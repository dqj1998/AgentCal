import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

import httpx

from agentcal.forms import FormStore
from agentcal.fsm import Fsm
from agentcal.notifier import TelegramNotifier
from agentcal.telegram import TelegramChannel, TelegramClient, short_id

from tests.helpers import FakeClock, make_env
from tests.test_telegram import FakeAPI


class FormTelegramTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.cfg, self.conn = make_env(self.dir)
        self.cfg = replace(
            self.cfg,
            policy=replace(self.cfg.policy, allowed_users=("42",), allowed_chats=("-100",)),
        )
        self.api = FakeAPI()
        self.client = TelegramClient(httpx.Client(transport=httpx.MockTransport(self.api)), "token")
        self.clock = FakeClock()
        self.fsm = Fsm(self.conn, self.cfg, self.clock)
        self.channel = TelegramChannel(self.conn, self.client, self.cfg, self.fsm, self.clock)
        self.store = FormStore(self.cfg.core.db_path)
        self.channel.forms = self.store
        self.submission_id = self._proposal()

    def _proposal(self):
        site_ids = self.store.upsert_sites(
            [
                {
                    "domain": "a.example",
                    "form_url": "https://a.example/contact",
                    "page_url": "https://a.example/contact",
                    "method": "post",
                    "fields": [
                        {"name": "email", "type": "email", "tag": "input", "placeholder": ""},
                        {"name": "message", "type": "text", "tag": "textarea", "placeholder": ""},
                    ],
                    "title": "Contact",
                    "status": "open",
                    "note": "",
                }
            ]
        )
        return self.store.add_submission(
            site_id=site_ids[0],
            domain="a.example",
            task_id="tsk_1",
            copy_hash="hash1",
            copy_text="Hello from AgentCal",
            values={"email": "me@example.com", "message": "Hello from AgentCal"},
            artifact_path="/tmp/plan.json",
        )

    def _message(self, text):
        return {
            "update_id": 7,
            "message": {
                "message_id": 7,
                "chat": {"id": -100},
                "from": {"id": 42},
                "text": text,
            },
        }

    def _callback(self, action, user=42):
        return {
            "update_id": 8,
            "callback_query": {
                "id": "cb1",
                "from": {"id": user},
                "message": {"chat": {"id": -100}},
                "data": f"f:{short_id(self.submission_id)}:{action}",
            },
        }

    # ------------------------------------------------------------------ notifier
    def test_pending_review_is_notified_once(self):
        pending = self.store.pending_review()
        self.assertEqual([row["id"] for row in pending], [self.submission_id])
        notifier = TelegramNotifier(self.conn, self.client, self.cfg, self.clock)
        sent = notifier.forms_summary(pending)
        self.assertEqual(sent, [self.submission_id])
        self.store.mark_notified(sent)
        self.assertEqual(self.store.pending_review(), [])
        row = self.conn.execute(
            "SELECT submission_id FROM tg_form_callbacks WHERE short_id=?",
            (short_id(self.submission_id),),
        ).fetchone()
        self.assertEqual(row["submission_id"], self.submission_id)
        card = next(payload for name, payload in self.api.calls if name == "sendMessage")
        self.assertIn("Hello from AgentCal", card["text"])
        self.assertIn("inline_keyboard", card["reply_markup"])

    # ------------------------------------------------------------------- channel
    def test_forms_command_lists_the_proposal(self):
        self.api.updates = [self._message("/forms")]
        self.assertEqual(self.channel.poll(), 1)
        card = next(payload for name, payload in self.api.calls if name == "sendMessage")
        self.assertIn(self.submission_id, card["text"])

    def test_forms_show_includes_copy_and_values(self):
        self.api.updates = [self._message(f"/forms show {self.submission_id}")]
        self.channel.poll()
        card = next(payload for name, payload in self.api.calls if name == "sendMessage")
        self.assertIn("Hello from AgentCal", card["text"])
        self.assertIn("a.example/contact", card["text"])

    def test_callback_records_human_submission_not_auto_send(self):
        self.conn.execute(
            "INSERT INTO tg_form_callbacks(short_id, submission_id, created_at) VALUES(?,?,?)",
            (short_id(self.submission_id), self.submission_id, "2026-01-01T09:00:00Z"),
        )
        self.api.updates = [self._callback("d")]
        self.channel.poll()
        row = self.store.get_submission(self.submission_id)
        self.assertEqual(row["state"], "submitted")
        self.assertIsNotNone(row["submitted_at"])

    def test_callback_skip_marks_skipped(self):
        self.conn.execute(
            "INSERT INTO tg_form_callbacks(short_id, submission_id, created_at) VALUES(?,?,?)",
            (short_id(self.submission_id), self.submission_id, "2026-01-01T09:00:00Z"),
        )
        self.api.updates = [self._callback("s")]
        self.channel.poll()
        self.assertEqual(self.store.get_submission(self.submission_id)["state"], "skipped")

    def test_supervisor_sends_the_review_card_once(self):
        from agentcal.supervisor import Supervisor

        notifier = TelegramNotifier(self.conn, self.client, self.cfg, self.clock)
        supervisor = Supervisor(
            self.conn, self.cfg, None, None, None, None, None, notifier, self.clock,
            forms=self.store,
        )
        self.assertEqual(supervisor._forms_tick(), {"pending": 1, "notified": 1})
        self.assertEqual(supervisor._forms_tick(), {"pending": 0, "notified": 0})

    def test_supervisor_runs_collection_when_enabled(self):
        from dataclasses import replace
        from unittest.mock import patch

        from agentcal.supervisor import Supervisor

        cfg = replace(self.cfg, collect=replace(self.cfg.collect, enabled=True))
        supervisor = Supervisor(
            self.conn, cfg, None, None, None, None, None, None, self.clock, forms=self.store
        )
        with patch(
            "agentcal.candidates.collect_candidates",
            return_value={"sources": {"seeds": 1}},
        ) as collect:
            report = supervisor._forms_tick()
        self.assertEqual(report["collect"], {"sources": {"seeds": 1}})
        self.assertEqual(collect.call_count, 1)

    def test_forms_allow_command_keeps_the_connection_open(self):
        import types

        from agentcal.cli import cmd_forms
        from agentcal.policy import trusted_domains

        config_path = self.dir / "allow.toml"
        config_path.write_text(
            f'[core]\ndb_path = "{self.cfg.core.db_path}"\n', encoding="utf-8"
        )
        args = types.SimpleNamespace(
            config=str(config_path),
            forms_command="allow",
            domain="candidate.example",
            force=False,
        )
        self.assertEqual(cmd_forms(args), 0)
        self.assertIn("candidate.example", trusted_domains(self.conn))

    def test_cli_runtime_wires_the_real_db_path(self):
        import os
        import types
        from unittest.mock import patch

        from agentcal.cli import _runtime

        config_path = self.dir / "runtime.toml"
        config_path.write_text(
            '[core]\n'
            f'db_path = "{self.cfg.core.db_path}"\n'
            f'artifacts_dir = "{self.dir}/art"\n'
            'owner_email = "me@example.com"\n'
            'calendar_enabled = false\n'
            '[policy]\n'
            'allowed_users = ["42"]\n'
            'allowed_chats = ["-100"]\n',
            encoding="utf-8",
        )
        args = types.SimpleNamespace(
            config=str(config_path), llm=False, offline=True, local=True, poll_timeout=0
        )
        with patch.dict(
            os.environ,
            {
                "AGENTCAL_VAULT_HEX": "11" * 32,
                "AGENTCAL_HMAC_HEX": "22" * 32,
                "AGENTCAL_TELEGRAM_TOKEN": "fake-token",
            },
        ):
            cfg, _conn, _fsm, supervisor, channel, _tg = _runtime(
                args, offline=True, local=True
            )
        self.assertEqual(supervisor.forms.db_path, cfg.core.db_path)
        self.assertEqual(channel.forms.db_path, cfg.core.db_path)
        pending = [row["id"] for row in supervisor.forms.pending_review()]
        self.assertEqual(pending, [self.submission_id])

    def test_unauthorized_callback_is_ignored(self):
        self.conn.execute(
            "INSERT INTO tg_form_callbacks(short_id, submission_id, created_at) VALUES(?,?,?)",
            (short_id(self.submission_id), self.submission_id, "2026-01-01T09:00:00Z"),
        )
        self.api.updates = [self._callback("d", user=99)]
        self.channel.poll()
        self.assertEqual(self.store.get_submission(self.submission_id)["state"], "proposed")
        self.assertNotIn("answerCallbackQuery", self.api.methods())
