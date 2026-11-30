"""Failure-monitoring agent: detection, verified patching, A/B/C decisions."""
from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

import httpx

from agentcal.config import SelfHealConfig, load
from agentcal.fsm import Fsm
from agentcal.llm.router import LlmRouter
from agentcal.selfheal import (
    GitCommitter,
    HealError,
    SelfHealAgent,
    SubprocessTestRunner,
    TestResult,
    failure_signature,
    normalize_detail,
)
from agentcal.supervisor import Supervisor
from agentcal.telegram import TelegramChannel, TelegramClient, callback_data, short_id

from tests.helpers import FakeClock, insert_task, make_env

SOURCE = """class MarketingAgent:
    def check(self):
        raise ValueError("no_source_text")
"""
FIND = 'raise ValueError("no_source_text")'
REPLACE = 'return "generated-from-brief"'
TEST_SOURCE = """import unittest


class NoSourceTextRegression(unittest.TestCase):
    def test_brief_is_used_when_source_is_missing(self):
        from agentcal.agents.marketing import MarketingAgent

        self.assertEqual(MarketingAgent().check(), "generated-from-brief")
        self.assertTrue(True)  # deterministic and offline
"""
RELOCATED_TEST_SOURCE = """import tomllib
import unittest
from pathlib import Path


class RelocatedPlaybookPathTest(unittest.TestCase):
    def test_playbook_is_readable_from_repo_root(self):
        root = Path(__file__).resolve().parents[3]
        with (root / "config/playbooks/desktop_app.toml").open("rb") as handle:
            data = tomllib.load(handle)
        self.assertEqual(data["version"], 1)
"""


class FakeProvider:
    def __init__(self, proposal=None, error=None, proposals=None):
        self.proposal = proposal
        self.proposals = list(proposals or [])
        self.error = error
        self.contexts: list[dict] = []

    def propose(self, context: dict) -> dict:
        self.contexts.append(context)
        if self.error is not None:
            raise self.error
        return self.proposals.pop(0) if self.proposals else self.proposal


class FakeRunner:
    def __init__(self, result=None):
        self.result = result or TestResult(True, "Ran 1 test\n\nOK")
        self.calls: list[tuple[list[str], list[str]]] = []

    def run(self, source_files, test_files):
        self.calls.append((list(source_files), list(test_files)))
        return self.result


class FakeCommitter:
    def __init__(self, ok=True, output="[main abc1234] repair"):
        self.ok = ok
        self.output = output
        self.calls: list[tuple[list[str], str]] = []

    def commit(self, files, message):
        self.calls.append((list(files), message))
        return self.ok, self.output


class FakeNotifier:
    def __init__(self):
        self.reports: list[tuple[str, str, bool]] = []

    def selfheal_report(self, heal_id, text, *, failure=False):
        self.reports.append((heal_id, text, failure))
        return True


class FakeSelfHeal:
    def __init__(self, report):
        self.report = report
        self.called = 0

    def tick(self):
        self.called += 1
        return self.report


class FakeAPI:
    def __init__(self, updates=None):
        self.calls = []
        self.updates = list(updates or [])

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        payload = json.loads(request.content or b"{}")
        self.calls.append((method, payload))
        if method == "getUpdates":
            result, self.updates = self.updates, []
        elif method in ("sendMessage", "editMessageText"):
            result = {"message_id": 900 + len(self.calls)}
        else:
            result = True
        return httpx.Response(200, json={"ok": True, "result": result})


class SelfHealTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.cfg, self.conn = make_env(self.dir)
        self.cfg = replace(
            self.cfg,
            policy=replace(self.cfg.policy, allowed_users=("42",), allowed_chats=("-100",)),
            self_heal=SelfHealConfig(allowed_config_prefixes=(), cooldown_hours=24),
        )
        self.clock = FakeClock()
        self.fsm = Fsm(self.conn, self.cfg, self.clock)
        self.repo = self.dir / "repo"
        target = self.repo / "src/agentcal/agents/marketing.py"
        target.parent.mkdir(parents=True)
        target.write_text(SOURCE, encoding="utf-8")
        (self.repo / "tests").mkdir()
        self.provider = FakeProvider(self._proposal())
        self.runner = FakeRunner()
        self.committer = FakeCommitter()
        self.notifier = FakeNotifier()
        self.agent = SelfHealAgent(
            self.conn,
            self.cfg,
            self.fsm,
            self.clock,
            provider=self.provider,
            notifier=self.notifier,
            tests=self.runner,
            committer=self.committer,
            repo_root=self.repo,
        )

    # ------------------------------------------------------------------ helpers
    def _proposal(self, *, find=FIND, replace=REPLACE, test_source=TEST_SOURCE, tests=True):
        items = [{"path": "tests/test_selfheal_no_source.py", "content": test_source}] if tests else []
        return {
            "diagnosis": "提示词要求附件但 materialized source_text 为空，generate 直接抛错。",
            "summary": "缺少附件时退回复用 brief 生成文案",
            "target_file": "src/agentcal/agents/marketing.py",
            "find": find,
            "replace": replace,
            "confidence": 0.8,
            "suggested_delay_minutes": 90,
            "tests": items,
        }

    def _failed(
        self,
        task_id: str,
        *,
        outlet: str = "medium",
        error: str = "human_required:no_source_text",
        state: str = "failed",
        step_kind: str = "generate",
        agent: str = "marketing",
    ) -> str:
        insert_task(self.conn, self.cfg, task_id=task_id, agent=agent, outlet=outlet, state=state)
        run_id = f"run_{task_id}"
        self.conn.execute(
            "INSERT INTO runs(id, task_id, attempt_no, state, exit_reason) VALUES(?,?,1,'failed',?)",
            (run_id, task_id, error),
        )
        self.conn.execute(
            "INSERT INTO steps(id, run_id, idx, kind, state, error_class) "
            "VALUES(?,?,0,?,'failed',?)",
            (f"stp_{task_id}", run_id, step_kind, error.split(":", 1)[0]),
        )
        return task_id

    # ------------------------------------------------------------- detection
    def test_signature_collapses_sibling_outlet_failures(self):
        for idx, outlet in enumerate(("medium", "x", "note", "substack", "linkedin")):
            self._failed(f"tsk_{idx}", outlet=outlet, state="blocked_human")
        groups = self.agent.detect_failures()
        self.assertEqual(len(groups), 1)
        self.assertEqual(len(groups[0].task_ids), 5)
        self.assertEqual(len(groups[0].outlets), 5)
        self.assertEqual(groups[0].error_class, "human_required")
        self.assertEqual(groups[0].step_kind, "generate")

    def test_defer_details_collapse_but_distinct_root_causes_do_not(self):
        self.assertEqual(normalize_detail("defer:retry_after_s=30:waiting_for_medium"), "defer")
        self.assertEqual(
            failure_signature("marketing", "policy", "publish", "text_too_long:120>100"),
            failure_signature("marketing", "policy", "publish", "text_too_long:999>10"),
        )
        self.assertNotEqual(
            failure_signature("marketing", "policy", "publish", "empty_text"),
            failure_signature("marketing", "policy", "publish", "text_too_long:120>100"),
        )
        self._failed("tsk_a", error="policy:empty_text")
        self._failed("tsk_b", error="policy:text_too_long:120>100")
        self.assertEqual(len(self.agent.detect_failures()), 2)

    def test_old_and_successful_tasks_are_ignored(self):
        self._failed("tsk_recent")
        insert_task(self.conn, self.cfg, task_id="tsk_ok", state="success", agent="marketing")
        self.conn.execute(
            "UPDATE tasks SET updated_at='2020-01-01T00:00:00Z' WHERE id='tsk_recent'"
        )
        self.assertEqual(self.agent.detect_failures(), [])
        self.conn.execute(
            "UPDATE tasks SET updated_at='2026-01-01T09:00:00Z' WHERE id='tsk_recent'"
        )
        self.assertEqual(len(self.agent.detect_failures()), 1)

    # ----------------------------------------------------------- validation
    def test_path_traversal_and_secret_config_are_rejected(self):
        for target in ("../../etc/passwd", "/etc/passwd", "config/agentcal.toml", "src/agentcal/db.py"):
            proposal = self._proposal()
            proposal["target_file"] = target
            with self.assertRaises(HealError):
                self.agent._validate(proposal)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM self_heal_runs").fetchone()[0], 0)

    def test_test_file_next_to_source_is_relocated_into_tests(self):
        proposal = self._proposal()
        proposal["tests"][0]["path"] = "src/agentcal/agents/test_marketing_no_source.py"
        validated = self.agent._validate(proposal)
        self.assertEqual(list(validated.tests), ["tests/test_marketing_no_source.py"])

    def test_relocated_test_still_reads_repo_config(self):
        playbook = self.repo / "config" / "playbooks" / "desktop_app.toml"
        playbook.parent.mkdir(parents=True)
        playbook.write_text("version = 1\n", encoding="utf-8")
        proposal = self._proposal(test_source=RELOCATED_TEST_SOURCE)
        proposal["tests"][0]["path"] = "src/agentcal/agents/test_relocated_playbook_path.py"
        self.provider.proposal = proposal
        self.agent.tests = SubprocessTestRunner(self.repo, self.cfg, timeout_s=10)
        self._failed("tsk_fail")

        row = self.agent.propose(self.agent.detect_failures()[0])

        self.assertEqual(row["state"], "ready", row["error"])
        self.assertEqual(
            list(json.loads(row["tests_json"])), ["tests/test_relocated_playbook_path.py"]
        )

    def test_semantic_rejection_gets_one_retry_with_feedback(self):
        bad = self._proposal()
        bad["target_file"] = "config/playbooks/missing.toml"
        self.provider.proposals = [bad, self._proposal()]
        self._failed("tsk_fail")
        row = self.agent.propose(self.agent.detect_failures()[0])
        self.assertEqual(row["state"], "ready")
        self.assertEqual(len(self.provider.contexts), 2)
        self.assertIn("上次补丁被拒绝", self.provider.contexts[-1]["operator_instruction"])

    def test_unsafe_test_content_is_rejected(self):
        proposal = self._proposal(test_source=TEST_SOURCE + "\nimport subprocess\n")
        with self.assertRaises(HealError):
            self.agent._validate(proposal)

    def test_missing_tests_are_rejected(self):
        with self.assertRaises(HealError):
            self.agent._validate(self._proposal(tests=False))

    # ---------------------------------------------------------- apply/test
    def test_find_must_match_exactly_once_and_file_stays_intact(self):
        target = self.repo / "src/agentcal/agents/marketing.py"
        target.write_text(SOURCE + FIND + "\n", encoding="utf-8")
        self._failed("tsk_fail")
        row = self.agent.propose(self.agent.detect_failures()[0])
        self.assertEqual(row["state"], "failed")
        self.assertIn("find_count=2", row["error"])
        self.assertIn(FIND, target.read_text(encoding="utf-8"))
        self.assertFalse((self.repo / "tests/test_selfheal_no_source.py").exists())

    def test_test_failure_rolls_back_everything(self):
        self.runner.result = TestResult(False, "FAILED: test_brief")
        self._failed("tsk_fail")
        row = self.agent.propose(self.agent.detect_failures()[0])
        self.assertEqual(row["state"], "failed")
        self.assertIn("tests_failed", row["error"])
        self.assertEqual(
            (self.repo / "src/agentcal/agents/marketing.py").read_text(encoding="utf-8"), SOURCE
        )
        self.assertFalse((self.repo / "tests/test_selfheal_no_source.py").exists())
        self.assertEqual(self.notifier.reports[-1][2], True)

    def test_ready_patch_adds_tests_backup_and_suggested_time(self):
        self._failed("tsk_fail")
        row = self.agent.propose(self.agent.detect_failures()[0])
        self.assertEqual(row["state"], "ready")
        self.assertIn(REPLACE, (self.repo / "src/agentcal/agents/marketing.py").read_text())
        self.assertTrue((self.repo / "tests/test_selfheal_no_source.py").is_file())
        self.assertTrue(
            (Path(self.cfg.core.artifacts_dir) / "selfheal" / row["id"] / "original.bak").is_file()
        )
        self.assertEqual(row["suggested_at"], "2026-01-01T10:30:00Z")
        self.assertEqual(self.notifier.reports[-1][2], False)
        self.assertIn("测试: 通过", self.notifier.reports[-1][1])
        self.assertEqual(self.runner.calls[0][1], ["tests/test_selfheal_no_source.py"])

    def test_tick_dedupes_active_and_cooldown_after_commit(self):
        self._failed("tsk_fail")
        first = self.agent.tick(limit=1)
        self.assertEqual(first["ready"], 1)
        second = self.agent.tick(limit=1)
        self.assertEqual(second["detected"], 1)
        self.assertEqual(second["skipped"], 1)
        self.agent.decide(self.agent.list_rows(1)[0]["id"], "b", "human")
        self.clock.advance(25 * 3600)
        third = self.agent.tick(limit=1)
        self.assertEqual(third["detected"], 1)
        self.assertEqual(third["skipped"], 0)

    def test_stale_proposing_row_is_expired_then_retried(self):
        self._failed("tsk_fail")
        signature = failure_signature("marketing", "human_required", "generate", "no_source_text")
        self.conn.execute(
            """INSERT INTO self_heal_runs(
                 id, signature, attempt_no, task_ids, target_agent, outlets, error_class,
                 detail, step_kind, state, created_at, updated_at)
               VALUES(?,?,1,?,?,?,?,?,?,'proposing',?,?)""",
            (
                "heal_stale",
                signature,
                '["tsk_fail"]',
                "marketing",
                '["medium"]',
                "human_required",
                "no_source_text",
                "generate",
                "2026-01-01T08:00:00Z",
                "2026-01-01T08:00:00Z",
            ),
        )
        report = self.agent.tick(limit=1)
        self.assertEqual(report["expired"], 1)
        self.assertEqual(report["ready"], 1)
        stale = self.agent.row("heal_stale")
        self.assertEqual(stale["state"], "interrupted")
        self.assertEqual(stale["error"], "diagnosis_interrupted")

    def test_tick_reaches_second_group_when_newest_is_active(self):
        self._failed("tsk_new", error="policy:empty_text")
        self._failed("tsk_old", error="human_required:no_source_text")
        first = self.agent.tick(limit=1)
        self.assertEqual(first["proposed"], 1)
        # The next diagnosis sees the already-patched file, so the fake LLM
        # must propose a patch against the new contents (as a real LLM would).
        self.provider.proposal = self._proposal(find=REPLACE, replace="return 'both'")
        second = self.agent.tick(limit=1)
        self.assertEqual(second["proposed"], 1)
        classes = {row["error_class"] for row in self.agent.list_rows(10)}
        self.assertEqual(classes, {"policy", "human_required"})

    def test_inert_without_provider(self):
        self.agent.provider = None
        self.assertEqual(
            self.agent.tick(),
            {"detected": 0, "proposed": 0, "ready": 0, "failed": 0, "skipped": -1, "expired": 0},
        )

    # ------------------------------------------------------------- decisions
    def test_choice_a_commits_and_reschedules_tasks(self):
        self._failed("tsk_fail")
        self.agent.tick(limit=1)
        heal = self.agent.list_rows(1)[0]
        self.assertTrue(self.agent.decide(heal["id"], "a", "tg:42"))
        files, message = self.committer.calls[-1]
        self.assertEqual(
            files,
            ["src/agentcal/agents/marketing.py", "tests/test_selfheal_no_source.py"],
        )
        self.assertIn("auto(selfheal):", message)
        task = self.fsm.task("tsk_fail")
        self.assertEqual(task["state"], "pending")
        self.assertEqual(task["not_before"], heal["suggested_at"])
        self.assertEqual(task["attempt"], 0)
        self.assertEqual(self.agent.row(heal["id"])["state"], "scheduled")

    def test_choice_b_commits_without_touching_the_task(self):
        self._failed("tsk_fail")
        self.agent.tick(limit=1)
        heal = self.agent.list_rows(1)[0]
        self.assertTrue(self.agent.decide(heal["id"], "b", "tg:42"))
        self.assertEqual(self.fsm.task("tsk_fail")["state"], "failed")
        self.assertEqual(self.agent.row(heal["id"])["state"], "committed")
        self.assertEqual(len(self.committer.calls), 1)

    def test_choice_c_without_instruction_waits_for_reply(self):
        self._failed("tsk_fail")
        self.agent.tick(limit=1)
        heal = self.agent.list_rows(1)[0]
        self.assertTrue(self.agent.decide(heal["id"], "c", "tg:42"))
        self.assertEqual(self.agent.row(heal["id"])["state"], "await_instruction")
        self.assertIn("请直接回复", self.notifier.reports[-1][1])

    def test_instruction_reproposes_and_is_passed_to_llm(self):
        self._failed("tsk_fail")
        self.agent.tick(limit=1)
        heal = self.agent.list_rows(1)[0]
        self.assertTrue(
            self.agent.decide(heal["id"], "c", "tg:42", "不要改 marketing.py，改 outlet 配置")
        )
        self.assertEqual(self.agent.row(heal["id"])["state"], "superseded")
        latest = self.agent.list_rows(1)[0]
        self.assertEqual(latest["state"], "ready")
        self.assertEqual(latest["instruction"], "不要改 marketing.py，改 outlet 配置")
        self.assertEqual(
            self.provider.contexts[-1]["operator_instruction"],
            "不要改 marketing.py，改 outlet 配置",
        )

    def test_git_failure_is_reported_without_rescheduling(self):
        self.committer.ok = False
        self.committer.output = "permission denied"
        self._failed("tsk_fail")
        self.agent.tick(limit=1)
        heal = self.agent.list_rows(1)[0]
        self.assertFalse(self.agent.decide(heal["id"], "a", "tg:42"))
        self.assertEqual(self.agent.row(heal["id"])["state"], "failed")
        self.assertIn("git_commit_failed", self.agent.row(heal["id"])["error"])
        self.assertEqual(self.fsm.task("tsk_fail")["state"], "failed")

    def test_cannot_fix_reports_details_and_accepts_next_instruction(self):
        self.provider.error = RuntimeError("llm offline")
        self._failed("tsk_fail")
        row = self.agent.propose(self.agent.detect_failures()[0])
        self.assertEqual(row["state"], "failed")
        report = self.notifier.reports[-1]
        self.assertEqual(report[2], True)
        self.assertIn("失败原因:", report[1])
        self.assertIn("调整方向", report[1])
        self.provider.error = None
        self.assertTrue(self.agent.retry_with_instruction(row["id"], "换一个修改方向", "tg:42"))
        self.assertEqual(self.agent.list_rows(1)[0]["state"], "ready")

    # ------------------------------------------------------------- telegram
    def _channel(self, updates):
        api = FakeAPI(updates)
        client = TelegramClient(httpx.Client(transport=httpx.MockTransport(api)), "token")
        channel = TelegramChannel(self.conn, client, self.cfg, self.fsm, self.clock)
        channel.selfheal = self.agent
        return channel, api

    def _message(self, text: str, *, user=42, chat=-100, message_id=7):
        return {
            "update_id": message_id,
            "message": {
                "message_id": message_id,
                "chat": {"id": chat},
                "from": {"id": user},
                "text": text,
            },
        }

    def _callback(self, data: str, *, user=42, chat=-100, update_id=8):
        return {
            "update_id": update_id,
            "callback_query": {
                "id": "cb1",
                "data": data,
                "from": {"id": user},
                "message": {"chat": {"id": chat}, "message_id": 1},
            },
        }

    def test_free_text_reply_becomes_repair_instruction(self):
        self._failed("tsk_fail")
        row = self.agent.propose(self.agent.detect_failures()[0])
        self.agent.decide(row["id"], "c", "tg:42")
        channel, _api = self._channel([self._message("请改成只在缺少附件时才降级", message_id=9)])
        self.assertEqual(channel.poll(), 1)
        latest = self.agent.list_rows(1)[0]
        self.assertEqual(latest["state"], "ready")
        self.assertEqual(latest["instruction"], "请改成只在缺少附件时才降级")

    def test_telegram_choice_b_commits(self):
        self._failed("tsk_fail")
        self.agent.tick(limit=1)
        heal = self.agent.list_rows(1)[0]
        self.conn.execute(
            "INSERT INTO tg_selfheal_callbacks(short_id, heal_id, created_at) VALUES(?,?,?)",
            (short_id(heal["id"]), heal["id"], "2026-01-01T09:00:00Z"),
        )
        channel, _api = self._channel([self._callback(callback_data("h", heal["id"], "b"))])
        self.assertEqual(channel.poll(), 1)
        self.assertEqual(self.agent.row(heal["id"])["state"], "committed")

    def test_unauthorized_callback_cannot_commit(self):
        self._failed("tsk_fail")
        self.agent.tick(limit=1)
        heal = self.agent.list_rows(1)[0]
        channel, _api = self._channel([self._callback(callback_data("h", heal["id"], "a"), user=99)])
        channel.poll()
        self.assertEqual(self.agent.row(heal["id"])["state"], "ready")
        self.assertEqual(self.committer.calls, [])

    # ------------------------------------------------------------- plumbing
    def test_fsm_retry_at_sets_one_future_time_in_one_step(self):
        self._failed("tsk_fail")
        when = "2026-01-02T03:00:00Z"
        self.assertTrue(self.fsm.retry_at("tsk_fail", when, "selfheal"))
        task = self.fsm.task("tsk_fail")
        self.assertEqual(task["state"], "pending")
        self.assertEqual(task["not_before"], when)
        self.assertEqual(task["due_at"], when)
        self.assertEqual(task["attempt"], 0)
        self.assertFalse(self.fsm.retry_at("tsk_missing", when))

    def test_supervisor_tick_invokes_self_heal(self):
        fake = FakeSelfHeal({"ready": 1})
        supervisor = Supervisor(
            self.conn, self.cfg, self.fsm, object(), object(), object(), clock=self.clock, selfheal=fake
        )
        supervisor.projector = _NoopProjector()
        supervisor.notifier = _NoopNotifier()
        supervisor.scheduler = _NoopScheduler()
        supervisor.executor = _NoopExecutor()
        report = supervisor.tick_once()
        self.assertEqual(fake.called, 1)
        self.assertEqual(report.selfheal, {"ready": 1})

    def test_git_committer_stages_only_named_files_and_never_pushes(self):
        committer = GitCommitter(self.repo)
        commands = []

        def fake_run(command):
            commands.append(command)
            return True, "ok"

        committer._run = fake_run
        ok, _ = committer.commit(["src/a.py", "tests/test_a.py"], "fix")
        self.assertTrue(ok)
        self.assertEqual(len(commands), 2)
        self.assertIn("add", commands[0])
        self.assertIn("commit", commands[1])
        self.assertFalse(any("push" in command for command in commands))

    def test_cli_repo_root_resolves_project_root(self):
        from agentcal.cli import _repo_root

        config = self.repo / "config" / "agentcal.toml"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text("[core]\n", encoding="utf-8")
        self.assertEqual(_repo_root(replace(self.cfg, path=config)), self.repo.resolve())

    def test_subprocess_runner_needs_a_test_module(self):
        result = SubprocessTestRunner(self.repo, self.cfg).run(
            ["src/agentcal/agents/marketing.py"], []
        )
        self.assertFalse(result.ok)
        self.assertIn("no_test_modules", result.output)


class _NoopProjector:
    def flush(self):
        return 0


class _NoopNotifier:
    def flush(self):
        return 0


class _NoopScheduler:
    def apply_commands(self):
        return 0


class _NoopExecutor:
    def run_due(self, limit=1):
        return 0


class ConfigAndRouterTest(unittest.TestCase):
    def test_self_heal_toml_round_trip(self):
        directory = Path(tempfile.mkdtemp())
        path = directory / "agentcal.toml"
        path.write_text(
            "[self-heal]\n"
            "enabled = false\n"
            'allowed_source_prefixes = ["src/agentcal/agents/", "src/agentcal/llm/"]\n'
            "retry_delay_hours = 6\n"
            "commit_prefix = \"fix(selfheal):\"\n",
            encoding="utf-8",
        )
        cfg = load(path)
        self.assertFalse(cfg.self_heal.enabled)
        self.assertEqual(len(cfg.self_heal.allowed_source_prefixes), 2)
        self.assertEqual(cfg.self_heal.retry_delay_hours, 6)
        self.assertEqual(cfg.self_heal.commit_prefix, "fix(selfheal):")

    def test_router_generate_validates_repairs_and_records_route(self):
        directory = Path(tempfile.mkdtemp())
        cfg, conn = make_env(directory)
        answers = [{"wrong": True}, {"ok": True}]
        calls = []

        def api(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content)
            calls.append(payload)
            content = json.dumps(answers[len(calls) - 1])
            return httpx.Response(
                200,
                json={"message": {"content": content}, "prompt_eval_count": 10, "eval_count": 5},
            )

        router = LlmRouter(
            httpx.Client(transport=httpx.MockTransport(api)),
            cfg,
            conn,
            FakeClock(),
            base_url="http://127.0.0.1:11434",
        )
        schema = {"type": "object", "required": ["ok"], "properties": {"ok": {"type": "boolean"}}}
        obj, _confidence = router.generate(
            [{"role": "user", "content": "x"}], schema, route="self_heal_fix"
        )
        self.assertEqual(obj, {"ok": True})
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[-1]["messages"][-1]["role"], "user")
        row = conn.execute("SELECT route, model FROM llm_calls").fetchone()
        self.assertEqual(row["route"], "self_heal_fix")


if __name__ == "__main__":
    unittest.main()
