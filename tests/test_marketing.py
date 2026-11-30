import json
import tempfile
import unittest
from pathlib import Path

import agentcal.agents.marketing as marketing
from agentcal.agents.marketing import MarketingAgent
from agentcal.agents.outlets.base import Outlet
from agentcal.clock import parse_iso, utcnow
from agentcal.runner.protocol import AgentError, Step


class FakeOutlet(Outlet):
    name = "fake"
    max_chars = 20
    content_format = "plain"

    def __init__(self):
        self.seen = []

    def steps(self, task):
        return [Step("emit", "ok")]

    def perform(self, step, ctx):
        self.seen.append(ctx)
        return "https://example.test/" + ctx["content"]


class NoteOutlet(FakeOutlet):
    name = "note"


class MediumLikeOutlet(FakeOutlet):
    name = "medium"


class FakeWriter:
    calls: list = []

    def __init__(self, settings):
        self.settings = settings

    def write(self, **kwargs):
        FakeWriter.calls.append(kwargs)
        return {
            "text": "hello copy",
            "model": "fake-model",
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "latency_ms": 7,
        }


class MarketingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.outlet = FakeOutlet()
        self.original_outlet = marketing.build_outlet
        marketing.build_outlet = lambda name, spec, settings: self.outlet
        self.addCleanup(setattr, marketing, "build_outlet", self.original_outlet)
        self.original_writer = marketing.Copywriter
        marketing.Copywriter = FakeWriter
        self.addCleanup(setattr, marketing, "Copywriter", self.original_writer)
        FakeWriter.calls = []
        self.settings = {
            "artifacts_dir": str(self.tmp),
            "outlet": {"name": "fake", "spec": {"max_chars": 20}},
            "copywrite": {"base_url": "http://llm/v1", "model": "fake-model"},
        }
        self.agent = MarketingAgent(self.settings)
        self.task = {"id": "tsk_1", "title": "T", "prompt": "write a post", "intent": {"outlet": "fake"}}

    def _run(self):
        steps = self.agent.steps(self.task)
        return [self.agent.perform(step, {"task": self.task, "settings": self.settings}) for step in steps]

    def test_steps_generate_then_delegate(self):
        kinds = [step.kind for step in self.agent.steps(self.task)]
        self.assertEqual(kinds, ["generate", "emit"])

    def test_generate_seals_copy_and_publish_reads_it(self):
        results = self._run()
        path = Path(results[0])
        self.assertTrue(path.exists())
        payload = json.loads(path.read_text())
        self.assertEqual(payload["text"], "hello copy")
        self.assertEqual(payload["outlet"], "fake")
        self.assertEqual(payload["language"], "en")
        self.assertEqual(results[1], "https://example.test/hello copy")
        self.assertEqual(self.outlet.seen[0]["content"], "hello copy")
        self.assertEqual(FakeWriter.calls[0]["max_chars"], 20)
        self.assertEqual(FakeWriter.calls[0]["outlet"], "fake")
        self.assertEqual(FakeWriter.calls[0]["language"], "en")

    def test_llm_title_is_sealed_and_published(self):
        class TitleWriter(FakeWriter):
            def write(self, **kwargs):
                FakeWriter.calls.append(kwargs)
                return {
                    "text": "hello copy",
                    "title": "Real Article Title",
                    "model": "fake-model",
                    "prompt_tokens": 1,
                    "completion_tokens": 1,
                }

        marketing.Copywriter = TitleWriter
        results = self._run()
        payload = json.loads(Path(results[0]).read_text())
        self.assertEqual(payload["article_title"], "Real Article Title")
        self.assertEqual(self.outlet.seen[0]["title"], "Real Article Title")

    def test_published_url_is_shared_with_sibling_outlets(self):
        self.task["event_id"] = "evt_shared"
        self._run()
        links = json.loads((self.tmp / "links" / "evt_shared.json").read_text())
        self.assertEqual(links["fake"], "https://example.test/hello copy")

    def test_sibling_defers_until_the_primary_publishes(self):
        self.task["event_id"] = "evt_wait"
        self.settings["outlet"]["spec"] = {"max_chars": 200}
        self.settings["marketing"] = {"primary_outlet": "medium"}
        with self.assertRaises(AgentError) as exc:
            self._run()
        self.assertEqual(exc.exception.error_class, "human_required")
        self.assertIn("defer:retry_after_s=", str(exc.exception))
        self.assertIn("waiting_for_medium", str(exc.exception))

        links = self.tmp / "links" / "evt_wait.json"
        links.parent.mkdir(parents=True, exist_ok=True)
        links.write_text(json.dumps({"medium": "https://medium.com/p/abc"}), encoding="utf-8")
        results = self._run()
        self.assertIn("https://medium.com/p/abc", json.loads(Path(results[0]).read_text())["text"])

    def test_primary_outlet_never_waits_for_itself(self):
        self.settings["marketing"] = {"primary_outlet": "fake"}
        results = self._run()
        self.assertEqual(json.loads(Path(results[0]).read_text())["outlet"], "fake")

    def test_sibling_stops_waiting_after_the_deadline(self):
        self.task["event_id"] = "evt_expired"
        self.settings["marketing"] = {"primary_outlet": "medium"}
        wait = self.tmp / "links" / "evt_expired-medium.wait"
        wait.parent.mkdir(parents=True, exist_ok=True)
        wait.write_text("2020-01-01T00:00:00Z", encoding="utf-8")
        with self.assertRaises(AgentError) as ctx:
            self._run()
        self.assertEqual(ctx.exception.error_class, "human_required")
        self.assertIn("primary_link_missing:medium", str(ctx.exception))
        self.assertEqual(self.outlet.seen, [])
        self.assertEqual(list((self.tmp / "copy").glob("*.json")), [])
        self.assertFalse(wait.exists())

    def test_expired_wait_is_rearmed_on_the_next_attempt(self):
        self.task["event_id"] = "evt_rearm"
        self.settings["marketing"] = {"primary_outlet": "medium", "primary_wait_s": 90}
        wait = self.tmp / "links" / "evt_rearm-medium.wait"
        wait.parent.mkdir(parents=True, exist_ok=True)
        wait.write_text("2020-01-01T00:00:00Z", encoding="utf-8")
        with self.assertRaises(AgentError):
            self._run()
        self.assertFalse(wait.exists())
        with self.assertRaises(AgentError) as ctx:
            self._run()
        self.assertEqual(ctx.exception.error_class, "human_required")
        self.assertIn("defer:retry_after_s=", str(ctx.exception))
        self.assertIn("waiting_for_medium", str(ctx.exception))
        self.assertGreater(parse_iso(wait.read_text(encoding="utf-8")), utcnow())

    def test_publish_step_blocks_when_primary_link_is_missing(self):
        self._run()
        self.outlet.seen.clear()
        self.task["event_id"] = "evt_lost_link"
        self.settings["marketing"] = {"primary_outlet": "medium"}
        steps = self.agent.steps(self.task)
        with self.assertRaises(AgentError) as ctx:
            self.agent.perform(steps[1], {"task": self.task, "settings": self.settings})
        self.assertEqual(ctx.exception.error_class, "human_required")
        self.assertIn("primary_link_missing:medium", str(ctx.exception))
        self.assertEqual(self.outlet.seen, [])

    def test_late_primary_link_is_added_to_sealed_copy(self):
        self.settings["outlet"]["spec"] = {"max_chars": 200}
        self._run()
        self.outlet.seen.clear()
        self.task["event_id"] = "evt_late"
        url = "https://medium.com/p/late"
        links_dir = self.tmp / "links"
        links_dir.mkdir(parents=True, exist_ok=True)
        (links_dir / "evt_late.json").write_text(
            json.dumps({"medium": url}), encoding="utf-8"
        )
        self.settings["marketing"] = {"primary_outlet": "medium"}
        steps = self.agent.steps(self.task)
        self.agent.perform(steps[1], {"task": self.task, "settings": self.settings})
        self.assertIn(url, self.outlet.seen[0]["content"])
        payload = json.loads(next((self.tmp / "copy").glob("*.json")).read_text())
        self.assertIn(url, payload["text"])

    def test_link_that_cannot_fit_blocks_instead_of_dropping(self):
        self.task["event_id"] = "evt_fit"
        self.settings["marketing"] = {"primary_outlet": "medium"}
        links_dir = self.tmp / "links"
        links_dir.mkdir(parents=True, exist_ok=True)
        (links_dir / "evt_fit.json").write_text(
            json.dumps({"medium": "https://medium.com/p/abcdef"}), encoding="utf-8"
        )
        with self.assertRaises(AgentError) as ctx:
            self._run()
        self.assertEqual(ctx.exception.error_class, "human_required")
        self.assertIn("primary_link_does_not_fit:medium", str(ctx.exception))
        self.assertEqual(self.outlet.seen, [])

    def test_medium_link_is_added_to_other_outlets_copy(self):
        self.task["event_id"] = "evt_shared"
        self.settings["outlet"]["spec"] = {"max_chars": 200}
        links_dir = self.tmp / "links"
        links_dir.mkdir(parents=True, exist_ok=True)
        (links_dir / "evt_shared.json").write_text(
            json.dumps({"medium": "https://medium.com/p/abcdef"}), encoding="utf-8"
        )
        results = self._run()
        payload = json.loads(Path(results[0]).read_text())
        self.assertIn("https://medium.com/p/abcdef", payload["text"])

    def test_medium_link_is_a_final_thread_post(self):
        self.task["event_id"] = "evt_shared"
        self.settings["outlet"]["spec"] = {"thread": True, "thread_max_parts": 8, "max_chars": 200}
        links_dir = self.tmp / "links"
        links_dir.mkdir(parents=True, exist_ok=True)
        (links_dir / "evt_shared.json").write_text(
            json.dumps({"medium": "https://medium.com/p/abcdef"}), encoding="utf-8"
        )
        results = self._run()
        payload = json.loads(Path(results[0]).read_text())
        self.assertIn("\n---\n", payload["text"])
        self.assertTrue(payload["text"].rstrip().endswith("https://medium.com/p/abcdef"))

    def test_medium_link_joins_last_post_when_thread_is_full(self):
        self.task["event_id"] = "evt_shared"
        self.settings["outlet"]["spec"] = {"thread": True, "thread_max_parts": 2, "max_chars": 500}
        links_dir = self.tmp / "links"
        links_dir.mkdir(parents=True, exist_ok=True)
        (links_dir / "evt_shared.json").write_text(
            json.dumps({"medium": "https://medium.com/p/abcdef"}), encoding="utf-8"
        )

        class ThreadWriter(FakeWriter):
            def write(self, **kwargs):
                FakeWriter.calls.append(kwargs)
                return {
                    "text": "Part one\n\n---\n\nPart two",
                    "model": "m",
                    "prompt_tokens": 1,
                    "completion_tokens": 1,
                }

        marketing.Copywriter = ThreadWriter
        results = self._run()
        payload = json.loads(Path(results[0]).read_text())
        self.assertEqual(payload["text"].count("\n---\n"), 1)
        self.assertTrue(payload["text"].rstrip().endswith("https://medium.com/p/abcdef"))

    def test_x_link_lands_in_the_first_post(self):
        self.task["event_id"] = "evt_x"
        self.settings["outlet"]["spec"] = {
            "thread": True,
            "thread_max_parts": 8,
            "max_chars": 280,
            "link_in_first": True,
        }
        links_dir = self.tmp / "links"
        links_dir.mkdir(parents=True, exist_ok=True)
        (links_dir / "evt_x.json").write_text(
            json.dumps({"medium": "https://medium.com/p/abcdef"}), encoding="utf-8"
        )

        class ThreadWriter(FakeWriter):
            def write(self, **kwargs):
                return {
                    "text": "A hook that stands alone.\n\n---\n\nA body post.",
                    "model": "m",
                    "prompt_tokens": 1,
                    "completion_tokens": 1,
                }

        marketing.Copywriter = ThreadWriter
        results = self._run()
        parts = [part.strip() for part in json.loads(Path(results[0]).read_text())["text"].split("\n---\n")]
        self.assertEqual(len(parts), 2)
        self.assertIn("https://medium.com/p/abcdef", parts[0])
        self.assertNotIn("medium.com", parts[1])

    def test_link_survives_a_tight_char_cap(self):
        self.task["event_id"] = "evt_tight"
        self.settings["outlet"]["spec"] = {"max_chars": 110}
        links_dir = self.tmp / "links"
        links_dir.mkdir(parents=True, exist_ok=True)
        (links_dir / "evt_tight.json").write_text(
            json.dumps({"medium": "https://medium.com/p/abcdef"}), encoding="utf-8"
        )

        class TightWriter(FakeWriter):
            def write(self, **kwargs):
                return {
                    "text": "This is a fairly long first sentence that sets up the whole idea. Tail.",
                    "model": "m",
                    "prompt_tokens": 1,
                    "completion_tokens": 1,
                }

        marketing.Copywriter = TightWriter
        results = self._run()
        text = json.loads(Path(results[0]).read_text())["text"]
        self.assertIn("https://medium.com/p/abcdef", text)
        self.assertIn("This is a fairly long first sentence that sets up the whole idea.", text)
        self.assertLessEqual(len(text), 110)

    def test_note_defaults_to_japanese(self):
        self.outlet = NoteOutlet()
        results = self._run()
        self.assertEqual(FakeWriter.calls[0]["language"], "ja")
        self.assertEqual(json.loads(Path(results[0]).read_text())["language"], "ja")

    def test_explicit_task_language_overrides_the_outlet_default(self):
        self.task["intent"]["language"] = "zh"
        results = self._run()
        self.assertEqual(FakeWriter.calls[0]["language"], "zh")
        self.assertEqual(json.loads(Path(results[0]).read_text())["language"], "zh")

    def test_source_and_media_reach_writer_and_outlet(self):
        self.task["source_text"] = "attached body"
        images = [{"path": "/tmp/cover.jpg", "mime": "image/jpeg", "title": "cover"}]
        media = images + [{"path": "/tmp/clip.mp4", "mime": "video/mp4", "title": "clip"}]
        self.task["images"] = images
        self.task["media"] = media
        results = self._run()
        self.assertEqual(FakeWriter.calls[0]["source"], "attached body")
        self.assertEqual(self.outlet.seen[0]["images"], images)
        self.assertEqual(self.outlet.seen[0]["media"], media)
        payload = json.loads(Path(results[0]).read_text())
        self.assertEqual(payload["source_chars"], len("attached body"))

    def test_source_as_copy_preserves_attached_markdown(self):
        source = "# T\n\n## S"
        self.task["source_text"] = source
        self.task["intent"]["source_as_copy"] = True
        results = self._run()
        payload = json.loads(Path(results[0]).read_text())
        self.assertEqual(payload["text"], source)
        self.assertEqual(payload["model"], "source")
        self.assertEqual(FakeWriter.calls, [])

    def test_configured_source_copy_skips_the_writer(self):
        source = "# T\n\n## S"
        self.settings["outlet"] = {"name": "fake"}
        self.settings["outlets"] = {"fake": {"source_as_copy": True}}
        self.task["source_text"] = source
        results = self._run()
        payload = json.loads(Path(results[0]).read_text())
        self.assertEqual(payload["text"], source)
        self.assertEqual(FakeWriter.calls, [])

    def test_file_publish_without_rewrite_intent_uses_verbatim_source(self):
        source = "# T\n\n## S"
        self.task["prompt"] = "发布附件内容"
        self.task["source_text"] = "## a.md\n" + source
        self.task["source_text_verbatim"] = source
        results = self._run()
        payload = json.loads(Path(results[0]).read_text())
        self.assertEqual(payload["text"], source)
        self.assertEqual(payload["model"], "source")
        self.assertEqual(FakeWriter.calls, [])

    def test_long_verbatim_source_falls_back_to_writer_for_short_outlet(self):
        source = "# T\n\n## S\n\n" + "x" * 100
        self.task["prompt"] = "发布附件内容"
        self.task["source_text"] = "## a.md\n" + source
        self.task["source_text_verbatim"] = source
        results = self._run()
        payload = json.loads(Path(results[0]).read_text())
        self.assertEqual(payload["text"], "hello copy")
        self.assertEqual(payload["model"], "fake-model")
        self.assertEqual(len(FakeWriter.calls), 1)
        self.assertEqual(FakeWriter.calls[0]["source"], "## a.md\n" + source)

    def test_note_always_rewrites_in_japanese_without_config_flag(self):
        self.outlet = NoteOutlet()
        self.task["prompt"] = "发布附件内容"
        self.task["source_text_verbatim"] = "# T\n\n## S"
        results = self._run()
        payload = json.loads(Path(results[0]).read_text())
        self.assertEqual(payload["text"], "hello copy")
        self.assertEqual(payload["language"], "ja")
        self.assertEqual(len(FakeWriter.calls), 1)

    def test_outlet_source_flag_false_forces_writer_despite_prompt(self):
        source = "# T\n\n## S"
        self.settings["outlet"] = {"name": "fake"}
        self.settings["outlets"] = {"fake": {"source_as_copy": False, "language": "ja"}}
        self.task["prompt"] = "发布附件内容"
        self.task["source_text_verbatim"] = source
        results = self._run()
        payload = json.loads(Path(results[0]).read_text())
        self.assertEqual(payload["text"], "hello copy")
        self.assertEqual(payload["language"], "ja")
        self.assertEqual(len(FakeWriter.calls), 1)

    def test_long_verbatim_source_with_explicit_flag_still_blocks(self):
        source = "# T\n\n## S\n\n" + "x" * 100
        self.task["prompt"] = "发布附件内容"
        self.task["source_text_verbatim"] = source
        self.task["intent"]["source_as_copy"] = True
        with self.assertRaises(AgentError) as ctx:
            self._run()
        self.assertEqual(ctx.exception.error_class, "policy")
        self.assertIn("text_too_long:", str(ctx.exception))

    def test_rewrite_intent_keeps_the_writer_path(self):
        source = "# T\n\n## S"
        self.task["source_text"] = "## a.md\n" + source
        self.task["source_text_verbatim"] = source
        for index, prompt in enumerate(("适当扩写附件内容", "根据各媒体特点调整附件内容")):
            with self.subTest(prompt=prompt):
                self.task["id"] = f"tsk_rewrite_{index}"
                self.task["prompt"] = prompt
                FakeWriter.calls.clear()
                results = self._run()
                payload = json.loads(Path(results[0]).read_text())
                self.assertEqual(payload["text"], "hello copy")
                self.assertEqual(FakeWriter.calls[0]["source"], "## a.md\n" + source)

    def test_file_reference_without_source_is_human_required(self):
        self.task["prompt"] = "发布附件内容"
        with self.assertRaises(AgentError) as ctx:
            self._run()
        self.assertEqual(ctx.exception.error_class, "human_required")
        self.assertIn("no_source_text", str(ctx.exception))

    def test_explicit_source_flag_false_keeps_the_writer_path(self):
        source = "# T\n\n## S"
        self.task["prompt"] = "发布附件内容"
        self.task["source_text_verbatim"] = source
        self.task["intent"]["source_as_copy"] = False
        results = self._run()
        payload = json.loads(Path(results[0]).read_text())
        self.assertEqual(payload["text"], "hello copy")
        self.assertEqual(len(FakeWriter.calls), 1)

    def test_required_structure_rejects_plain_copy(self):
        self.outlet = MediumLikeOutlet()
        with self.assertRaises(AgentError) as ctx:
            self._run()
        self.assertEqual(ctx.exception.error_class, "policy")
        self.assertIn("missing_structure", str(ctx.exception))
        self.assertEqual(FakeWriter.calls[0]["content_format"], "markdown")

    def test_retry_reuses_sealed_copy(self):
        self._run()
        second = MarketingAgent(self.settings)
        steps = second.steps(self.task)
        second.perform(steps[0], {"task": self.task, "settings": self.settings})
        self.assertEqual(len(FakeWriter.calls), 1)

    def test_missing_outlet_is_policy_error(self):
        agent = MarketingAgent({"artifacts_dir": str(self.tmp)})
        with self.assertRaises(AgentError) as ctx:
            agent.steps({"prompt": "x", "intent": {}})
        self.assertEqual(ctx.exception.error_class, "policy")
        self.assertIn("no_outlet", str(ctx.exception))

    def test_empty_prompt_is_policy_error(self):
        with self.assertRaises(AgentError) as ctx:
            self.agent.steps({"id": "t", "prompt": "  ", "intent": {"outlet": "fake"}})
        self.assertEqual(ctx.exception.error_class, "policy")

    def test_corrupt_artifact_is_transient(self):
        self._run()
        path = next((self.tmp / "copy").glob("*.json"))
        path.write_text("not json")
        agent = MarketingAgent(self.settings)
        step = agent.steps(self.task)[0]
        with self.assertRaises(AgentError) as ctx:
            agent.perform(step, {"task": self.task, "settings": self.settings})
        self.assertEqual(ctx.exception.error_class, "transient")

    def test_outlet_measure_drives_the_length_check(self):
        self.outlet.measure = lambda text: len(text) * 2

        class Writer(FakeWriter):
            def write(self, **kwargs):
                FakeWriter.calls.append(kwargs)
                return {"text": "x" * 11, "model": "m", "prompt_tokens": 1, "completion_tokens": 1}

        marketing.Copywriter = Writer
        agent = MarketingAgent(self.settings)
        with self.assertRaises(AgentError) as ctx:
            agent.perform(agent.steps(self.task)[0], {"task": self.task, "settings": self.settings})
        self.assertEqual(ctx.exception.error_class, "policy")
        self.assertIn("text_too_long:22>20", str(ctx.exception))
        self.assertEqual(FakeWriter.calls[0]["max_chars"], 20)
        self.assertIs(FakeWriter.calls[0]["measure"], self.outlet.measure)

    def test_text_over_outlet_limit_blocks_generation(self):
        class LongWriter(FakeWriter):
            def write(self, **kwargs):
                FakeWriter.calls.append(kwargs)
                return {"text": "x" * 50, "model": "m", "prompt_tokens": 1, "completion_tokens": 1}

        marketing.Copywriter = LongWriter
        agent = MarketingAgent(self.settings)
        with self.assertRaises(AgentError) as ctx:
            agent.perform(agent.steps(self.task)[0], {"task": self.task, "settings": self.settings})
        self.assertEqual(ctx.exception.error_class, "policy")
