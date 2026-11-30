import json
import tempfile
import unittest
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

from agentcal.clock import iso
from agentcal.config import AgentConfig
from agentcal.executor import Executor
from agentcal.fsm import Fsm
from agentcal.runner.protocol import AgentError
from agentcal.vault import Vault

from tests.helpers import VAULT_KEY, FakeClock, insert_task, make_env


class CaptureRunner:
    def __init__(self):
        self.requests = []

    def run(self, request):
        self.requests.append(request)
        yield {"event": "steps", "steps": []}
        yield {"event": "done", "ok": True}


class DeferringRunner:
    """A worker that reports a time-based refusal instead of asking a human."""

    def __init__(self, detail="defer:retry_after_s=3600:publish_blocked:maximum number of stories"):
        self.detail = detail

    def run(self, request):
        yield {"event": "steps", "steps": [{"kind": "verify_published", "target": None}]}
        yield {"event": "step", "idx": 0, "state": "started"}
        yield {"event": "step", "idx": 0, "state": "failed", "error_class": "human_required"}
        yield {
            "event": "done",
            "ok": False,
            "error_class": "human_required",
            "detail": self.detail,
        }


class FakeFetcher:
    def __init__(self):
        self.calls = []

    def materialize(self, attachments, run_id):
        self.calls.append((attachments, run_id))
        return {
            "source_text": "src body",
            "source_text_verbatim": "verbatim body",
            "images": [{"path": "/tmp/i.jpg", "mime": "image/jpeg", "title": "i"}],
            "media": [
                {"path": "/tmp/i.jpg", "mime": "image/jpeg", "title": "i"},
                {"path": "/tmp/c.mp4", "mime": "video/mp4", "title": "c"},
            ],
            "skipped": [],
        }


class FailingFetcher:
    def materialize(self, attachments, run_id):
        raise AgentError("human_required", "drive_scope_missing")


class ExecutorOutletTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cfg, self.conn = make_env(self.tmp)
        self.cfg = replace(
            self.cfg,
            outlets={
                "telegraph": {"domains": ["api.telegra.ph"]},
                "x": {"domains": ["x.com"]},
            },
            llm=replace(
                self.cfg.llm,
                copywrite_base_url="http://llm/v1",
                copywrite_model="copy-model",
                copywrite_key_name="",
            ),
        )
        self.clock = FakeClock()
        self.fsm = Fsm(self.conn, self.cfg, self.clock)

    def _executor(self, runner):
        return Executor(self.conn, self.cfg, self.fsm, self.clock, runner=runner, vault=Vault(VAULT_KEY))

    def test_publish_quota_defers_the_task_instead_of_blocking_it(self):
        task_id = insert_task(
            self.conn,
            self.cfg,
            agent="marketing",
            outlet="telegraph",
            intent={"prompt": "hello", "outlet": "telegraph"},
        )
        self.assertEqual(self._executor(DeferringRunner()).run_due(1), 1)
        row = self.conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        self.assertEqual(row["state"], "pending")
        self.assertEqual(row["not_before"], iso(self.clock() + timedelta(seconds=3600)))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM approvals").fetchone()[0], 0)
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM projection_outbox WHERE kind='retry_notice'"
            ).fetchone()[0],
            1,
        )

    def test_pre_rename_publish_blocked_detail_still_defers(self):
        insert_task(
            self.conn,
            self.cfg,
            agent="marketing",
            outlet="telegraph",
            intent={"prompt": "hello", "outlet": "telegraph"},
        )
        runner = DeferringRunner("publish_blocked:retry_after_s=60:quota")
        self.assertEqual(self._executor(runner).run_due(1), 1)
        row = self.conn.execute("SELECT * FROM tasks").fetchone()
        self.assertEqual(row["state"], "pending")
        self.assertEqual(row["not_before"], iso(self.clock() + timedelta(seconds=60)))

    def test_marketing_task_carries_only_its_outlet_domain(self):
        insert_task(
            self.conn,
            self.cfg,
            agent="marketing",
            outlet="telegraph",
            intent={"prompt": "hello", "outlet": "telegraph"},
        )
        runner = CaptureRunner()
        self.assertEqual(self._executor(runner).run_due(1), 1)
        request = runner.requests[0]
        self.assertEqual(request["settings"]["allowed_domains"], ["api.telegra.ph"])
        self.assertEqual(request["settings"]["outlet"]["name"], "telegraph")
        self.assertEqual(request["settings"]["outlet"]["spec"]["domains"], ["api.telegra.ph"])
        self.assertEqual(request["settings"]["copywrite"]["model"], "copy-model")
        self.assertEqual(request["task"]["outlet"], "telegraph")
        state = self.conn.execute("SELECT state FROM tasks").fetchone()["state"]
        self.assertEqual(state, "success")

    def test_marketing_settings_carry_primary_wait(self):
        self.cfg = replace(
            self.cfg,
            agents={"marketing": AgentConfig(primary_outlet="medium", primary_wait_s=45)},
        )
        insert_task(
            self.conn,
            self.cfg,
            agent="marketing",
            outlet="telegraph",
            intent={"prompt": "hello", "outlet": "telegraph"},
        )
        runner = CaptureRunner()
        self.assertEqual(self._executor(runner).run_due(1), 1)
        self.assertEqual(
            runner.requests[0]["settings"]["marketing"],
            {"primary_outlet": "medium", "primary_wait_s": 45},
        )

    def test_attachments_are_materialized_into_the_request(self):
        attachments = [{"file_id": "f1", "title": "a.md", "mime_type": "text/markdown"}]
        insert_task(
            self.conn,
            self.cfg,
            agent="marketing",
            outlet="telegraph",
            intent={"prompt": "p", "outlet": "telegraph", "attachments": attachments},
        )
        fetcher = FakeFetcher()
        runner = CaptureRunner()
        executor = Executor(
            self.conn,
            self.cfg,
            self.fsm,
            self.clock,
            runner=runner,
            vault=Vault(VAULT_KEY),
            attachment_fetcher=fetcher,
        )
        self.assertEqual(executor.run_due(1), 1)
        self.assertEqual(fetcher.calls[0][0], attachments)
        self.assertEqual(runner.requests[0]["task"]["source_text"], "src body")
        self.assertEqual(runner.requests[0]["task"]["source_text_verbatim"], "verbatim body")
        self.assertEqual(runner.requests[0]["task"]["images"][0]["title"], "i")
        self.assertEqual(runner.requests[0]["task"]["media"][1]["mime"], "video/mp4")

    def test_copywrite_cost_uses_its_own_price(self):
        self.cfg = replace(
            self.cfg,
            llm=replace(
                self.cfg.llm,
                copywrite_price_in_per_1k=0.0003,
                copywrite_price_out_per_1k=0.0012,
            ),
        )
        path = self.tmp / "copy.json"
        path.write_text(
            json.dumps({"prompt_tokens": 1000, "completion_tokens": 1000, "model": "m", "latency_ms": 5})
        )
        self._executor(CaptureRunner())._record_copywrite("run_x", str(path))
        row = self.conn.execute("SELECT route, cost_usd FROM llm_calls").fetchone()
        self.assertEqual(row["route"], "copywrite")
        self.assertAlmostEqual(row["cost_usd"], 0.0015)

    def test_attachment_scope_error_blocks_the_task(self):
        attachments = [{"file_id": "f1", "title": "a.md", "mime_type": "text/markdown"}]
        insert_task(
            self.conn,
            self.cfg,
            agent="marketing",
            outlet="telegraph",
            intent={"prompt": "p", "outlet": "telegraph", "attachments": attachments},
        )
        runner = CaptureRunner()
        executor = Executor(
            self.conn,
            self.cfg,
            self.fsm,
            self.clock,
            runner=runner,
            vault=Vault(VAULT_KEY),
            attachment_fetcher=FailingFetcher(),
        )
        self.assertEqual(executor.run_due(1), 1)
        self.assertEqual(runner.requests, [])
        self.assertEqual(self.conn.execute("SELECT state FROM tasks").fetchone()["state"], "blocked_human")

    def test_profile_lease_depends_on_outlet(self):
        insert_task(self.conn, self.cfg, task_id="tsk_browser", agent="marketing", outlet="x")
        insert_task(self.conn, self.cfg, task_id="tsk_api", agent="marketing", outlet="telegraph")
        insert_task(self.conn, self.cfg, task_id="tsk_scan", agent="security-scan")
        rows = {row["id"]: row for row in self.conn.execute("SELECT * FROM tasks")}
        executor = self._executor(CaptureRunner())
        self.assertTrue(executor._needs_profile(rows["tsk_browser"]))
        self.assertFalse(executor._needs_profile(rows["tsk_api"]))
        self.assertFalse(executor._needs_profile(rows["tsk_scan"]))

    def test_cover_is_generated_when_the_brief_asks_for_one(self):
        self.cfg = replace(self.cfg, llm=replace(self.cfg.llm, image_model="img-model"))
        insert_task(
            self.conn,
            self.cfg,
            task_id="tsk_cover",
            event_id="evt_cover",
            agent="marketing",
            outlet="telegraph",
            intent={
                "prompt": "expand into an English article and a cover image, then publish",
                "outlet": "telegraph",
            },
        )
        generator = FakeImageGenerator()
        runner = CaptureRunner()
        executor = Executor(
            self.conn,
            self.cfg,
            self.fsm,
            self.clock,
            runner=runner,
            vault=Vault(VAULT_KEY),
            image_generator=generator,
        )
        self.assertEqual(executor.run_due(1), 1)
        request = runner.requests[0]
        self.assertEqual(len(generator.calls), 1)
        self.assertEqual(request["settings"]["image"]["model"], "img-model")
        self.assertEqual(len(request["task"]["images"]), 1)
        self.assertEqual(Path(request["task"]["images"][0]["path"]).name, "evt_cover-cover.png")
        self.assertTrue(Path(request["task"]["images"][0]["path"]).is_file())

    def test_cover_is_cached_for_sibling_outlets(self):
        self.cfg = replace(self.cfg, llm=replace(self.cfg.llm, image_model="img-model"))
        for task_id in ("tsk_a", "tsk_b"):
            insert_task(
                self.conn,
                self.cfg,
                task_id=task_id,
                event_id="evt_siblings",
                agent="marketing",
                outlet="telegraph",
                intent={"prompt": "write an article and generate a cover image", "outlet": "telegraph"},
            )
        generator = FakeImageGenerator()
        runner = CaptureRunner()
        executor = Executor(
            self.conn,
            self.cfg,
            self.fsm,
            self.clock,
            runner=runner,
            vault=Vault(VAULT_KEY),
            image_generator=generator,
        )
        self.assertEqual(executor.run_due(2), 2)
        self.assertEqual(len(generator.calls), 1)
        paths = [r["task"]["images"][0]["path"] for r in runner.requests]
        self.assertEqual(paths[0], paths[1])

    def test_local_media_is_materialized_within_the_artifacts_tree(self):
        image = self.tmp / "artifacts" / "images" / "a.png"
        image.parent.mkdir(parents=True, exist_ok=True)
        image.write_bytes(b"png")
        insert_task(
            self.conn,
            self.cfg,
            task_id="tsk_local",
            agent="marketing",
            outlet="telegraph",
            intent={"prompt": "p", "outlet": "telegraph", "local_media": ["images/a.png"]},
        )
        runner = CaptureRunner()
        self.assertEqual(self._executor(runner).run_due(1), 1)
        self.assertEqual(runner.requests[0]["task"]["images"][0]["mime"], "image/png")
        self.assertEqual(Path(runner.requests[0]["task"]["images"][0]["path"]).resolve(), image.resolve())

    def test_local_media_path_traversal_blocks_the_task(self):
        insert_task(
            self.conn,
            self.cfg,
            task_id="tsk_escape",
            agent="marketing",
            outlet="telegraph",
            intent={"prompt": "p", "outlet": "telegraph", "local_media": ["../secret.png"]},
        )
        runner = CaptureRunner()
        self.assertEqual(self._executor(runner).run_due(1), 1)
        self.assertEqual(runner.requests, [])
        self.assertEqual(self.conn.execute("SELECT state FROM tasks").fetchone()["state"], "failed")


class FakeImageGenerator:
    def __init__(self):
        self.calls = []

    def generate(self, *, title, brief, dest):
        self.calls.append((title, brief, dest))
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"\x89PNG\r\n\x1a\n")
        return dest
