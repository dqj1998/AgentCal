import json
import tempfile
import unittest
from pathlib import Path

import httpx

from agentcal.agents import REGISTRY
from agentcal.agents.prospect_reply import ProspectReplyAgent, ProspectWriter
from agentcal.config import load
from agentcal.runner.protocol import AgentError, Step
from agentcal.telegram import TelegramChannel, TelegramClient

from tests.helpers import insert_task, make_env


class FakeQualifier:
    def __init__(self):
        self.calls = []

    def qualify(self, **kwargs):
        self.calls.append(kwargs)
        relevant = "relevant" in kwargs["snippet"]
        return {
            "intent": "question" if relevant else "unrelated",
            "relevance": 0.9 if relevant else 0.2,
            "reason": "matches tab overload" if relevant else "not about the product",
            "claim_hits": ["local-only"] if relevant else [],
            "model": "fake",
        }


class FakeWriter:
    def __init__(self, text=None):
        self.calls = []
        self.text = text

    def reply(self, **kwargs):
        self.calls.append(kwargs)
        return {
            "text": self.text or (kwargs["disclosure"] + " Here is general advice that stands alone."),
            "claim_refs": ["local-only"],
            "model": "fake",
        }


class ProspectReplyTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.cfg, self.conn = make_env(self.dir)
        self.qualifier = FakeQualifier()
        self.writer = FakeWriter()

        products = self.dir / "products"
        products.mkdir()
        self.claims = self.dir / "claims.md"
        self.claims.write_text(
            "## claim: local-only\n- 事实: 页面与查询都在设备端处理，不上传。\n- 来源: README.md\n",
            encoding="utf-8",
        )
        (products / "spotrecall.toml").write_text(
            "id = \"spotrecall\"\nname = \"SpotRecall\"\n"
            "positioning = \"local page recall\"\n"
            f"claims_file = \"{self.claims}\"\n",
            encoding="utf-8",
        )
        self.products_dir = str(products)

    def _settings(self, **overrides):
        settings = {
            "artifacts_dir": str(self.dir / "artifacts"),
            "db_path": self.cfg.core.db_path,
            "allowed_domains": ["dev.to", "medium.com"],
            "copywrite": {"base_url": "http://llm", "model": "m", "key_name": None},
            "prospects": {
                "products_dir": self.products_dir,
                "products": {
                    "spotrecall": {
                        "positioning": "local page recall",
                        "keywords": ["too many tabs"],
                        "claims_file": str(self.claims),
                    }
                },
                "max_per_run": 2,
                "min_relevance": 0.7,
                "max_age_days": 14,
                "max_replies_per_domain_day": 2,
                "reply_max_chars": 600,
                "language": "en",
                "disclosure": "I build {product} — happy to answer specifics.",
                "auto_approve": False,
                "collect": {"qualify_per_run": 3},
            },
        }
        settings.update(overrides)
        return settings

    def _agent(self, settings):
        return ProspectReplyAgent(
            settings,
            qualifier_factory=lambda: self.qualifier,
            writer_factory=lambda: self.writer,
        )

    @staticmethod
    def _task():
        return {"id": "tsk_prospect", "intent": {"prospect": "spotrecall"}, "prompt": "find questions"}

    @staticmethod
    def _step(kind, target=None):
        return Step(kind, target)

    def _ctx(self, settings, task=None):
        return {"settings": settings, "task": task or self._task()}

    def _seed(self, store):
        store.insert(
            "spotrecall",
            [
                {"url": "https://dev.to/a/relevant", "title": "Q1", "snippet": "relevant complaint"},
                {"url": "https://dev.to/b/irrelevant", "title": "Q2", "snippet": "unrelated news"},
            ],
            "test",
        )

    # ------------------------------------------------------------------ config
    def test_config_parses_products_and_keeps_approval_default(self):
        path = self.dir / "agentcal.toml"
        path.write_text(
            '[prospects]\nmin_relevance = 0.75\nauto_approve = false\n'
            '[prospects.products.spotrecall]\nkeywords = ["too many tabs"]\n',
            encoding="utf-8",
        )
        cfg = load(path)
        self.assertEqual(cfg.prospects.min_relevance, 0.75)
        self.assertFalse(cfg.prospects.auto_approve)
        self.assertEqual(cfg.prospects.products["spotrecall"]["keywords"], ["too many tabs"])
        self.assertIn("prospect-reply", REGISTRY)

    def test_steps_are_collect_draft_gate_with_no_publish(self):
        agent = self._agent(self._settings())
        self.assertEqual(
            [(step.kind, step.target) for step in agent.steps(self._task())],
            [("collect", "spotrecall"), ("draft", "spotrecall"), ("gate", None)],
        )

    # ----------------------------------------------------------------- collect
    def test_collect_qualifies_relevant_and_skips_irrelevant(self):
        from agentcal.prospects import ProspectStore

        settings = self._settings()
        store = ProspectStore(self.cfg.core.db_path)
        self._seed(store)
        agent = self._agent(settings)
        path = agent.perform(self._step("collect", "spotrecall"), self._ctx(settings))
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        self.assertEqual(len(payload["qualified"]), 1)
        skipped = json.loads(
            (Path(settings["artifacts_dir"]) / "prospect-reply" / "tsk_prospect" / "skipped.json").read_text(encoding="utf-8")
        )
        self.assertEqual(len(skipped["skipped"]), 1)
        self.assertEqual(store.qualified(product_id="spotrecall")[0]["intent"], "question")
        # Replay: the artifact is the step memory, no re-qualification.
        agent.perform(self._step("collect", "spotrecall"), self._ctx(settings))
        self.assertEqual(len(self.qualifier.calls), 2)

    def test_collect_skips_an_unknown_domain_without_failing_the_batch(self):
        from agentcal.prospects import ProspectStore

        settings = self._settings()
        store = ProspectStore(self.cfg.core.db_path)
        store.insert(
            "spotrecall",
            [
                {"url": "https://unknown.example/x", "snippet": "relevant"},
                {"url": "https://dev.to/a/relevant", "snippet": "relevant"},
            ],
            "test",
        )
        self._agent(settings).perform(
            self._step("collect", "spotrecall"), self._ctx(settings)
        )
        skipped = json.loads(
            (Path(settings["artifacts_dir"]) / "prospect-reply" / "tsk_prospect" / "skipped.json").read_text(encoding="utf-8")
        )
        self.assertIn("domain_not_allowed:unknown.example", skipped["skipped"][0]["reason"])
        self.assertEqual(len(store.qualified(product_id="spotrecall")), 1)

    def test_collect_without_candidates_asks_for_a_collection_run(self):
        settings = self._settings()
        with self.assertRaises(AgentError) as ctx:
            self._agent(settings).perform(
                self._step("collect", "spotrecall"), self._ctx(settings)
            )
        self.assertEqual(ctx.exception.error_class, "human_required")
        self.assertIn("agentcal prospects collect spotrecall", str(ctx.exception))

    # ------------------------------------------------------------------- draft
    def test_draft_writes_drafts_review_and_is_idempotent(self):
        from agentcal.prospects import ProspectStore

        settings = self._settings()
        store = ProspectStore(self.cfg.core.db_path)
        self._seed(store)
        agent = self._agent(settings)
        agent.perform(self._step("collect", "spotrecall"), self._ctx(settings))
        path = agent.perform(self._step("draft", "spotrecall"), self._ctx(settings))
        drafts = json.loads(Path(path).read_text(encoding="utf-8"))["drafts"]
        self.assertEqual(len(drafts), 1)
        self.assertTrue(drafts[0]["reply"].startswith("I build SpotRecall"))
        self.assertIn("I build SpotRecall", drafts[0]["disclosure"])
        self.assertEqual(drafts[0]["claim_refs"], ["local-only"])
        self.assertEqual(store.list(state="drafted")[0]["id"], drafts[0]["id"])
        review = Path(settings["artifacts_dir"]) / "prospect-reply" / "tsk_prospect" / "review.md"
        self.assertIn("M1 不发送", review.read_text(encoding="utf-8"))
        agent.perform(self._step("draft", "spotrecall"), self._ctx(settings))
        self.assertEqual(len(self.writer.calls), 1)

    def test_draft_requires_a_claims_file(self):
        from agentcal.prospects import ProspectStore

        settings = self._settings()
        products = self.dir / "products_noclaims"
        products.mkdir()
        (products / "spotrecall.toml").write_text(
            'id = "spotrecall"\nname = "SpotRecall"\npositioning = "local page recall"\n',
            encoding="utf-8",
        )
        settings["prospects"]["products_dir"] = str(products)
        settings["prospects"]["products"]["spotrecall"]["claims_file"] = str(self.dir / "missing.md")
        store = ProspectStore(self.cfg.core.db_path)
        self._seed(store)
        agent = self._agent(settings)
        agent.perform(self._step("collect", "spotrecall"), self._ctx(settings))
        with self.assertRaises(AgentError) as ctx:
            agent.perform(self._step("draft", "spotrecall"), self._ctx(settings))
        self.assertIn("claims_file_missing", str(ctx.exception))

    # -------------------------------------------------------------------- gate
    def test_gate_blocks_until_approval_then_passes(self):
        settings = self._settings()
        task = self._task()
        agent = self._agent(settings)
        agent._write_json(agent._path(settings, task, "drafts.json"), {"drafts": [{"id": "rc_1"}]})
        with self.assertRaises(AgentError) as ctx:
            agent.perform(self._step("gate"), self._ctx(settings, task))
        self.assertEqual(ctx.exception.error_class, "human_required")
        self.assertIn("prospect_review:", str(ctx.exception))
        self.conn.execute(
            "INSERT INTO approvals(id, task_id, reason, requested_at, expires_at, decision, decided_at) "
            "VALUES('ap_test', ?, 'prospect_review:x', '2026-01-01T09:00:00Z', "
            "'2026-01-02T09:00:00Z', 'approve', '2026-01-01T09:30:00Z')",
            (task["id"],),
        )
        self.assertEqual(agent.perform(self._step("gate"), self._ctx(settings, task)), "approved")

    # -------------------------------------------------------------- grounded writer
    def test_writer_enforces_disclosure_and_claim_bounds(self):
        def handler(request):
            body = json.loads(request.content)
            instruction = body["messages"][-1]["content"]
            if "disclosure_missing" in instruction:
                obj = {"text": "SpotRecall solves it.", "claim_refs": ["local-only"]}
            elif "claim_out_of_bounds" in instruction:
                obj = {"text": "I build SpotRecall — disclosed. See invented claim.", "claim_refs": ["invented"]}
            else:
                obj = {
                    "text": "I build SpotRecall — happy to answer specifics. General advice first.",
                    "claim_refs": ["local-only"],
                }
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": json.dumps(obj)}}],
                    "usage": {"prompt_tokens": 3, "completion_tokens": 2},
                },
            )

        client = httpx.Client(transport=httpx.MockTransport(handler))
        writer = ProspectWriter(
            {"base_url": "http://llm", "model": "m", "key_name": None, "timeout_s": 5}, client=client
        )
        kwargs = dict(
            question="too many tabs",
            product={"name": "SpotRecall"},
            facts={"local-only": {"fact": "no upload"}},
            disclosure="I build SpotRecall — happy to answer specifics.",
            language="en",
            max_chars=600,
            url="https://dev.to/a/q",
        )
        result = writer.reply(**kwargs)
        self.assertEqual(result["claim_refs"], ["local-only"])
        # A product mention without the disclosure is rejected, not silently posted.
        kwargs["disclosure"] = "NEVER_SHOWN"
        with self.assertRaises(AgentError) as ctx:
            writer.reply(**kwargs)
        self.assertIn("reply_disclosure_missing", str(ctx.exception))

    # ------------------------------------------------------------------ telegram
    def test_prospects_show_command_displays_the_draft(self):
        settings = self._settings()
        agent = self._agent(settings)
        task = self._task()
        agent._write_json(
            agent._path(settings, task, "drafts.json"),
            {"drafts": [{"domain": "dev.to", "url": "https://dev.to/a/q", "title": "Q", "reply": "answer"}]},
        )
        channel = TelegramChannel(self.conn, TelegramClient(None, ""), self.cfg, None, None)
        text = channel._prospects_text("show " + task["id"])
        self.assertIn("answer", text)
        self.assertIn("M1 不发送", text)


if __name__ == "__main__":
    unittest.main()
