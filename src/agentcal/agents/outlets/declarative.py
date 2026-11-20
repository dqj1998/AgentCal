"""Declarative browser outlets: X, Bluesky, Medium and LinkedIn share one step engine."""
from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import urlparse

from ...browser.driver import BrowserSession
from ...runner.protocol import AgentError, Step
from ..domains import check_domain
from .base import Outlet, first_line_title

MEDIUM_DRAFT = re.compile(r"/p/([0-9a-f]+)/(?:edit|submission)")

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
        # The file input appears only after the editor's "+" opens the insert menu.
        "media_open": ["[data-testid='editorAddButton']", "button[data-action='inline-menu-image']"],
        "media_ready": "figure[data-testid='editorImageParagraph']",
        "max_images": 6,
        "draft_selector": "div.postArticle-content",
        "title_selector": "h3[data-testid='editorTitleParagraph']",
        "text_selector": "p[data-testid='editorParagraphText']",
        "title_from": "first_line",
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


_LIST_MARKER = re.compile(r"(?m)^[ \t]*(?:\d+[.)]|[-*•])[ \t]+")
_ZWSP = "\u200b"


def normalize(text: str) -> str:
    return " ".join((text or "").split())


def canonical_text(text: str) -> str:
    """Comparison form: editor list markers are CSS and absent from innerText."""
    cleaned = (text or "").replace(_ZWSP, "")
    return normalize(_LIST_MARKER.sub("", cleaned))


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
        ops = list(self._ops_for(self.spec))
        media = self._media(task)
        if media and self.spec.get("file_selector") and not self.spec.get("thread"):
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
            return None
        if step.kind == "clear_text":
            self._clear_text(session, step.target or "")
            return None
        if step.kind == "save_draft":
            self._save_draft(session)
            return None
        if step.kind == "clear_editor":
            # A reused draft already holds the sealed copy; retyping it would duplicate text.
            if self._reused_draft:
                selector = step.target or ""
                expected = f"{title}\n{body}" if title else body
                actual = session.read_text(selector)
                self._content_ready = canonical_text(actual) == canonical_text(expected)
                if not self._content_ready:
                    self._clear_editor(session, selector)
            return None
        if step.kind == "wait_visible":
            try:
                session.wait_for(step.target or "", 20000)
            except Exception as exc:  # noqa: BLE001 - an absent control is a human hand-off
                raise AgentError("human_required", f"wait_timeout:{step.target}") from exc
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
            if title and not self._content_ready:
                session.type_into(step.target or "", title, click_first=self._click_first())
            return None
        if step.kind == "type_text":
            if not self._content_ready:
                if self.spec.get("paragraphs"):
                    session.type_paragraphs(step.target or "", body, click_first=self._click_first())
                else:
                    session.type_into(step.target or "", body, click_first=self._click_first())
            return None
        if step.kind == "verify_text":
            expected = f"{title}\n{body}" if title else body
            actual = session.read_text(step.target or "")
            if canonical_text(actual) != canonical_text(expected):
                raise AgentError("human_required", self._mismatch_detail(session, expected, actual))
            return None
        if step.kind == "wait_optional":
            try:
                session.wait_for(step.target or "", 20000)
            except Exception:  # noqa: BLE001 - success does not require the toast
                return None
            return None
        raise AgentError("policy", f"unknown_step:{step.kind}")

    def _mismatch_detail(self, session: BrowserSession, expected: str, actual: str) -> str:
        exp, act = canonical_text(expected), canonical_text(actual)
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
        if openers:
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

    @staticmethod
    def _clear_editor(session: BrowserSession, selector: str) -> None:
        if not selector:
            return
        try:
            session.evaluate(
                "(() => { const el = document.querySelector(%s); if (!el) return 'missing'; "
                "el.focus(); const r = document.createRange(); r.selectNodeContents(el); "
                "const s = window.getSelection(); s.removeAllRanges(); s.addRange(r); return 'ok'; })()"
                % json.dumps(selector)
            )
        except Exception:  # noqa: BLE001 - older editors expose no selection API path
            return
        session.press_key("Backspace")

    def _goto(self, session: BrowserSession, target: str) -> None:
        url = target
        if self._reused_draft and self._draft_path is not None:
            try:
                url = self._draft_path.read_text(encoding="utf-8").strip() or target
            except OSError:
                url = target
        session.goto(url)
        if not self._reused_draft or not self._draft_path:
            return
        current = ""
        try:
            current = str(session.evaluate("location.href") or "")
        except Exception:  # noqa: BLE001 - a missing URL only disables draft reuse
            current = ""
        if "/edit" not in current:
            # The saved draft was published or removed; start a fresh one instead.
            session.goto(str(self.spec["compose_url"]))

    def _save_draft(self, session: BrowserSession) -> None:
        if not self.spec.get("reuse_draft") or self._draft_path is None:
            return
        try:
            current = str(session.evaluate("location.href") or "")
        except Exception:  # noqa: BLE001 - an unreadable URL only disables draft reuse
            return
        match = MEDIUM_DRAFT.search(current)
        if match:
            self._draft_path.parent.mkdir(parents=True, exist_ok=True)
            self._draft_path.write_text(f"https://medium.com/p/{match.group(1)}/edit", encoding="utf-8")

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

    def _content(self, text: str, fallback_title: str = "") -> tuple[str, str]:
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
