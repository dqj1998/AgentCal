import json
import re
import unittest

import agentcal.agents.outlets.substack as substack
from agentcal.agents.outlets import build_outlet, outlet_domains, outlet_needs_profile
from agentcal.agents.outlets.substack import NO_BUTTONS, TITLE, SubstackOutlet
from agentcal.runner.protocol import AgentError

_WANT = re.compile(r'const want = ("(?:[^"\\]|\\.)*");')
_BODY = re.compile(r"dt\.setData\('text/plain', (\"(?:[^\"\\]|\\.)*\")")
_PUBLISHED = "https://dqj11.substack.com/p/a-title"


def _want(script):
    match = _WANT.search(script)
    return json.loads(match.group(1)) if match else ""


def _pasted(script):
    match = _BODY.search(script)
    return json.loads(match.group(1)) if match else ""


class FakeSession:
    def __init__(self):
        self.calls = []
        self.url = "https://substack.com/publish/post"
        self.title_value = ""
        self.paste_result = "ok"
        self.click_result = "ok"
        self.clicked = []
        self.pasted = []
        self.publish_texts = {NO_BUTTONS}

    def goto(self, url):
        self.calls.append(("goto", url))
        self.url = url

    def evaluate(self, script):
        self.calls.append(("evaluate",))
        if "ClipboardEvent" in script:
            self.pasted.append(_pasted(script))
            return self.paste_result
        if "selectNodeContents" in script:
            return "ok"
        if "el.value" in script:
            return self.title_value
        if "el.click()" in script:
            text = _want(script)
            self.clicked.append(text)
            if text in self.publish_texts and self.click_result == "ok":
                self.url = _PUBLISHED
            return self.click_result
        return self.url

    def fill(self, selector, text, *, click_first=True):
        self.calls.append(("fill", selector, text))
        if selector == TITLE:
            self.title_value = text

    def click_by_role(self, role, name):
        self.calls.append(("role_click", role, name))
        if self.click_result != "ok":
            raise LookupError(name)
        self.clicked.append(name)
        if name in self.publish_texts and self.click_result == "ok":
            self.url = _PUBLISHED

    def clear_editor(self, selector):
        self.calls.append(("clear", selector))

    def type_paragraphs(self, selector, text, *, click_first=False):
        self.calls.append(("paragraphs", selector))

    def sleep(self, seconds):
        pass


class SubstackOutletTest(unittest.TestCase):
    def setUp(self):
        self.session = FakeSession()
        original = substack.make_session
        substack.make_session = lambda settings: self.session
        self.addCleanup(setattr, substack, "make_session", original)
        self.settings = {"allowed_domains": ["substack.com"]}
        self.task = {"id": "tsk_1", "title": "Task title", "intent": {}}

    def _outlet(self, spec=None):
        return SubstackOutlet("substack", spec or {}, self.settings)

    def _run(self, outlet, content="A Title\n\nBody paragraph."):
        context = {"task": self.task, "content": content}
        results = []
        for step in outlet.steps(self.task):
            results.append(outlet.perform(step, context))
        return results

    def test_steps_follow_the_three_step_publish_flow(self):
        kinds = [step.kind for step in self._outlet().steps(self.task)]
        self.assertEqual(
            kinds,
            [
                "goto",
                "clear_title",
                "title",
                "body",
                "continue",
                "send",
                "no_buttons",
                "verify",
            ],
        )

    def test_subtitle_step_is_included_when_configured(self):
        kinds = [step.kind for step in self._outlet({"subtitle": "A subtitle"}).steps(self.task)]
        self.assertIn("subtitle", kinds)
        self.assertEqual(kinds.index("subtitle"), kinds.index("title") + 1)

    def test_stale_title_is_cleared_before_the_new_one_is_filled(self):
        self.session.title_value = "Old draft title"
        self._run(self._outlet())
        self.assertIn(("clear", substack.TITLE), self.session.calls)
        self.assertIn(("fill", substack.TITLE, "A Title"), self.session.calls)

    def test_body_is_pasted_and_the_three_buttons_are_clicked_in_order(self):
        results = self._run(self._outlet())
        self.assertEqual(
            self.session.clicked,
            [substack.CONTINUE, substack.SEND, substack.NO_BUTTONS],
        )
        self.assertNotIn(("paragraphs", substack.BODY), self.session.calls)
        self.assertEqual(results[-1], _PUBLISHED)

    def test_subtitle_from_task_intent_wins_over_spec(self):
        self.task["intent"] = {"subtitle": "Intent subtitle"}
        self._run(self._outlet({"subtitle": "Spec subtitle"}))
        fills = [call for call in self.session.calls if call[0] == "fill"]
        self.assertIn(("fill", substack.SUBTITLE, "Intent subtitle"), fills)
        self.assertNotIn(("fill", substack.SUBTITLE, "Spec subtitle"), fills)

    def test_rejected_paste_falls_back_to_typing(self):
        self.session.paste_result = "not-prevented"
        self._run(self._outlet())
        self.assertIn(("paragraphs", substack.BODY), self.session.calls)

    def test_missing_publish_button_is_human_required(self):
        self.session.click_result = "missing"
        with self.assertRaises(AgentError) as ctx:
            self._run(self._outlet())
        self.assertEqual(ctx.exception.error_class, "human_required")
        self.assertIn(f"substack_button_missing:{substack.CONTINUE}", str(ctx.exception))

    def test_unconfirmed_publication_is_human_required(self):
        self.session.click_never_publishes = True
        original = self.session.evaluate

        def evaluate(script):
            if self.session.click_never_publishes and "el.click()" in script:
                self.session.clicked.append(_want(script))
                return "ok"
            return original(script)

        self.session.evaluate = evaluate
        with self.assertRaises(AgentError) as ctx:
            self._run(self._outlet())
        self.assertEqual(ctx.exception.error_class, "human_required")
        self.assertIn("substack_publish_not_confirmed", str(ctx.exception))

    def test_share_center_confirms_publication_and_returns_post_url(self):
        original = self.session.evaluate
        share = "https://dqj11.substack.com/publish/posts/detail/123/share-center"
        post = "https://dqj11.substack.com/p/two-clocks-a-12-week-pi-around-a"

        def evaluate(script):
            if "location.href" in script:
                return share
            if "outerHTML" in script:
                return f'<a href="{post}?utm_campaign=post">View post</a>'
            if "document.body.innerText" in script:
                return "Two Clocks\nPublished at 10:01 AM"
            return original(script)

        self.session.evaluate = evaluate
        self.session.publish_texts = {"Send to everyone now", NO_BUTTONS}
        results = self._run(self._outlet())
        self.assertEqual(results[-1], post)

    def test_custom_compose_url_and_buttons_from_spec(self):
        spec = {
            "compose_url": "https://dqj11.substack.com/publish/post",
            "continue_button": "Next",
            "send_button": "Publish now",
            "no_buttons_button": "Just publish",
        }
        outlet = self._outlet(spec)
        kinds = [step.kind for step in outlet.steps(self.task)]
        self.assertEqual(kinds[0], "goto")
        self.assertEqual(outlet.steps(self.task)[0].target, spec["compose_url"])
        self.session.publish_texts = {"Just publish"}
        self._run(outlet)
        self.assertIn("Next", self.session.clicked)
        self.assertIn("Publish now", self.session.clicked)
        self.assertIn("Just publish", self.session.clicked)

    def test_send_retries_until_the_dialog_appears(self):
        original = self.session.evaluate
        attempts = {"n": 0}

        def flaky(script):
            if 'const want = "Send to everyone now"' in script:
                attempts["n"] += 1
                if attempts["n"] < 3:
                    return "missing"
            return original(script)

        self.session.evaluate = flaky
        self.session.publish_texts = {"Send to everyone now", NO_BUTTONS}
        self._run(self._outlet())
        self.assertGreaterEqual(attempts["n"], 3)

    def test_task_title_is_used_when_copy_has_no_title_line(self):
        self._run(self._outlet(), content="Body only.")
        fills = [call for call in self.session.calls if call[0] == "fill"]
        self.assertIn(("fill", substack.TITLE, "Task title"), fills)
        self.assertIn("Body only.", self.session.pasted)

    def test_empty_content_is_policy_error(self):
        with self.assertRaises(AgentError) as ctx:
            self._run(self._outlet(), content="  ")
        self.assertEqual(ctx.exception.error_class, "policy")

    def test_outlet_registry_exposes_substack(self):
        self.assertIsInstance(build_outlet("substack"), SubstackOutlet)
        self.assertEqual(outlet_domains("substack"), ("substack.com",))
        self.assertTrue(outlet_needs_profile("substack"))


if __name__ == "__main__":
    unittest.main()
