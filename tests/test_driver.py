import tempfile
import unittest
from pathlib import Path

from agentcal.browser.driver import BrowserSession, PlaywrightPage, pick_page
from agentcal.browser.grounding import Target


class FakePage:
    device_pixel_ratio = 2.0
    scroll_y = 50.0

    def __init__(self, *, click_fails=False, text=""):
        self.calls = []
        self.text = text
        self.click_fails = click_fails

    def goto(self, url):
        self.calls.append(("goto", url))

    def focus(self, selector):
        self.calls.append(("focus", selector))

    def type_char(self, char):
        self.text += char

    def press_backspace(self):
        self.text = self.text[:-1]
        self.calls.append(("backspace",))

    def insert_text(self, text):
        self.text += text
        self.calls.append(("insert", len(text)))

    def paste_text(self, text):
        self.text += text
        self.calls.append(("paste", len(text)))

    def paste_html(self, html, text):
        self.text += text
        self.calls.append(("paste_html", len(html)))

    def paste_files(self, paths):
        self.calls.append(("paste_files", list(paths)))

    def click(self, selector):
        if self.click_fails:
            raise TimeoutError("selector not clickable")
        self.calls.append(("click", selector))

    def click_by_role(self, role, name):
        self.calls.append(("role", role, name))

    def mouse_click(self, x, y):
        self.calls.append(("mouse", x, y))

    def hover(self, selector):
        self.calls.append(("hover", selector))

    def inner_text(self, selector):
        return self.text

    def wait_for(self, selector, timeout_ms):
        self.calls.append(("wait", selector))

    def set_input_files(self, selector, paths):
        self.calls.append(("files", selector, list(paths)))

    def set_files_via_chooser(self, selectors, paths):
        self.calls.append(("chooser", list(selectors), list(paths)))

    def remove_elements(self, selector):
        self.calls.append(("remove", selector))

    def wait_hidden(self, selector, timeout_ms):
        self.calls.append(("hidden", selector))

    def press_key(self, key):
        self.calls.append(("key", key))

    def screenshot(self):
        return b"PNG"


class _FakeTab:
    def __init__(self, url):
        self.url = url


class _FakeContext:
    def __init__(self, pages):
        self.pages = pages
        self.created = []

    def new_page(self):
        tab = _FakeTab("about:blank")
        self.created.append(tab)
        self.pages.append(tab)
        return tab


class PickPageTest(unittest.TestCase):
    def test_reuses_tab_on_same_host(self):
        mine = _FakeTab("https://x.com/compose/post")
        context = _FakeContext([_FakeTab("https://news.ycombinator.com/"), mine])
        page, owned = pick_page(context, "x.com")
        self.assertIs(page, mine)
        self.assertFalse(owned)

    def test_opens_new_tab_when_no_match(self):
        context = _FakeContext([_FakeTab("https://other.example/")])
        page, owned = pick_page(context, "x.com")
        self.assertTrue(owned)
        self.assertIn(page, context.created)

    def test_host_suffix_is_not_a_false_positive(self):
        context = _FakeContext([_FakeTab("https://notx.com/")])
        _page, owned = pick_page(context, "x.com")
        self.assertTrue(owned)

    def test_without_host_always_opens_new(self):
        context = _FakeContext([_FakeTab("https://x.com/")])
        _page, owned = pick_page(context, None)
        self.assertTrue(owned)


class DriverTest(unittest.TestCase):
    def _session(self, page, **kwargs):
        return BrowserSession(page, sleep=lambda seconds: None, **kwargs)

    def test_typing_plan_reproduces_text(self):
        page = FakePage()
        self._session(page).type_into("#box", "hello, world!")
        self.assertEqual(page.text, "hello, world!")

    def test_long_text_uses_insert_text(self):
        page = FakePage()
        self._session(page).type_into("#box", "x" * 300)
        self.assertEqual(page.text, "x" * 300)
        self.assertTrue(any(call[0] == "insert" for call in page.calls))

    def test_click_selector_hovers_first(self):
        page = FakePage()
        self._session(page).click_selector("#go")
        self.assertEqual(page.calls[-2:], [("hover", "#go"), ("click", "#go")])

    def test_upload_files_delegates_to_page(self):
        page = FakePage()
        self._session(page).upload_files("input[type=file]", ["/tmp/a.jpg"])
        self.assertEqual(page.calls[-1], ("files", "input[type=file]", ["/tmp/a.jpg"]))

    def test_chooser_upload_delegates_to_page(self):
        page = FakePage()
        self._session(page).upload_via_chooser(["#media", "#photo"], ["/tmp/a.jpg"])
        self.assertEqual(page.calls[-1], ("chooser", ["#media", "#photo"], ["/tmp/a.jpg"]))

    def test_chooser_openers_scroll_then_click_trusted(self):
        class Locator:
            def __init__(self, page, selector):
                self.page = page
                self.selector = selector
                self.first = self

            def scroll_into_view_if_needed(self, timeout=None):
                self.page.calls.append(("scroll", self.selector))

            def click(self, timeout=None):
                self.page.calls.append(("click", self.selector))

        class ChooserPage:
            def __init__(self):
                self.calls = []
                self.value = self

            def expect_file_chooser(self, timeout=None):
                self.calls.append(("chooser", timeout))
                return self

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def set_files(self, paths):
                self.calls.append(("set_files", list(paths)))

            def locator(self, selector):
                return Locator(self, selector)

        page = ChooserPage()
        PlaywrightPage(page).set_files_via_chooser(["#media", "#photo"], ["/tmp/a.jpg"])
        self.assertEqual(
            page.calls,
            [
                ("chooser", 30000),
                ("scroll", "#media"),
                ("click", "#media"),
                ("scroll", "#photo"),
                ("click", "#photo"),
                ("set_files", ["/tmp/a.jpg"]),
            ],
        )

    def test_type_paragraphs_separates_blocks_with_enter(self):
        page = FakePage()
        self._session(page).type_paragraphs("#body", "a\n\nb\n\nc")
        self.assertEqual(
            page.calls,
            [("focus", "#body"), ("insert", 1), ("key", "Enter"), ("insert", 1), ("key", "Enter"), ("insert", 1)],
        )

    def test_paste_text_focuses_then_dispatches_one_paste(self):
        page = FakePage()
        self._session(page).paste_text("#body", "a\n\nb", click_first=True)
        self.assertEqual(page.calls, [("click", "#body"), ("paste", 4)])

    def test_paste_html_focuses_then_dispatches_one_rich_paste(self):
        page = FakePage()
        self._session(page).paste_html("#body", "<h2>Hi</h2>", "Hi", click_first=True)
        self.assertEqual(page.calls, [("click", "#body"), ("paste_html", 11)])

    def test_paste_html_sends_both_clipboard_flavors(self):
        class Page:
            def __init__(self):
                self.payload = None

            def evaluate(self, script, payload):
                self.payload = payload

        page = Page()
        PlaywrightPage(page).paste_html("<h2>Hi</h2>", "Hi")
        self.assertEqual(page.payload, {"html": "<h2>Hi</h2>", "text": "Hi"})

    def test_paste_files_sends_name_mime_and_bytes(self):
        path = Path(tempfile.mkdtemp()) / "cover.jpg"
        path.write_bytes(b"\xff\xd8\xff")

        class Page:
            def __init__(self):
                self.payload = None

            def evaluate(self, script, payload):
                self.payload = payload

        page = Page()
        PlaywrightPage(page).paste_files([str(path)])
        self.assertEqual(
            page.payload,
            [{"name": "cover.jpg", "type": "image/jpeg", "data": "/9j/"}],
        )

    def test_paragraph_typing_guards_editor_auto_numbering(self):
        page = FakePage()
        self._session(page).type_paragraphs("#body", "1. one\n\n2. two")
        self.assertIn("1.\u200b one", page.text)
        self.assertIn("2.\u200b two", page.text)

    def test_clear_editor_selects_all_and_deletes(self):
        page = FakePage()
        self._session(page).clear_editor("div.postArticle-content")
        self.assertEqual(
            page.calls[-3:],
            [("click", "div.postArticle-content"), ("key", "ControlOrMeta+A"), ("key", "Backspace")],
        )

    def test_click_first_places_the_caret_before_typing(self):
        page = FakePage()
        self._session(page).type_into("div[contenteditable='true']", "x" * 300, click_first=True)
        self.assertEqual(page.calls[-2:], [("click", "div[contenteditable='true']"), ("insert", 300)])

    def test_point_target_uses_dpr_and_scroll(self):
        page = FakePage()
        self._session(page).click_target(Target("point", px=400.0, py=600.0))
        self.assertEqual(page.calls[-1], ("mouse", 200.0, 250.0))

    def test_vision_fallback_prefers_a11y(self):
        page = FakePage(click_fails=True)
        session = self._session(page, vision=lambda shot, instruction: Target("a11y", role="button", name="稍后提醒"))
        session.click_or_ground("#missing", "点击稍后提醒")
        self.assertEqual(page.calls[-1], ("role", "button", "稍后提醒"))

    def test_without_vision_the_original_error_surfaces(self):
        page = FakePage(click_fails=True)
        with self.assertRaises(TimeoutError):
            self._session(page).click_or_ground("#missing", "click")
