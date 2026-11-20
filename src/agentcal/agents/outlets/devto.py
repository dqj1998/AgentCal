"""dev.to outlet: markdown editor, tags, canonical URL, cover image."""
from __future__ import annotations

import json

from ...browser.driver import BrowserSession
from ...runner.protocol import AgentError, Step
from ..domains import check_domain
from .base import Outlet, first_line_title

NEW_POST = "https://dev.to/new"
TITLE = "#article-form-title"
BODY = "#article_body_markdown"
TAGS = "#tag-input"
COVER = "#cover-image-input"
ADVANCED = "button[aria-label='Advanced Post options']"
CANONICAL = "#canonicalUrl"
PUBLISH = "button:text-is('Publish')"
COVER_READY = "button:text-is('Remove')"

VALUE = "(() => { const el = document.querySelector(%s); return el ? el.value : ''; })()"


def make_session(settings: dict) -> BrowserSession:
    from ...browser.driver import connect

    browser = settings.get("browser") or {}
    page, handle = connect(
        mode=browser.get("mode", "cdp"),
        cdp_endpoint=browser.get("cdp_endpoint", "http://127.0.0.1:9222"),
        profile_dir=browser.get("profile_dir", "profiles/main"),
        preferred_host="dev.to",
    )
    session = BrowserSession(page)
    session.handle = handle
    return session


class DevtoOutlet(Outlet):
    name = "devto"
    needs_profile = True
    max_chars = 40000
    content_format = "markdown"

    def __init__(self, name: str = "devto", spec: dict | None = None, settings: dict | None = None):
        self.name = name
        self.settings = settings or {}
        self.spec = spec or {}
        self.tags = [str(tag)[:20] for tag in (self.spec.get("tags") or [])][:4]
        self._canonical = str(self.spec.get("canonical_url") or "").strip()
        self._media: list[dict] = []
        self._session: BrowserSession | None = None

    def steps(self, task: dict) -> list[Step]:
        self._check_domain()
        self._media = [item for item in (task.get("media") or task.get("images") or []) if item.get("path")]
        intent = task.get("intent") or {}
        self._canonical = str(intent.get("canonical_url") or self._canonical).strip()
        steps = [
            Step("goto", NEW_POST),
            Step("wait_visible", BODY),
            Step("clear"),
            Step("title", TITLE),
            Step("body", BODY),
        ]
        if self.tags:
            steps.append(Step("tags", TAGS))
        if self._canonical:
            steps.append(Step("canonical", ADVANCED))
        if self._cover_path():
            steps.append(Step("cover", COVER))
            steps.append(Step("wait_optional", COVER_READY))
        steps.extend([Step("publish", PUBLISH), Step("verify", "verify")])
        return steps

    def perform(self, step: Step, ctx: dict) -> str | None:
        session = self._session_obj()
        text = (ctx.get("content") or "").strip()
        if not text:
            raise AgentError("policy", "empty_text")
        task = ctx.get("task") or {}
        title, body = self._split(text, task)
        if step.kind == "goto":
            session.goto(step.target or NEW_POST)
            return None
        if step.kind == "wait_visible":
            try:
                session.wait_for(step.target or BODY, 20000)
            except Exception as exc:  # noqa: BLE001 - an editor that never boots needs a human
                raise AgentError("human_required", f"wait_timeout:{step.target}") from exc
            return None
        if step.kind == "clear":
            for selector in (TITLE, BODY):
                if self._value(session, selector).strip():
                    session.clear_editor(selector)
            return None
        if step.kind == "title":
            session.fill(step.target or TITLE, title[:120])
            return None
        if step.kind == "body":
            session.fill(step.target or BODY, body)
            return None
        if step.kind == "tags":
            self._fill_tags(session)
            return None
        if step.kind == "canonical":
            session.click_selector(step.target or ADVANCED)
            session.fill(CANONICAL, self._canonical)
            return None
        if step.kind == "cover":
            cover = self._cover_path()
            if cover:
                session.upload_files(step.target or COVER, [cover])
            return None
        if step.kind == "publish":
            session.click_selector(step.target or PUBLISH)
            return None
        if step.kind == "wait_optional":
            try:
                session.wait_for(step.target or COVER_READY, 30000)
            except Exception:  # noqa: BLE001 - a cover is recommended, not required
                return None
            return None
        if step.kind == "verify":
            return self._await_publication(session)
        raise AgentError("policy", f"unknown_step:{step.kind}")

    def _split(self, text: str, task: dict) -> tuple[str, str]:
        title, body = first_line_title(text, max_len=200)
        if title:
            return title, body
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

    def _fill_tags(self, session: BrowserSession) -> None:
        for tag in self.tags:
            session.fill(TAGS, tag)
            session.press_key("Tab")
            session.sleep(0.3)

    def _cover_path(self) -> str:
        for item in self._media:
            mime = str(item.get("mime") or "").lower()
            if not mime.startswith("video/"):
                return str(item.get("path") or "")
        return ""

    def _await_publication(self, session: BrowserSession) -> str:
        url = ""
        for _ in range(20):
            url = str(session.evaluate("location.href") or "")
            if "/new" not in url and "/edit" not in url and "/dev.to/" in url:
                return url
            session.sleep(1.0)
        raise AgentError("human_required", f"devto_publish_not_confirmed@{url or '-'}")

    def _check_domain(self) -> None:
        check_domain("https://dev.to/", self.settings)

    def _session_obj(self) -> BrowserSession:
        from ...browser.driver import DriverUnavailable

        if self._session is None:
            try:
                self._session = make_session(self.settings)
            except DriverUnavailable as exc:
                raise AgentError("policy", str(exc)) from exc
        return self._session
