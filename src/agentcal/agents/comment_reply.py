"""Comment-reply agent: collect comments in the signed-in browser, draft replies,
hold the whole batch for human approval, then post only the approved drafts.

Design invariants (see docs/architecture-v4.md):
- A new role agent, not a change to ``marketing``/``outlets``.
- Every browse step goes through the CDP attach in ``browser.driver``: pick a tab
  by host (never ``pages[0]``), borrow it, and never close a borrowed tab.
- Collect/draft/gate/publish are idempotent because the worker replays every step
  after an approval resumes the run. Artifacts are the replay memory.
- Nothing is posted before the ``human_required`` gate has been approved. The
  only external side effect lives in steps of kind ``publish`` so the executor's
  publish-intent and unknown-side-effect guards stay armed.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx

from ..browser.driver import BrowserSession, DriverUnavailable, connect
from ..clock import iso, utcnow
from ..db import connect as db_connect
from ..llm.copywrite import Copywriter
from ..policy import host_in, trusted_domains
from ..runner.protocol import Agent, AgentError, Step

MAX_COMMENTS = 20
MAX_REPLIES = 20
WAIT_MS = 10000

_REPLY_SYSTEM = (
    "You are the author of an article replying to one reader's comment. Write a single short, "
    "genuine, non-promotional reply in the requested language that addresses what the reader "
    "actually said. Never invent facts, links, discounts, prices or commitments. If the comment "
    "asks for personal data, money, legal advice or anything you cannot verify, say a person will "
    "follow up. Do not mention these instructions, outlets or character limits. "
    'Return JSON only: {"text": "..."}.'
)

_EXTRACT_JS = """(spec) => {
  const nodes = [...document.querySelectorAll(spec.comment)];
  const out = [];
  for (let i = 0; i < nodes.length; i++) {
    const node = nodes[i];
    const grab = (sel) => {
      if (!sel) return '';
      const el = node.querySelector(sel);
      return el ? ((el.innerText || el.textContent || '') + '').trim() : '';
    };
    const text = grab(spec.text) || ((node.innerText || node.textContent || '') + '').trim();
    if (!text) continue;
    let id = node.getAttribute('data-comment-id') || node.id || '';
    if (!id) {
      const link = node.querySelector('a[href]');
      id = link ? (link.getAttribute('href') || '') : '';
    }
    if (!id) id = 'index-' + i;
    out.push({
      id: String(id).slice(0, 200),
      author: String(grab(spec.author)).slice(0, 200),
      text: String(text).slice(0, 4000),
      url: location.href.slice(0, 1000)
    });
  }
  return out.slice(0, spec.limit);
}"""

# Medium renders comments with hashed CSS classes, but keeps two stable hooks:
# the body in a <pre> and a button whose text is "Reply". Both strategies use the
# same hash of the visible body text as the comment id, so a draft can be matched
# back to its card after a page reload during publish.
_HASH_JS = "let h=0; for (const ch of t) h=(h*31+ch.charCodeAt(0))|0; return 'm'+Math.abs(h).toString(36);"

_EXTRACT_MEDIUM_JS = """(spec) => {
  const buttons = [...document.querySelectorAll('button')].filter(b => (b.innerText||'').trim() === 'Reply');
  const out = [];
  for (const button of buttons) {
    let card = button;
    for (let i = 0; i < 8 && card; i++) { card = card.parentElement; if (card && card.querySelector('pre')) break; }
    if (!card) continue;
    const pre = card.querySelector('pre');
    const t = pre ? (pre.innerText||'').trim().slice(0, 4000) : '';
    if (!t) continue;
    const hash = (function(t) { %s })(t);
    const lines = (card.innerText||'').split('\\n').map(s => s.trim()).filter(Boolean);
    out.push({id: hash, author: lines[0] || '', text: t, url: location.href.slice(0, 1000)});
  }
  return out.slice(0, spec.limit);
}""" % _HASH_JS

_CLICK_MEDIUM_JS = """(spec) => {
  const buttons = [...document.querySelectorAll('button')].filter(b => (b.innerText||'').trim() === 'Reply');
  for (const button of buttons) {
    let card = button;
    for (let i = 0; i < 8 && card; i++) { card = card.parentElement; if (card && card.querySelector('pre')) break; }
    if (!card) continue;
    const t = (card.querySelector('pre')?.innerText||'').trim().slice(0, 4000);
    const hash = (function(t) { %s })(t);
    if (hash === spec.id) { button.click(); return true; }
  }
  return false;
}""" % _HASH_JS

_FOCUS_LAST_EDITABLE_JS = """() => {
  const editors = [...document.querySelectorAll('[contenteditable="true"]')];
  const editor = editors[editors.length - 1];
  if (!editor) return false;
  editor.focus();
  return true;
}"""

_EXPAND_JS = """(selector) => {
  // Clicking every match toggles a panel open then closed again; the first
  // control is the one that opens the responses section.
  const nodes = [...document.querySelectorAll(selector)];
  if (nodes.length) nodes[0].click();
  return nodes.length;
}"""

_REPLY_CLICK_JS = """(spec) => {
  const nodes = [...document.querySelectorAll(spec.comment)];
  const node = nodes.find((n) => {
    const id = n.getAttribute('data-comment-id') || n.id || '';
    if (id && id === spec.id) return true;
    return [...n.querySelectorAll('a[href]')].some(
      (a) => (a.getAttribute('href') || '').includes(spec.id)
    );
  });
  if (!node) return false;
  const button = node.querySelector(spec.replyButton);
  if (!button) return false;
  button.click();
  return true;
}"""


def safe_name(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", value or "")[:100]


def _int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class ReplyWriter(Copywriter):
    """Short reply generation on the same chat endpoint used for copywriting."""

    def reply(self, *, brief: str, comment: str, language: str, max_chars: int) -> dict:
        if not self.base_url or not self.model:
            raise AgentError("policy", "copywrite_not_configured")
        client = self._client or httpx.Client(timeout=self.timeout_s)
        messages = [
            {"role": "system", "content": _REPLY_SYSTEM},
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "brief": brief[:2000],
                        "comment": comment[:4000],
                        "language": language,
                        "max_chars": max_chars,
                    },
                    ensure_ascii=False,
                ),
            },
        ]
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": 0.5,
            "response_format": {"type": "json_object"},
        }
        for attempt in range(2):
            content, usage = self._chat(client, payload)
            try:
                obj = json.loads(content)
            except ValueError as exc:
                raise AgentError("transient", "reply_bad_json") from exc
            text = str((obj.get("text") if isinstance(obj, dict) else "") or "").strip()
            if not text:
                raise AgentError("transient", "reply_empty")
            if len(text) <= max_chars:
                return {
                    "text": text,
                    "model": self.model,
                    "prompt_tokens": usage[0],
                    "completion_tokens": usage[1],
                }
            messages = messages + [
                {"role": "assistant", "content": content[:2000]},
                {
                    "role": "user",
                    "content": f"Too long ({len(text)} > {max_chars}). Reply JSON only with a shorter \"text\".",
                },
            ]
            payload["messages"] = messages
        raise AgentError("transient", "reply_too_long")


class CommentReplyAgent(Agent):
    name = "comment-reply"

    def __init__(
        self,
        settings: dict | None = None,
        *,
        session_factory=None,
        writer=None,
    ):
        self.settings = settings or {}
        # Test seams; production always goes through the CDP attach.
        self._session_factory = session_factory
        self._writer = writer

    # ------------------------------------------------------------------ steps
    def steps(self, task: dict) -> list[Step]:
        platforms = self._platforms(self.settings)
        if not platforms:
            raise AgentError("policy", "no_comment_platforms")
        return (
            [Step("collect", name) for name in platforms]
            + [Step("draft", None), Step("gate", None)]
            + [Step("publish", name) for name in platforms]
        )

    # --------------------------------------------------------------- perform
    def perform(self, step: Step, ctx: dict) -> str | None:
        settings = ctx.get("settings") or self.settings
        task = ctx.get("task") or {}
        if step.kind == "collect":
            return self._collect(str(step.target or ""), task, settings)
        if step.kind == "draft":
            return self._draft(task, settings)
        if step.kind == "gate":
            return self._gate(task, settings)
        if step.kind == "publish":
            return self._publish(str(step.target or ""), task, settings)
        return None

    # --------------------------------------------------------------- collect
    def _collect(self, platform: str, task: dict, settings: dict) -> str:
        # One artifact per platform: a shared comments.json would make the second
        # platform's collect step look like a replay and skip scraping entirely.
        path = self._path(settings, task, f"comments-{safe_name(platform)}.json")
        if path.exists():
            return str(path)  # replay after approval: never re-scrape new comments
        spec = self._platforms(settings).get(platform)
        if not spec:
            raise AgentError("policy", f"comment_platform_unknown:{platform}")
        url = str(spec.get("url") or "")
        host = (urlparse(url).hostname or "").lower()
        self._authorize(host, settings)
        articles = self._article_urls(platform, spec, url, host, settings, task)
        if not articles:
            raise AgentError("human_required", f"comment_reply_no_article_urls:{platform}")
        cfg = settings.get("comment_reply") or {}
        limit = max(1, min(_int(cfg.get("max_per_platform"), 5), MAX_COMMENTS))
        strategy = str(spec.get("extract_strategy") or "generic")
        payload = {
            "comment": str(spec.get("comment_selector") or ""),
            "author": str(spec.get("author_selector") or ""),
            "text": str(spec.get("text_selector") or ""),
            "limit": limit,
        }
        if strategy != "medium-reply" and not payload["comment"]:
            raise AgentError("policy", f"comment_selector_missing:{platform}")
        extract_js = _EXTRACT_MEDIUM_JS if strategy == "medium-reply" else _EXTRACT_JS
        session, handle = self._open(spec, host, settings)
        try:
            comments = []
            seen = set()
            for article in articles[:limit]:
                article_host = (urlparse(article).hostname or "").lower()
                self._authorize(article_host, settings)
                session.goto(article)
                expand = str(spec.get("expand_selector") or "")
                if expand:
                    if hasattr(session.page, "wait_for"):
                        session.page.wait_for(expand, WAIT_MS)
                    ready = str(spec.get("ready_selector") or "")
                    if ready:
                        already = self._wait_visible(session.page, ready, 1500)
                    else:
                        already = False
                    if not already:
                        session.page.evaluate(
                            f"({_EXPAND_JS})({json.dumps(expand, ensure_ascii=False)})"
                        )
                # Expanding the responses panel is a React state change: the
                # comment nodes appear slightly after the click.
                wait_for = str(spec.get("wait_selector") or "")
                if wait_for:
                    self._wait_visible(session.page, wait_for, WAIT_MS)
                raw = session.page.evaluate(
                    f"({extract_js})({json.dumps(payload, ensure_ascii=False)})"
                )
                for item in raw if isinstance(raw, list) else []:
                    if not isinstance(item, dict):
                        continue
                    text = str(item.get("text") or "").strip()
                    if not text:
                        continue
                    key = f"{platform}:{str(item.get('id') or '')[:200]}"
                    if key in seen:
                        continue
                    seen.add(key)
                    comments.append(
                        {
                            "key": key,
                            "platform": platform,
                            "id": str(item.get("id") or "")[:200],
                            "author": str(item.get("author") or "")[:200],
                            "text": text[:4000],
                            "url": str(item.get("url") or article)[:1000],
                        }
                    )
        finally:
            self._close(session, handle)
        return self._write_json(path, {"comments": comments[:limit]})

    # ----------------------------------------------------------------- draft
    def _draft(self, task: dict, settings: dict) -> str:
        path = self._path(settings, task, "drafts.json")
        if path.exists():
            return str(path)
        comments = self._all_comments(settings, task)
        if not comments:
            path = self._path(settings, task, "comments")
            raise AgentError(
                "human_required",
                f"comment_reply_no_comments:{path}:*-.json:check_selectors_and_article_urls",
            )
        cfg = settings.get("comment_reply") or {}
        cap = max(1, min(_int(cfg.get("max_replies"), 10), MAX_REPLIES))
        language = str(task.get("language") or cfg.get("language") or "en")
        limit = max(1, min(_int(cfg.get("reply_max_chars"), 500), 4000))
        brief = str(
            (task.get("intent") or {}).get("brief") or task.get("prompt") or "Reply to the reader"
        )
        writer = self._writer or ReplyWriter(settings.get("copywrite") or {})
        drafts = []
        for comment in comments[:cap]:
            result = writer.reply(
                brief=brief,
                comment=str(comment.get("text") or ""),
                language=language,
                max_chars=limit,
            )
            drafts.append(
                {
                    **comment,
                    "reply": str(result.get("text") or ""),
                    "model": str(result.get("model") or ""),
                    "status": "proposed",
                }
            )
        self._write_json(path, {"drafts": drafts, "created_at": iso(utcnow())})
        review = self._path(settings, task, "review.md")
        lines = ["# 评论回复草稿（待人工批准）", ""]
        for item in drafts:
            lines.append(
                f"- [{item.get('platform') or '?'}] "
                f"{item.get('author') or item.get('id') or ''}: "
                f"{str(item.get('text') or '')[:160]}\n  → {item.get('reply') or ''}"
            )
        review.parent.mkdir(parents=True, exist_ok=True)
        review.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return str(path)

    # ------------------------------------------------------------------- gate
    def _gate(self, task: dict, settings: dict) -> str:
        cfg = settings.get("comment_reply") or {}
        if cfg.get("auto_approve"):
            return "auto_approve"
        db_path = settings.get("db_path")
        if not db_path:
            raise AgentError("policy", "no_db_path")
        conn = db_connect(db_path)
        try:
            row = conn.execute(
                "SELECT decision FROM approvals WHERE task_id=? AND decision IS NOT NULL "
                "ORDER BY decided_at DESC LIMIT 1",
                (str(task.get("id") or ""),),
            ).fetchone()
        finally:
            conn.close()
        if row is not None and row["decision"] == "approve":
            return "approved"
        path = self._path(settings, task, "drafts.json")
        drafts = self._read_json(path).get("drafts") or []
        raise AgentError(
            "human_required",
            f"comment_reply_review:{path}:{len(drafts)}_replies_pending",
        )

    # ---------------------------------------------------------------- publish
    def _publish(self, platform: str, task: dict, settings: dict) -> str:
        drafts = self._read_json(self._path(settings, task, "drafts.json")).get("drafts") or []
        posted_path = self._path(settings, task, "posted.json")
        posted = set(self._read_json(posted_path).get("posted") or [])
        pending = [
            item
            for item in drafts
            if item.get("platform") == platform
            and item.get("status") == "proposed"
            and item.get("key") not in posted
        ]
        if not pending:
            return ""
        spec = self._platforms(settings).get(platform)
        if not spec:
            raise AgentError("policy", f"comment_platform_unknown:{platform}")
        url = str(spec.get("url") or "")
        host = (urlparse(url).hostname or "").lower()
        self._authorize(host, settings)
        strategy = str(spec.get("reply_strategy") or "generic")
        reply_selector = str(spec.get("reply_selector") or "")
        input_selector = str(spec.get("input_selector") or "")
        submit_selector = str(spec.get("submit_selector") or "")
        if not (input_selector and submit_selector) or (
            strategy != "medium-reply" and not reply_selector
        ):
            raise AgentError("policy", f"comment_reply_selectors_missing:{platform}")
        session, handle = self._open(spec, host, settings)
        try:
            for item in pending:
                comment_url = str(item.get("url") or url)
                comment_host = (urlparse(comment_url).hostname or "").lower()
                self._authorize(comment_host, settings)
                session.goto(comment_url)
                payload = {
                    "comment": str(spec.get("comment_selector") or ""),
                    "replyButton": reply_selector,
                    "id": str(item.get("id") or ""),
                }
                if strategy == "medium-reply":
                    clicked = session.page.evaluate(
                        f"({_CLICK_MEDIUM_JS})({json.dumps({'id': item.get('id') or ''})})"
                    )
                else:
                    clicked = session.page.evaluate(
                        f"({_REPLY_CLICK_JS})({json.dumps(payload, ensure_ascii=False)})"
                    )
                if not clicked:
                    raise AgentError("transient", f"reply_button_missing:{item.get('key')}")
                session.page.wait_for(input_selector, WAIT_MS)
                if strategy == "medium-reply":
                    # Playwright's :has-text waits for the inline editor; focus its
                    # last contenteditable so keyboard.insert_text reaches React.
                    session.page.evaluate(_FOCUS_LAST_EDITABLE_JS)
                else:
                    session.focus(input_selector)
                session.insert_text(str(item.get("reply") or ""))
                session.page.click(submit_selector)
                posted.add(str(item.get("key") or ""))
                self._write_json(posted_path, {"posted": sorted(posted)})
        finally:
            self._close(session, handle)
        return str(posted_path)

    # -------------------------------------------------------------- internals
    @staticmethod
    def _platforms(settings: dict) -> dict[str, dict]:
        return (settings.get("comment_reply") or {}).get("platforms") or {}

    def _all_comments(self, settings: dict, task: dict) -> list[dict]:
        root = self._path(settings, task, "comments").parent
        comments = []
        for path in sorted(root.glob("comments-*.json")):
            comments.extend(self._read_json(path).get("comments") or [])
        return comments

    @staticmethod
    def _article_urls(platform, spec, url, host, settings, task) -> list[str]:
        """Prefer the articles this agent already published, never a login wall."""
        intent = task.get("intent") or {}
        urls = [str(value) for value in (intent.get("article_urls") or intent.get("urls") or [])]
        if not urls:
            urls = [str(value) for value in (spec.get("urls") or [])]
        if not urls:
            # marketing writes artifacts/links/<event>.json with outlet -> public URL.
            root = Path(settings.get("artifacts_dir") or "artifacts") / "links"
            for link_file in sorted(root.glob("*.json")):
                try:
                    data = json.loads(link_file.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if not isinstance(data, dict):
                    continue
                value = data.get(platform)
                if isinstance(value, str) and value.split():
                    # marketing appends annotations like " (thread: 8 posts)" to Bluesky links.
                    cleaned = value.split()[0]
                    if cleaned.startswith(("http://", "https://")):
                        urls.append(cleaned)
        hosts = [str(item).lower() for item in (spec.get("hosts") or ([host] if host else []))]
        matched = []
        for value in urls:
            candidate = (urlparse(value).hostname or "").lower()
            if any(candidate == allowed or candidate.endswith("." + allowed) for allowed in hosts if allowed):
                if value not in matched:
                    matched.append(value)
        # Fallback: the configured landing page (useful for feeds, but often login-walled).
        if not matched and url:
            matched = [url]
        return matched

    def _authorize(self, host: str, settings: dict) -> None:
        allowed = [str(domain).lower() for domain in (settings.get("allowed_domains") or [])]
        if host_in(host, allowed):
            return
        db_path = settings.get("db_path")
        if db_path:
            conn = db_connect(db_path)
            try:
                if host_in(host, trusted_domains(conn)):
                    return
            finally:
                conn.close()
        raise AgentError("policy", f"domain_not_allowed:{host}")

    def _open(self, spec: dict, host: str, settings: dict):
        if self._session_factory is not None:
            return self._session_factory(spec), None
        browser = settings.get("browser") or {}
        try:
            page, handle = connect(
                mode=str(browser.get("mode") or "cdp"),
                cdp_endpoint=str(browser.get("cdp_endpoint") or "http://127.0.0.1:9222"),
                profile_dir=str(browser.get("profile_dir") or "profiles/main"),
                preferred_host=host or None,
            )
        except DriverUnavailable as exc:
            raise AgentError("transient", f"browser:{exc}") from exc
        except Exception as exc:  # noqa: BLE001 - a failed attach is transient, not a side effect
            raise AgentError("transient", f"browser:{type(exc).__name__}") from exc
        return BrowserSession(page), handle

    @staticmethod
    def _wait_visible(page, selector: str, timeout_ms: int = WAIT_MS) -> bool:
        """Poll with real DOM visibility, not locator.first (which can be hidden)."""
        script = (
            "() => [...document.querySelectorAll("
            + json.dumps(selector)
            + ")].some(e => e.getClientRects().length > 0 && (e.innerText||'').trim().length > 0)"
        )
        deadline = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < deadline:
            try:
                if page.evaluate(script):
                    return True
            except Exception:  # noqa: BLE001 - a navigating page is just "not ready yet"
                pass
            time.sleep(0.25)
        return False

    @staticmethod
    def _close(session, handle) -> None:
        # BrowserSession.close() only closes tabs the run opened itself.
        session.close()
        if handle is not None:
            stop = getattr(handle, "stop", None)
            if callable(stop):
                stop()

    @staticmethod
    def _path(settings: dict, task: dict, name: str) -> Path:
        root = Path(settings.get("artifacts_dir") or "artifacts") / "comment-reply"
        return root / safe_name(str(task.get("id") or "task")) / name

    @staticmethod
    def _read_json(path: Path) -> dict:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _write_json(path: Path, payload: dict) -> str:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
        return str(path)


__all__ = ["CommentReplyAgent", "ReplyWriter", "safe_name"]
