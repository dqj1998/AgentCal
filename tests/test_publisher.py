import tempfile
import unittest
from pathlib import Path

import agentcal.agents.outlets.declarative as declarative
from agentcal.agents.outlets import (
    build_outlet,
    outlet_domains,
    outlet_language,
    outlet_needs_profile,
)
from agentcal.agents.outlets.base import first_line_title, markdown_to_html, rich_text
from agentcal.agents.outlets.declarative import DeclarativeOutlet, canonical_text
from agentcal.policy import revoke_domain, trust_domain
from agentcal.runner.protocol import AgentError

from tests.helpers import make_env


class FakeSession:
    def __init__(self):
        self.calls = []
        self.text = ""
        self.parts = []
        self.fields = {}
        self.html = {}
        self.url = ""
        self.redirect = ""

    def goto(self, url):
        self.calls.append(("goto", url))
        self.url = self.redirect or url

    def evaluate(self, script):
        self.calls.append(("evaluate",))
        if "location.href" in script:
            return self.url
        return ""

    def sleep(self, seconds):
        pass

    def fill(self, selector, text, *, click_first=True):
        if click_first:
            self.calls.append(("click", selector))
        self.calls.append(("fill", selector, text))
        self.fields[selector] = text

    def type_into(self, selector, text, *, click_first=False):
        if click_first:
            self.calls.append(("click", selector))
        self.calls.append(("type", selector))
        self.text = text
        self.fields[selector] = text
        self.parts.append(text)

    def type_paragraphs(self, selector, text, *, click_first=False):
        if click_first:
            self.calls.append(("click", selector))
        self.calls.append(("paragraphs", selector))
        self.text = text
        self.fields[selector] = text
        self.parts.append(text)

    def paste_text(self, selector, text, *, click_first=False):
        if click_first:
            self.calls.append(("click", selector))
        self.calls.append(("paste", selector))
        self.text = text
        self.fields[selector] = text
        self.parts.append(text)

    def paste_html(self, selector, html, text, *, click_first=False):
        if click_first:
            self.calls.append(("click", selector))
        self.calls.append(("paste_html", selector))
        self.text = text
        # The editor renders the HTML back to plain text, so reads see the text.
        self.fields[selector] = text
        self.html[selector] = html
        self.parts.append(text)

    def paste_files(self, paths):
        self.calls.append(("paste_files", list(paths)))

    def read_text(self, selector):
        if selector in self.fields:
            return self.fields[selector]
        return "\n".join(self.parts) if len(self.parts) > 1 else self.text

    def click_selector(self, selector):
        self.calls.append(("click", selector))

    def wait_for(self, selector, timeout_ms):
        self.calls.append(("wait", selector))

    def upload_files(self, selector, paths):
        self.calls.append(("upload", selector, list(paths)))

    def upload_via_chooser(self, selectors, paths):
        self.calls.append(("chooser", list(selectors), list(paths)))

    def remove_elements(self, selector):
        self.calls.append(("remove", selector))

    def wait_hidden(self, selector, timeout_ms):
        self.calls.append(("hidden", selector))

    def clear_editor(self, selector):
        self.calls.append(("clear", selector))

    def press_key(self, key):
        self.calls.append(("key", key))


class DeclarativeOutletTest(unittest.TestCase):
    def setUp(self):
        self.session = FakeSession()
        original = declarative.make_session
        declarative.make_session = lambda settings, compose_url: self.session
        self.addCleanup(setattr, declarative, "make_session", original)
        self.outlet = DeclarativeOutlet("x", {}, {})
        self.task = {"prompt": "hello world", "title": "post"}

    def _run(self, text=None):
        content = self.task["prompt"] if text is None else text
        for step in self.outlet.steps(self.task):
            self.outlet.perform(step, {"task": self.task, "content": content})

    def test_steps_order(self):
        kinds = [step.kind for step in self.outlet.steps(self.task)]
        self.assertEqual(kinds, ["goto", "clear_text", "thread", "publish", "wait_optional"])

    def test_single_post_is_still_one_tweet(self):
        self._run()
        self.assertEqual([call[0] for call in self.session.calls], ["goto", "click", "type", "click", "wait"])

    def test_thread_adds_every_post_and_verifies_it(self):
        content = "hook\n\n---\n\nsecond\n\n---\n\nthird"
        self._run(content)
        self.assertEqual(
            [call for call in self.session.calls if call[0] in ("type", "click")],
            [
                ("click", "[data-testid='tweetTextarea_0']"),
                ("type", "[data-testid='tweetTextarea_0']"),
                ("click", "[data-testid='addButton']"),
                ("click", "[data-testid='tweetTextarea_1']"),
                ("type", "[data-testid='tweetTextarea_1']"),
                ("click", "[data-testid='addButton']"),
                ("click", "[data-testid='tweetTextarea_2']"),
                ("type", "[data-testid='tweetTextarea_2']"),
                ("click", "[data-testid='tweetButton']"),
            ],
        )
        self.assertEqual(self.session.fields["[data-testid='tweetTextarea_2']"], "third")

    def test_thread_part_mismatch_blocks_before_reply_or_publish(self):
        self.session.read_text = lambda selector: "something else"
        steps = self.outlet.steps(self.task)
        context = {"task": self.task, "content": "hook\n---\nsecond"}
        self.outlet.perform(steps[0], context)
        with self.assertRaises(AgentError) as ctx:
            self.outlet.perform(steps[2], context)
        self.assertEqual(ctx.exception.error_class, "human_required")
        self.assertNotIn(("click", "[data-testid='tweetButton']"), self.session.calls)

    def test_images_attach_to_the_first_tweet_before_replies(self):
        self.task["images"] = [{"path": "/tmp/a.jpg", "mime": "image/jpeg", "title": "a"}]
        steps = self.outlet.steps(self.task)
        self.assertEqual([step.kind for step in steps], ["goto", "clear_text", "thread", "publish", "wait_optional"])
        self.outlet.perform(
            steps[2],
            {"task": self.task, "content": "hook\n---\nsecond", "images": self.task["images"]},
        )
        upload = ("upload", "input[type='file'][data-testid='fileInput']", ["/tmp/a.jpg"])
        self.assertIn(upload, self.session.calls)
        self.assertLess(
            self.session.calls.index(upload),
            self.session.calls.index(("click", "[data-testid='addButton']")),
        )

    def test_video_replaces_images_and_images_are_capped(self):
        media = [{"path": f"/tmp/{i}.jpg", "mime": "image/jpeg"} for i in range(6)]
        media.append({"path": "/tmp/clip.mp4", "mime": "video/mp4"})
        self.task["images"] = media
        steps = self.outlet.steps(self.task)
        self.outlet.perform(
            steps[2],
            {"task": self.task, "content": "hook", "images": media},
        )
        self.assertIn(
            ("upload", "input[type='file'][data-testid='fileInput']", ["/tmp/clip.mp4"]),
            self.session.calls,
        )

    def test_domain_allowlist_requests_approval_for_foreign_url(self):
        outlet = DeclarativeOutlet("x", {}, {"allowed_domains": ["internal.example"]})
        with self.assertRaises(AgentError) as ctx:
            outlet.steps(self.task)
        self.assertEqual(ctx.exception.error_class, "human_required")
        self.assertIn("new_domain:x.com", str(ctx.exception))

    def test_domain_allowlist_accepts_its_own_site(self):
        outlet = DeclarativeOutlet("x", {}, {"allowed_domains": ["x.com"]})
        self.assertEqual([s.kind for s in outlet.steps(self.task)][0], "goto")

    def test_empty_allowlist_also_asks_a_human(self):
        outlet = DeclarativeOutlet("x", {}, {"allowed_domains": []})
        with self.assertRaises(AgentError) as ctx:
            outlet.steps(self.task)
        self.assertEqual(ctx.exception.error_class, "human_required")

    def test_happy_path_publishes_and_confirms(self):
        self._run()
        self.assertEqual(self.session.calls[0][0], "goto")
        self.assertEqual([call[0] for call in self.session.calls], ["goto", "click", "type", "click", "wait"])

    def test_content_mismatch_blocks_before_publish(self):
        self.session.read_text = lambda selector: "different"
        steps = self.outlet.steps(self.task)
        context = {"task": self.task, "content": self.task["prompt"]}
        self.outlet.perform(steps[0], context)
        self.outlet.perform(steps[1], context)
        with self.assertRaises(AgentError) as ctx:
            self.outlet.perform(steps[2], context)
        self.assertEqual(ctx.exception.error_class, "human_required")
        self.assertNotIn(("click", "[data-testid='tweetButton']"), self.session.calls)

    def test_medium_verify_accepts_rendered_list_items(self):
        outlet = DeclarativeOutlet("medium", {}, {})
        task = {"prompt": "x"}
        # A pasted list renders as items without their numbers.
        self.session.read_text = lambda selector: "Title\none\ntwo"
        step = next(s for s in outlet.steps(task) if s.kind == "verify_text")
        outlet.perform(step, {"task": task, "content": "Title\n1. one\n2. two"})

    def test_medium_verify_accepts_bullet_lists_rendered_by_editor(self):
        outlet = DeclarativeOutlet("medium", {}, {})
        task = {"prompt": "x"}
        self.session.read_text = lambda selector: "Title\n\nOne\n\nTwo"
        step = next(s for s in outlet.steps(task) if s.kind == "verify_text")
        outlet.perform(step, {"task": task, "content": "Title\n\n- One\n\n- Two"})

    def test_medium_verify_rejects_a_body_that_does_not_match(self):
        outlet = DeclarativeOutlet("medium", {}, {})
        task = {"prompt": "x"}
        self.session.read_text = lambda selector: "Title\nwrong words"
        step = next(s for s in outlet.steps(task) if s.kind == "verify_text")
        with self.assertRaises(AgentError) as ctx:
            outlet.perform(step, {"task": task, "content": "Title\nright words"})
        self.assertEqual(ctx.exception.error_class, "human_required")

    def test_content_mismatch_reports_diff_and_draft_url(self):
        outlet = DeclarativeOutlet("medium", {}, {})
        task = {"prompt": "x"}
        self.session.read_text = lambda selector: "Title\nwrong body"
        self.session.evaluate = lambda script: "https://medium.com/p/abc/edit"
        step = next(s for s in outlet.steps(task) if s.kind == "verify_text")
        with self.assertRaises(AgentError) as ctx:
            outlet.perform(step, {"task": task, "content": "Title\nright body"})
        message = str(ctx.exception)
        self.assertEqual(ctx.exception.error_class, "human_required")
        self.assertIn("content_mismatch@https://medium.com/p/abc/edit", message)
        self.assertIn("exp[", message)
        self.assertIn("got[", message)

    def test_medium_pastes_headings_and_bold_as_html_blocks(self):
        outlet = DeclarativeOutlet("medium", {}, {})
        task = {"prompt": "x"}
        copy = (
            "Title\n\n**Body before.**\n\n---\n\n## 1. First section\n\n---\n\n"
            "## 2. Second section\n\n> `quoted` after."
        )
        steps = outlet.steps(task)
        context = {"task": task, "content": copy}
        for step in steps:
            if step.kind == "verify_text":
                break
            outlet.perform(step, context)
        selector = "p[data-testid='editorParagraphText']"
        html = self.session.html[selector]
        self.assertIn("<strong>Body before.</strong>", html)
        self.assertIn("<h2>First section</h2>", html)
        self.assertIn("<h2>Second section</h2>", html)
        self.assertIn("<hr>", html)
        self.assertIn("<blockquote>", html)
        self.assertIn("<code>quoted</code>", html)
        self.assertNotIn("##", html)
        self.assertNotIn("---", html)
        self.assertIn("First section", self.session.fields[selector])

    def test_medium_verify_accepts_the_rendered_rich_body(self):
        outlet = DeclarativeOutlet("medium", {}, {})
        task = {"prompt": "x"}
        # What the editor shows after an HTML paste: blocks, no markers.
        self.session.read_text = lambda selector: "Title\n\nBody.\n\nFirst section\n\nquoted"
        step = next(s for s in outlet.steps(task) if s.kind == "verify_text")
        outlet.perform(
            step,
            {
                "task": task,
                "content": "Title\n\n**Body.**\n\n---\n\n## 1. First section\n\n> `quoted`",
            },
        )

    def test_medium_pastes_numbered_paragraphs_as_an_ordered_list(self):
        outlet = DeclarativeOutlet("medium", {}, {})
        task = {"prompt": "x"}
        copy = "Title\n\n1. First\n\n2. Second"
        steps = outlet.steps(task)
        context = {"task": task, "content": copy}
        for step in steps:
            if step.kind == "verify_text":
                break
            outlet.perform(step, context)
        self.assertEqual(
            self.session.html["p[data-testid='editorParagraphText']"],
            "<ol><li>First</li><li>Second</li></ol>",
        )

    def test_medium_pastes_the_whole_body_in_one_event(self):
        outlet = DeclarativeOutlet("medium", {}, {})
        task = {"prompt": "x"}
        context = {"task": task, "content": "Title\n\nFirst.\n\nSecond."}
        for step in outlet.steps(task):
            if step.kind == "verify_text":
                break
            outlet.perform(step, context)
        selector = "p[data-testid='editorParagraphText']"
        self.assertIn(("paste_html", selector), self.session.calls)
        self.assertNotIn("paragraphs", [call[0] for call in self.session.calls])
        self.assertEqual(self.session.html[selector], "<p>First.</p><p>Second.</p>")

    def test_medium_verify_tolerates_editor_typography(self):
        outlet = DeclarativeOutlet("medium", {}, {})
        task = {"prompt": "x"}
        self.session.read_text = lambda selector: "Title\n\nI couldn\u2019t stop \u2014 it was \u201cfrozen\u201d."
        step = next(s for s in outlet.steps(task) if s.kind == "verify_text")
        outlet.perform(
            step,
            {"task": task, "content": 'Title\n\nI couldn\'t stop\u2014it was "frozen".'},
        )

    def test_medium_reuse_retypes_a_draft_that_does_not_match(self):
        root = Path(tempfile.mkdtemp())
        draft = root / "drafts" / "tsk_9-medium.txt"
        draft.parent.mkdir(parents=True)
        draft.write_text("https://medium.com/p/abc123/edit")
        outlet = DeclarativeOutlet("medium", {}, {"artifacts_dir": str(root)})
        self.session.url = "https://medium.com/p/abc123/edit"
        selector = "div.postArticle-content"
        self.session.fields[selector] = "Title\n\nStale body"
        task = {"id": "tsk_9", "prompt": "x"}
        copy = "Title\n\n1. First\n\n2. Second"
        context = {"task": task, "content": copy}
        for step in outlet.steps(task):
            if step.kind == "type_text":
                outlet.perform(step, context)
                break
            outlet.perform(step, context)
        title = "h3[data-testid='editorTitleParagraph']"
        self.assertIn(("fill", title, ""), self.session.calls)
        self.assertNotIn(("key", "Backspace"), self.session.calls)
        self.assertEqual(self.session.fields[title], "Title")
        self.assertIn(("remove", "div.postArticle-content figure"), self.session.calls)
        self.assertEqual(
            self.session.html["p[data-testid='editorParagraphText']"],
            "<ol><li>First</li><li>Second</li></ol>",
        )

    def test_medium_publish_ready_draft_skips_all_editing(self):
        root = Path(tempfile.mkdtemp())
        draft = root / "drafts" / "tsk_ready-medium.txt"
        draft.parent.mkdir(parents=True)
        draft.write_text("https://medium.com/p/abc123/edit")
        draft.with_suffix(".ready").write_text("https://medium.com/p/abc123/edit")
        outlet = DeclarativeOutlet("medium", {}, {"artifacts_dir": str(root)})
        kinds = [step.kind for step in outlet.steps({"id": "tsk_ready", "prompt": "x"})]
        self.assertNotIn("clear_editor", kinds)
        self.assertNotIn("type_title", kinds)
        self.assertNotIn("type_text", kinds)
        self.assertNotIn("verify_text", kinds)
        self.assertEqual(kinds.count("publish"), 2)
        self.assertIn("verify_published", kinds)

    def test_medium_marks_a_draft_publish_ready_at_the_prepublish_step(self):
        root = Path(tempfile.mkdtemp())
        draft = root / "drafts" / "tsk_mark-medium.txt"
        draft.parent.mkdir(parents=True)
        draft.write_text("https://medium.com/p/abc123/edit")
        outlet = DeclarativeOutlet("medium", {}, {"artifacts_dir": str(root)})
        self.session.redirect = "https://medium.com/p/abc123/edit"
        task = {"id": "tsk_mark", "prompt": "x"}
        for step in outlet.steps(task):
            outlet.perform(step, {"task": task, "content": "Title\n\nBody"})
            if step.kind == "save_draft":
                break
        ready = draft.with_suffix(".ready")
        self.assertTrue(ready.exists())
        self.assertEqual(ready.read_text(), "https://medium.com/p/abc123/edit")
        # The next run now skips editing.
        again = DeclarativeOutlet("medium", {}, {"artifacts_dir": str(root)})
        kinds = [step.kind for step in again.steps(task)]
        self.assertNotIn("type_text", kinds)

    def test_medium_stale_publish_marker_is_ignored(self):
        root = Path(tempfile.mkdtemp())
        draft = root / "drafts" / "tsk_stale-medium.txt"
        draft.parent.mkdir(parents=True)
        draft.write_text("https://medium.com/p/newid/edit")
        draft.with_suffix(".ready").write_text("https://medium.com/p/oldid/edit")
        outlet = DeclarativeOutlet("medium", {}, {"artifacts_dir": str(root)})
        kinds = [step.kind for step in outlet.steps({"id": "tsk_stale", "prompt": "x"})]
        self.assertIn("type_text", kinds)

    def test_medium_recreates_the_body_paragraph_cleared_from_a_reused_draft(self):
        root = Path(tempfile.mkdtemp())
        draft = root / "drafts" / "tsk_8-medium.txt"
        draft.parent.mkdir(parents=True)
        draft.write_text("https://medium.com/p/abc123/edit")
        outlet = DeclarativeOutlet("medium", {}, {"artifacts_dir": str(root)})
        self.session.url = "https://medium.com/p/abc123/edit"
        self.session.fields["div.postArticle-content"] = "Title\n\nStale body"
        paragraph = "p[data-testid='editorParagraphText']"

        def evaluate(script):
            if "location.href" in script:
                return self.session.url
            if "querySelector" in script and "editorParagraphText" in script:
                return False  # the cleared draft has no empty body paragraph yet
            return False

        self.session.evaluate = evaluate
        context = {"task": {"id": "tsk_8"}, "content": "Title\n\nFirst.\n\nSecond."}
        for step in outlet.steps({"id": "tsk_8", "prompt": "x"}):
            outlet.perform(step, context)
            if step.kind == "type_text":
                break
        calls = self.session.calls
        title = "h3[data-testid='editorTitleParagraph']"
        # The title is filled as a whole; only the recovery helper presses End.
        self.assertIn(("fill", title, ""), calls)
        self.assertEqual(calls.count(("key", "End")), 1)
        self.assertEqual(calls.count(("key", "Enter")), 2)
        self.assertIn(("wait", paragraph), calls)
        self.assertIn(("paste_html", paragraph), calls)
        self.assertLess(calls.index(("wait", paragraph)), calls.index(("paste_html", paragraph)))

    def test_medium_keeps_an_existing_body_paragraph(self):
        root = Path(tempfile.mkdtemp())
        draft = root / "drafts" / "tsk_10-medium.txt"
        draft.parent.mkdir(parents=True)
        draft.write_text("https://medium.com/p/abc123/edit")
        outlet = DeclarativeOutlet("medium", {}, {"artifacts_dir": str(root)})
        self.session.url = "https://medium.com/p/abc123/edit"
        self.session.fields["div.postArticle-content"] = "Title\n\nOld"
        paragraph = "p[data-testid='editorParagraphText']"
        self.session.fields[paragraph] = ""

        def evaluate(script):
            if "location.href" in script:
                return self.session.url
            if "querySelector" in script and "editorParagraphText" in script:
                return True
            return False

        self.session.evaluate = evaluate
        context = {"task": {"id": "tsk_10"}, "content": "Title\n\nBody"}
        for step in outlet.steps({"id": "tsk_10", "prompt": "x"}):
            outlet.perform(step, context)
            if step.kind == "type_text":
                break
        self.assertNotIn(("wait", paragraph), self.session.calls)
        self.assertIn(("paste_html", paragraph), self.session.calls)

    def test_canonical_text_ignores_list_markers_and_guard_space(self):
        self.assertEqual(
            canonical_text("1.\u200b one\n\n2. two"),
            canonical_text("one\n2. two"),
        )

    def test_markdown_to_html_renders_headings_lists_and_inline_marks(self):
        html = markdown_to_html(
            "## Section\n\nA **bold** and *soft* word.\n\n- one\n- two\n\n---\n\n> quoted"
        )
        self.assertEqual(
            html,
            "<h2>Section</h2>"
            "<p>A <strong>bold</strong> and <em>soft</em> word.</p>"
            "<ul><li>one</li><li>two</li></ul>"
            "<hr>"
            "<blockquote>quoted</blockquote>",
        )

    def test_markdown_to_html_remaps_heading_levels_and_escapes_angle_brackets(self):
        html = markdown_to_html("### 1. Deep <tag>\n\n2. one\n\n3. two", levels={3: 4})
        self.assertEqual(html, "<h4>Deep &lt;tag&gt;</h4><ol><li>one</li><li>two</li></ol>")

    def test_rich_text_matches_the_words_a_pasted_body_renders(self):
        self.assertEqual(
            rich_text("## Section\n\nA **bold** word.\n\n1. one\n\n2. two"),
            rich_text("Section\n\nA bold word.\n\none\ntwo"),
        )

    def test_rich_text_preserves_fenced_code_backticks(self):
        line = 'Sample ("Sure" / "```json" / "{")'
        self.assertEqual(rich_text(line), line)

    def test_missing_confirmation_toast_is_tolerated(self):
        def boom(selector, timeout_ms):
            raise TimeoutError("no toast")

        self.session.wait_for = boom
        self._run()
        self.assertIn(("click", "[data-testid='tweetButton']"), self.session.calls)

    def test_x_length_counts_cjk_as_two(self):
        outlet = DeclarativeOutlet("x", {}, {})
        self.assertEqual(outlet.measure("abc"), 3)
        self.assertEqual(outlet.measure("中文"), 4)
        self.assertEqual(outlet.measure("see https://example.com/x"), 4 + 23)
        self.assertGreater(outlet.measure("中" * 150), 280)

    def test_x_thread_length_checks_every_post_and_the_part_count(self):
        outlet = DeclarativeOutlet("x", {}, {})
        self.assertEqual(outlet.measure("a" * 280 + "\n---\n" + "b" * 100), 280)
        self.assertGreater(outlet.measure("a" * 281 + "\n---\n" + "b"), 280)
        self.assertGreater(outlet.measure("\n---\n".join(["x"] * 9)), 280)

    def test_empty_content_is_policy_error(self):
        step = self.outlet.steps(self.task)[1]
        with self.assertRaises(AgentError) as exc:
            self.outlet.perform(step, {"task": self.task, "content": "  "})
        self.assertEqual(exc.exception.error_class, "policy")

    def test_linkedin_opens_picker_and_confirms_the_crop_editor(self):
        outlet = DeclarativeOutlet("linkedin", {}, {})
        task = {"prompt": "hello", "images": [{"path": "/tmp/a.jpg", "mime": "image/jpeg"}]}
        steps = outlet.steps(task)
        self.assertEqual(steps[1].kind, "upload_files")
        outlet.perform(steps[1], {"task": task, "content": "hello", "images": task["images"]})
        self.assertIn(
            (
                "chooser",
                ["button[aria-label='Media'], button[aria-label='メディア']"],
                ["/tmp/a.jpg"],
            ),
            self.session.calls,
        )
        self.assertIn(
            ("click", "dialog[open] button:has-text('Next'), dialog[open] button:has-text('次へ')"),
            self.session.calls,
        )
        publish = next(step for step in outlet.steps(task) if step.kind == "publish")
        self.assertIn("投稿", publish.target)
        self.assertIn("Post", publish.target)

    def test_medium_pastes_cover_first_then_body_and_publishes_from_the_panel(self):
        outlet = DeclarativeOutlet("medium", {}, {})
        task = {"prompt": "hello", "images": [{"path": "/tmp/a.jpg", "mime": "image/jpeg"}]}
        steps = outlet.steps(task)
        self.assertEqual(
            [step.kind for step in steps],
            [
                "goto",
                "wait_visible",
                "clear_editor",
                "clear_dom",
                "type_title",
                "press_enter",
                "upload_files",
                "type_text",
                "verify_text",
                "publish",
                "wait_visible",
                "save_draft",
                "publish",
                "wait_optional",
                "verify_published",
            ],
        )
        context = {"task": task, "content": "我的标题\n\n第一段。", "images": task["images"]}
        for step in steps:
            outlet.perform(step, context)
        self.assertIn(("paste_files", ["/tmp/a.jpg"]), self.session.calls)
        # The cover must be pasted into the empty body paragraph (after the title's
        # Enter) before the article text, not appended after it.
        self.assertLess(
            self.session.calls.index(("paste_files", ["/tmp/a.jpg"])),
            self.session.calls.index(("paste_html", "p[data-testid='editorParagraphText']")),
        )
        self.assertNotIn("chooser", [call[0] for call in self.session.calls])
        self.assertIn(("wait", "div.postArticle-content figure img[src^='http']"), self.session.calls)
        self.assertNotIn(("clear", "div.postArticle-content"), self.session.calls)
        self.assertIn(("remove", "span.defaultValue"), self.session.calls)
        self.assertIn(("click", "h3[data-testid='editorTitleParagraph']"), self.session.calls)
        self.assertIn(("click", "p[data-testid='editorParagraphText']"), self.session.calls)
        self.assertIn(("key", "Enter"), self.session.calls)
        self.assertEqual(self.session.text, "第一段。")
        publishes = [step.target for step in steps if step.kind == "publish"]
        self.assertEqual(publishes, ["button[data-action='show-prepublish']", "button:text-is('Publish')"])

    def test_medium_blocks_when_the_publish_quota_banner_is_shown(self):
        outlet = DeclarativeOutlet("medium", {}, {})
        task = {"prompt": "x"}
        self.session.evaluate = lambda script: (
            "The author of this story has published or scheduled the maximum number of "
            "stories allowed in the past 24 hours."
        )
        step = next(s for s in outlet.steps(task) if s.kind == "verify_published")
        with self.assertRaises(AgentError) as ctx:
            outlet.perform(step, {"task": task, "content": "Title\n\nBody"})
        self.assertEqual(ctx.exception.error_class, "human_required")
        self.assertIn("defer:retry_after_s=86400", str(ctx.exception))

    def test_publish_quota_banner_yields_its_retry_window(self):
        from agentcal.agents.outlets.declarative import retry_after_seconds

        self.assertEqual(retry_after_seconds("try again in 24 hours."), 86400)
        self.assertEqual(retry_after_seconds("try again in 30 minutes."), 1800)
        self.assertEqual(retry_after_seconds("in 2 days."), 172800)
        self.assertEqual(retry_after_seconds("no window given"), 86400)

    def test_medium_reuses_the_image_already_in_the_draft(self):
        outlet = DeclarativeOutlet("medium", {}, {})
        task = {"prompt": "hello", "images": [{"path": "/tmp/a.jpg", "mime": "image/jpeg"}]}
        self.session.evaluate = lambda script: "1"
        step = next(s for s in outlet.steps(task) if s.kind == "upload_files")
        outlet.perform(step, {"task": task, "content": "hello", "images": task["images"]})
        self.assertNotIn("paste_files", [call[0] for call in self.session.calls])

    def test_medium_publish_passes_when_no_banner_is_shown(self):
        outlet = DeclarativeOutlet("medium", {}, {})
        task = {"prompt": "x"}
        self.session.evaluate = lambda script: ""
        step = next(s for s in outlet.steps(task) if s.kind == "verify_published")
        outlet.perform(step, {"task": task, "content": "Title\n\nBody"})

    def test_medium_reuses_its_saved_draft_instead_of_opening_a_new_one(self):
        root = Path(tempfile.mkdtemp())
        draft = root / "drafts" / "tsk_1-medium.txt"
        draft.parent.mkdir(parents=True)
        draft.write_text("https://medium.com/p/abc123/edit")
        outlet = DeclarativeOutlet("medium", {}, {"artifacts_dir": str(root)})
        self.session.url = "https://medium.com/p/abc123/edit"
        steps = outlet.steps({"id": "tsk_1", "prompt": "x"})
        outlet.perform(steps[0], {"task": {"id": "tsk_1"}, "content": "Title\n\nBody"})
        self.assertEqual(self.session.calls[0], ("goto", "https://medium.com/p/abc123/edit"))
        self.assertEqual(draft.read_text(), "https://medium.com/p/abc123/edit")

    def test_fresh_medium_draft_is_recorded_before_any_typing(self):
        root = Path(tempfile.mkdtemp())
        outlet = DeclarativeOutlet("medium", {}, {"artifacts_dir": str(root)})
        self.session.redirect = "https://medium.com/p/abc789/edit"
        task = {"id": "tsk_new", "prompt": "x"}
        steps = outlet.steps(task)
        outlet.perform(steps[0], {"task": task, "content": "Title\n\nBody"})
        self.assertEqual(
            (root / "drafts" / "tsk_new-medium.txt").read_text(),
            "https://medium.com/p/abc789/edit",
        )

    def test_medium_reuse_skips_retyping_when_the_draft_already_matches(self):
        root = Path(tempfile.mkdtemp())
        draft = root / "drafts" / "tsk_4-medium.txt"
        draft.parent.mkdir(parents=True)
        draft.write_text("https://medium.com/p/abc123/edit")
        outlet = DeclarativeOutlet("medium", {}, {"artifacts_dir": str(root)})
        self.session.url = "https://medium.com/p/abc123/edit"
        self.session.fields["div.postArticle-content"] = "Title\n\nBody"
        context = {"task": {"id": "tsk_4"}, "content": "Title\n\nBody"}
        for step in outlet.steps({"id": "tsk_4", "prompt": "x"}):
            outlet.perform(step, context)
            if step.kind == "verify_text":
                break
        kinds = [call[0] for call in self.session.calls]
        self.assertNotIn("type", kinds)
        self.assertNotIn("paragraphs", kinds)
        self.assertNotIn("paste", kinds)
        self.assertNotIn("paste_html", kinds)
        self.assertNotIn("clear", kinds)

    def test_medium_reuse_rewrites_a_draft_whose_headings_are_missing(self):
        root = Path(tempfile.mkdtemp())
        draft = root / "drafts" / "tsk_5-medium.txt"
        draft.parent.mkdir(parents=True)
        draft.write_text("https://medium.com/p/abc123/edit")
        outlet = DeclarativeOutlet("medium", {}, {"artifacts_dir": str(root)})
        self.session.url = "https://medium.com/p/abc123/edit"
        self.session.fields["div.postArticle-content"] = "Title\n\nBody"

        def evaluate(script):
            if "location.href" in script:
                return "https://medium.com/p/abc123/edit"
            return "0"

        self.session.evaluate = evaluate
        context = {"task": {"id": "tsk_5"}, "content": "Title\n\n## Section\n\nBody"}
        for step in outlet.steps({"id": "tsk_5", "prompt": "x"}):
            outlet.perform(step, context)
            if step.kind == "type_text":
                break
        title = "h3[data-testid='editorTitleParagraph']"
        self.assertIn(("fill", title, ""), self.session.calls)
        self.assertNotIn(("key", "Backspace"), self.session.calls)
        self.assertIn(("remove", "div.postArticle-content figure"), self.session.calls)
        self.assertIn(("paste_html", "p[data-testid='editorParagraphText']"), self.session.calls)

    def test_medium_reuse_keeps_a_draft_that_already_has_its_headings(self):
        root = Path(tempfile.mkdtemp())
        draft = root / "drafts" / "tsk_6-medium.txt"
        draft.parent.mkdir(parents=True)
        draft.write_text("https://medium.com/p/abc123/edit")
        outlet = DeclarativeOutlet("medium", {}, {"artifacts_dir": str(root)})
        self.session.url = "https://medium.com/p/abc123/edit"
        self.session.fields["div.postArticle-content"] = "Title\n\nSection\n\nBody"

        def evaluate(script):
            if "location.href" in script:
                return "https://medium.com/p/abc123/edit"
            return "3"

        self.session.evaluate = evaluate
        self.session.fields["h3[data-testid='editorTitleParagraph']"] = "Title"
        context = {"task": {"id": "tsk_6"}, "content": "Title\n\n## Section\n\nBody"}
        for step in outlet.steps({"id": "tsk_6", "prompt": "x"}):
            outlet.perform(step, context)
            if step.kind == "type_text":
                break
        kinds = [call[0] for call in self.session.calls]
        self.assertNotIn("clear", kinds)
        self.assertNotIn("paste_html", kinds)
        self.assertNotIn(("type", "h3[data-testid='editorTitleParagraph']"), self.session.calls)

    def test_medium_saves_the_new_draft_url_for_retries(self):
        root = Path(tempfile.mkdtemp())
        outlet = DeclarativeOutlet("medium", {}, {"artifacts_dir": str(root)})
        self.session.redirect = "https://medium.com/p/def456/edit"
        self.session.redirect = "https://medium.com/p/def456/submission?submitType=publishing-post"
        steps = outlet.steps({"id": "tsk_2", "prompt": "x"})
        context = {"task": {"id": "tsk_2"}, "content": "Title\n\nBody"}
        for step in steps:
            outlet.perform(step, context)
            if step.kind == "save_draft":
                break
        self.assertEqual((root / "drafts" / "tsk_2-medium.txt").read_text(), "https://medium.com/p/def456/edit")

    def test_fresh_medium_draft_is_opened_only_once(self):
        outlet = DeclarativeOutlet("medium", {}, {})
        steps = outlet.steps({"id": "tsk_3", "prompt": "x"})
        outlet.perform(steps[0], {"task": {"id": "tsk_3"}, "content": "Title\n\nBody"})
        self.assertEqual(
            [call for call in self.session.calls if call[0] == "goto"],
            [("goto", "https://medium.com/new-story")],
        )


class FirstLineTitleTest(unittest.TestCase):
    def test_blank_line_separates_title_from_body(self):
        self.assertEqual(first_line_title("Title\n\nBody"), ("Title", "Body"))

    def test_hard_wrapped_first_paragraph_is_not_a_title(self):
        text = "first line\nsecond line\n\nBody"
        self.assertEqual(first_line_title(text), ("", text))

    def test_markdown_heading_marker_is_stripped(self):
        self.assertEqual(first_line_title("## Title\n\nBody"), ("Title", "Body"))

    def test_image_only_first_line_is_not_a_title(self):
        text = "![Header](header.png)\n\n# Real Title\n\nBody"
        self.assertEqual(first_line_title(text), ("Real Title", "Body"))

    def test_overlong_first_line_is_not_a_title(self):
        text = "x" * 201 + "\n\nBody"
        self.assertEqual(first_line_title(text, max_len=200), ("", text))


class OutletRegistryTest(unittest.TestCase):
    def test_builtin_sites_resolve_to_their_compose_url(self):
        outlet = build_outlet("medium")
        self.assertEqual(outlet.spec["compose_url"], "https://medium.com/new-story")

    def test_unknown_outlet_is_rejected(self):
        with self.assertRaises(AgentError) as ctx:
            build_outlet("tumblr")
        self.assertEqual(ctx.exception.error_class, "policy")
        self.assertIn("unknown_outlet", str(ctx.exception))

    def test_config_overrides_builtin_spec(self):
        outlet = build_outlet("medium", {"compose_url": "https://example.com/new", "max_chars": 123})
        self.assertEqual(outlet.spec["compose_url"], "https://example.com/new")
        self.assertEqual(outlet.max_chars, 123)

    def test_profile_needs_follow_the_outlet(self):
        self.assertTrue(outlet_needs_profile("x"))
        self.assertTrue(outlet_needs_profile("blogger"))
        self.assertFalse(outlet_needs_profile("telegraph"))
        self.assertFalse(outlet_needs_profile("hashnode"))

    def test_language_defaults_to_english_except_note(self):
        self.assertEqual(outlet_language("x"), "en")
        self.assertEqual(outlet_language("medium"), "en")
        self.assertEqual(outlet_language("telegraph"), "en")
        self.assertEqual(outlet_language("note"), "ja")
        self.assertEqual(outlet_language("note.com"), "ja")

    def test_outlet_spec_language_overrides_the_default(self):
        self.assertEqual(outlet_language("x", {"language": "de"}), "de")
        self.assertEqual(outlet_language("note", {"language": "en"}), "en")

    def test_domains_are_outlet_scoped(self):
        self.assertEqual(outlet_domains("x"), ("x.com",))
        self.assertEqual(outlet_domains("medium"), ("medium.com",))
        self.assertEqual(outlet_domains("blogger"), ("blogger.com", "blogspot.com"))
        self.assertEqual(outlet_domains("x", {"domains": ["custom.example"]}), ("custom.example",))


class OutletDomainTrustTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.cfg, self.conn = make_env(self.dir)
        self.settings = {"allowed_domains": ["x.com"], "db_path": self.cfg.core.db_path}

    def test_unknown_domain_requests_approval(self):
        outlet = DeclarativeOutlet("medium", {}, self.settings)
        with self.assertRaises(AgentError) as ctx:
            outlet.steps({"prompt": "hello"})
        self.assertEqual(ctx.exception.error_class, "human_required")
        self.assertIn("new_domain:medium.com", str(ctx.exception))

    def test_trusted_domain_passes_without_config_change(self):
        trust_domain(self.conn, "medium.com", "approval", "2026-01-01T00:00:00Z")
        outlet = DeclarativeOutlet("medium", {}, self.settings)
        self.assertEqual([s.kind for s in outlet.steps({"prompt": "hello"})][0], "goto")

    def test_revoked_domain_blocks_again(self):
        trust_domain(self.conn, "medium.com", "approval", "2026-01-01T00:00:00Z")
        revoke_domain(self.conn, "medium.com")
        with self.assertRaises(AgentError):
            DeclarativeOutlet("medium", {}, self.settings).steps({"prompt": "hello"})
