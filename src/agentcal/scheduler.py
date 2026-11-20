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

# Only the inputs matter: a moved due time or a description edit is not new content.
CONTENT_FIELDS = ("title", "agent", "outlets", "attachments", "prompt", "language")
# Re-running any of these would duplicate work or fight a pending human decision.
SKIP_DUPLICATE_STATES = ("pending", "claimed", "running", "success", "blocked_human")


def _content_key(parsed: dict) -> str:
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
    ) -> set[str | None]:
        """Outlets whose task from an identical previous revision must not be re-created."""
        event_id = str(parsed.get("event_id") or "")
        if row["source"] != "calendar" or not event_id:
            return set()
        key = _content_key(parsed)
        previous = self.conn.execute(
            "SELECT idem_key, parsed_json FROM commands "
            "WHERE source='calendar' AND raw_ref=? AND applied_at IS NOT NULL AND idem_key<>? "
            "ORDER BY received_at DESC LIMIT 20",
            (event_id, row["idem_key"]),
        ).fetchall()
        skip: set[str | None] = set()
        for prev in previous:
            try:
                prev_parsed = json.loads(prev["parsed_json"] or "{}")
            except ValueError:
                continue
            if _content_key(prev_parsed) != key:
                continue
            for outlet in outlets:
                idem = prev["idem_key"] + (f":{outlet}" if outlet else "")
                existing = self.conn.execute(
                    "SELECT state FROM tasks WHERE idem_key=?", (idem,)
                ).fetchone()
                if existing is not None and existing["state"] in SKIP_DUPLICATE_STATES:
                    skip.add(outlet)
        return skip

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
        return names or [None]
