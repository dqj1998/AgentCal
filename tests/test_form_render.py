import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from agentcal.form_render import (
    FORM_EXTRACT_JS,
    HybridFormDiscoverer,
    RenderedFormDiscoverer,
    RendererUnavailable,
)

from tests.helpers import make_env

PAGE = "https://example.com/"


def rendered_data(*, captcha=False, with_message=True):
    fields = [{"name": "email", "tag": "input", "type": "email", "placeholder": ""}]
    if with_message:
        fields.append({"name": "message", "tag": "textarea", "type": "textarea", "placeholder": ""})
    return {
        "url": "https://example.com/contact",
        "title": "Contact Us",
        "forms": [{"action": "/contact", "method": "post", "fields": fields}],
        "captcha": captcha,
    }


class FakePage:
    def __init__(self, data):
        self.data = data
        self.gotos = []
        self.closed = False
        self.evaluations = 0

    def goto(self, url):
        self.gotos.append(url)

    def wait_for(self, selector, timeout_ms):
        return None

    def evaluate(self, script):
        self.evaluations += 1
        return self.data

    def close(self):
        self.closed = True


class FakeHandle:
    def __init__(self):
        self.stopped = False

    def stop(self):
        self.stopped = True


class FakeStatic:
    def __init__(self, records=None, *, allow=True, pages=None):
        self.records = records or []
        self.allow = allow
        self.pages_list = pages or [PAGE]
        self.closed = False

    def crawl(self, url):
        return self.records

    def pages(self, url):
        return self.pages_list

    def allowed_by_robots(self, url):
        return self.allow

    def close(self):
        self.closed = True


class NoRenderer:
    def crawl(self, url, skip=None):
        raise AssertionError("renderer must not run")


class RenderedFormTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.cfg, self.conn = make_env(self.dir)
        self.page = FakePage(rendered_data())
        self.handle = FakeHandle()
        self.settings = {
            "collect": {"renderer_enabled": True, "renderer_wait_ms": 10},
            "browser": {"mode": "cdp", "profile_dir": str(self.dir / "profile")},
            "db_path": self.cfg.core.db_path,
            "max_actions_per_min_per_domain": 10,
        }

    def _renderer(self, static=None):
        return RenderedFormDiscoverer(
            static or FakeStatic(),
            self.settings,
            connect_fn=lambda **kwargs: (self.page, self.handle),
        )

    def test_rendered_dom_yields_an_open_contact_form(self):
        records = self._renderer().crawl(PAGE)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["status"], "open")
        self.assertEqual(records[0]["form_url"], "https://example.com/contact")
        self.assertEqual(records[0]["domain"], "example.com")
        self.assertEqual(records[0]["note"], "rendered:cdp")
        self.assertEqual(self.page.gotos, [PAGE])
        self.assertTrue(self.page.closed)
        self.assertTrue(self.handle.stopped)

    def test_captcha_marks_the_form_ineligible(self):
        self.page = FakePage(rendered_data(captcha=True))
        records = self._renderer().crawl(PAGE)
        self.assertEqual(records[0]["status"], "blocked_captcha")

    def test_form_without_a_message_body_is_ignored(self):
        self.page = FakePage(rendered_data(with_message=False))
        self.assertEqual(self._renderer().crawl(PAGE), [])

    def test_robots_denial_skips_the_browser_entirely(self):
        self.assertEqual(self._renderer(FakeStatic(allow=False)).crawl(PAGE), [])
        self.assertEqual(self.page.gotos, [])

    def test_disabled_renderer_reports_unavailable(self):
        settings = dict(self.settings, collect={"renderer_enabled": False})
        with self.assertRaises(RendererUnavailable):
            RenderedFormDiscoverer(FakeStatic(), settings).crawl(PAGE)

    def test_extract_js_is_a_single_expression(self):
        self.assertTrue(FORM_EXTRACT_JS.startswith("(() =>"))


class HybridFormTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.cfg, self.conn = make_env(self.dir)
        self.settings = {"collect": {"renderer_enabled": True}}

    def test_static_hit_skips_the_renderer(self):
        static = FakeStatic(records=[{"status": "open", "page_url": PAGE}])
        hybrid = HybridFormDiscoverer(self.settings, static=static, rendered=NoRenderer())
        self.assertEqual(hybrid.crawl(PAGE), [{"status": "open", "page_url": PAGE}])

    def test_static_miss_falls_back_to_rendered(self):
        class Renderer:
            def crawl(self, url, skip=None):
                return [{"status": "open", "page_url": PAGE, "form_url": PAGE + "contact"}]

        static = FakeStatic(records=[{"status": "error", "page_url": PAGE + "contact"}])
        hybrid = HybridFormDiscoverer(self.settings, static=static, rendered=Renderer())
        records = hybrid.crawl(PAGE)
        self.assertEqual([r["status"] for r in records], ["error", "open"])

    def test_renderer_unavailable_is_recorded_not_raised(self):
        class Unavailable:
            def crawl(self, url, skip=None):
                raise RendererUnavailable("playwright_missing")

        hybrid = HybridFormDiscoverer(
            self.settings, static=FakeStatic(), rendered=Unavailable()
        )
        records = hybrid.crawl(PAGE)
        self.assertEqual(records[0]["note"], "renderer_unavailable:playwright_missing")

    def test_renderer_disabled_keeps_static_only(self):
        settings = {"collect": {"renderer_enabled": False}}
        hybrid = HybridFormDiscoverer(settings, static=FakeStatic(), rendered=NoRenderer())
        self.assertEqual(hybrid.crawl(PAGE), [])
