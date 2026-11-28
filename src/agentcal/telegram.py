"""Telegram control plane: allow-listed commands, callbacks, rate-limited replies."""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import sqlite3
from datetime import timedelta
from pathlib import Path

import httpx

from .clock import iso
from .config import AppConfig
from .db import tx
from .fsm import Fsm, new_id

log = logging.getLogger(__name__)

CALLBACK_MAX_BYTES = 64


class TelegramError(RuntimeError):
    def __init__(self, message: str, status: int | None = None, retry_after: float | None = None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


def short_id(task_id: str) -> str:
    """8 base32 chars (40 bits) - stable, collision-safe enough for one user's task list."""
    digest = hashlib.blake2b(task_id.encode(), digest_size=5).digest()
    return base64.b32encode(digest).decode().rstrip("=")[:8]


def callback_data(card: str, task_id: str, action: str) -> str:
    data = f"{card}:{short_id(task_id)}:{action}"
    if len(data.encode()) > CALLBACK_MAX_BYTES:
        raise ValueError("callback_data exceeds 64 bytes")
    return data


class ChatRateLimiter:
    """One message per chat per interval; callers skip instead of sleeping."""

    def __init__(self, clock, min_interval_s: float = 1.0):
        self.clock = clock
        self.min_interval_s = min_interval_s
        self._last: dict[str, float] = {}

    def ok(self, chat_id) -> bool:
        now = self.clock().timestamp()
        last = self._last.get(str(chat_id), 0.0)
        if now - last < self.min_interval_s:
            return False
        self._last[str(chat_id)] = now
        return True


class TelegramClient:
    def __init__(self, client: httpx.Client, token: str, base_url: str = "https://api.telegram.org"):
        self._client = client
        self._base = f"{base_url.rstrip('/')}/bot{token}"

    def _call(self, method: str, payload: dict, timeout: float = 30.0):
        try:
            response = self._client.post(f"{self._base}/{method}", json=payload, timeout=timeout)
        except httpx.HTTPError as exc:
            raise TelegramError(f"{method}: {type(exc).__name__}") from exc
        try:
            data = response.json()
        except ValueError:
            data = {}
        if response.status_code == 429:
            retry = float(response.headers.get("Retry-After", data.get("parameters", {}).get("retry_after", 1)))
            raise TelegramError(f"{method}: 429", 429, retry)
        if response.status_code >= 400 or not data.get("ok", True):
            raise TelegramError(f"{method}: {response.status_code} {data.get('description', '')}", response.status_code)
        return data.get("result")

    def get_updates(self, offset: int, timeout_s: int = 0, limit: int = 50) -> list[dict]:
        payload = {
            "offset": offset,
            "limit": limit,
            "timeout": timeout_s,
            "allowed_updates": ["message", "callback_query"],
        }
        return self._call("getUpdates", payload, timeout=timeout_s + 15) or []

    def send_message(self, chat_id, text: str, keyboard: dict | None = None, thread_id: int | None = None) -> dict:
        payload = {"chat_id": chat_id, "text": text[:4000], "disable_web_page_preview": True}
        if keyboard:
            payload["reply_markup"] = keyboard
        if thread_id:
            payload["message_thread_id"] = thread_id
        return self._call("sendMessage", payload)

    def edit_message_text(self, chat_id, message_id: int, text: str, keyboard: dict | None = None) -> dict:
        payload = {"chat_id": chat_id, "message_id": message_id, "text": text[:4000]}
        if keyboard:
            payload["reply_markup"] = keyboard
        return self._call("editMessageText", payload)

    def answer_callback_query(self, callback_id: str, text: str = "") -> None:
        self._call("answerCallbackQuery", {"callback_query_id": callback_id, "text": text[:200]})

    def get_file(self, file_id: str) -> dict:
        return self._call("getFile", {"file_id": file_id})

    def download(self, file_path: str) -> bytes:
        url = f"{self._base.rsplit('/bot', 1)[0]}/file/bot{self._base.rsplit('/bot', 1)[1]}/{file_path}"
        response = self._client.get(url, timeout=60)
        if response.status_code >= 400:
            raise TelegramError(f"download: {response.status_code}", response.status_code)
        return response.content


class TelegramChannel:
    def __init__(self, conn: sqlite3.Connection, client: TelegramClient, cfg: AppConfig, fsm: Fsm, clock, router=None):
        self.conn = conn
        self.client = client
        self.cfg = cfg
        self.fsm = fsm
        self.clock = clock
        self.router = router
        self.campaign = None  # set by CLI when campaign planning is enabled
        self.forms = None  # set by CLI when form-outreach review is enabled
        self.prospects = None  # set by CLI when prospect-reply review is enabled
        self.voice = None  # set by CLI when whisper.cpp is configured
        self.selfheal = None  # set by CLI when the failure monitor is enabled
        self.offset = self._load_offset()

    # ------------------------------------------------------------------ public
    def poll(self, timeout_s: int = 0, limit: int = 50) -> int:
        try:
            updates = self.client.get_updates(self.offset, timeout_s=timeout_s, limit=limit)
        except TelegramError as exc:
            log.warning("telegram poll failed: %s", exc)
            return 0
        handled = 0
        for update in updates:
            try:
                self.handle_update(update)
                handled += 1
            except Exception:  # noqa: BLE001 - one bad update must not stop the loop
                log.exception("telegram update failed: %s", update.get("update_id"))
            self.offset = int(update.get("update_id", self.offset)) + 1
        if updates:
            self._save_offset()
        return handled

    def handle_update(self, update: dict) -> None:
        if "message" in update:
            self._on_message(update["message"])
        elif "callback_query" in update:
            self._on_callback(update["callback_query"])

    # ------------------------------------------------------------------ inbound
    def _on_message(self, message: dict) -> None:
        chat = message.get("chat") or {}
        user = message.get("from") or {}
        if not self._authorized(user.get("id"), chat.get("id")):
            log.warning("telegram unauthorized actor=%s chat=%s", user.get("id"), chat.get("id"))
            return
        if message.get("voice") and self.voice is not None:
            from .voice import SttUnavailable

            try:
                transcript = self.voice.transcribe_message(message)
            except SttUnavailable as exc:
                self._reply(message, f"语音处理失败：{exc}")
                return
            if transcript:
                self._create_task(message, transcript)
            else:
                self._reply(message, "没听清，请重发或直接打字")
            return

        text = (message.get("text") or "").strip()
        actor = str(user.get("id"))
        if not text.startswith("/"):
            self._maybe_selfheal_instruction(message, text, actor)
            return
        command, _, argument = text.partition(" ")
        command = command.split("@", 1)[0].lower()
        if command == "/start" or command == "/help":
            self._reply(message, "AgentCal\n/task <文本>\n/status\n/approve <id>\n/deny <id>\n/retry <id>\n/cancel <id>\n/published <id>\n/campaign [list|show|pause|resume]\n/forms [list|show|approve|skip|submitted|suppress]\n/comments [list|show <task_id>]（草稿经 /approve <task_id> 批准后发送）\n/prospects [list|show <task_id>|skip <候选id>]（外部提问发现，M1 只草稿不发送）\n/heal [list|<id> <指示>]（失败自愈：查看补丁、提交/重跑或调整方向）")
        elif command == "/status":
            self._reply(message, self._status_text())
        elif command == "/task":
            self._create_task(message, argument.strip())
        elif command in ("/approve", "/deny"):
            target = argument.strip()
            if target.startswith("req_"):
                self._reply(message, self._decide_campaign(target, command[1:], actor))
                return
            ok = self.fsm.resolve_approval(target, command[1:], actor)
            self._reply(message, "已处理" if ok else "没有待审批记录")
        elif command == "/campaign":
            self._reply(message, self._campaign_text(argument.strip()))
        elif command == "/forms":
            self._reply(message, self._forms_text(argument.strip(), actor))
        elif command == "/comments":
            self._reply(message, self._comments_text(argument.strip()))
        elif command == "/prospects":
            self._reply(message, self._prospects_text(argument.strip()))
        elif command == "/heal":
            self._reply(message, self._heal_text(argument.strip(), actor))
        elif command == "/retry":
            task_id = argument.strip()
            ok = self.fsm.retry(task_id, actor)
            self._reply(message, "已重排" if ok else "该任务当前不可重试")
        elif command == "/domains":
            self._reply(message, self._domains_text())
        elif command == "/revoke":
            host = argument.strip().lower()
            from .policy import revoke_domain

            with tx(self.conn):
                ok = revoke_domain(self.conn, host)
            self._reply(message, ("已撤销 " + host) if ok else "未找到该域名")
        elif command == "/cancel":
            ok = self.fsm.cancel(argument.strip(), actor, "telegram_cancel")
            self._reply(message, "已取消" if ok else "无法取消")
        elif command == "/published":
            ok = self.fsm.cancel(argument.strip(), actor, "manually_published")
            self._reply(message, "已记录人工发布" if ok else "无法记录")
        else:
            self._reply(message, "未知命令，/help 查看")

    def _on_callback(self, callback: dict) -> None:
        user = callback.get("from") or {}
        message = callback.get("message") or {}
        chat = message.get("chat") or {}
        if not self._authorized(user.get("id"), chat.get("id")):
            return
        try:
            self.client.answer_callback_query(callback.get("id", ""), "已受理")
        except TelegramError:
            pass
        parts = (callback.get("data") or "").split(":")
        if len(parts) != 3:
            return
        card, short, action = parts
        if card == "c":
            self._on_campaign_callback(chat, short, action, user)
            return
        if card == "f":
            self._on_form_callback(chat, short, action, user)
            return
        if card == "h":
            self._on_selfheal_callback(chat, short, action, user)
            return
        row = self.conn.execute("SELECT task_id FROM tg_callbacks WHERE short_id=?", (short,)).fetchone()
        if row is None:
            self._send(chat.get("id"), "回调已过期")
            return
        task_id = row["task_id"]
        actor = str(user.get("id"))
        if action == "a":
            self.fsm.resolve_approval(task_id, "approve", actor)
            self._send(chat.get("id"), f"已批准 {task_id}")
        elif action == "d":
            self.fsm.resolve_approval(task_id, "deny", actor)
            self._send(chat.get("id"), f"已拒绝 {task_id}")
        elif action == "r":
            ok = self.fsm.retry(task_id, actor)
            self._send(chat.get("id"), "已重排" if ok else "不可重试")
        elif action == "t":
            self._send(chat.get("id"), self._status_text())

    def _on_selfheal_callback(self, chat: dict, short: str, action: str, user: dict) -> None:
        if self.selfheal is None:
            self._send(chat.get("id"), "失败自愈未启用")
            return
        row = self.conn.execute(
            "SELECT heal_id FROM tg_selfheal_callbacks WHERE short_id=?", (short,)
        ).fetchone()
        if row is None:
            self._send(chat.get("id"), "回调已过期")
            return
        heal_id = row["heal_id"]
        ok = self.selfheal.decide(heal_id, action, f"tg:{user.get('id')}")
        labels = {"a": "已提交并安排重跑", "b": "已提交 Git", "c": "请直接回复你的指示"}
        self._send(chat.get("id"), labels.get(action, "已受理") if ok else "当前状态无法执行该操作")

    def _maybe_selfheal_instruction(self, message: dict, text: str, actor: str) -> bool:
        """A free-text reply to a pending repair card is an operator instruction."""
        if self.selfheal is None or not text:
            return False
        chat = message.get("chat") or {}
        row = self.selfheal.pending_instruction(chat.get("id"))
        if row is None:
            return False
        self.selfheal.retry_with_instruction(row["id"], text[:2000], f"tg:{actor}")
        self._reply(message, f"已收到指示，正在重新生成补丁 {row['id']}")
        return True

    def _heal_text(self, argument: str, actor: str) -> str:
        if self.selfheal is None:
            return "失败自愈未启用"
        verb, _, rest = argument.partition(" ")
        rest = rest.strip()
        if verb in ("", "list"):
            rows = self.selfheal.list_rows(10)
            if not rows:
                return "没有自愈记录"
            return "\n".join(
                f"- {row['id']} | {row['state']} | {row['target_agent']} | {row['error_class']}"
                for row in rows
            )
        heal_id = verb
        row = self.selfheal.row(heal_id)
        if row is None:
            return "没有该自愈记录"
        if rest:
            ok = self.selfheal.retry_with_instruction(heal_id, rest[:2000], f"tg:{actor}")
            return "已提交指示，正在重新诊断" if ok else "当前状态无法重做"
        return (
            f"{row['id']} | {row['state']}\n"
            f"agent: {row['target_agent']} | error: {row['error_class']}\n"
            f"诊断: {str(row['diagnosis'] or '-')[:600]}\n"
            f"失败原因: {str(row['error'] or '-')[:400]}\n"
            f"用法：/heal {heal_id} <你的指示>"
        )

    def _on_campaign_callback(self, chat: dict, short: str, action: str, user: dict) -> None:
        if self.campaign is None:
            self._send(chat.get("id"), "campaign 未启用")
            return
        row = self.conn.execute(
            "SELECT request_id FROM tg_campaign_callbacks WHERE short_id=?", (short,)
        ).fetchone()
        if row is None:
            self._send(chat.get("id"), "回调已过期")
            return
        decision = "approve" if action == "a" else "reject"
        self._send(chat.get("id"), self._decide_campaign(row["request_id"], decision, str(user.get("id"))))

    def _decide_campaign(self, request_id: str, decision: str, actor: str) -> str:
        if self.campaign is None:
            return "campaign 未启用"
        ok = self.campaign.decide_request(request_id, decision, f"tg:{actor}")
        if not ok:
            return "没有待审批的营销请求"
        return "已批准，等待 dispatch" if decision == "approve" else "已拒绝"

    def _campaign_text(self, argument: str) -> str:
        if self.campaign is None:
            return "campaign 未启用"
        verb, _, rest = argument.partition(" ")
        verb = verb.strip().lower()
        if verb in ("pause", "resume"):
            campaign_id = rest.strip()
            if not campaign_id:
                return "用法：/campaign pause <campaign_id>"
            ok = self.campaign.set_status(campaign_id, "paused" if verb == "pause" else "active", "tg")
            return "已暂停" if ok and verb == "pause" else ("已恢复" if ok else "未找到该 campaign")
        return "\n".join(self.campaign.summary_lines())

    def _forms_text(self, argument: str, actor: str) -> str:
        if self.forms is None:
            return "forms 未启用"
        verb, _, rest = argument.partition(" ")
        verb = verb.strip().lower()
        rest = rest.strip()
        if verb in ("", "list"):
            return "\n".join(self.forms.summary_lines())
        if verb == "show":
            row = self.forms.get_submission(rest)
            if row is None:
                return "未找到提案"
            return (
                f"{row['id']} | {row['state']} | {row['domain']}\n"
                f"{row.get('form_url') or ''}\n"
                f"文案：{str(row.get('copy_text') or '')[:1200]}\n"
                f"预填值：{str(row.get('values_json') or '')[:1200]}\n"
                f"Artifact: {row.get('artifact_path') or ''}"
            )
        if verb in ("approve", "skip", "submitted"):
            state = {"approve": "approved", "skip": "skipped", "submitted": "submitted"}[verb]
            ok = self.forms.mark(rest, state, f"tg:{actor}")
            return "已记录" if ok else "没有匹配的待处理提案"
        if verb == "suppress":
            if not rest:
                return "用法：/forms suppress <domain>"
            self.forms.suppress(rest, "telegram")
            return "已加入抑制名单 " + rest
        return "用法：/forms [list|show <id>|approve <id>|skip <id>|submitted <id>|suppress <domain>]"

    def _comments_text(self, argument: str) -> str:
        verb, _, rest = argument.partition(" ")
        verb, rest = verb.strip().lower(), rest.strip()
        if verb in ("", "list"):
            rows = self.conn.execute(
                "SELECT id, title, state FROM tasks WHERE agent='comment-reply' "
                "AND state NOT IN ('success','failed','canceled') ORDER BY updated_at DESC LIMIT 8"
            ).fetchall()
            if not rows:
                return "没有评论回复任务"
            return "\n".join(
                f"- {row['id']} | {row['state']} | {str(row['title'] or '')[:60]}" for row in rows
            )
        if verb == "show":
            if not rest:
                return "用法：/comments show <task_id>"
            name = re.sub(r"[^A-Za-z0-9_.-]", "_", rest)[:100]
            path = (
                Path(self.cfg.core.artifacts_dir)
                / "comment-reply"
                / name
                / "drafts.json"
            )
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return "没有草稿（可能还没到审批步骤）"
            drafts = payload.get("drafts") or []
            lines = [f"评论回复草稿 {rest}（{len(drafts)} 条）"]
            for idx, item in enumerate(drafts[:8], 1):
                lines.append(
                    f"{idx}. [{item.get('platform') or '?'}] "
                    f"{item.get('author') or item.get('id') or ''}\n"
                    f"   评论：{str(item.get('text') or '')[:100]}\n"
                    f"   回复：{str(item.get('reply') or '')[:200]}"
                )
            lines.append("审阅后用 /approve <task_id> 批准发送（约 90 秒内自动重跑）")
            return "\n".join(lines)
        return "用法：/comments [list|show <task_id>]"

    def _prospects_text(self, argument: str) -> str:
        verb, _, rest = argument.partition(" ")
        verb, rest = verb.strip().lower(), rest.strip()
        if verb in ("", "list"):
            rows = self.conn.execute(
                "SELECT id, title, state FROM tasks WHERE agent='prospect-reply' "
                "AND state NOT IN ('success','failed','canceled') ORDER BY updated_at DESC LIMIT 8"
            ).fetchall()
            if not rows:
                return "没有外部提问发现任务"
            return "\n".join(
                f"- {row['id']} | {row['state']} | {str(row['title'] or '')[:60]}" for row in rows
            )
        if verb == "show":
            if not rest:
                return "用法：/prospects show <task_id>"
            name = re.sub(r"[^A-Za-z0-9_.-]", "_", rest)[:100]
            path = (
                Path(self.cfg.core.artifacts_dir)
                / "prospect-reply"
                / name
                / "drafts.json"
            )
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return "没有草稿（可能还没到审批步骤）"
            drafts = payload.get("drafts") or []
            lines = [f"外部提问回复草稿 {rest}（{len(drafts)} 条，M1 不发送）"]
            for idx, item in enumerate(drafts[:8], 1):
                lines.append(
                    f"{idx}. [{item.get('domain') or '?'}] {str(item.get('title') or '')[:80]}\n"
                    f"   {str(item.get('url') or '')[:120]}\n"
                    f"   回复：{str(item.get('reply') or '')[:250]}"
                )
            lines.append("审阅后用 /approve <task_id> 批准（约 90 秒内自动重跑）")
            return "\n".join(lines)
        if verb == "skip":
            if not rest or self.prospects is None:
                return "用法：/prospects skip <候选id>"
            return "已跳过" if self.prospects.suppress(rest) else "没有匹配候选"
        return "用法：/prospects [list|show <task_id>|skip <候选id>]"

    def _on_form_callback(self, chat: dict, short: str, action: str, user: dict) -> None:
        if self.forms is None:
            self._send(chat.get("id"), "forms 未启用")
            return
        row = self.conn.execute(
            "SELECT submission_id FROM tg_form_callbacks WHERE short_id=?", (short,)
        ).fetchone()
        if row is None:
            self._send(chat.get("id"), "回调已过期")
            return
        states = {"a": "approved", "s": "skipped", "d": "submitted"}
        state = states.get(action)
        if state is None:
            return
        ok = self.forms.mark(row["submission_id"], state, f"tg:{user.get('id')}")
        labels = {
            "a": "已批准（仍需你本人到表单页提交）",
            "s": "已跳过",
            "d": "已记录人工提交",
        }
        self._send(chat.get("id"), labels[action] if ok else "该提案已处理")

    # ------------------------------------------------------------------ outbound
    def _create_task(self, message: dict, text: str) -> None:
        if not text:
            self._reply(message, "用法：/task 描述你想做的事")
            return
        agent = None
        if self.router is not None:
            classification = self.router.classify(text, self.clock())
            if not classification.is_task:
                self._reply(message, "这看起来不像需要执行的任务")
                return
            agent = classification.agent
        agent = agent or (self.cfg.core.default_agent or None)
        if not agent:
            self._reply(message, "未配置 agent：设置 core.default_agent 或启用 LLM 路由")
            return
        chat = message.get("chat") or {}
        now_s = iso(self.clock())
        idem = f"tg:{chat.get('id')}:{message.get('message_id')}"
        parsed = {
            "title": text[:1024],
            "agent": agent,
            "outlets": None,
            "prompt": text,
            "due_at": now_s,
            "calendar_id": None,
            "event_id": None,
        }
        with tx(self.conn):
            cur = self.conn.execute(
                """INSERT OR IGNORE INTO commands(
                     id, idem_key, source, actor_id, raw_ref, parsed_json,
                     signature_ok, policy_verdict, received_at, applied_at)
                   VALUES(?,?,?,?,?,?,1,'allow',?,NULL)""",
                (
                    new_id("cmd"),
                    idem,
                    "telegram",
                    str((message.get("from") or {}).get("id", "")),
                    str(message.get("message_id", "")),
                    json.dumps(parsed, ensure_ascii=False),
                    now_s,
                ),
            )
        self._reply(message, "已受理" if cur.rowcount else "重复消息，已忽略")

    def _domains_text(self) -> str:
        from .policy import trusted_domains

        from .agents.outlets import outlet_domains

        lines = ["\u5df2\u4fe1\u4efb\uff08\u6c38\u4e45\uff09\uff1a" + (", ".join(trusted_domains(self.conn)) or "\u65e0")]
        for name, spec in self.cfg.agents.items():
            lines.append("- " + name + ": " + (", ".join(spec.domains) or "\u65e0"))
        for name, spec in self.cfg.outlets.items():
            lines.append("- outlet " + name + ": " + (", ".join(outlet_domains(name, spec)) or "\u65e0"))
        return chr(10).join(lines)

    def _status_text(self) -> str:
        rows = self.conn.execute("SELECT state, COUNT(*) AS n FROM tasks GROUP BY state").fetchall()
        counts = ", ".join(f"{row['state']}={row['n']}" for row in rows) or "无任务"
        pending = self.conn.execute(
            "SELECT task_id, reason FROM approvals WHERE decision IS NULL LIMIT 5"
        ).fetchall()
        lines = [counts]
        for row in pending:
            lines.append(f"待审批 {row['task_id']} ({row['reason']})")
        return "\n".join(lines)

    def _reply(self, message: dict, text: str) -> None:
        chat = message.get("chat") or {}
        self._send(chat.get("id"), text, message.get("message_thread_id"))

    def _send(self, chat_id, text: str, thread_id=None) -> None:
        try:
            self.client.send_message(chat_id, text, thread_id=thread_id)
        except TelegramError as exc:
            log.warning("telegram send failed: %s", exc)

    # ------------------------------------------------------------------ helpers
    def _authorized(self, user_id, chat_id) -> bool:
        users = {str(u) for u in self.cfg.policy.allowed_users}
        chats = {str(c) for c in self.cfg.policy.allowed_chats}
        if not users or not chats:
            return False
        return str(user_id) in users and str(chat_id) in chats

    def _load_offset(self) -> int:
        row = self.conn.execute("SELECT offset FROM tg_state WHERE kind='updates'").fetchone()
        return row["offset"] if row else 0

    def _save_offset(self) -> None:
        with tx(self.conn):
            self.conn.execute(
                "INSERT INTO tg_state(kind, offset) VALUES('updates', ?) "
                "ON CONFLICT(kind) DO UPDATE SET offset=excluded.offset",
                (self.offset,),
            )
