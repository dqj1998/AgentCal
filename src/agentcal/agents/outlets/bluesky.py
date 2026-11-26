"""Bluesky outlet: a thread composer driven by the logged-in CDP tab (readme §五)."""
from __future__ import annotations

import io
import json
import re
import unicodedata
from pathlib import Path

from ...browser.driver import BrowserSession
from ...runner.protocol import AgentError, Step
from ..domains import check_domain
from .base import Outlet, canonical_text

DEFAULT_COMPOSE_URL = "https://bsky.app/"
COMPOSE = 'button[aria-label="Compose new post"]'
EDITOR = 'div[contenteditable="true"]'
CURRENT_EDITOR = '[data-agentcal-current="1"]'
MEDIA_ADD = '[aria-label="Add media to post"]'
MEDIA_READY = 'img[src^="data:image"]'
THREAD_ADD = '[aria-label="Add another post to thread"]'
PUBLISH = 'button[aria-label="Publish posts"]'

# A failed run leaves the compose modal open; its backdrop swallows every hover.
CLEAR_STALE_COMPOSER = """(() => {
  let clicks = 0;
  for (const d of [...document.querySelectorAll('[role=dialog][aria-modal=true]')]) {
    const compose = !!d.querySelector('[aria-label="Add media to post"]');
    const buttons = [...d.querySelectorAll('button')].map(b => (b.innerText || '').trim());
    const want = buttons.includes('Discard') ? 'Discard' : (compose && buttons.includes('Cancel') ? 'Cancel' : '');
    if (!want) continue;
    const btn = [...d.querySelectorAll('button')].find(b => (b.innerText || '').trim() === want);
    if (btn) { btn.click(); clicks++; }
  }
  return clicks;
})()"""

_THREAD_BREAK = re.compile(r"(?m)^[ \t]*---[ \t]*$")
_VS = frozenset(range(0xFE00, 0xFE10)) | frozenset(range(0xE0100, 0xE01F0))
_RI = frozenset(range(0x1F1E6, 0x1F200))
_ZWJ = 0x200D
_MAX_MEDIA_BYTES = 1_000_000

MARK_LAST = """(() => {
  const eds = [...document.querySelectorAll(%s)];
  if (eds.length < %d) return 'missing:' + eds.length;
  eds.forEach(e => e.removeAttribute('data-agentcal-current'));
  const last = eds[eds.length - 1];
  last.setAttribute('data-agentcal-current', '1');
  last.focus();
  return 'ok:' + eds.length;
})()"""

ALT_OPEN = """(() => {
  const el = [...document.querySelectorAll('button')].find(
    (b) => (b.innerText || '').trim().toLowerCase() === 'add alt text'
  );
  if (!el) return 'missing';
  el.click();
  return 'ok';
})()"""

ALT_SET = """(() => {
  const dlg = [...document.querySelectorAll('[role=dialog]')].find(
    (d) => d.querySelector('textarea') && d.querySelector('button[aria-label="Save"]')
  );
  if (!dlg) return 'no-dialog';
  const ta = dlg.querySelector('textarea');
  const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value').set;
  setter.call(ta, %s);
  ta.dispatchEvent(new Event('input', { bubbles: true }));
  return 'ok';
})()"""

ALT_SAVE = """(() => {
  const dlg = [...document.querySelectorAll('[role=dialog]')].find(
    (d) => d.querySelector('textarea') && d.querySelector('button[aria-label="Save"]')
  );
  if (!dlg) return 'no-dialog';
  dlg.querySelector('button[aria-label="Save"]').click();
  return 'ok';
})()"""

# Feeds truncate long posts (and innerText normalises whitespace), so matching
# the whole first post is a false-negative: a published story gets reported as
# blocked. A short distinctive prefix plus the canonical post URL are reliable;
# a closed composer is strong evidence the submit itself went through.
VERIFY_POST = """(() => {
  const body = (document.body && document.body.innerText) || '';
  if (body.includes(%s)) return 'ok:feed';
  const url = location.href || '';
  if (/\\/profile\\/[^/]+\\/post\\/[A-Za-z0-9]+/.test(url)) return 'ok:' + url;
  if (document.querySelector('[role=dialog] div[contenteditable="true"]')) return 'composing';
  return 'submitted';
})()"""


def graphemes(text: str) -> int:
    """Count grapheme clusters (Intl.Segmenter granularity=grapheme in the web client).

    Python's len() counts code points, so emoji ZWJ families, flags and combining
    marks are overcounted. This is the stdlib subset that matters for the 300 limit.
    """
    count = 0
    skip_next = False
    ri_run = 0
    for char in text or "":
        code = ord(char)
        if skip_next:
            skip_next = False
            continue
        if code == _ZWJ:
            skip_next = True
            continue
        if code in _VS or unicodedata.combining(char) or unicodedata.category(char) in ("Mn", "Mc", "Me"):
            continue
        if code in _RI:
            ri_run += 1
            if ri_run == 1:
                count += 1
            elif ri_run == 2:
                ri_run = 0
            continue
        ri_run = 0
        count += 1
    return count


def thread_parts(text: str) -> list[str]:
    return [part.strip() for part in _THREAD_BREAK.split(text or "") if part.strip()]


def shrink_image(path: str, max_bytes: int) -> str | None:
    """Return a JPEG copy of an oversized image that fits Bluesky's media cap.

    Pillow is an optional extra: when unavailable the caller keeps the existing
    human_required path instead of silently publishing without the cover.
    """
    try:
        from PIL import Image
    except ImportError:
        return None
    src = Path(path)
    try:
        with Image.open(src) as image:
            image.load()
            if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
                rgba = image.convert("RGBA")
                base = Image.new("RGB", rgba.size, (255, 255, 255))
                base.paste(rgba, mask=rgba.getchannel("A"))
            else:
                base = image.convert("RGB")
            for scale in (1.0, 0.9, 0.8, 0.7, 0.6, 0.5, 0.4, 0.3, 0.2):
                sized = (
                    base
                    if scale == 1.0
                    else base.resize(
                        (max(1, int(base.width * scale)), max(1, int(base.height * scale))),
                        Image.LANCZOS,
                    )
                )
                for quality in (85, 75, 65):
                    buf = io.BytesIO()
                    sized.save(buf, format="JPEG", quality=quality, optimize=True)
                    if buf.tell() <= max_bytes:
                        out = src.with_name(f"{src.stem}-bluesky.jpg")
                        out.write_bytes(buf.getvalue())
                        return str(out)
    except Exception:  # noqa: BLE001 - unreadable image keeps the human gate
        return None
    return None


def make_session(settings: dict) -> BrowserSession:
    from ...browser.driver import connect

    browser = settings.get("browser") or {}
    page, handle = connect(
        mode=browser.get("mode", "cdp"),
        cdp_endpoint=browser.get("cdp_endpoint", "http://127.0.0.1:9222"),
        profile_dir=browser.get("profile_dir", "profiles/main"),
        preferred_host="bsky.app",
    )
    session = BrowserSession(page)
    session.handle = handle
    return session


class BlueskyOutlet(Outlet):
    name = "bluesky"
    needs_profile = True
    max_chars = 300
    content_format = "plain"
    length_note = (
        "Write a thread of 2-8 posts, each within max_chars grapheme clusters "
        "(emoji and CJK count as one cluster). Separate posts with a line containing "
        "only ---. Attach the cover to the first post; the first post stands alone."
    )

    def __init__(self, name: str = "bluesky", spec: dict | None = None, settings: dict | None = None):
        self.name = name
        self.settings = settings or {}
        self.spec = spec or {}
        self.compose_url = str(self.spec.get("compose_url") or DEFAULT_COMPOSE_URL).strip()
        self.editor = str(self.spec.get("editor_selector") or EDITOR).strip()
        self.thread_max_parts = int(self.spec.get("thread_max_parts") or 8)
        self.max_images = int(self.spec.get("max_images") or 4)
        self.max_media_bytes = int(self.spec.get("max_media_bytes") or _MAX_MEDIA_BYTES)
        self._session: BrowserSession | None = None

    def measure(self, text: str) -> int:
        parts = thread_parts(text)
        if len(parts) > self.thread_max_parts:
            return self.max_chars + 1
        return max((graphemes(part) for part in parts), default=0)

    def steps(self, task: dict) -> list[Step]:
        self._check_domain()
        return [
            Step("compose", COMPOSE),
            Step("thread", "thread"),
            Step("publish", PUBLISH),
            Step("verify", "verify"),
        ]

    def perform(self, step: Step, ctx: dict) -> str | None:
        session = self._session_obj()
        text = (ctx.get("content") or "").strip()
        if not text:
            raise AgentError("policy", "empty_text")
        task = ctx.get("task") or {}
        if step.kind == "compose":
            self._clear_stale_composer(session)
            session.click_selector(step.target or COMPOSE)
            return None
        if step.kind == "thread":
            self._write_thread(session, text, ctx)
            return None
        if step.kind == "publish":
            session.click_selector(step.target or PUBLISH)
            session.sleep(5)  # the web client posts asynchronously (readme §五 5)
            return None
        if step.kind == "verify":
            return self._verify(session, text, ctx)
        raise AgentError("policy", f"unknown_step:{step.kind}")

    @staticmethod
    def _clear_stale_composer(session: BrowserSession, attempts: int = 3) -> None:
        """Close a compose modal left by a failed run (Cancel -> Discard)."""
        for _ in range(max(attempts, 1)):
            try:
                clicks = int(session.evaluate(CLEAR_STALE_COMPOSER) or 0)
            except (TypeError, ValueError):  # no dialog API on a stub session
                return
            if not clicks:
                return
            session.sleep(0.5)

    def _write_thread(self, session: BrowserSession, text: str, ctx: dict) -> None:
        parts = thread_parts(text)
        if not parts:
            raise AgentError("policy", "empty_text")
        if len(parts) > self.thread_max_parts:
            raise AgentError("policy", f"thread_too_long:{len(parts)}>{self.thread_max_parts}")
        for part in parts:
            if graphemes(part) > self.max_chars:
                raise AgentError("policy", f"text_too_long:{graphemes(part)}>{self.max_chars}")
        session.fill(self.editor, parts[0], click_first=True)
        self._verify_part(session, self.editor, parts[0])
        media = self._media_paths(self._media(ctx))
        if media:
            self._attach(session, media, self._alt_text(ctx))
        for index, part in enumerate(parts[1:], 1):
            self._add_part(session, index + 1, part)

    def _add_part(self, session: BrowserSession, expected: int, part: str) -> None:
        # Confirm the new editor exists before typing, or the text lands on the
        # previous post (readme §五 4, hit in practice).
        session.click_selector(THREAD_ADD)
        result = str(session.evaluate(MARK_LAST % (json.dumps(self.editor), expected)) or "")
        if not result.startswith("ok"):
            raise AgentError("human_required", f"bluesky_editor_missing:{result}")
        session.fill(CURRENT_EDITOR, part, click_first=False)
        self._verify_part(session, CURRENT_EDITOR, part)

    @staticmethod
    def _verify_part(session: BrowserSession, selector: str, part: str) -> None:
        actual = session.read_text(selector)
        if canonical_text(actual) != canonical_text(part):
            raise AgentError("human_required", "bluesky_text_mismatch")

    def _attach(self, session: BrowserSession, paths: list[str], alt: str) -> None:
        # expect_file_chooser + a trusted click is the driver's equivalent of
        # Page.setInterceptFileChooserDialog + DOM.setFileInputFiles (readme §五 3).
        try:
            session.upload_via_chooser([MEDIA_ADD], paths[: self.max_images])
        except Exception as exc:  # noqa: BLE001 - a stuck chooser needs a clean tab, not a retry
            raise AgentError("human_required", "bluesky_media_chooser_stuck") from exc
        try:
            session.wait_for(MEDIA_READY, 45000)
        except Exception as exc:  # noqa: BLE001 - a stuck chooser never emits the preview
            raise AgentError("human_required", "bluesky_media_not_attached") from exc
        self._set_alt(session, alt)

    @staticmethod
    def _set_alt(session: BrowserSession, alt: str) -> None:
        if not alt:
            return
        for script in (ALT_OPEN, ALT_SET % json.dumps(alt), ALT_SAVE):
            try:
                result = str(session.evaluate(script) or "")
            except Exception:  # noqa: BLE001 - ALT is best-effort; never block the post
                return
            if result != "ok":
                return

    def _verify(self, session: BrowserSession, text: str, ctx: dict) -> str:
        parts = thread_parts(text)
        if not parts:
            raise AgentError("policy", "empty_text")
        # The web client publishes asynchronously: give the feed a few seconds to
        # show the post before treating the confirmation as missing.
        prefix = parts[0].strip()[:60]
        last = "missing"
        for _ in range(6):
            try:
                last = str(session.evaluate(VERIFY_POST % json.dumps(prefix)) or "")
            except Exception:  # noqa: BLE001 - an unreadable page only costs confirmation
                last = "missing"
            if last == "ok:feed":
                return f"https://bsky.app/ (thread: {len(parts)} posts)"
            if last.startswith("ok:"):
                return f"{last[3:]} (thread: {len(parts)} posts)"
            if last == "submitted":
                # The composer closed after the publish click; the feed just has
                # not rendered the post (or the tab moved). Do not re-publish.
                return f"https://bsky.app/ (thread: {len(parts)} posts)"
            session.sleep(1.5)
        raise AgentError("human_required", f"bluesky_publish_not_confirmed:{last}")

    def _alt_text(self, ctx: dict) -> str:
        spec = self.spec
        task = ctx.get("task") or {}
        intent = task.get("intent") or {}
        explicit = str(intent.get("alt_text") or spec.get("alt_text") or "").strip()
        if explicit:
            return explicit
        for item in self._media(ctx):
            alt = str(item.get("alt") or item.get("title") or "").strip()
            if alt:
                return alt
        return str(task.get("title") or "").strip()

    @staticmethod
    def _media(ctx: dict) -> list[dict]:
        raw = ctx.get("media")
        if raw is None:
            raw = ctx.get("images") or []
        return [item for item in (raw or []) if isinstance(item, dict)]

    def _media_paths(self, media: list[dict]) -> list[str]:
        videos = [item for item in media if self._is_video(item)]
        images = [item for item in media if not self._is_video(item)]
        chosen = videos[:1] if videos else images[: self.max_images]
        paths: list[str] = []
        for item in chosen:
            path = str(item.get("path") or "")
            if not path:
                continue
            try:
                if Path(path).stat().st_size > self.max_media_bytes and not self._is_video(item):
                    path = shrink_image(path, self.max_media_bytes) or path
                if Path(path).stat().st_size > self.max_media_bytes:
                    continue
            except OSError:
                continue
            paths.append(path)
        if media and not paths:
            # A too-large or unreadable cover must not silently publish bare text.
            raise AgentError("human_required", "bluesky_media_too_large")
        return paths

    @staticmethod
    def _is_video(media: dict) -> bool:
        mime = str(media.get("mime") or "").lower()
        suffix = Path(str(media.get("path") or "")).suffix.lower()
        return mime.startswith("video/") or suffix in (".mp4", ".mov", ".m4v", ".webm")

    def _check_domain(self) -> None:
        check_domain("https://bsky.app/", self.settings)

    def _session_obj(self) -> BrowserSession:
        from ...browser.driver import DriverUnavailable

        if self._session is None:
            try:
                self._session = make_session(self.settings)
            except DriverUnavailable as exc:
                raise AgentError("policy", str(exc)) from exc
        return self._session
