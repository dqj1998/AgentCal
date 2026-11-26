"""Command -> task materialisation. Idempotent on idem_key."""
from __future__ import annotations

import json
import logging
import sqlite3

from .clock import iso
from .config import AppConfig
from .db import tx
from .fsm import Fsm, new_id

log = logging.getLogger(__name__)

# Only the inputs matter: a moved due time is not new content either, but it does
# move the schedule of still-pending tasks (see _reschedule_moved).
CONTENT_FIELDS = (
    "title",
    "agent",
    "outlets",
    "attachments",
    "prompt",
    "language",
    "targets",
    "copy",
    "count",
)
# Re-running any of these would duplicate work or fight a pending human decision.
SKIP_DUPLICATE_STATES = ("pending", "claimed", "running", "success", "blocked_human")
# Campaign publishing fields passed through to the publishing agent's intent.
CAMPAIGN_INTENT_KEYS = (
    "canonical_url",
    "canonical_from",
    "source_refs",
    "local_media",
    "source_as_copy",
    "campaign_request_id",
    "campaign_id",
    "product_id",
)
# Planning fields the campaign agent reads from intent; the publishing agent never sees them.
CAMPAIGN_PLAN_INTENT_KEYS = (
    "campaign",
    "product_id",
    "beat",
    "horizon_days",
    "mode",
    "max_items",
    "window_days",
)
# Form outreach reads these from intent; submission itself stays manual.
FORM_INTENT_KEYS = ("targets", "count", "copy")


def content_key(parsed: dict) -> str:
    """Identity of the work itself: a changed due time is not new content.

    Shared with the calendar poller so it can tell a time-only edit (which must
    reach this scheduler and move pending tasks) from a content edit of an
    already-ingested past event (which must not fan out again).
    """
    return json.dumps(
        {key: parsed.get(key) for key in CONTENT_FIELDS}, sort_keys=True, default=str
    )


class Scheduler:
    def __init__(self, conn: sqlite3.Connection, cfg: AppConfig, fsm: Fsm, clock, vault):
        self.conn = conn
        self.cfg = cfg
        self.fsm = fsm
        self.clock = clock
        self.vault = vault

    def apply_commands(self, limit: int = 50) -> int:
        rows = self.conn.execute(
            "SELECT * FROM commands WHERE applied_at IS NULL ORDER BY received_at LIMIT ?", (limit,)
        ).fetchall()
        applied = 0
        for row in rows:
            now_s = iso(self.clock())
            with tx(self.conn):
                fresh = self.conn.execute(
                    "SELECT applied_at FROM commands WHERE id=?", (row["id"],)
                ).fetchone()
                if fresh is None or fresh["applied_at"]:
                    continue
                if row["policy_verdict"] == "allow":
                    parsed = json.loads(row["parsed_json"] or "{}")
                    due_at = parsed.get("due_at") or now_s
                    outlets = self._outlets(parsed.get("agent"), parsed.get("outlets"))
                    skip = self._already_materialised(row, parsed, outlets)
                    if skip:
                        log.info(
                            "dedupe %s: identical content already ran for %s",
                            row["idem_key"],
                            sorted(str(item) for item in skip),
                        )
                        moved = self._reschedule_moved(skip, parsed.get("due_at"))
                        if moved:
                            log.info(
                                "reschedule %s: moved %d pending task(s) to %s",
                                row["idem_key"],
                                moved,
                                due_at,
                            )
                    for outlet in outlets:
                        if outlet in skip:
                            continue
                        intent = {
                            "agent": parsed.get("agent"),
                            "payload_ref": parsed.get("payload_ref"),
                            "attachments": parsed.get("attachments") or [],
                            "prompt": parsed.get("prompt", ""),
                            "language": parsed.get("language"),
                            "event_id": parsed.get("event_id"),
                            "outlet": outlet,
                        }
                        # Campaign whitelist: only these keys cross the command -> task boundary;
                        # the publishing agent reads them from intent, never from plan.json.
                        if parsed.get("agent") == "campaign":
                            passthrough = CAMPAIGN_PLAN_INTENT_KEYS
                        elif parsed.get("agent") == "form-outreach":
                            passthrough = FORM_INTENT_KEYS
                        else:
                            passthrough = CAMPAIGN_INTENT_KEYS
                        for key in passthrough:
                            if key in parsed and parsed[key] not in (None, "", [], False):
                                intent[key] = parsed[key]
                        cur = self.conn.execute(
                            """INSERT OR IGNORE INTO tasks(
                                 id, idem_key, source, actor_id, title, intent_enc, agent, confidence,
                                 state, attempt, not_before, due_at, policy_snap,
                                 calendar_id, event_id, outlet, created_at, updated_at
                               ) VALUES(?,?,?,?,?,?,?,?,'pending',0,?,?,?,?,?,?,?,?)""",
                            (
                                new_id("tsk"),
                                row["idem_key"] + (f":{outlet}" if outlet else ""),
                                row["source"],
                                row["actor_id"],
                                parsed.get("title", "")[:1024],
                                self.vault.seal(intent),
                                parsed.get("agent"),
                                parsed.get("confidence"),
                                due_at,
                                due_at,
                                json.dumps({"decision": "allow"}),
                                parsed.get("calendar_id"),
                                parsed.get("event_id"),
                                outlet,
                                now_s,
                                now_s,
                            ),
                        )
                        applied += cur.rowcount
                self.conn.execute("UPDATE commands SET applied_at=? WHERE id=?", (now_s, row["id"]))
        return applied

    def _already_materialised(
        self, row: sqlite3.Row, parsed: dict, outlets: list[str | None]
    ) -> dict[str | None, str]:
        """Outlets -> task id from an identical previous revision not to be re-created.

        The id is kept so a later, time-only revision can move the pending task
        instead of silently leaving it on the old calendar time.
        """
        event_id = str(parsed.get("event_id") or "")
        if row["source"] != "calendar" or not event_id:
            return {}
        key = content_key(parsed)
        previous = self.conn.execute(
            "SELECT idem_key, parsed_json FROM commands "
            "WHERE source='calendar' AND raw_ref=? AND applied_at IS NOT NULL AND idem_key<>? "
            "ORDER BY received_at DESC LIMIT 20",
            (event_id, row["idem_key"]),
        ).fetchall()
        skip: dict[str | None, str] = {}
        for prev in previous:
            try:
                prev_parsed = json.loads(prev["parsed_json"] or "{}")
            except ValueError:
                continue
            if content_key(prev_parsed) != key:
                continue
            for outlet in outlets:
                if outlet in skip:
                    continue
                idem = prev["idem_key"] + (f":{outlet}" if outlet else "")
                existing = self.conn.execute(
                    "SELECT id, state FROM tasks WHERE idem_key=?", (idem,)
                ).fetchone()
                if existing is not None and existing["state"] in SKIP_DUPLICATE_STATES:
                    skip[outlet] = existing["id"]
        return skip

    def _reschedule_moved(self, skip: dict[str | None, str], due_at: str | None) -> int:
        """Follow a moved calendar time on tasks that have not started yet."""
        if not due_at:
            return 0
        moved = 0
        for task_id in skip.values():
            if self.fsm.reschedule(task_id, due_at):
                moved += 1
        return moved

    def _outlets(self, agent: str | None, configured) -> list[str | None]:
        if agent != "marketing":
            return [None]
        values = configured
        if isinstance(values, str):
            values = [values]
        if not values:
            spec = self.cfg.agents.get("marketing")
            values = list(spec.outlets) if spec else []
        names: list[str] = []
        for value in values or []:
            name = str(value).strip().lower()
            if name and name not in names:
                names.append(name)
        # The primary outlet publishes first: later outlets share its link through
        # the event's links file, so fan-out order is part of the contract.
        primary = str(getattr(self.cfg.agents.get("marketing"), "primary_outlet", "") or "")
        primary = primary.strip().lower()
        if primary and primary in names and names[0] != primary:
            names.remove(primary)
            names.insert(0, primary)
        return names or [None]
