import json
import re
import unittest

import agentcal.agents.outlets.note as note
from agentcal.agents.outlets import build_outlet, outlet_domains, outlet_language, outlet_needs_profile
from agentcal.agents.outlets.note import NoteOutlet
from agentcal.runner.protocol import AgentError

_WANT = re.compile(r'const want = ("(?:[^"\\]|\\.)*");')


def _want(script):
    match = _WANT.search(script)
    return json.loads(match.group(1)) if match else ""


class FakeSession:
    def __init__(self):
        self.calls = []
        self.url = "https://note.com/notes/new"
        self.title_value = ""
        self.paste_result = "ok"
        self.click_result = "ok"
        self.find_result = "ok"
        self.clicked = []

    def goto(self, url):
        self.calls.append(("goto", url))
        self.url = url

    def evaluate(self, script):
        self.calls.append(("evaluate",))
        if "ClipboardEvent" in script:
            return self.paste_result
        if "selectNodeContents" in script:
            return "ok"
        if "el.value" in script:
            return self.title_value
        if "el.click()" in script:
            self.clicked.append(_want(script))
            return self.click_result
        if "const want" in script:
            return self.find_result
        return self.url

    def fill(self, selector, text, *, click_first=True):
        self.calls.append(("fill", selector, text))

    def clear_editor(self, selector):
        self.calls.append(("clear", selector))

    def type_paragraphs(self, selector, text, *, click_first=False):
        self.calls.append(("paragraphs", selector))

    def sleep(self, seconds):
        pass


class NoteOutletTest(unittest.TestCase):
    def setUp(self):
        self.session = FakeSession()
        original = note.make_session
        note.make_session = lambda settings: self.session
        self.addCleanup(setattr, note, "make_session", original)
        self.settings = {"allowed_domains": ["note.com"]}
        self.task = {"id": "tsk_1", "title": "Task title", "intent": {}}

    def _run(self, content="タイトル\n\n本文。"):
        outlet = NoteOutlet("note", {}, self.settings)
        context = {"task": self.task, "content": content}
        for step in outlet.steps(self.task):
            outlet.perform(step, context)
        return outlet

    def test_steps_follow_the_two_step_publish_flow(self):
        outlet = NoteOutlet("note", {}, self.settings)
        self.assertEqual(
            [step.kind for step in outlet.steps(self.task)],
            ["goto", "clear_title", "title", "body", "save", "to_publish", "publish", "verify"],
        )

    def test_stale_title_is_cleared_before_the_new_one_is_typed(self):
        self.session.title_value = "古いタイトル"
        self._run()
        self.assertIn(("clear", note.TITLE), self.session.calls)
        self.assertIn(("fill", note.TITLE, "タイトル"), self.session.calls)

    def test_body_is_pasted_and_the_draft_is_published(self):
        self._run()
        self.assertEqual(self.session.clicked, [note.SAVE, note.TO_PUBLISH, note.PUBLISH])
        self.assertNotIn(("paragraphs", note.BODY), self.session.calls)

    def test_rejected_paste_falls_back_to_typing(self):
        self.session.paste_result = "not-prevented"
        self._run()
        self.assertIn(("paragraphs", note.BODY), self.session.calls)

    def test_missing_save_button_is_human_required(self):
        self.session.click_result = "missing"
        outlet = NoteOutlet("note", {}, self.settings)
        with self.assertRaises(AgentError) as ctx:
            context = {"task": self.task, "content": "タイトル\n\n本文。"}
            for step in outlet.steps(self.task):
                outlet.perform(step, context)
        self.assertEqual(ctx.exception.error_class, "human_required")
        self.assertIn("note_button_missing", str(ctx.exception))

    def test_unconfirmed_publish_is_human_required(self):
        self.session.find_result = "missing"
        outlet = NoteOutlet("note", {}, self.settings)
        with self.assertRaises(AgentError) as ctx:
            context = {"task": self.task, "content": "タイトル\n\n本文。"}
            for step in outlet.steps(self.task):
                outlet.perform(step, context)
        self.assertEqual(ctx.exception.error_class, "human_required")
        self.assertIn("note_publish_not_confirmed", str(ctx.exception))

    def test_outlet_registry_exposes_note_in_japanese(self):
        self.assertIsInstance(build_outlet("note"), NoteOutlet)
        self.assertEqual(outlet_domains("note"), ("note.com", "editor.note.com"))
        self.assertEqual(outlet_language("note"), "ja")
        self.assertTrue(outlet_needs_profile("note"))
