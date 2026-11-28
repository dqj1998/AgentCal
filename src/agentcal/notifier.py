"""Outbound notifications: task state -> Telegram card (never blocks the FSM)."""
from __future__ import annotations

import logging
import sqlite3
from datetime import timedelta

from .clock import iso
from .config import AppConfig
from .db import tx
from .telegram import ChatRateLimiter, TelegramClient, TelegramError, callback_data, short_id

log = logging.getLogger(__name__)

ICONS = {"success": "✅", "failed": "❌", "blocked": "⏳", "canceled": "⚪", "scheduled": "🗓"}


class TelegramNotifier:
    def __init__(self, conn: sqlite3.Connection, client: TelegramClient | None, cfg: AppConfig, clock):
        self.conn = conn
        self.client = client
        self.cfg = cfg
        self.clock = clock
        self.limiter = ChatRateLimiter(clock)

    def system(self, text: str, key: str = "system", throttle_s: int = 3600) -> bool:
        """Throttled operator alert (auth expiry, degraded mode)."""
        if self.client is None:
            return False
        chat = next(iter(self.cfg.policy.allowed_chats), None)
        if chat is None:
            return False
        now = int(self.clock().timestamp())
        row = self.conn.execute("SELECT offset FROM tg_state WHERE kind=?", ("sys:" + key,)).fetchone()
        if row is not None and now - int(row["offset"]) < throttle_s:
            return False
        try:
            self.client.send_message(chat, text)
        except TelegramError as exc:
            log.warning("system alert failed: %s", exc)
            return False
        with tx(self.conn):
            self.conn.execute(
                "INSERT INTO tg_state(kind, offset) VALUES(?,?)"
                " ON CONFLICT(kind) DO UPDATE SET offset=excluded.offset",
                ("sys:" + key, now),
            )
        return True

    def selfheal_report(self, heal_id: str, text: str, *, failure: bool = False) -> bool:
        """Detailed repair report with the three operator choices (A/B/C)."""
        if self.client is None:
            return False
        chat = next(iter(self.cfg.policy.allowed_chats), None)
        if chat is None:
            return False
        with tx(self.conn):
            self.conn.execute(
                "INSERT OR REPLACE INTO tg_selfheal_callbacks(short_id, heal_id, created_at) VALUES(?,?,?)",
                (short_id(heal_id), heal_id, iso(self.clock())),
            )
        if failure:
            keyboard = {
                "inline_keyboard": [
                    [{"text": "调整方向", "callback_data": callback_data("h", heal_id, "c")}]
                ]
            }
        else:
            keyboard = {
                "inline_keyboard": [
                    [
                        {"text": "A 提交并重跑", "callback_data": callback_data("h", heal_id, "a")},
                        {"text": "B 只提交", "callback_data": callback_data("h", heal_id, "b")},
                    ],
                    [{"text": "C 我的指示", "callback_data": callback_data("h", heal_id, "c")}],
                ]
            }
        try:
            self.client.send_message(chat, text, keyboard=keyboard)
        except TelegramError as exc:
            log.warning("selfheal report failed: %s", exc)
            return False
        return True

    def campaign_summary(self, rows) -> list[str]:
        """One card listing proposed campaign requests; returns the request ids actually sent."""
        if self.client is None or not rows:
            return []
        chat = next(iter(self.cfg.policy.allowed_chats), None)
        if chat is None or not self.limiter.ok(chat):
            return []
        batch = list(rows)[:8]
        lines = [f"\U0001f5d3 营销计划：{len(batch)} 条待批准请求"]
        keyboard = []
        for row in batch:
            lines.append(
                f"- {row['outlet']} | {row['title'][:60]} | due {str(row['due_at'])[:16]}"
            )
            self._register_campaign_callback(row["id"])
            keyboard.append(
                [
                    {"text": f"批准 {row['outlet']}", "callback_data": callback_data("c", row["id"], "a")},
                    {"text": "拒绝", "callback_data": callback_data("c", row["id"], "d")},
                ]
            )
        try:
            self.client.send_message(chat, "\n".join(lines), keyboard={"inline_keyboard": keyboard})
        except TelegramError as exc:
            log.warning("campaign summary failed: %s", exc)
            return []
        return [row["id"] for row in batch]

    def _register_campaign_callback(self, request_id: str) -> None:
        with tx(self.conn):
            self.conn.execute(
                "INSERT OR REPLACE INTO tg_campaign_callbacks(short_id, request_id, created_at) VALUES(?,?,?)",
                (short_id(request_id), request_id, iso(self.clock())),
            )

    def forms_summary(self, rows) -> list[str]:
        """One card of contact-form proposals; the human still submits each one."""
        if self.client is None or not rows:
            return []
        chat = next(iter(self.cfg.policy.allowed_chats), None)
        if chat is None or not self.limiter.ok(chat):
            return []
        batch = list(rows)[:8]
        lines = ["\U0001f4ee 表单提案：以下需你最终审核（Agent 不会自动提交）"]
        keyboard = []
        for row in batch:
            copy = str(row.get("copy_text") or "").replace("\n", " ")[:160]
            lines.append(f"- {row['domain']} | {row['id']}\n  {copy}")
            self._register_form_callback(row["id"])
            keyboard.append(
                [
                    {"text": "批准", "callback_data": callback_data("f", row["id"], "a")},
                    {"text": "跳过", "callback_data": callback_data("f", row["id"], "s")},
                    {"text": "已提交", "callback_data": callback_data("f", row["id"], "d")},
                ]
            )
        try:
            self.client.send_message(chat, "\n".join(lines), keyboard={"inline_keyboard": keyboard})
        except TelegramError as exc:
            log.warning("forms summary failed: %s", exc)
            return []
        return [row["id"] for row in batch]

    def _register_form_callback(self, submission_id: str) -> None:
        with tx(self.conn):
            self.conn.execute(
                "INSERT OR REPLACE INTO tg_form_callbacks(short_id, submission_id, created_at) VALUES(?,?,?)",
                (short_id(submission_id), submission_id, iso(self.clock())),
            )

    def flush(self, limit: int = 10) -> int:
        if self.client is None:
            with tx(self.conn):
                self.conn.execute(
                    "DELETE FROM notifications WHERE next_attempt_at < ?",
                    (iso(self.clock() - timedelta(days=30)),),
                )
            return 0
        now_s = iso(self.clock())
        rows = self.conn.execute(
            "SELECT * FROM notifications WHERE next_attempt_at<=? ORDER BY next_attempt_at LIMIT ?",
            (now_s, limit),
        ).fetchall()
        sent = 0
        for row in rows:
            if self._send(row):
                with tx(self.conn):
                    self.conn.execute("DELETE FROM notifications WHERE id=?", (row["id"],))
                sent += 1
        return sent

    # ----------------------------------------------------------------- internals
    def _send(self, row: sqlite3.Row) -> bool:
        chat_id = next(iter(self.cfg.policy.allowed_chats), None)
        if chat_id is None:
            self._defer(row, "no_chat_configured")
            return False
        if not self.limiter.ok(chat_id):
            self._defer(row, "rate_limited")
            return False
        task = self.conn.execute("SELECT * FROM tasks WHERE id=?", (row["task_id"],)).fetchone()
        if task is None:
            return True  # nothing to say; drop
        text, keyboard = self._render(task, row["kind"])
        try:
            result = self.client.send_message(chat_id, text, keyboard=keyboard)
        except TelegramError as exc:
            self._defer(row, str(exc))
            return False
        message_id = (result or {}).get("message_id")
        if message_id:
            with tx(self.conn):
                self.conn.execute(
                    "INSERT OR REPLACE INTO tg_messages(chat_id, message_id, thread_id, task_id, kind, updated_at) "
                    "VALUES(?,?,?,?,?,?)",
                    (str(chat_id), int(message_id), None, task["id"], row["kind"], iso(self.clock())),
                )
        return True

    def _render(self, task: sqlite3.Row, kind: str) -> tuple[str, dict | None]:
        icon = ICONS.get(kind, "•")
        lines = [f"{icon} {task['title'][:200]}", f"id: {task['id']}", f"state: {task['state']}"]
        if task["outlet"] and kind in ("blocked", "failed"):
            lines.append(f"outlet: {task['outlet']}")
        keyboard = None
        if kind == "blocked":
            approval = self.conn.execute(
                "SELECT reason FROM approvals WHERE task_id=? AND decision IS NULL "
                "ORDER BY requested_at DESC LIMIT 1",
                (task["id"],),
            ).fetchone()
            run = self._latest_run(task["id"])
            step = self._problem_step(run["id"] if run is not None else None)
            if step is not None:
                target = f" -> {step['target']}" if step["target"] else ""
                lines.append(f"step: {step['kind']}{target}")
            reason = approval["reason"] if approval is not None else ""
            if reason:
                lines.append(f"reason: {reason[:400]}")
            self._register_callback(task["id"])
            if reason.startswith("new_domain:") or reason.startswith("comment_reply"):
                # These refusals are yes/no approvals; a resumed run can replay its
                # idempotent steps, so offer the action that actually unblocks it.
                first = {"text": "批准", "callback_data": callback_data("q", task["id"], "a")}
            else:
                # Nothing can resume a dead worker, so offer the action that really works.
                first = {"text": "重试", "callback_data": callback_data("q", task["id"], "r")}
            keyboard = {
                "inline_keyboard": [
                    [
                        first,
                        {"text": "拒绝", "callback_data": callback_data("q", task["id"], "d")},
                    ]
                ]
            }
        elif kind == "success":
            step = self.conn.execute(
                "SELECT s.output_ref FROM steps s JOIN runs r ON r.id=s.run_id "
                "WHERE r.task_id=? AND s.kind='publish' AND s.state='done' AND s.output_ref IS NOT NULL "
                "ORDER BY s.ended_at DESC LIMIT 1",
                (task["id"],),
            ).fetchone()
            if step is not None and step["output_ref"]:
                if task["outlet"]:
                    lines.append(f"outlet: {task['outlet']}")
                lines.append(str(step["output_ref"])[:300])
        elif kind == "scheduled":
            lines.append(f"retry_at: {task['not_before'] or '-'}")
            lines.append("Agent 会到点自动重试，无需人工操作")
        elif kind == "failed":
            run = self._latest_run(task["id"])
            if run is not None and run["exit_reason"]:
                lines.append(f"reason: {run['exit_reason'][:300]}")
            self._register_callback(task["id"])
            keyboard = {
                "inline_keyboard": [
                    [{"text": "重试", "callback_data": callback_data("q", task["id"], "r")}]
                ]
            }
        return "\n".join(lines), keyboard

    def _latest_run(self, task_id: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM runs WHERE task_id=? ORDER BY attempt_no DESC LIMIT 1", (task_id,)
        ).fetchone()

    def _problem_step(self, run_id: str | None) -> sqlite3.Row | None:
        if not run_id:
            return None
        row = self.conn.execute(
            "SELECT * FROM steps WHERE run_id=? AND state='failed' ORDER BY idx DESC LIMIT 1",
            (run_id,),
        ).fetchone()
        if row is not None:
            return row
        return self.conn.execute(
            "SELECT * FROM steps WHERE run_id=? ORDER BY idx DESC LIMIT 1", (run_id,)
        ).fetchone()

    def _register_callback(self, task_id: str) -> None:
        with tx(self.conn):
            self.conn.execute(
                "INSERT OR REPLACE INTO tg_callbacks(short_id, task_id, created_at) VALUES(?,?,?)",
                (short_id(task_id), task_id, iso(self.clock())),
            )

    def _defer(self, row: sqlite3.Row, reason: str) -> None:
        attempts = row["attempts"] + 1
        delay = min(30 * (2 ** min(attempts, 6)), 1800)
        with tx(self.conn):
            self.conn.execute(
                "UPDATE notifications SET attempts=?, next_attempt_at=?, last_error=? WHERE id=?",
                (attempts, iso(self.clock() + timedelta(seconds=delay)), reason[:500], row["id"]),
            )


__all__ = ["TelegramNotifier"]
