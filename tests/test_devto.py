import unittest

import agentcal.agents.outlets.devto as devto
from agentcal.agents.outlets import build_outlet, outlet_domains, outlet_max_chars, outlet_needs_profile
from agentcal.agents.outlets.devto import DevtoOutlet
from agentcal.runner.protocol import AgentError


class FakeSession:
    def __init__(self):
        self.calls = []
        self.url = "https://dev.to/new"
        self.uploads = []

    def goto(self, url):
        self.calls.append(("goto", url))
        self.url = url

    def evaluate(self, script):
        self.calls.append(("evaluate",))
        if "Selected items" in script:
            return "selected items: ai agents"
        return self.url

    def fill(self, selector, text, *, click_first=True):
        self.calls.append(("fill", selector, text))

    def clear_editor(self, selector):
        self.calls.append(("clear", selector))

    def click_selector(self, selector):
        self.calls.append(("click", selector))
        if selector == devto.PUBLISH:
            self.url = "https://dev.to/dqj/agentcal-abc"

    def upload_files(self, selector, paths):
        self.calls.append(("upload", selector, list(paths)))

    def press_key(self, key):
        self.calls.append(("key", key))

    def wait_for(self, selector, timeout_ms):
        self.calls.append(("wait", selector))

    def sleep(self, seconds):
        pass


class DevtoOutletTest(unittest.TestCase):
    def setUp(self):
        self.session = FakeSession()
        original = devto.make_session
        devto.make_session = lambda settings: self.session
        self.addCleanup(setattr, devto, "make_session", original)
        self.settings = {"allowed_domains": ["dev.to"]}
        self.task = {
            "id": "tsk_1",
            "title": "Task title",
            "intent": {},
            "images": [{"path": "/tmp/cover.jpg", "mime": "image/jpeg"}],
        }

    def _outlet(self, spec=None):
        spec = {"tags": ["ai", "agents"], **(spec or {})}
        return DevtoOutlet("devto", spec, self.settings)

    def _run(self, outlet, content="A Title\n\nBody paragraph."):
        context = {"task": self.task, "content": content, "images": self.task["images"]}
        results = []
        for step in outlet.steps(self.task):
            results.append(outlet.perform(step, context))
        return results

    def test_steps_include_clear_tags_canonical_cover_publish(self):
        outlet = self._outlet({"canonical_url": "https://medium.com/p/abc"})
        kinds = [step.kind for step in outlet.steps(self.task)]
        self.assertEqual(
            kinds,
            [
                "goto",
                "wait_visible",
                "clear",
                "title",
                "body",
                "tags",
                "canonical",
                "cover",
                "wait_optional",
                "publish",
                "verify",
            ],
        )

    def test_canonical_url_from_the_task_intent_wins(self):
        self.task["intent"] = {"canonical_url": "https://medium.com/p/intent"}
        outlet = self._outlet({"canonical_url": "https://medium.com/p/spec"})
        self._run(outlet)
        fills = [call for call in self.session.calls if call[0] == "fill"]
        self.assertIn(("fill", devto.CANONICAL, "https://medium.com/p/intent"), fills)

    def test_publish_fills_title_body_tags_and_returns_the_public_url(self):
        results = self._run(self._outlet())
        fills = [call for call in self.session.calls if call[0] == "fill"]
        self.assertIn(("fill", devto.TITLE, "A Title"), fills)
        self.assertIn(("fill", devto.BODY, "Body paragraph."), fills)
        self.assertEqual(
            [call for call in self.session.calls if call[0] == "key"],
            [("key", "Tab"), ("key", "Tab")],
        )
        self.assertIn(("upload", devto.COVER, ["/tmp/cover.jpg"]), self.session.calls)
        self.assertIn(("wait", devto.COVER_READY), self.session.calls)
        self.assertEqual(results[-1], "https://dev.to/dqj/agentcal-abc")

    def test_task_title_is_used_when_the_copy_has_no_title_line(self):
        self._run(self._outlet(), content="Body only.")
        fills = [call for call in self.session.calls if call[0] == "fill"]
        self.assertIn(("fill", devto.TITLE, "Task title"), fills)
        self.assertIn(("fill", devto.BODY, "Body only."), fills)

    def test_unconfirmed_publication_is_human_required(self):
        self.session.click_selector = lambda selector: self.session.calls.append(("click", selector))
        outlet = self._outlet()
        with self.assertRaises(AgentError) as ctx:
            self._run(outlet)
        self.assertEqual(ctx.exception.error_class, "human_required")
        self.assertIn("devto_publish_not_confirmed", str(ctx.exception))

    def test_outlet_registry_exposes_devto(self):
        outlet = build_outlet("devto")
        self.assertIsInstance(outlet, DevtoOutlet)
        self.assertEqual(outlet.content_format, "markdown")
        self.assertEqual(outlet_domains("devto"), ("dev.to",))
        self.assertEqual(outlet_max_chars("devto"), 40000)
        self.assertTrue(outlet_needs_profile("devto"))
