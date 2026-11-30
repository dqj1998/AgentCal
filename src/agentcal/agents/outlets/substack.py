"""Substack outlet: tiptap editor and the three-step publish with subscribe buttons."""
from __future__ import annotations

import json
import re

from ...browser.driver import BrowserSession
from ...runner.protocol import AgentError, Step
from ..domains import check_domain
from .base import Outlet, first_line_title

DEFAULT_COMPOSE_URL = "https://substack.com/publish/post"
TITLE = 'textarea[placeholder="Title"]'
SUBTITLE = 'textarea[placeholder="Add a subtitle\u2026"]'
BODY = ".tiptap.ProseMirror"

# The publish flow is three clicks; skipping the last one leaves the post unpublished
# (readme §七 G2: "/api/v1/archive" stays empty without "Publish without buttons").
CONTINUE = "Continue"
SEND = "Send to everyone now"
NO_BUTTONS = "Publish without buttons"

VALUE = "(() => { const el = document.querySelector(%s); return el ? el.value : ''; })()"

CLICK_TEXT = """(() => {
  const want = %s;
  const el = [...document.querySelectorAll('button, [role=button]')].find(
    (b) => (b.innerText || '').trim() === want && b.getBoundingClientRect().width > 0
  );
  if (!el) return 'missing';
  el.click();
  return 'ok';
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

# Substack's tiptap editor accepts a synthetic ClipboardEvent (prevented: true),
# so headings, quotes and lists survive in one paste (same as note.com).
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
        preferred_host="substack.com",
    )
    session = BrowserSession(page)
    session.handle = handle
    return session


class SubstackOutlet(Outlet):
    name = "substack"
    needs_profile = True
    max_chars = 20000
    content_format = "plain"

    def __init__(self, name: str = "substack", spec: dict | None = None, settings: dict | None = None):
        self.name = name
        self.settings = settings or {}
        self.spec = spec or {}
        self.compose_url = str(self.spec.get("compose_url") or DEFAULT_COMPOSE_URL).strip()
        self.subtitle = str(self.spec.get("subtitle") or "").strip()
        self.buttons = {
            "continue": str(self.spec.get("continue_button") or CONTINUE),
            "send": str(self.spec.get("send_button") or SEND),
            "no_buttons": str(self.spec.get("no_buttons_button") or NO_BUTTONS),
        }
        self._session: BrowserSession | None = None

    def steps(self, task: dict) -> list[Step]:
        self._check_domain()
        intent = task.get("intent") or {}
        self.subtitle = str(intent.get("subtitle") or self.subtitle).strip()
        steps = [
            Step("goto", self.compose_url),
            Step("clear_title", TITLE),
            Step("title", TITLE),
        ]
        if self.subtitle:
            steps.append(Step("subtitle", SUBTITLE))
        steps.extend(
            [
                Step("body", BODY),
                Step("continue", self.buttons["continue"]),
                Step("send", self.buttons["send"]),
                Step("no_buttons", self.buttons["no_buttons"]),
                Step("verify", "verify"),
            ]
        )
        return steps

    def perform(self, step: Step, ctx: dict) -> str | None:
        session = self._session_obj()
        text = (ctx.get("content") or "").strip()
        if not text:
            raise AgentError("policy", "empty_text")
        task = ctx.get("task") or {}
        title, body = self._split(text, task)
        if step.kind == "goto":
            session.goto(step.target or self.compose_url)
            return None
        if step.kind == "clear_title":
            self._clear_title(session, step.target or TITLE)
            return None
        if step.kind == "title":
            self._set_title(session, step.target or TITLE, title)
            return None
        if step.kind == "subtitle":
            session.fill(step.target or SUBTITLE, self.subtitle)
            return None
        if step.kind == "body":
            self._write_body(session, step.target or BODY, body)
            return None
        if step.kind == "continue":
            # Pasting the body re-renders the React editor and can reset the title;
            # check it again before opening the publish dialog.
            if self._value(session, TITLE).strip() != title.strip():
                self._set_title(session, TITLE, title)
            session.sleep(1.0)  # let the React title state settle after the body paste
            self._click_text(session, step.target or "")
            return None
        if step.kind in ("send", "no_buttons"):
            # Both publish dialogs are rendered asynchronously; retry briefly
            # instead of failing the moment the button is not there yet.
            self._click_text(session, step.target or "", attempts=20)
            return None
        if step.kind == "verify":
            return self._await_publication(session)
        raise AgentError("policy", f"unknown_step:{step.kind}")

    def _split(self, text: str, task: dict) -> tuple[str, str]:
        title, body = first_line_title(text, max_len=200)
        if title:
            return title[:120], body
        fallback = str(task.get("title") or "").strip()
        if fallback:
            return fallback[:120], text
        lines = text.splitlines()
        return lines[0].strip()[:120], "\n".join(lines[1:]).strip() or text

    @staticmethod
    def _value(session: BrowserSession, selector: str) -> str:
        try:
            return str(session.evaluate(VALUE % json.dumps(selector)) or "")
        except Exception:  # noqa: BLE001 - an unreadable draft field counts as empty
            return ""

    def _clear_title(self, session: BrowserSession, selector: str) -> None:
        if self._value(session, selector).strip():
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

    def _set_title(self, session: BrowserSession, selector: str, title: str) -> None:
        for attempt in range(3):
            try:
                session.fill(selector, title)
            except Exception:  # noqa: BLE001 - title field can mount after navigation
                if attempt + 1 >= 3:
                    raise
                session.sleep(1.0)
                continue
            if self._value(session, selector).strip() == title.strip():
                return
            # A React editor can swallow one insert_text; retry briefly.
            if attempt + 1 < 3:
                session.sleep(0.5)
        raise AgentError("human_required", "substack_title_missing")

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
        raise AgentError("human_required", f"substack_button_missing:{text}")

    @staticmethod
    def _await_publication(session: BrowserSession) -> str:
        url = ""
        for _ in range(20):
            try:
                url = str(session.evaluate("location.href") or "")
            except Exception:  # noqa: BLE001 - poll again until the deadline
                url = ""
            if "/p/" in url and "/publish/" not in url:
                return url
            if "/publish/posts/detail/" in url:
                # Newer Substack lands on a share-center page; the public link
                # is in the page HTML and the headline confirms publication.
                try:
                    html = str(session.evaluate("document.documentElement.outerHTML") or "")
                    text = str(session.evaluate("document.body.innerText") or "")
                except Exception:  # noqa: BLE001 - keep polling
                    html = text = ""
                if "Published at" in text:
                    match = re.search(r"https?://[^\s\"']+/p/[^\s\"']+", html)
                    if match:
                        return match.group(0).split("?")[0].replace("&amp;", "&")
            session.sleep(1)
        raise AgentError("human_required", f"substack_publish_not_confirmed@{url or '-'}")

    def _check_domain(self) -> None:
        check_domain("https://substack.com/", self.settings)

    def _session_obj(self) -> BrowserSession:
        from ...browser.driver import DriverUnavailable

        if self._session is None:
            try:
                self._session = make_session(self.settings)
            except DriverUnavailable as exc:
                raise AgentError("policy", str(exc)) from exc
        return self._session
