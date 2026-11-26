"""CDP-rendered contact-form discovery: read-only, never fills or submits.

Static HTML misses forms mounted by client-side frameworks. This module opens a
throwaway tab in the user's Chrome over the existing CDP endpoint, waits for the
DOM, and extracts only form structure. robots.txt is still a hard stop.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any, cast
from urllib.parse import urljoin, urlparse

from .browser.driver import BrowserSession, DriverUnavailable, Page
from .browser.profile import ProfileBusy, ProfileLease
from .db import connect
from .forms import FormDiscoverer, pick_contact_form
from .policy import RateGate

FORM_EXTRACT_JS = """(() => {
  const skip = ['submit', 'button', 'reset', 'image', 'file', 'hidden'];
  const forms = Array.from(document.querySelectorAll('form')).map(f => ({
    action: f.getAttribute('action') || location.href,
    method: (f.getAttribute('method') || 'get').toLowerCase(),
    fields: Array.from(f.querySelectorAll('input,textarea,select')).map(el => {
      const tag = el.tagName.toLowerCase();
      const type = (el.getAttribute('type') || (tag === 'textarea' ? 'textarea' : 'text')).toLowerCase();
      return {
        name: el.getAttribute('name') || el.getAttribute('id') || '',
        tag, type,
        placeholder: (el.getAttribute('placeholder') || '').slice(0, 120),
      };
    }).filter(x => x.name && !(x.tag === 'input' && skip.includes(x.type))),
  }));
  return {
    url: location.href,
    title: document.title || '',
    forms,
    captcha: /g-recaptcha|recaptcha\\/api|hcaptcha|cf-turnstile|turnstile|data-sitekey/i
      .test(document.documentElement.outerHTML),
  };
})()"""


class RendererUnavailable(RuntimeError):
    pass


class RenderedFormDiscoverer:
    def __init__(
        self,
        static: FormDiscoverer,
        settings: dict,
        *,
        connect_fn: Callable[..., tuple[Any, Any]] | None = None,
        clock=None,
    ):
        self.static = static
        self.settings = settings or {}
        self.collect_cfg = self.settings.get("collect") or {}
        self.browser = self.settings.get("browser") or {}
        self._connect = connect_fn
        self.clock = clock
        self.rate_limit = int(self.settings.get("max_actions_per_min_per_domain") or 6)

    def crawl(self, url: str, *, skip: set[str] | None = None) -> list[dict]:
        if not self.collect_cfg.get("renderer_enabled"):
            raise RendererUnavailable("renderer_disabled")
        connect_fn = self._connect
        if connect_fn is None:
            from .browser.driver import connect

            connect_fn = connect
        pages = [
            page
            for page in self.static.pages(url)
            if (not skip or page not in skip) and self.static.allowed_by_robots(page)
        ]
        if not pages:
            return []

        lease = ProfileLease(
            self.browser.get("profile_dir") or "profiles/main",
            wait_s=float(self.browser.get("wait_s") or 30.0),
        )
        try:
            lease.acquire()
        except ProfileBusy as exc:
            raise RendererUnavailable("profile_busy") from exc

        records: list[dict] = []
        try:
            try:
                page, handle = connect_fn(
                    mode=self.browser.get("mode") or "cdp",
                    cdp_endpoint=self.browser.get("cdp_endpoint") or "http://127.0.0.1:9222",
                    profile_dir=self.browser.get("profile_dir") or "profiles/main",
                    preferred_host=None,
                )
            except DriverUnavailable as exc:
                raise RendererUnavailable(str(exc)) from exc
            session = BrowserSession(cast(Page, page))
            try:
                for page_url in pages:
                    host = (urlparse(page_url).hostname or "").lower()
                    if not self._rate_gate(host):
                        records.append(
                            {
                                "domain": host,
                                "page_url": page_url,
                                "status": "error",
                                "note": "rate_limited",
                            }
                        )
                        continue
                    try:
                        session.goto(page_url)
                        try:
                            session.wait_for(
                                "form",
                                timeout_ms=int(self.collect_cfg.get("renderer_wait_ms") or 2500),
                            )
                        except Exception:  # noqa: BLE001 - a page with no form is still readable
                            pass
                        data = session.evaluate(FORM_EXTRACT_JS) or {}
                    except Exception as exc:  # noqa: BLE001 - one bad page must not kill the batch
                        records.append(
                            {
                                "domain": host,
                                "page_url": page_url,
                                "status": "error",
                                "note": f"render_error:{type(exc).__name__}",
                            }
                        )
                        continue
                    if not isinstance(data, dict):
                        continue
                    for form in data.get("forms") or []:
                        fields = form.get("fields") or []
                        candidate = {
                            "action": urljoin(page_url, str(form.get("action") or page_url)),
                            "method": str(form.get("method") or "post"),
                            "fields": fields,
                        }
                        if pick_contact_form([candidate]) is None:
                            continue
                        blocked = bool(data.get("captcha"))
                        records.append(
                            {
                                "domain": (urlparse(str(data.get("url") or page_url)).hostname or host).lower(),
                                "page_url": str(data.get("url") or page_url),
                                "form_url": candidate["action"],
                                "method": candidate["method"],
                                "fields": fields,
                                "title": str(data.get("title") or "")[:200],
                                "status": "blocked_captcha" if blocked else "open",
                                "note": "rendered:cdp" if not blocked else "captcha present; never automated",
                            }
                        )
            finally:
                session.close()
                try:
                    handle.stop()
                except Exception:  # noqa: BLE001 - driver shutdown is best effort
                    pass
        finally:
            lease.release()
        return records

    def _rate_gate(self, host: str) -> bool:
        db_path = self.settings.get("db_path")
        if not db_path:
            return True
        clock = self.clock
        if clock is None:
            from .clock import utcnow

            clock = utcnow
        conn = connect(db_path)
        try:
            return RateGate(conn, clock).allow(host, self.rate_limit)
        finally:
            conn.close()


class HybridFormDiscoverer:
    """Static first; only render pages that did not already yield a usable form."""

    def __init__(self, settings: dict, *, static=None, rendered=None):
        forms_cfg = settings.get("forms") or {}
        self.static = static or FormDiscoverer(
            max_pages=int(forms_cfg.get("max_pages_per_site") or 3),
            timeout_s=float(forms_cfg.get("timeout_s") or 10.0),
            contact_paths=forms_cfg.get("contact_paths"),
        )
        self.rendered = rendered or RenderedFormDiscoverer(self.static, settings)
        self.collect_cfg = settings.get("collect") or {}

    def crawl(self, url: str) -> list[dict]:
        records = self.static.crawl(url)
        if any(record.get("status") == "open" for record in records):
            return records
        if not self.collect_cfg.get("renderer_enabled"):
            return records
        skip = {
            str(record.get("page_url") or "")
            for record in records
            if record.get("status") == "error"
        }
        try:
            extra = self.rendered.crawl(url, skip=skip)
        except RendererUnavailable as exc:
            return records + [
                {
                    "domain": (urlparse(url).hostname or "").lower(),
                    "page_url": url,
                    "status": "error",
                    "note": f"renderer_unavailable:{exc}",
                }
            ]
        return records + extra

    def close(self) -> None:
        self.static.close()
