import json
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import httpx

from agentcal.campaign import (
    CampaignService,
    build_plan,
    load_playbook,
    load_product,
    product_playbook_id,
)
from agentcal.clock import UTC
from agentcal.config import CampaignConfig
from agentcal.executor import Executor
from agentcal.fsm import Fsm
from agentcal.notifier import TelegramNotifier
from agentcal.poller import CalendarPoller
from agentcal.projector import CalendarProjector
from agentcal.runner.protocol import Agent, AgentError, Step
from agentcal.runner.rpc import LocalRunner
from agentcal.scheduler import Scheduler
from agentcal.supervisor import Supervisor
from agentcal.telegram import TelegramChannel, TelegramClient, short_id
from agentcal.vault import Vault

from tests.helpers import (
    SECRET,
    FakeCalendar,
    FakeClock,
    description,
    insert_task,
    make_env,
    make_event,
    sign,
    VAULT_KEY,
)

REPO = Path(__file__).resolve().parent.parent
PRODUCTS = REPO / "config" / "products"
PLAYBOOKS = REPO / "config" / "playbooks"


class StubMarketing(Agent):
    name = "marketing"

    def steps(self, task):
        return [Step("publish", "stub")]

    def perform(self, step, ctx):
        return "https://example.com/published"


class FakeAPI:
    def __init__(self):
        self.calls = []
        self.updates = []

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

    def methods(self):
        return [name for name, _ in self.calls]


def make_cfg(tmp: Path):
    cfg, conn = make_env(tmp)
    cfg = replace(
        cfg,
        campaign=replace(
            CampaignConfig(),
            products_dir=str(PRODUCTS),
            playbooks_dir=str(PLAYBOOKS),
        ),
    )
    return cfg, conn


class CampaignTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.cfg, self.conn = make_cfg(self.dir)
        self.clock = FakeClock(datetime.now(UTC) + timedelta(hours=2))
        self.fsm = Fsm(self.conn, self.cfg, self.clock)
        self.vault = Vault(VAULT_KEY)
        self.service = CampaignService(self.conn, self.cfg, self.clock)

    def _supervisor(self):
        runner = LocalRunner(
            {"campaign": _campaign_agent(), "marketing": StubMarketing()}
        )
        scheduler = Scheduler(self.conn, self.cfg, self.fsm, self.clock, self.vault)
        executor = Executor(
            self.conn, self.cfg, self.fsm, self.clock, runner=runner, vault=self.vault
        )
        projector = CalendarProjector(self.conn, FakeCalendar(self.clock), self.cfg, self.clock)
        return Supervisor(
            self.conn,
            self.cfg,
            self.fsm,
            scheduler,
            executor,
            projector,
            clock=self.clock,
            campaign=self.service,
        )

    def _plan_task(self, task_id="tsk_camp", horizon_days=14):
        return insert_task(
            self.conn,
            self.cfg,
            task_id=task_id,
            agent="campaign",
            intent={"campaign": "spotrecall", "beat": "plan", "horizon_days": horizon_days},
        )

    def test_build_plan_uses_playbook_channels(self):
        product = load_product(PRODUCTS, "spotrecall")
        playbook = load_playbook(PLAYBOOKS, product_playbook_id(product))
        plan = build_plan(
            product,
            playbook,
            beat="plan",
            horizon_days=14,
            now=datetime(2026, 1, 1, 9, 0, 0, tzinfo=UTC),
        )
        self.assertEqual(plan["schema_version"], 1)
        self.assertEqual(plan["product_id"], "spotrecall")
        self.assertTrue(plan["items"])
        outlets = {pub["outlet"] for item in plan["items"] for pub in item["publish"]}
        self.assertTrue(outlets)
        self.assertTrue(outlets <= {"medium", "telegraph", "x", "linkedin", "devto"})

    def test_plan_reaches_dispatched_then_published_request(self):
        self._plan_task()
        supervisor = self._supervisor()

        first = supervisor.tick_once()
        self.assertEqual(first.applied, 0)
        self.assertEqual(first.executed, 1)
        self.assertEqual(first.campaign["ingested"]["plans"], 1)
        self.assertGreater(first.campaign["dispatched"], 0)
        self.assertEqual(first.campaign["applied"], 1)

        states = {
            row["state"]
            for row in self.conn.execute("SELECT state FROM publish_requests").fetchall()
        }
        self.assertIn("dispatched", states)
        self.assertIn("proposed", states)

        second = supervisor.tick_once()
        self.assertEqual(second.executed, 1)
        self.assertGreater(second.campaign["synced"], 0)

        published = self.conn.execute(
            "SELECT * FROM publish_requests WHERE state='published'"
        ).fetchall()
        self.assertTrue(published)
        self.assertEqual(published[0]["result_url"], "https://example.com/published")
        self.assertEqual(
            self.conn.execute(
                "SELECT state FROM campaign_items WHERE id=?", (published[0]["item_id"],)
            ).fetchone()["state"],
            "published",
        )

    def test_decide_request_is_approve_once(self):
        self._plan_task()
        self._supervisor().tick_once()
        row = self.conn.execute(
            "SELECT id FROM publish_requests WHERE state='proposed' LIMIT 1"
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertTrue(self.service.decide_request(row["id"], "approve", "test"))
        self.assertFalse(self.service.decide_request(row["id"], "approve", "test"))
        state = self.conn.execute(
            "SELECT state FROM publish_requests WHERE id=?", (row["id"],)
        ).fetchone()["state"]
        self.assertEqual(state, "approved")

    def test_pending_requests_are_notified_once(self):
        self._plan_task()
        self._supervisor().tick_once()
        pending = self.service.pending_requests()
        self.assertTrue(pending)
        self.service.mark_notified([row["id"] for row in pending])
        self.assertEqual(self.service.pending_requests(), [])

    def test_scheduler_passes_campaign_fields_into_intent(self):
        parsed = {
            "title": "SpotRecall — Long form",
            "agent": "marketing",
            "outlets": ["medium"],
            "prompt": "write the article",
            "due_at": "2026-01-01T08:00:00Z",
            "canonical_url": "https://telegraph.example/post",
            "source_refs": ["config/products/spotrecall.claims.md"],
            "local_media": ["artifacts/marketing/spotrecall/media/cover.png"],
            "campaign_request_id": "req_abc",
            "campaign_id": "cmp_abc",
            "product_id": "spotrecall",
        }
        self.conn.execute(
            """INSERT INTO commands(id, idem_key, source, actor_id, raw_ref, parsed_json,
                 signature_ok, policy_verdict, received_at, applied_at)
               VALUES(?,?,?,?,?,?,?,?,?,NULL)""",
            ("cmd_1", "campaign:req_abc", "campaign", "campaign", "req_abc",
             json.dumps(parsed), 1, "allow", "2026-01-01T09:00:00Z"),
        )
        scheduler = Scheduler(self.conn, self.cfg, self.fsm, self.clock, self.vault)
        self.assertEqual(scheduler.apply_commands(), 1)
        task = self.conn.execute("SELECT * FROM tasks").fetchone()
        intent = self.vault.open(task["intent_enc"])
        self.assertEqual(intent["canonical_url"], "https://telegraph.example/post")
        self.assertEqual(intent["campaign_request_id"], "req_abc")
        self.assertEqual(intent["local_media"], ["artifacts/marketing/spotrecall/media/cover.png"])
        self.assertEqual(task["outlet"], "medium")

    def test_campaign_agent_requires_product(self):
        agent = _campaign_agent()
        with self.assertRaises(AgentError):
            agent.steps({"intent": {}})

    def test_telegram_callback_approves_campaign_request(self):
        self._plan_task()
        self._supervisor().tick_once()
        row = self.conn.execute(
            "SELECT id FROM publish_requests WHERE state='proposed' LIMIT 1"
        ).fetchone()
        self.assertIsNotNone(row)
        cfg = replace(
            self.cfg,
            policy=replace(self.cfg.policy, allowed_users=("42",), allowed_chats=("-100",)),
        )
        api = FakeAPI()
        client = TelegramClient(httpx.Client(transport=httpx.MockTransport(api)), "token")
        channel = TelegramChannel(self.conn, client, cfg, self.fsm, self.clock)
        channel.campaign = self.service
        self.conn.execute(
            "INSERT INTO tg_campaign_callbacks(short_id, request_id, created_at) VALUES(?,?,?)",
            (short_id(row["id"]), row["id"], "2026-01-01T09:00:00Z"),
        )
        api.updates = [
            {
                "update_id": 21,
                "callback_query": {
                    "id": "cb1",
                    "from": {"id": 42},
                    "message": {"chat": {"id": -100}},
                    "data": f"c:{short_id(row['id'])}:a",
                },
            }
        ]
        channel.poll()
        self.assertEqual(
            self.conn.execute(
                "SELECT state FROM publish_requests WHERE id=?", (row["id"],)
            ).fetchone()["state"],
            "approved",
        )
        self.assertIn("sendMessage", api.methods())

    def test_calendar_envelope_carries_campaign_plan_fields(self):
        cal = FakeCalendar(self.clock)
        signed = sign(
            SECRET,
            {
                "v": 1,
                "tid": "tsk_c1",
                "nonce": "n1",
                "exp": "2026-12-01T00:00:00Z",
                "agent": "campaign",
                "product_id": "spotrecall",
                "beat": "plan",
                "horizon_days": 14,
            },
        )
        cal.add(make_event(desc=description("plan spotrecall", env=signed)))
        poller = CalendarPoller(self.conn, cal, self.cfg, SECRET, self.fsm, self.clock)
        stats = poller.tick()
        self.assertEqual(stats.created, 1)
        parsed = json.loads(
            self.conn.execute("SELECT parsed_json FROM commands").fetchone()["parsed_json"]
        )
        self.assertEqual(parsed["product_id"], "spotrecall")
        self.assertEqual(parsed["beat"], "plan")
        Scheduler(self.conn, self.cfg, self.fsm, self.clock, self.vault).apply_commands()
        task = self.conn.execute("SELECT intent_enc FROM tasks").fetchone()
        intent = self.vault.open(task["intent_enc"])
        self.assertEqual(intent["product_id"], "spotrecall")
        self.assertEqual(intent["horizon_days"], 14)

    def test_notifier_summary_registers_callback(self):
        self._plan_task()
        self._supervisor().tick_once()
        pending = self.service.pending_requests()
        self.assertTrue(pending)
        cfg = replace(
            self.cfg,
            policy=replace(self.cfg.policy, allowed_users=("42",), allowed_chats=("-100",)),
        )
        api = FakeAPI()
        client = TelegramClient(httpx.Client(transport=httpx.MockTransport(api)), "token")
        notifier = TelegramNotifier(self.conn, client, cfg, self.clock)
        sent = notifier.campaign_summary(pending)
        self.assertEqual(sent, [row["id"] for row in pending])
        self.assertIn("sendMessage", api.methods())
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM tg_campaign_callbacks").fetchone()[0],
            len(pending),
        )


def _campaign_agent():
    from agentcal.agents import build_agent

    return build_agent("campaign", {})


if __name__ == "__main__":
    unittest.main()
