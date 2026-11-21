"""Declarative browser outlets: X, Bluesky, Medium and LinkedIn share one step engine."""
from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import urlparse

from ...browser.driver import BrowserSession
from ...runner.protocol import AgentError, Step
from ..domains import check_domain
from .base import (
    Outlet,
    canonical_text,
    draft_text,
    first_line_title,
    markdown_to_html,
    rich_text,
    strip_numbered_headings,
)

MEDIUM_DRAFT = re.compile(r"/p/([0-9a-f]+)/(?:edit|submission)")
_HEADING_TAG = re.compile(r"<h[1-6]>")
_HEADING_TAGS = ("h2", "h3", "h4")
_PUBLISH_BLOCKED = re.compile(r"(?i)maximum number of stories|try to publish or schedule again")
_RETRY_AFTER = re.compile(r"(?i)in\s+(\d+)\s+(day|hour|minute)")
_RETRY_UNIT_S = {"day": 86400, "hour": 3600, "minute": 60}
# Editing ops skipped when a saved draft is already at the publish stage.
_PUBLISH_ONLY_SKIP = frozenset(
    {"clear_editor", "clear_dom", "type_title", "press_enter", "type_text", "verify_text"}
)


def retry_after_seconds(notice: str) -> int:
    """The banner's \"again in 24 hours\" as seconds; a full day when it is silent."""
    match = _RETRY_AFTER.search(notice or "")
    if match is None:
        return 24 * 3600
    return int(match.group(1)) * _RETRY_UNIT_S[match.group(2).lower()]
_ALERT_TEXT = """(() => { const el = document.querySelector("[role='alert']"); return el ? el.innerText : ''; })()"""

BUILTIN_SITES = {
    "x": {
        "compose_url": "https://x.com/compose/post",
        "max_chars": 280,
        "length": "twitter",
        "length_note": (
            "Write a thread of 3-8 posts. Every post must stay within max_chars "
            "(CJK characters count as 2, every URL counts as 23). Separate posts with "
            "a line containing only ---. The first post must stand alone as the hook."
        ),
        "thread": True,
        "thread_selector": "[data-testid='tweetTextarea_%d']",
        "thread_add": "[data-testid='addButton']",
        "thread_max_parts": 8,
        "file_selector": "input[type='file'][data-testid='fileInput']",
        "media_ready": "[data-testid='attachments'] img, [data-testid='attachments'] video",
        "max_images": 4,
        "ops": [
            {"op": "goto", "target": "compose_url"},
            {"op": "clear_text", "selector": "thread_selector_0"},
            {"op": "thread"},
            {"op": "publish", "selector": "[data-testid='tweetButton']"},
            {"op": "wait_optional", "selector": "[data-testid='toast']"},
        ],
    },
    "bluesky": {
        "compose_url": "https://bsky.app/",
        "max_chars": 300,
        "file_selector": "input[type='file']",
        "media_open": ["button[aria-label='Add media to post']"],
        "media_ready": "[role=dialog] img[src^='data:image']",
        "max_images": 4,
        "ops": [
            {"op": "goto", "target": "compose_url"},
            {"op": "click", "selector": "button[aria-label='Compose new post']"},
            {"op": "type_text", "selector": "div[contenteditable='true']"},
            {"op": "verify_text", "selector": "div[contenteditable='true']"},
            {"op": "publish", "selector": "button[aria-label='Publish posts']"},
            {"op": "wait_optional", "selector": "[data-testid='toast']"},
        ],
    },
    "medium": {
        "compose_url": "https://medium.com/new-story",
        "max_chars": 20000,
        # A failed publish must retry the same draft, never open another /new-story tab.
        "reuse_draft": True,
        "file_selector": "input[type='file']",
        # The insert menu's "+" is hover-only and off-screen; a pasted file uploads too.
        "media_paste": True,
        # The first image of an empty draft is a leading figure without the
        # editorImageParagraph testid, so match any uploaded image in the body.
        "media_ready": "div.postArticle-content figure img[src^='http']",
        "max_images": 6,
        "draft_selector": "div.postArticle-content",
        "title_selector": "h3[data-testid='editorTitleParagraph']",
        "text_selector": "p[data-testid='editorParagraphText']",
        "title_from": "first_line",
        # LLM copy sometimes numbers section headings; Medium turns them into lists.
        "strip_numbered_headings": True,
        # Paste the copy as HTML so Medium renders its own headings and bold runs;
        # "###" maps to its sub-heading level and "##" to its heading level.
        "rich_paste": True,
        "heading_levels": {2: 2, 3: 4},
        "click_before_type": True,
        "paragraphs": True,
        "upload_after": "verify_text",
        "ops": [
            {"op": "goto", "target": "compose_url"},
            {"op": "wait_visible", "selector": "title_selector"},
            {"op": "clear_editor", "selector": "draft_selector"},
            {"op": "clear_dom", "selector": "span.defaultValue"},
            {"op": "type_title", "selector": "title_selector"},
            {"op": "press_enter"},
            {"op": "type_text", "selector": "text_selector"},
            {"op": "verify_text", "selector": "draft_selector"},
            {"op": "publish", "selector": "button[data-action='show-prepublish']"},
            {"op": "wait_visible", "selector": "button:text-is('Schedule for later')"},
            # The submission route carries the draft id; save it before the irreversible click.
            {"op": "save_draft"},
            # The submission page's own button; the hidden header button no longer matches.
            {"op": "publish", "selector": "button:text-is('Publish')"}, 
            {"op": "wait_optional", "selector": "[data-testid='toast']"},
            # A disabled Publish button or a quota banner must block, never pass.
            {"op": "verify_published"},
        ],
    },
    "linkedin": {
        "compose_url": "https://www.linkedin.com/feed/?shareActive=true",
        "max_chars": 3000,
        "file_selector": "input[type='file']",
        "max_images": 9,
        # The composer has no file input until the Media button opens the picker.
        "media_open": ["button[aria-label='Media'], button[aria-label='メディア']"],
        # A picked image opens a crop editor that must be confirmed before posting.
        "media_confirm": ["dialog[open] button:has-text('Next'), dialog[open] button:has-text('次へ')"],
        "ops": [
            {"op": "goto", "target": "compose_url"},
            {"op": "type_text", "selector": "dialog[open] div[contenteditable='true']"},
            {"op": "verify_text", "selector": "dialog[open] div[contenteditable='true']"},
            {"op": "publish", "selector": "button:has(span:text-is('投稿')), button:has(span:text-is('Post'))"},
            {"op": "wait_optional", "selector": "[role='alert']"},
        ],
    },
}

# twitter-text weighted ranges: these count as two units, everything else as one.
_WIDE_RANGES = (
    (0x1100, 0x115F),
    (0x2011, 0x2011),
    (0x2E80, 0xA4CF),
    (0xAC00, 0xD7A3),
    (0xF900, 0xFAFF),
    (0xFE10, 0xFE19),
    (0xFE30, 0xFE6F),
    (0xFF00, 0xFF60),
    (0xFFE0, 0xFFE6),
    (0x1F200, 0x1F2FF),
    (0x1F300, 0x1F64F),
    (0x1F680, 0x1F6FF),
    (0x1F900, 0x1F9FF),
    (0x1FA70, 0x1FAFF),
    (0x20000, 0x2FFFD),
    (0x30000, 0x3FFFD),
)
_URL_RE = re.compile(r"https?://\S+")


def _weighted(segment: str) -> int:
    total = 0
    for char in segment:
        code = ord(char)
        total += 2 if any(low <= code <= high for low, high in _WIDE_RANGES) else 1
    return total


def twitter_length(text: str) -> int:
    """Approximate twitter-text weighted length: wide chars count 2, links count 23."""
    text = text or ""
    total = 0
    start = 0
    for match in _URL_RE.finditer(text):
        total += _weighted(text[start : match.start()]) + 23
        start = match.end()
    return total + _weighted(text[start:])


_THREAD_BREAK = re.compile(r"(?m)^[ \t]*---[ \t]*$")
_VIDEO_MIME = ("video/",)
_VIDEO_SUFFIX = (".mp4", ".mov", ".m4v", ".webm")


def split_thread(text: str) -> list[str]:
    """Split a generated thread on its own ``---`` lines, dropping empty parts."""
    return [part.strip() for part in _THREAD_BREAK.split(text or "") if part.strip()]


def is_video(media: dict) -> bool:
    mime = str(media.get("mime") or "").lower()
    suffix = Path(str(media.get("path") or "")).suffix.lower()
    return mime.startswith(_VIDEO_MIME) or suffix in _VIDEO_SUFFIX


def _window(text: str, index: int, before: int = 40, after: int = 60) -> str:
    return text[max(0, index - before) : index + after]


def make_session(settings: dict, compose_url: str) -> BrowserSession:
    from ...browser.driver import connect

    browser = settings.get("browser") or {}
    page, handle = connect(
        mode=browser.get("mode", "cdp"),
        cdp_endpoint=browser.get("cdp_endpoint", "http://127.0.0.1:9222"),
        profile_dir=browser.get("profile_dir", "profiles/main"),
        preferred_host=urlparse(compose_url).hostname,
    )
    session = BrowserSession(page)
    session.handle = handle
    return session


class DeclarativeOutlet(Outlet):
    needs_profile = True
    content_format = "plain"

    def __init__(self, name: str, spec: dict | None = None, settings: dict | None = None):
        if name not in BUILTIN_SITES:
            raise AgentError("policy", f"unknown_outlet:{name}")
        self.name = name
        self.settings = settings or {}
        self.spec = {**BUILTIN_SITES[name], **(spec or {})}
        self.max_chars = int(self.spec.get("max_chars") or 20000)
        self._session: BrowserSession | None = None
        self._draft_path: Path | None = None
        self._reused_draft = False
        self._content_ready = False
        self._publish_ready = False

    def measure(self, text: str) -> int:
        if self.spec.get("thread"):
            parts = split_thread(text)
            if len(parts) > int(self.spec.get("thread_max_parts") or 8):
                return self.max_chars + 1
            return max((twitter_length(part) for part in parts), default=0)
        if self.spec.get("length") == "twitter":
            return twitter_length(text)
        return len(text)

    @property
    def length_note(self) -> str:
        return str(self.spec.get("length_note") or "")

    def steps(self, task: dict) -> list[Step]:
        self._check_domain(self.spec["compose_url"])
        self._draft_path = self._draft_file(task)
        self._reused_draft = bool(self._draft_path and self._draft_path.exists())
        self._content_ready = False
        self._publish_ready = self._draft_is_publish_ready()
        ops = list(self._ops_for(self.spec))
        # A draft that reached prepublish needs no rewriting: a retry just opens
        # it and clicks Publish. Rewriting risks clobbering a good draft.
        if self._publish_ready:
            ops = [op for op in ops if op["op"] not in _PUBLISH_ONLY_SKIP]
        media = self._media(task)
        if (
            media
            and self.spec.get("file_selector")
            and not self.spec.get("thread")
            and not self._publish_ready
        ):
            anchor = str(self.spec.get("upload_after") or "goto")
            at = max((i for i, op in enumerate(ops) if op["op"] == anchor), default=-1) + 1
            ops.insert(at, {"op": "upload_files", "target": self.spec["file_selector"]})
        return [Step(op["op"], self._resolve(op)) for op in ops]

    def perform(self, step: Step, ctx: dict) -> str | None:
        session = self._session_obj()
        text = (ctx.get("content") or "").strip()
        if not text:
            raise AgentError("policy", "empty_text")
        task = ctx.get("task") or {}
        fallback_title = str(ctx.get("title") or task.get("title") or "").strip()
        title, body = self._content(text, fallback_title)
        if step.kind == "goto":
            self._goto(session, step.target or self.spec["compose_url"])
            if self._publish_ready and MEDIUM_DRAFT.search(self._location(session)) is None:
                # The saved draft vanished: never publish a blank story in its place.
                raise AgentError("human_required", "publish_draft_unavailable")
            return None
        if step.kind == "clear_text":
            self._clear_text(session, step.target or "")
            return None
        if step.kind == "save_draft":
            self._save_draft(session)
            self._mark_publish_ready(session)
            return None
        if step.kind == "clear_editor":
            # A reused draft already holds the sealed copy; retyping it would duplicate text.
            if self._reused_draft:
                selector = step.target or ""
                expected = f"{title}\n{body}" if title else body
                actual = session.read_text(selector)
                compare = self._compare()
                self._content_ready = compare(actual) == compare(expected)
                if self._content_ready and self.spec.get("rich_paste"):
                    # The words can match while the formatting is gone: a draft typed
                    # before the rich paste carries no headings, so it must be rewritten.
                    self._content_ready = self._rich_ready(session, body)
                if not self._content_ready:
                    self._clear_editor(session, selector)
            return None
        if step.kind == "wait_visible":
            try:
                session.wait_for(step.target or "", 20000)
            except Exception as exc:  # noqa: BLE001 - an absent control is a human hand-off
                raise AgentError("human_required", f"wait_timeout:{step.target}") from exc
            # The editor is up: /new-story has redirected, so record the draft now.
            self._save_draft(session)
            return None
        if step.kind == "thread":
            self._publish_thread(session, self._thread_parts(text), ctx)
            return None
        if step.kind in ("click", "publish", "media_confirm"):
            session.click_selector(step.target or "")
            return None
        if step.kind == "click_optional":
            try:
                session.click_selector(step.target or "")
            except Exception:  # noqa: BLE001 - optional confirmation button
                return None
            return None
        if step.kind == "clear_dom":
            session.remove_elements(step.target or "")
            return None
        if step.kind == "clear_draft":
            session.clear_editor(step.target or "")
            return None
        if step.kind == "press_enter":
            if not self._content_ready:
                session.press_key("Enter")
            return None
        if step.kind == "upload_files":
            paths = self._media_paths(self._media(ctx))
            if paths:
                self._attach(session, step.target or "", paths)
            return None
        if step.kind == "type_title":
            if title and not self._content_ready and not self._title_ready(session, step.target or "", title):
                session.type_into(step.target or "", title, click_first=self._click_first())
            return None
        if step.kind == "type_text":
            if not self._content_ready:
                self._type_body(session, step.target or "", title, body)
                # The editor only mints the /p/<id> URL once the draft is autosaved.
                self._save_draft(session, tries=16)
            return None
        if step.kind == "verify_text":
            expected = f"{title}\n{body}" if title else body
            actual = session.read_text(step.target or "")
            compare = self._compare()
            if compare(actual) != compare(expected):
                raise AgentError("human_required", self._mismatch_detail(session, expected, actual))
            return None
        if step.kind == "wait_optional":
            try:
                session.wait_for(step.target or "", 20000)
            except Exception:  # noqa: BLE001 - success does not require the toast
                return None
            return None
        if step.kind == "verify_published":
            self._verify_published(session)
            return None
        raise AgentError("policy", f"unknown_step:{step.kind}")

    def _verify_published(self, session: BrowserSession) -> None:
        """A quota banner means the Publish click was refused, not that it worked."""
        evaluate = getattr(session, "evaluate", None)
        if not callable(evaluate):
            return
        notice = ""
        try:
            notice = " ".join(str(evaluate(_ALERT_TEXT) or "").split())
        except Exception:  # noqa: BLE001 - an unreadable banner only skips the check
            notice = ""
        if notice and _PUBLISH_BLOCKED.search(notice):
            seconds = retry_after_seconds(notice)
            raise AgentError(
                "human_required",
                f"defer:retry_after_s={seconds}:publish_blocked:{notice[:160]}",
            )

    def _type_body(self, session: BrowserSession, selector: str, title: str, body: str) -> None:
        if not self.spec.get("paragraphs"):
            session.type_into(selector, body, click_first=self._click_first())
            return
        # A cleared reused draft has no empty body paragraph yet; recreate it
        # before a click-first paste waits 30s on a locator Medium never minted.
        self._ensure_body_paragraph(session, selector)
        # One paste, not one Enter per paragraph: the editor re-renders asynchronously
        # and its caret jumps back to the title, rotating the article.
        if self.spec.get("rich_paste"):
            session.paste_html(
                selector,
                markdown_to_html(body, self.spec.get("heading_levels")),
                body,
                click_first=self._click_first(),
            )
        else:
            session.paste_text(selector, body, click_first=self._click_first())
        compare = self._compare()
        expected = f"{title}\n{body}" if title else body
        target = str(self.spec.get("draft_selector") or selector)
        sleep = getattr(session, "sleep", None)
        for _ in range(5):
            if compare(session.read_text(target)) == compare(expected) or not callable(sleep):
                return
            sleep(0.4)  # the editor applies a paste after its own render pass

    def _ensure_body_paragraph(self, session: BrowserSession, selector: str) -> None:
        """Give a cleared reused draft a fresh body paragraph before pasting.

        Medium only tags an empty paragraph with editorParagraphText once the
        caret sits in the body. _clear_editor wipes a reused draft's whole
        document, so the paragraph the click-first paste wants to click can be
        gone. Enter at the end of the title makes Medium mint a new one.
        """
        evaluate = getattr(session, "evaluate", None)
        if not callable(evaluate):
            return
        try:
            present = bool(evaluate(f"document.querySelector({json.dumps(selector)}) !== null"))
        except Exception:  # noqa: BLE001 - an unreadable page still tries the paste
            return
        if present:
            return
        title_selector = str(self.spec.get("title_selector") or "")
        try:
            if title_selector:
                session.click_selector(title_selector)
                session.press_key("End")
                session.press_key("Enter")
            else:
                session.click_selector(str(self.spec.get("draft_selector") or selector))
        except Exception:  # noqa: BLE001 - let the paste itself report a real block
            return
        try:
            session.wait_for(selector, 5000)
        except Exception:  # noqa: BLE001 - a slow editor still gets the paste attempt
            pass

    def _mismatch_detail(self, session: BrowserSession, expected: str, actual: str) -> str:
        compare = self._compare()
        exp, act = compare(expected), compare(actual)
        index = 0
        limit = min(len(exp), len(act))
        while index < limit and exp[index] == act[index]:
            index += 1
        url = ""
        evaluate = getattr(session, "evaluate", None)
        if callable(evaluate):
            try:
                url = str(evaluate("location.href") or "")
            except Exception:  # noqa: BLE001 - diagnostics must not replace the block
                url = ""
        return f"content_mismatch@{url or '-'} exp[{_window(exp, index)}] got[{_window(act, index)}]"

    def _attach(self, session: BrowserSession, selector: str, paths: list[str]) -> None:
        openers = [str(item) for item in (self.spec.get("media_open") or [])]
        if self.spec.get("media_paste"):
            if not self._media_present(session):
                session.paste_files(paths)
        elif openers:
            session.upload_via_chooser(openers, paths)
        else:
            session.upload_files(selector, paths)
        for confirm in self.spec.get("media_confirm") or []:
            session.click_selector(str(confirm))
            session.wait_hidden(str(confirm), 30000)
        ready = str(self.spec.get("media_ready") or "")
        if ready:
            try:
                session.wait_for(ready, 45000)
            except Exception as exc:  # noqa: BLE001 - media must be attached before publishing
                raise AgentError("human_required", f"media_not_attached:{ready}") from exc

    def _media_present(self, session: BrowserSession) -> bool:
        """A reused draft already holds its image; pasting again would duplicate it."""
        ready = str(self.spec.get("media_ready") or "")
        evaluate = getattr(session, "evaluate", None)
        if not ready or not callable(evaluate):
            return False
        try:
            return bool(evaluate(f"document.querySelector({json.dumps(ready)}) !== null"))
        except Exception:  # noqa: BLE001 - an unreadable page just uploads again
            return False

    def _publish_thread(self, session: BrowserSession, parts: list[str], ctx: dict) -> None:
        if not parts:
            raise AgentError("policy", "empty_text")
        limit = int(self.spec.get("thread_max_parts") or 8)
        if len(parts) > limit:
            raise AgentError("policy", f"thread_too_long:{len(parts)}>{limit}")
        pattern = str(self.spec.get("thread_selector") or "[data-testid='tweetTextarea_%d']")
        first = pattern % 0
        self._type_part(session, first, parts[0])
        media = self._media_paths(self._media(ctx))
        if media:
            self._attach(session, str(self.spec.get("file_selector") or ""), media)
        add = str(self.spec.get("thread_add") or "[data-testid='addButton']")
        for index, part in enumerate(parts[1:], 1):
            session.click_selector(add)
            selector = pattern % index
            session.wait_for(selector, 20000)
            self._type_part(session, selector, part)

    def _type_part(self, session: BrowserSession, selector: str, text: str) -> None:
        session.type_into(selector, text, click_first=True)
        actual = session.read_text(selector)
        sleep = getattr(session, "sleep", None)
        for _ in range(2):
            if canonical_text(actual) == canonical_text(text) or not callable(sleep):
                break
            sleep(0.4)  # the editor mirrors its model asynchronously
            actual = session.read_text(selector)
        if canonical_text(actual) != canonical_text(text):
            raise AgentError("human_required", self._mismatch_detail(session, text, actual))

    def _clear_text(self, session: BrowserSession, selector: str) -> None:
        if not selector:
            return
        try:
            current = session.read_text(selector)
        except Exception:  # noqa: BLE001 - a missing draft is nothing to clear
            current = ""
        if current.strip():
            session.clear_editor(selector)

    def _clear_editor(self, session: BrowserSession, selector: str) -> None:
        """Clear the body while keeping the title block.

        Deleting the title too makes the editor drop the title element entirely, so
        the next type_title has no target and the retry dies on a missing selector.
        Selecting from the title's end keeps the title and deletes everything after it.
        """
        if not selector:
            return
        title_selector = str(self.spec.get("title_selector") or selector)
        try:
            session.click_selector(title_selector)
            session.press_key("End")
        except Exception:  # noqa: BLE001 - an absent title still leaves the body to clear
            try:
                session.click_selector(selector)
            except Exception:  # noqa: BLE001 - an empty draft has nothing to clear
                return
        session.press_key("ControlOrMeta+Shift+ArrowDown")
        session.press_key("Backspace")
        # Media blocks are not text: they survive the delete and republish as copies.
        session.remove_elements(f"{selector} figure")

    def _goto(self, session: BrowserSession, target: str) -> None:
        url = target
        if self._reused_draft and self._draft_path is not None:
            try:
                url = self._draft_path.read_text(encoding="utf-8").strip() or target
            except OSError:
                url = target
        session.goto(url)
        if self._reused_draft and self._draft_path and "/edit" not in self._location(session):
            # The saved draft was published or removed; start a fresh one instead.
            session.goto(str(self.spec["compose_url"]))
        self._save_draft(session)

    def _save_draft(self, session: BrowserSession, tries: int = 1) -> None:
        """Persist the draft id as soon as the editor mints it.

        Recording it only after the prepublish panel means a failure at verify or
        media upload orphans the draft and every retry opens yet another one.
        """
        if not self.spec.get("reuse_draft") or self._draft_path is None:
            return
        sleep = getattr(session, "sleep", None)
        for _ in range(max(tries, 1)):
            match = MEDIUM_DRAFT.search(self._location(session))
            if match:
                self._draft_path.parent.mkdir(parents=True, exist_ok=True)
                self._draft_path.write_text(
                    f"https://medium.com/p/{match.group(1)}/edit", encoding="utf-8"
                )
                return
            if tries <= 1 or not callable(sleep):
                return
            sleep(0.5)  # /new-story becomes /p/<id>/edit on the first autosave

    @staticmethod
    def _location(session: BrowserSession) -> str:
        evaluate = getattr(session, "evaluate", None)
        if not callable(evaluate):
            return ""
        try:
            return str(evaluate("location.href") or "")
        except Exception:  # noqa: BLE001 - an unreadable URL only disables draft reuse
            return ""

    def _media(self, ctx: dict) -> list[dict]:
        raw = ctx.get("media")
        if raw is None:
            raw = ctx.get("images") or []
        return [item for item in (raw or []) if isinstance(item, dict)]

    def _media_paths(self, media: list[dict]) -> list[str]:
        videos = [item for item in media if is_video(item)]
        images = [item for item in media if not is_video(item)]
        limit = int(self.spec.get("max_images") or 4)
        chosen = videos[:1] if videos else images[:limit]
        return [str(item.get("path")) for item in chosen if item.get("path")]

    def _thread_parts(self, text: str) -> list[str]:
        return split_thread(text)

    def _draft_file(self, task: dict) -> Path | None:
        if not self.spec.get("reuse_draft"):
            return None
        root = self.settings.get("artifacts_dir")
        task_id = str(task.get("id") or "")
        if not root or not task_id:
            return None
        name = re.sub(r"[^A-Za-z0-9_.-]", "_", task_id)[:80]
        return Path(str(root)) / "drafts" / f"{name}-{self.name}.txt"

    @staticmethod
    def _draft_ready_path(draft_path: Path) -> Path:
        return draft_path.with_suffix(".ready")

    def _draft_is_publish_ready(self) -> bool:
        """Only a draft that reached prepublish is safe to republish untouched."""
        if not self.spec.get("reuse_draft") or self._draft_path is None:
            return False
        ready = self._draft_ready_path(self._draft_path)
        if not ready.exists() or not self._draft_path.exists():
            return False
        try:
            saved = self._draft_path.read_text(encoding="utf-8").strip()
            marked = ready.read_text(encoding="utf-8").strip()
        except OSError:
            return False
        return bool(saved) and saved == marked

    def _mark_publish_ready(self, session: BrowserSession) -> None:
        """The save_draft op sits after the prepublish panel: the draft is ready."""
        if not self.spec.get("reuse_draft") or self._draft_path is None:
            return
        match = MEDIUM_DRAFT.search(self._location(session))
        if match is None:
            return
        url = f"https://medium.com/p/{match.group(1)}/edit"
        try:
            self._draft_ready_path(self._draft_path).write_text(url, encoding="utf-8")
        except OSError:
            pass

    def _compare(self):
        """Comparison form matching how the body was written into the editor."""
        if self.spec.get("rich_paste"):
            return rich_text
        return draft_text if self.spec.get("strip_numbered_headings") else canonical_text

    def _title_ready(self, session: BrowserSession, selector: str, title: str) -> bool:
        """A kept title block already holds the copy's title; retyping would double it."""
        if not selector:
            return False
        try:
            current = session.read_text(selector)
        except Exception:  # noqa: BLE001 - a missing title must be typed
            return False
        return canonical_text(current) == canonical_text(title)

    def _rich_ready(self, session: BrowserSession, body: str) -> bool:
        """A reused draft must already show the copy's headings, not only its words."""
        want = len(_HEADING_TAG.findall(markdown_to_html(body, self.spec.get("heading_levels"))))
        if not want:
            return True
        evaluate = getattr(session, "evaluate", None)
        if not callable(evaluate):
            return True
        selector = str(self.spec.get("draft_selector") or "div.postArticle-content")
        query = ", ".join(f"{selector} {tag}" for tag in _HEADING_TAGS)
        try:
            got = evaluate(f"document.querySelectorAll({json.dumps(query)}).length")
        except Exception:  # noqa: BLE001 - an uncountable draft only costs a rewrite
            return True
        try:
            return int(got or 0) >= want
        except (TypeError, ValueError):
            return True

    def _content(self, text: str, fallback_title: str = "") -> tuple[str, str]:
        # A rich paste keeps its Markdown: the converter renders it into HTML blocks.
        if self.spec.get("strip_numbered_headings") and not self.spec.get("rich_paste"):
            text = strip_numbered_headings(text)
        if self.spec.get("title_from") != "first_line":
            return "", text
        head, body = first_line_title(text, max_len=200)
        if head:
            return head, body
        # No blank-line title in the copy: use the task title instead of stealing a paragraph.
        return fallback_title, text

    def _click_first(self) -> bool:
        return bool(self.spec.get("click_before_type"))

    def _ops_for(self, spec: dict) -> list[dict]:
        if spec.get("ops"):
            return spec["ops"]
        ops = [
            {"op": "goto", "target": "compose_url"},
            {"op": "type_text", "selector": spec["text_selector"]},
            {"op": "verify_text", "selector": spec["text_selector"]},
            {"op": "publish", "selector": spec["publish_selector"]},
        ]
        if spec.get("confirm_selector"):
            ops.append({"op": "wait_optional", "selector": spec["confirm_selector"]})
        return ops

    def _resolve(self, op: dict) -> str | None:
        target = op.get("target") or op.get("selector")
        if target == "compose_url":
            return self.spec["compose_url"]
        if isinstance(target, str) and target.startswith("thread_selector_"):
            pattern = str(self.spec.get("thread_selector") or "[data-testid='tweetTextarea_%d']")
            return pattern % int(target.rsplit("_", 1)[-1])
        if isinstance(target, str) and target.endswith("_selector") and target in self.spec:
            return str(self.spec[target])
        return target

    def _check_domain(self, url: str) -> None:
        check_domain(url, self.settings)

    def _session_obj(self) -> BrowserSession:
        from ...browser.driver import DriverUnavailable

        if self._session is None:
            try:
                self._session = make_session(self.settings, self.spec["compose_url"])
            except DriverUnavailable as exc:
                raise AgentError("policy", str(exc)) from exc
        return self._session
