import json
import re
import tempfile
import unittest
from pathlib import Path

import agentcal.agents.outlets.bluesky as bluesky
from agentcal.agents.outlets import build_outlet, outlet_domains, outlet_max_chars, outlet_needs_profile
from agentcal.agents.outlets.bluesky import BlueskyOutlet, graphemes
from agentcal.runner.protocol import AgentError

_EXPECT = re.compile(r"eds\.length < (\d+)")
_INCLUDES = re.compile(r'includes\(("(?:[^"\\]|\\.)*")\)')
_SET = re.compile(r"setter\.call\(ta, (\"(?:[^\"\\]|\\.)*\")\);")


class FakeSession:
    def __init__(self):
        self.calls = []
        self.editors = 1
        self.fields = {}
        self.alt = ""
        self.feed_text = "feed with hook only one second third inside"
        self.chooser_fail = False
        self.wait_fail = False
        self.url = "https://bsky.app/"
        self.composer_open = False
        self.count_editors = True

    def click_selector(self, selector):
        self.calls.append(("click", selector))
        if selector == bluesky.THREAD_ADD and self.count_editors:
            self.editors += 1

    def fill(self, selector, text, *, click_first=True):
        self.calls.append(("click" if click_first else "focus", selector))
        self.calls.append(("fill", selector, text))
        self.fields[selector] = text

    def evaluate(self, script):
        self.calls.append(("evaluate",))
        if "data-agentcal-current" in script:
            match = _EXPECT.search(script)
            expected = int(match.group(1)) if match else 0
            if self.editors < expected:
                return "missing:%d" % self.editors
            self.fields[bluesky.CURRENT_EDITOR] = ""
            return "ok:%d" % self.editors
        if "add alt text" in script:
            return "ok"
        if "HTMLTextAreaElement" in script:
            match = _SET.search(script)
            self.alt = json.loads(match.group(1)) if match else ""
            return "ok"
        if 'button[aria-label="Save"]' in script:
            return "ok"
        if "includes(" in script:
            match = _INCLUDES.search(script)
            want = json.loads(match.group(1)) if match else ""
            if want in self.feed_text:
                return "ok:feed"
            if "/post/" in self.url:
                return "ok:" + self.url
            return "composing" if self.composer_open else "submitted"
        if "location.href" in script:
            return self.url
        return ""

    def read_text(self, selector):
        # The client adds a trailing blank line to innerText; trim handles it.
        return self.fields.get(selector, "") + "\n"

    def upload_via_chooser(self, selectors, paths):
        self.calls.append(("chooser", list(selectors), list(paths)))
        if self.chooser_fail:
            raise TimeoutError("chooser stuck")

    def wait_for(self, selector, timeout_ms):
        self.calls.append(("wait", selector, timeout_ms))
        if self.wait_fail:
            raise TimeoutError("no preview")

    def sleep(self, seconds):
        self.calls.append(("sleep", seconds))


class BlueskyOutletTest(unittest.TestCase):
    def setUp(self):
        self.session = FakeSession()
        original = bluesky.make_session
        bluesky.make_session = lambda settings: self.session
        self.addCleanup(setattr, bluesky, "make_session", original)
        self.settings = {"allowed_domains": ["bsky.app"]}
        self.task = {
            "id": "tsk_1",
            "title": "Cover title",
            "intent": {},
            "images": [{"path": "/tmp/cover.png", "mime": "image/png", "title": "cover alt"}],
        }
        # The real cover file is only needed when media is present; make it small.
        self.tmp = Path(tempfile.mkdtemp())
        self.cover = self.tmp / "cover.png"
        self.cover.write_bytes(b"x" * 1000)
        self.task["images"][0]["path"] = str(self.cover)

    def _outlet(self, spec=None):
        return BlueskyOutlet("bluesky", spec or {}, self.settings)

    def _context(self, content, task=None):
        task = task or self.task
        return {"task": task, "content": content, "images": task.get("images") or []}

    def _run(self, outlet, content, context=None):
        context = context or self._context(content)
        results = []
        for step in outlet.steps(self.task):
            results.append(outlet.perform(step, context))
        return results

    def test_steps_follow_the_thread_publish_flow(self):
        kinds = [step.kind for step in self._outlet().steps(self.task)]
        self.assertEqual(kinds, ["compose", "thread", "publish", "verify"])

    def test_thread_writes_every_post_with_a_confirmed_editor(self):
        self._run(self._outlet(), "hook\n\n---\n\nsecond\n\n---\n\nthird")
        self.assertIn(("fill", bluesky.EDITOR, "hook"), self.session.calls)
        fills = [call for call in self.session.calls if call[0] == "fill"]
        self.assertEqual(fills[1], ("fill", bluesky.CURRENT_EDITOR, "second"))
        self.assertEqual(fills[2], ("fill", bluesky.CURRENT_EDITOR, "third"))
        self.assertEqual(self.session.calls.count(("click", bluesky.THREAD_ADD)), 2)

    def test_single_post_does_not_add_a_reply_editor(self):
        self._run(self._outlet(), "only one")
        self.assertNotIn(("click", bluesky.THREAD_ADD), self.session.calls)

    def test_missing_new_editor_blocks_before_typing(self):
        self.session.count_editors = False
        with self.assertRaises(AgentError) as ctx:
            self._run(self._outlet(), "hook\n\n---\n\nsecond")
        self.assertEqual(ctx.exception.error_class, "human_required")
        self.assertIn("bluesky_editor_missing", str(ctx.exception))
        fills = [call for call in self.session.calls if call[0] == "fill"]
        self.assertEqual(len(fills), 1)

    def test_text_mismatch_blocks_before_publish(self):
        self.session.fields = {}  # reads come back blank
        original = self.session.read_text
        self.session.read_text = lambda selector: "wrong words\n"
        with self.assertRaises(AgentError) as ctx:
            self._run(self._outlet(), "hook")
        self.assertEqual(ctx.exception.error_class, "human_required")
        self.assertIn("bluesky_text_mismatch", str(ctx.exception))
        self.assertNotIn(("click", bluesky.PUBLISH), self.session.calls)

    def test_media_is_attached_to_the_first_post_with_alt_text(self):
        self._run(self._outlet(), "hook\n\n---\n\nsecond")
        chooser = next(call for call in self.session.calls if call[0] == "chooser")
        self.assertEqual(chooser[1], [bluesky.MEDIA_ADD])
        self.assertEqual(chooser[2], [str(self.cover)])
        self.assertLess(
            self.session.calls.index(chooser),
            self.session.calls.index(("click", bluesky.THREAD_ADD)),
        )
        self.assertEqual(self.session.alt, "cover alt")
        self.assertIn(("wait", bluesky.MEDIA_READY, 45000), self.session.calls)

    def test_alt_text_from_the_task_intent_wins(self):
        self.task["intent"] = {"alt_text": "intent alt"}
        self._run(self._outlet(), "hook")
        self.assertEqual(self.session.alt, "intent alt")

    def test_oversized_media_blocks_instead_of_publishing_bare_text(self):
        self.cover.write_bytes(b"x" * 2000)
        with self.assertRaises(AgentError) as ctx:
            self._run(self._outlet({"max_media_bytes": 1000}), "hook")
        self.assertEqual(ctx.exception.error_class, "human_required")
        self.assertIn("bluesky_media_too_large", str(ctx.exception))

    def test_oversized_image_is_shrunk_before_attach(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow not installed")
        Image.new("RGB", (1200, 800), (200, 30, 40)).save(self.cover, "PNG")
        self.assertGreater(self.cover.stat().st_size, 1000)
        self._run(self._outlet({"max_media_bytes": 1000}), "hook")
        chooser = next(call for call in self.session.calls if call[0] == "chooser")
        shrunk = Path(chooser[2][0])
        self.assertTrue(shrunk.exists())
        self.assertLessEqual(shrunk.stat().st_size, 1000)

    def test_stuck_file_chooser_blocks_with_a_clean_tab_hint(self):
        self.session.chooser_fail = True
        with self.assertRaises(AgentError) as ctx:
            self._run(self._outlet(), "hook")
        self.assertEqual(ctx.exception.error_class, "human_required")
        self.assertIn("bluesky_media_chooser_stuck", str(ctx.exception))

    def test_publish_clicks_and_waits_for_the_async_post(self):
        self._run(self._outlet(), "hook")
        self.assertIn(("click", bluesky.PUBLISH), self.session.calls)
        self.assertIn(("sleep", 5), self.session.calls)

    def test_verify_accepts_a_visible_post_and_rejects_a_still_open_composer(self):
        self.session.feed_text = "feed with hook inside"
        results = self._run(self._outlet(), "hook")
        self.assertIn("thread: 1 posts", results[-1])
        self.session.feed_text = "unrelated feed"
        self.session.composer_open = True
        with self.assertRaises(AgentError) as ctx:
            self._run(self._outlet(), "hook")
        self.assertEqual(ctx.exception.error_class, "human_required")
        self.assertIn("bluesky_publish_not_confirmed", str(ctx.exception))

    def test_verify_accepts_a_truncated_feed_by_its_prefix(self):
        content = "hook " + "x" * 200  # within Bluesky's 300-grapheme cap
        self.session.feed_text = "feed with " + content[:60]  # feed truncates the rest
        results = self._run(self._outlet(), content)
        self.assertIn("thread: 1 posts", results[-1])

    def test_verify_accepts_a_post_url(self):
        self.session.feed_text = "unrelated feed"
        self.session.url = "https://bsky.app/profile/dqj/post/3k2abc"
        results = self._run(self._outlet(), "hook")
        self.assertIn("profile/dqj/post/3k2abc", results[-1])

    def test_verify_does_not_block_when_the_composer_closed_after_publish(self):
        # A published post may never render in the shared tab's feed; the
        # composer closing after the publish click is still a success signal.
        self.session.feed_text = "unrelated feed"
        results = self._run(self._outlet(), "hook")
        self.assertIn("thread: 1 posts", results[-1])

    def test_empty_content_is_policy_error(self):
        with self.assertRaises(AgentError) as ctx:
            self._run(self._outlet(), "  ")
        self.assertEqual(ctx.exception.error_class, "policy")

    def test_overlong_part_is_policy_error(self):
        with self.assertRaises(AgentError) as ctx:
            self._run(self._outlet(), "x" * 301)
        self.assertEqual(ctx.exception.error_class, "policy")

    def test_graphemes_counts_clusters_not_code_points(self):
        self.assertEqual(graphemes("abc"), 3)
        self.assertEqual(graphemes("中文"), 2)
        self.assertEqual(graphemes("e\u0301"), 1)  # combining acute
        self.assertEqual(graphemes("\U0001f1fa\U0001f1f8"), 1)  # flag
        self.assertEqual(graphemes("\U0001f468\u200d\U0001f469\u200d\U0001f467"), 1)  # family

    def test_measure_checks_each_part_and_the_part_count(self):
        outlet = self._outlet()
        self.assertEqual(outlet.measure("a" * 300 + "\n---\n" + "b" * 100), 300)
        self.assertGreater(outlet.measure("a" * 301), 300)
        self.assertGreater(outlet.measure("\n---\n".join(["x"] * 9)), 300)

    def test_registry_exposes_bluesky(self):
        self.assertIsInstance(build_outlet("bluesky"), BlueskyOutlet)
        self.assertEqual(outlet_domains("bluesky"), ("bsky.app",))
        self.assertEqual(outlet_max_chars("bluesky"), 300)
        self.assertTrue(outlet_needs_profile("bluesky"))


if __name__ == "__main__":
    unittest.main()
