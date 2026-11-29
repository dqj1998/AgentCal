import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from agentcal.envelope import parse_description
from agentcal.projector import NOTICE_MARKER, CalendarProjector

from tests.helpers import (
    FakeCalendar,
    FakeClock,
    description,
    enqueue_projection,
    insert_task,
    make_env,
    make_event,
)


class ProjectionTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.cfg, self.conn = make_env(self.dir)
        self.clock = FakeClock()
        self.cal = FakeCalendar(self.clock)
        self.projector = CalendarProjector(self.conn, self.cal, self.cfg, self.clock)

    def _prepared_task(self, event_id="evt1", state="success"):
        self.cal.add(make_event(event_id, desc=description("human prompt", log="old log")))
        insert_task(self.conn, self.cfg, event_id=event_id, state=state)
        enqueue_projection(self.conn, "tsk_manual")

    def test_t3_projection_preserves_human_prompt_and_params(self):
        self._prepared_task()
        self.assertEqual(self.projector.flush(), 1)
        event = self.cal.events["evt1"]
        prompt, log, params = parse_description(event["description"])
        self.assertEqual(prompt, "human prompt")
        self.assertIn("state: success", log)
        self.assertEqual(params, parse_description(description())[2])
        self.assertEqual(event["colorId"], "10")
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM projection_outbox").fetchone()[0], 0
        )
        self.assertEqual(event["summary"], "ac: weekly note")

    def test_existing_marker_variant_is_normalised(self):
        self.cal.add(make_event(event_id="evt2", summary="(ac) human title", desc=description()))
        insert_task(self.conn, self.cfg, task_id="tsk_ac", event_id="evt2")
        enqueue_projection(self.conn, "tsk_ac")
        self.assertEqual(self.projector.flush(), 1)
        self.assertEqual(self.cal.events["evt2"]["summary"], "ac: human title")

    def test_412_is_retried_and_succeeds(self):
        self._prepared_task()
        self.cal.patch_conflicts_remaining = 1
        self.assertEqual(self.projector.flush(), 1)
        self.assertEqual(self.cal.calls["patch"], 2)
        self.assertEqual(self.cal.events["evt1"]["colorId"], "10")

    def test_conflict_exhaustion_defers_to_outbox(self):
        self._prepared_task()
        self.cal.patch_conflicts_remaining = 10
        self.assertEqual(self.projector.flush(), 0)
        row = self.conn.execute("SELECT * FROM projection_outbox").fetchone()
        self.assertEqual(row["attempts"], 1)
        self.assertGreater(row["next_attempt_at"], "2026-01-01T09:00:00Z")

    def test_retry_notice_is_inserted_as_an_explicit_agent_event(self):
        task_id = insert_task(
            self.conn,
            self.cfg,
            task_id="tsk_retry",
            state="pending",
            not_before="2026-01-02T09:00:00Z",
        )
        self.conn.execute(
            "INSERT INTO projection_outbox(task_id, kind, attempts, next_attempt_at, last_error) "
            "VALUES(?, 'retry_notice', 0, ?, NULL)",
            (task_id, "2026-01-01T09:00:00Z"),
        )
        self.assertEqual(self.projector.flush(), 1)
        notice = next(
            event for event in self.cal.events.values() if "[Agent]" in (event.get("summary") or "")
        )
        self.assertEqual(notice["calendar_id"], self.cfg.core.calendar_id)
        self.assertIn("Agent 操作", notice["description"])
        self.assertIn(NOTICE_MARKER, notice["description"])
        self.assertEqual(notice["start"]["dateTime"], "2026-01-02T09:00:00Z")
        self.assertTrue(notice["id"].startswith("agentcal"))
        self.assertEqual(self.cal.calls["insert"], 1)

    def test_repeated_retries_update_one_notice_event(self):
        task_id = insert_task(
            self.conn, self.cfg, task_id="tsk_retry", state="pending",
            not_before="2026-01-02T09:00:00Z",
        )
        self.conn.execute(
            "INSERT INTO projection_outbox(task_id, kind, attempts, next_attempt_at, last_error) "
            "VALUES(?, 'retry_notice', 0, ?, NULL)",
            (task_id, "2026-01-01T09:00:00Z"),
        )
        self.assertEqual(self.projector.flush(), 1)
        self.assertEqual(self.cal.calls["insert"], 1)
        self.conn.execute(
            "UPDATE tasks SET not_before='2026-01-02T10:00:00Z' WHERE id=?", (task_id,)
        )
        self.conn.execute(
            "INSERT INTO projection_outbox(task_id, kind, attempts, next_attempt_at, last_error) "
            "VALUES(?, 'retry_notice', 0, ?, NULL)",
            (task_id, "2026-01-01T08:59:00Z"),
        )
        self.assertEqual(self.projector.flush(), 1)
        notices = [e for e in self.cal.events.values() if "[Agent]" in (e.get("summary") or "")]
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0]["start"]["dateTime"], "2026-01-02T10:00:00Z")
        self.assertEqual(self.cal.calls["insert"], 1)
        self.assertEqual(self.cal.calls["patch"], 1)

    def test_notice_calendar_can_be_overridden(self):
        cfg = replace(
            self.cfg, core=replace(self.cfg.core, notice_calendar_id="notices@example.com")
        )
        projector = CalendarProjector(self.conn, self.cal, cfg, self.clock)
        task_id = insert_task(
            self.conn,
            self.cfg,
            task_id="tsk_retry2",
            state="pending",
            not_before="2026-01-02T09:00:00Z",
        )
        self.conn.execute(
            "INSERT INTO projection_outbox(task_id, kind, attempts, next_attempt_at, last_error) "
            "VALUES(?, 'retry_notice', 0, ?, NULL)",
            (task_id, "2026-01-01T09:00:00Z"),
        )
        self.assertEqual(projector.flush(), 1)
        notice = next(
            event for event in self.cal.events.values() if "[Agent]" in (event.get("summary") or "")
        )
        self.assertEqual(notice["calendar_id"], "notices@example.com")

    def test_task_without_event_is_a_noop(self):
        insert_task(self.conn, self.cfg, event_id=None)
        enqueue_projection(self.conn, "tsk_manual")
        self.assertEqual(self.projector.flush(), 1)

    def test_projection_failure_never_touches_task_state(self):
        self._prepared_task()
        self.conn.execute("DELETE FROM projected_events")
        self.cal.events.clear()
        self.assertEqual(self.projector.flush(), 0)
        self.assertEqual(
            self.conn.execute("SELECT state FROM tasks").fetchone()["state"], "success"
        )
