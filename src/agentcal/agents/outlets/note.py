"""note.com outlet: Japanese editor, draft save, then the two-step publish flow."""
from __future__ import annotations

import json

from ...browser.driver import BrowserSession
from ...runner.protocol import AgentError, Step
from ..domains import check_domain
from .base import Outlet, first_line_title

NEW_NOTE = "https://note.com/notes/new"
TITLE = "textarea[placeholder='\u8a18\u4e8b\u30bf\u30a4\u30c8\u30eb']"
BODY = ".ProseMirror"
SAVE = "\u4e0b\u66f8\u304d\u4fdd\u5b58"
TO_PUBLISH = "\u516c\u958b\u306b\u9032\u3080"
PUBLISH = "\u6295\u7a3f\u3059\u308b"
UPDATED = "\u66f4\u65b0\u3059\u308b"
PUBLISHED = "\u8a18\u4e8b\u304c\u516c\u958b\u3055\u308c\u307e\u3057\u305f"

CLICK_TEXT = """(() => {
  const want = %s;
  const el = [...document.querySelectorAll('button')].find(
    (b) => (b.innerText || '').trim() === want && b.getBoundingClientRect().width > 0
  );
  if (!el) return 'missing';
  el.click();
  return 'ok';
})()"""

HAS_TEXT = """(() => {
  const want = %s;
  return document.body.innerText.includes(want) ? 'ok' : 'missing';
})()"""

FIND_TEXT = """(() => {
  const want = %s;
  return [...document.querySelectorAll('button')].some(
    (b) => (b.innerText || '').trim() === want && b.getBoundingClientRect().width > 0
  ) ? 'ok' : 'missing';
})()"""

CLEAR_BODY = """(() => {
  const el = document.querySelector(%s);
  if (!el) return 'missing';
  el.focus();
  const r = document.createRange();
  r.selectNodeContents(el);
  const s = window.getSelection();
  s.removeAllRanges();
  s.addRange(r);
  return 'ok';
})()"""

PASTE_BODY = """(() => {
  const el = document.querySelector(%s);
  if (!el) return 'missing';
  el.focus();
  const dt = new DataTransfer();
  dt.setData('text/plain', %s);
  const event = new ClipboardEvent('paste', { clipboardData: dt, bubbles: true, cancelable: true });
  el.dispatchEvent(event);
  return event.defaultPrevented ? 'ok' : 'not-prevented';
})()"""


def make_session(settings: dict) -> BrowserSession:
    from ...browser.driver import connect

    browser = settings.get("browser") or {}
    page, handle = connect(
        mode=browser.get("mode", "cdp"),
        cdp_endpoint=browser.get("cdp_endpoint", "http://127.0.0.1:9222"),
        profile_dir=browser.get("profile_dir", "profiles/main"),
        preferred_host="note.com",
    )
    session = BrowserSession(page)
    session.handle = handle
    return session


class NoteOutlet(Outlet):
    name = "note"
    needs_profile = True
    max_chars = 20000
    content_format = "plain"

    def __init__(self, name: str = "note", spec: dict | None = None, settings: dict | None = None):
        self.name = name
        self.settings = settings or {}
        self.spec = spec or {}
        self._session: BrowserSession | None = None

    def steps(self, task: dict) -> list[Step]:
        self._check_domain()
        return [
            Step("goto", NEW_NOTE),
            Step("clear_title", TITLE),
            Step("title", TITLE),
            Step("body", BODY),
            Step("save", SAVE),
            Step("to_publish", TO_PUBLISH),
            Step("publish", PUBLISH),
            Step("verify", UPDATED),
        ]

    def perform(self, step: Step, ctx: dict) -> str | None:
        session = self._session_obj()
        text = (ctx.get("content") or "").strip()
        if not text:
            raise AgentError("policy", "empty_text")
        task = ctx.get("task") or {}
        title, body = self._split(text, task)
        if step.kind == "goto":
            session.goto(step.target or NEW_NOTE)
            return None
        if step.kind == "clear_title":
            self._clear_title(session, step.target or TITLE)
            return None
        if step.kind == "title":
            session.fill(step.target or TITLE, title)
            return None
        if step.kind == "body":
            self._write_body(session, step.target or BODY, body)
            return None
        if step.kind in ("save", "to_publish", "publish"):
            # note.com renders each publish-stage button asynchronously.
            self._click_text(
                session,
                step.target or "",
                attempts=20 if step.kind in ("to_publish", "publish") else 1,
            )
            return None
        if step.kind == "verify":
            self._confirm_publish(session)
            return None
        raise AgentError("policy", f"unknown_step:{step.kind}")

    def _split(self, text: str, task: dict) -> tuple[str, str]:
        title, body = first_line_title(text, max_len=200)
        if title:
            return title, body
        fallback = str(task.get("title") or "").strip()
        if fallback:
            return fallback, text
        lines = text.splitlines()
        return lines[0].strip()[:120], "\n".join(lines[1:]).strip() or text

    def _clear_title(self, session: BrowserSession, selector: str) -> None:
        try:
            current = str(
                session.evaluate(
                    "(() => { const el = document.querySelector(%s); return el ? el.value : ''; })()"
                    % json.dumps(selector)
                )
                or ""
            )
        except Exception:  # noqa: BLE001 - a missing draft title is nothing to clear
            current = ""
        if current.strip():
            session.clear_editor(selector)

    def _write_body(self, session: BrowserSession, selector: str, body: str) -> None:
        try:
            session.evaluate(CLEAR_BODY % json.dumps(selector))
        except Exception:  # noqa: BLE001 - an empty draft needs no clearing
            pass
        result = "missing"
        try:
            result = str(
                session.evaluate(PASTE_BODY % (json.dumps(selector), json.dumps(body))) or ""
            )
        except Exception:  # noqa: BLE001 - fall back to typing below
            result = "missing"
        if result != "ok":
            session.type_paragraphs(selector, body, click_first=True)

    @staticmethod
    def _click_text(session: BrowserSession, text: str, *, attempts: int = 1) -> None:
        for attempt in range(max(attempts, 1)):
            try:
                result = str(session.evaluate(CLICK_TEXT % json.dumps(text)) or "")
            except Exception:  # noqa: BLE001 - report the control, not the JS stack
                result = ""
            if result == "ok":
                return
            if attempt + 1 < attempts:
                session.sleep(0.5)
        raise AgentError("human_required", f"note_button_missing:{text}")

    @staticmethod
    def _appears(session: BrowserSession, text: str, seconds: int) -> bool:
        for _ in range(max(seconds, 1)):
            try:
                if str(session.evaluate(FIND_TEXT % json.dumps(text)) or "") == "ok":
                    return True
            except Exception:  # noqa: BLE001 - poll again until the deadline
                pass
            session.sleep(1)
        return False

    def _confirm_publish(self, session: BrowserSession) -> None:
        """The editor now reports success with a toast, not the old Update button."""
        for _ in range(45):
            for text in (UPDATED, PUBLISHED):
                for script in (FIND_TEXT % json.dumps(text), HAS_TEXT % json.dumps(text)):
                    try:
                        if str(session.evaluate(script) or "") == "ok":
                            return
                    except Exception:  # noqa: BLE001 - poll again until the deadline
                        pass
            session.sleep(1)
        raise AgentError("human_required", "note_publish_not_confirmed")

    def _check_domain(self) -> None:
        check_domain("https://note.com/", self.settings)

    def _session_obj(self) -> BrowserSession:
        from ...browser.driver import DriverUnavailable

        if self._session is None:
            try:
                self._session = make_session(self.settings)
            except DriverUnavailable as exc:
                raise AgentError("policy", str(exc)) from exc
        return self._session
