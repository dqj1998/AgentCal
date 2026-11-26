import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from agentcal.config import AgentConfig
from agentcal.fsm import Fsm
from agentcal.scheduler import Scheduler
from agentcal.vault import Vault

from tests.helpers import VAULT_KEY, FakeClock, make_env


class SchedulerFanoutTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cfg, self.conn = make_env(self.tmp)
        self.clock = FakeClock()
        self.fsm = Fsm(self.conn, self.cfg, self.clock)
        self.vault = Vault(VAULT_KEY)
        self.scheduler = Scheduler(self.conn, self.cfg, self.fsm, self.clock, self.vault)

    def _command(
        self,
        agent="marketing",
        outlets=None,
        idem="cal:evt1:v1",
        language=None,
        prompt="hello",
        due_at=None,
        extra=None,
    ):
        parsed = {
            "title": "post",
            "agent": agent,
            "prompt": prompt,
            "event_id": "evt1",
            "outlets": outlets,
        }
        if language:
            parsed["language"] = language
        if due_at:
            parsed["due_at"] = due_at
        if extra:
            parsed.update(extra)
        self.conn.execute(
            """INSERT INTO commands(id, idem_key, source, actor_id, raw_ref, parsed_json,
                 signature_ok, policy_verdict, received_at, applied_at)
               VALUES(?,?,?,?,?,?,1,'allow',?,NULL)""",
            (
                "cmd_" + idem.replace(":", "_"),
                idem,
                "calendar",
                "me@example.com",
                "evt1",
                json.dumps(parsed),
                "2026-01-01T09:00:00Z",
            ),
        )

    def _tasks(self):
        return self.conn.execute(
            "SELECT id, agent, outlet, idem_key, intent_enc FROM tasks ORDER BY outlet"
        ).fetchall()

    def test_two_outlets_materialise_two_tasks(self):
        self._command(outlets=["x", "medium"])
        self.assertEqual(self.scheduler.apply_commands(), 2)
        rows = self._tasks()
        self.assertEqual([row["outlet"] for row in rows], ["medium", "x"])
        self.assertEqual(
            sorted(row["idem_key"] for row in rows),
            ["cal:evt1:v1:medium", "cal:evt1:v1:x"],
        )
        for row in rows:
            intent = self.vault.open(row["intent_enc"])
            self.assertEqual(intent["outlet"], row["outlet"])
            self.assertEqual(intent["agent"], "marketing")

    def test_language_reaches_the_task_intent(self):
        self._command(outlets=["note"], language="ja")
        self.assertEqual(self.scheduler.apply_commands(), 1)
        intent = self.vault.open(self._tasks()[0]["intent_enc"])
        self.assertEqual(intent["language"], "ja")

    def test_form_outreach_inputs_reach_the_task_intent(self):
        self._command(
            agent="form-outreach",
            prompt="copy body",
            extra={
                "targets": ["https://a.example"],
                "count": 3,
                "copy": "copy body",
            },
        )
        self.assertEqual(self.scheduler.apply_commands(), 1)
        intent = self.vault.open(self._tasks()[0]["intent_enc"])
        self.assertEqual(intent["agent"], "form-outreach")
        self.assertEqual(intent["targets"], ["https://a.example"])
        self.assertEqual(intent["count"], 3)
        self.assertEqual(intent["copy"], "copy body")

    def test_absent_language_stays_none_in_the_intent(self):
        self._command(outlets=["x"])
        self.assertEqual(self.scheduler.apply_commands(), 1)
        self.assertIsNone(self.vault.open(self._tasks()[0]["intent_enc"])["language"])

    def test_default_outlets_come_from_agent_config(self):
        cfg = replace(self.cfg, agents={"marketing": AgentConfig(outlets=("x",))})
        self.scheduler = Scheduler(self.conn, cfg, self.fsm, self.clock, self.vault)
        self._command(outlets=None)
        self.assertEqual(self.scheduler.apply_commands(), 1)
        row = self._tasks()[0]
        self.assertEqual(row["outlet"], "x")
        self.assertEqual(row["idem_key"], "cal:evt1:v1:x")

    def test_non_marketing_agent_ignores_outlets(self):
        self._command(agent="security-scan", outlets=["x"])
        self.assertEqual(self.scheduler.apply_commands(), 1)
        row = self._tasks()[0]
        self.assertIsNone(row["outlet"])
        self.assertEqual(row["idem_key"], "cal:evt1:v1")

    def test_marketing_without_outlets_fails_later_not_silently(self):
        self._command(outlets=None)
        self.assertEqual(self.scheduler.apply_commands(), 1)
        self.assertIsNone(self._tasks()[0]["outlet"])

    def test_reapplying_the_command_is_idempotent(self):
        self._command(outlets=["x", "medium"])
        self.scheduler.apply_commands()
        self.assertEqual(self.scheduler.apply_commands(), 0)
        self.assertEqual(len(self._tasks()), 2)

    def _finish(self, task_id, state):
        run = self.fsm.claim(task_id)
        self.fsm.start(run["id"])
        if state == "success":
            self.fsm.succeed(run["id"])
        elif state == "failed":
            self.fsm.fail(run["id"], "policy", "boom")
        elif state == "blocked":
            self.fsm.block(run["id"], "content_mismatch")
        return run

    def test_identical_content_revision_skips_success_and_pending(self):
        self._command(outlets=["x", "medium"])
        self.scheduler.apply_commands()
        x_id = self.conn.execute("SELECT id FROM tasks WHERE outlet='x'").fetchone()["id"]
        self._finish(x_id, "success")
        self._command(outlets=["x", "medium"], idem="cal:evt1:v2")
        self.assertEqual(self.scheduler.apply_commands(), 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 2)

    def test_identical_content_revision_skips_blocked_human(self):
        self._command(outlets=["medium"])
        self.scheduler.apply_commands()
        self._finish(self._tasks()[0]["id"], "blocked")
        self._command(outlets=["medium"], idem="cal:evt1:v2")
        self.assertEqual(self.scheduler.apply_commands(), 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 1)

    def test_identical_content_revision_recreates_only_failed_outlets(self):
        self._command(outlets=["x", "medium"])
        self.scheduler.apply_commands()
        x_id = self.conn.execute("SELECT id FROM tasks WHERE outlet='x'").fetchone()["id"]
        medium_id = self.conn.execute("SELECT id FROM tasks WHERE outlet='medium'").fetchone()["id"]
        self._finish(x_id, "success")
        self._finish(medium_id, "failed")
        self._command(outlets=["x", "medium"], idem="cal:evt1:v2")
        self.assertEqual(self.scheduler.apply_commands(), 1)
        rows = self.conn.execute(
            "SELECT outlet, state FROM tasks WHERE idem_key LIKE 'cal:evt1:v2%'"
        ).fetchall()
        self.assertEqual([(row["outlet"], row["state"]) for row in rows], [("medium", "pending")])

    def test_time_only_revision_reschedules_pending_tasks_without_new_work(self):
        self._command(outlets=["x", "medium"], due_at="2026-01-01T08:00:00Z")
        self.scheduler.apply_commands()
        self._command(
            outlets=["x", "medium"], idem="cal:evt1:v2", due_at="2026-01-01T11:30:00Z"
        )
        self.assertEqual(self.scheduler.apply_commands(), 0)
        rows = self.conn.execute(
            "SELECT outlet, not_before, due_at FROM tasks ORDER BY outlet"
        ).fetchall()
        self.assertEqual(
            [(row["outlet"], row["not_before"], row["due_at"]) for row in rows],
            [
                ("medium", "2026-01-01T11:30:00Z", "2026-01-01T11:30:00Z"),
                ("x", "2026-01-01T11:30:00Z", "2026-01-01T11:30:00Z"),
            ],
        )

    def test_primary_outlet_is_materialised_first(self):
        cfg = replace(
            self.cfg,
            agents={
                **self.cfg.agents,
                "marketing": AgentConfig(
                    outlets=("x", "linkedin", "medium"), primary_outlet="medium"
                ),
            },
        )
        scheduler = Scheduler(self.conn, cfg, self.fsm, self.clock, self.vault)
        self._command(outlets=["x", "linkedin", "medium"])
        self.assertEqual(scheduler.apply_commands(), 3)
        rows = self.conn.execute("SELECT outlet, created_at FROM tasks ORDER BY rowid").fetchall()
        self.assertEqual([row["outlet"] for row in rows], ["medium", "x", "linkedin"])

    def test_time_only_revision_leaves_started_and_decided_tasks_alone(self):
        self._command(
            outlets=["x", "medium", "linkedin"], due_at="2026-01-01T08:00:00Z"
        )
        self.scheduler.apply_commands()
        self._finish(
            self.conn.execute("SELECT id FROM tasks WHERE outlet='x'").fetchone()["id"], "success"
        )
        self._finish(
            self.conn.execute("SELECT id FROM tasks WHERE outlet='medium'").fetchone()["id"],
            "blocked",
        )
        self._command(
            outlets=["x", "medium", "linkedin"],
            idem="cal:evt1:v2",
            due_at="2026-01-01T12:00:00Z",
        )
        self.assertEqual(self.scheduler.apply_commands(), 0)
        rows = {
            row["outlet"]: row
            for row in self.conn.execute("SELECT outlet, not_before, due_at FROM tasks")
        }
        self.assertEqual(rows["x"]["due_at"], "2026-01-01T08:00:00Z")
        self.assertEqual(rows["medium"]["due_at"], "2026-01-01T08:00:00Z")
        self.assertEqual(rows["linkedin"]["due_at"], "2026-01-01T12:00:00Z")

    def test_changed_content_fans_out_again(self):
        self._command(outlets=["x", "medium"])
        self.scheduler.apply_commands()
        for row in self._tasks():
            self._finish(row["id"], "success")
        self._command(outlets=["x", "medium"], idem="cal:evt1:v2", prompt="changed")
        self.assertEqual(self.scheduler.apply_commands(), 2)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 4)
