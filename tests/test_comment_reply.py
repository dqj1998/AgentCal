import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlparse

import httpx

from agentcal.config import load
from agentcal.telegram import TelegramChannel, TelegramClient
from agentcal.fsm import Fsm
from agentcal.executor import Executor
from agentcal.agents.comment_reply import CommentReplyAgent
from agentcal.notifier import TelegramNotifier
from agentcal.runner.protocol import AgentError
from agentcal.clock import utcnow

from tests.helpers import FakeClock, insert_task, make_env


MEDIUM = {
    "url": "https://medium.com/me/stories",
    "host": "medium.com",
    "expand_selector": 'button[aria-label="responses"]',
    "comment_selector": "[data-testid='response']",
    "author_selector": ".author",
    "text_selector": "p",
    "reply_selector": "button[aria-label*='Respond']",
    "input_selector": "textarea",
    "submit_selector": "button[type='submit']",
}
BLOGGER = {
    "url": "https://www.blogger.com/blog/posts/123",
    "host": "blogger.com",
    "comment_selector": ".comment",
    "author_selector": ".author",
    "text_selector": ".body",
    "reply_selector": "a.reply",
    "input_selector": "textarea",
    "submit_selector": "button[type='submit']",
}


class FakePage:
    def __init__(self, evaluate_result=None):
        self.calls = []
        self.evaluate_result = evaluate_result

    def wait_for(self, selector, timeout_ms):
        self.calls.append(("wait", selector))

    def evaluate(self, script):
        self.calls.append(("evaluate", script))
        return self.evaluate_result

    def click(self, selector):
        self.calls.append(("click", selector))


class FakeSession:
    def __init__(self, evaluate_result=None):
        self.page = FakePage(evaluate_result)
        self.calls = []

    def goto(self, url):
        self.calls.append(("goto", url))

    def focus(self, selector):
        self.calls.append(("focus", selector))

    def insert_text(self, text):
        self.calls.append(("insert", text))

    def close(self):
        self.calls.append(("close",))


class FakeWriter:
    def __init__(self, text="Thanks for reading — happy to clarify."):
        self.text = text
        self.calls = []

    def reply(self, **kwargs):
        self.calls.append(kwargs)
        return {"text": self.text, "model": "fake"}


class CommentReplyTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.cfg, self.conn = make_env(self.dir)
        self.sessions = []
        self.writer = FakeWriter()

    def _settings(self, platforms=None, allowed=None, **overrides):
        settings = {
            "artifacts_dir": str(self.dir / "artifacts"),
            "db_path": self.cfg.core.db_path,
            "allowed_domains": allowed or ["medium.com", "blogger.com"],
            "copywrite": {},
            "browser": {"mode": "cdp", "cdp_endpoint": "http://127.0.0.1:9222", "profile_dir": "profiles/main"},
            "comment_reply": {
                "platforms": platforms if platforms is not None else {"medium": MEDIUM},
                "max_per_platform": 5,
                "max_replies": 10,
                "reply_max_chars": 500,
                "language": "en",
                "auto_approve": False,
            },
        }
        settings.update(overrides)
        return settings

    def _agent(self, settings, evaluate_result=None):
        def factory(_spec):
            session = FakeSession(evaluate_result)
            self.sessions.append(session)
            return session

        return CommentReplyAgent(settings, session_factory=factory, writer=self.writer)

    def _step(self, kind, target=None):
        from agentcal.runner.protocol import Step

        return Step(kind, target)

    def _ctx(self, settings, task=None):
        return {"settings": settings, "task": task or {"id": "tsk_comments", "prompt": "Reply to readers"}}

    # ------------------------------------------------------------------ config
    def test_config_parses_platforms_and_keeps_approval_default(self):
        path = self.dir / "agentcal.toml"
        path.write_text(
            """
[comment-reply]
max_per_platform = 3
max_replies = 4
auto_approve = false

[comment-reply.platforms.medium]
url = "https://medium.com/me/stories"
comment_selector = "[data-testid='response']"
""",
            encoding="utf-8",
        )
        cfg = load(path)
        self.assertEqual(cfg.comment_reply.max_per_platform, 3)
        self.assertEqual(cfg.comment_reply.max_replies, 4)
        self.assertFalse(cfg.comment_reply.auto_approve)
        self.assertEqual(
            cfg.comment_reply.platforms["medium"]["comment_selector"],
            "[data-testid='response']",
        )

    # ------------------------------------------------------------------- steps
    def test_steps_are_collect_draft_gate_publish_per_platform(self):
        settings = self._settings({"medium": MEDIUM, "blogger": BLOGGER})
        steps = CommentReplyAgent(settings).steps({})
        self.assertEqual(
            [(s.kind, s.target) for s in steps],
            [
                ("collect", "medium"), ("collect", "blogger"),
                ("draft", None), ("gate", None),
                ("publish", "medium"), ("publish", "blogger"),
            ],
        )

    # ----------------------------------------------------------------- collect
    def test_collect_writes_artifact_and_replays_without_rescraping(self):
        settings = self._settings()
        agent = self._agent(
            settings,
            evaluate_result=[
                {"id": "c1", "author": "Ann", "text": "Nice article", "url": "https://medium.com/@x/a"},
                {"id": "c2", "author": "Bob", "text": "What about tests?", "url": "https://medium.com/@x/a"},
            ],
        )
        task = {"id": "tsk_comments"}
        first = agent.perform(self._step("collect", "medium"), self._ctx(settings, task))
        payload = json.loads(Path(first).read_text())
        self.assertEqual([c["key"] for c in payload["comments"]], ["medium:c1", "medium:c2"])
        calls = self.sessions[0].page.calls
        self.assertTrue(any("responses" in call[1] for call in calls if call[0] == "evaluate"))
        self.assertTrue(any("data-testid" in call[1] for call in calls if call[0] == "evaluate"))
        second = agent.perform(self._step("collect", "medium"), self._ctx(settings, task))
        self.assertEqual(first, second)
        self.assertEqual(len(self.sessions), 1)  # no new browser session on replay

    def test_each_platform_keeps_its_own_comments_artifact(self):
        settings = self._settings({"medium": MEDIUM, "blogger": BLOGGER})
        results = {
            "medium.com": [{"id": "m1", "author": "Ann", "text": "Medium comment"}],
            "www.blogger.com": [{"id": "b1", "author": "Bob", "text": "Blogger comment"}],
        }

        def factory(spec):
            session = FakeSession(results.get(urlparse(spec["url"]).hostname))
            self.sessions.append(session)
            return session

        agent = CommentReplyAgent(settings, session_factory=factory, writer=self.writer)
        task = {"id": "tsk_comments"}
        for platform in ("medium", "blogger"):
            agent.perform(self._step("collect", platform), self._ctx(settings, task))
        self.assertEqual(
            sorted(c["platform"] for c in agent._all_comments(settings, task)),
            ["blogger", "medium"],
        )

    def test_collect_rejects_platform_outside_allowlist(self):
        settings = self._settings(allowed=["example.com"])
        agent = self._agent(settings, evaluate_result=[])
        with self.assertRaises(AgentError) as ctx:
            agent.perform(self._step("collect", "medium"), self._ctx(settings))
        self.assertEqual(ctx.exception.error_class, "policy")
        self.assertIn("domain_not_allowed", str(ctx.exception))

    # ------------------------------------------------------------------- draft
    def test_draft_uses_writer_writes_review_and_is_idempotent(self):
        settings = self._settings()
        agent = self._agent(settings)
        task = {"id": "tsk_comments"}
        comments = agent._path(settings, task, "comments-medium.json")
        agent._write_json(
            comments,
            {"comments": [{"key": "medium:c1", "platform": "medium", "id": "c1", "text": "Can you explain X?", "url": "https://medium.com/a"}]},
        )
        path = agent.perform(self._step("draft"), self._ctx(settings, task))
        drafts = json.loads(Path(path).read_text())["drafts"]
        self.assertEqual(drafts[0]["reply"], self.writer.text)
        self.assertEqual(drafts[0]["status"], "proposed")
        self.assertEqual(len(self.writer.calls), 1)
        self.assertIn(self.writer.text, agent._path(settings, task, "review.md").read_text())
        calls = len(self.writer.calls)
        agent.perform(self._step("draft"), self._ctx(settings, task))
        self.assertEqual(len(self.writer.calls), calls)  # replay reuses the artifact

    def test_draft_without_comments_asks_human_instead_of_silently_succeeding(self):
        settings = self._settings()
        agent = self._agent(settings)
        with self.assertRaises(AgentError) as ctx:
            agent.perform(self._step("draft"), self._ctx(settings))
        self.assertEqual(ctx.exception.error_class, "human_required")
        self.assertIn("check_selectors_and_article_urls", str(ctx.exception))

    # -------------------------------------------------------------------- gate
    def test_gate_blocks_until_approval_then_passes(self):
        settings = self._settings()
        agent = self._agent(settings)
        task = {"id": "tsk_comments"}
        agent._write_json(agent._path(settings, task, "drafts.json"), {"drafts": [{"key": "medium:c1"}]})
        with self.assertRaises(AgentError) as ctx:
            agent.perform(self._step("gate"), self._ctx(settings, task))
        self.assertEqual(ctx.exception.error_class, "human_required")
        self.assertIn("comment_reply_review:", str(ctx.exception))
        self.conn.execute(
            "INSERT INTO approvals(id, task_id, reason, requested_at, expires_at, decision, decided_at) "
            "VALUES('ap_test', ?, 'comment_reply_review:x', '2026-01-01T09:00:00Z', "
            "'2026-01-02T09:00:00Z', 'approve', '2026-01-01T09:30:00Z')",
            (task["id"],),
        )
        self.assertEqual(agent.perform(self._step("gate"), self._ctx(settings, task)), "approved")

    def test_auto_approve_explicit_opt_in_skips_the_gate(self):
        settings = self._settings()
        settings["comment_reply"]["auto_approve"] = True
        agent = self._agent(settings)
        self.assertEqual(agent.perform(self._step("gate"), self._ctx(settings)), "auto_approve")

    # ----------------------------------------------------------------- publish
    def test_publish_posts_only_drafts_and_marks_them_posted(self):
        settings = self._settings()
        agent = self._agent(settings, evaluate_result=True)
        task = {"id": "tsk_comments"}
        agent._write_json(
            agent._path(settings, task, "drafts.json"),
            {"drafts": [
                {"key": "medium:c1", "platform": "medium", "id": "c1", "text": "Nice", "reply": "Thanks!", "url": "https://medium.com/a", "status": "proposed"},
                {"key": "blogger:c2", "platform": "blogger", "id": "c2", "text": "Other", "reply": "Hi", "url": "https://www.blogger.com/b", "status": "proposed"},
            ]},
        )
        result = agent.perform(self._step("publish", "medium"), self._ctx(settings, task))
        posted = json.loads(Path(result).read_text())["posted"]
        self.assertEqual(posted, ["medium:c1"])
        session = self.sessions[0]
        self.assertIn(("insert", "Thanks!"), session.calls)
        self.assertIn(("close",), session.calls)
        self.assertTrue(any(call[0] == "click" for call in session.page.calls))
        self.assertEqual(len(self.sessions), 1)
        # Replay after approval: already-posted replies are skipped.
        agents = len(self.sessions)
        agent.perform(self._step("publish", "medium"), self._ctx(settings, task))
        self.assertEqual(len(self.sessions), agents)

    def test_publish_requires_configured_reply_selectors(self):
        settings = self._settings()
        del settings["comment_reply"]["platforms"]["medium"]["submit_selector"]
        agent = self._agent(settings, evaluate_result=True)
        task = {"id": "tsk_comments"}
        agent._write_json(
            agent._path(settings, task, "drafts.json"),
            {"drafts": [{"key": "medium:c1", "platform": "medium", "id": "c1", "reply": "x", "status": "proposed"}]},
        )
        with self.assertRaises(AgentError) as ctx:
            agent.perform(self._step("publish", "medium"), self._ctx(settings, task))
        self.assertEqual(ctx.exception.error_class, "policy")

    # ---------------------------------------------------------------- executor
    def test_executor_serializes_comment_reply_with_publishing(self):
        executor = Executor(self.conn, self.cfg, None, utcnow)
        self.assertTrue(executor._needs_profile({"agent": "comment-reply", "outlet": None}))
        self.assertFalse(executor._needs_profile({"agent": "noop", "outlet": None}))

    # ---------------------------------------------------------------- telegram
    def test_comments_show_command_displays_the_draft(self):
        cfg = replace(
            self.cfg,
            policy=replace(self.cfg.policy, allowed_users=("42",), allowed_chats=("-100",)),
        )
        api_calls = []

        def api(request):
            method = request.url.path.rsplit("/", 1)[-1]
            payload = json.loads(request.content or b"{}")
            api_calls.append((method, payload))
            if method == "getUpdates":
                result = []
            elif method == "sendMessage":
                result = {"message_id": 1}
            else:
                result = True
            return httpx.Response(200, json={"ok": True, "result": result})

        client = TelegramClient(httpx.Client(transport=httpx.MockTransport(api)), "token")
        clock = FakeClock()
        channel = TelegramChannel(self.conn, client, cfg, Fsm(self.conn, cfg, clock), clock)
        drafts = self.dir / "artifacts" / "comment-reply" / "tsk_comments" / "drafts.json"
        drafts.parent.mkdir(parents=True, exist_ok=True)
        drafts.write_text(
            json.dumps({"drafts": [{"platform": "medium", "author": "Ann", "text": "Great post", "reply": "Thanks Ann!"}]}),
            encoding="utf-8",
        )
        update = {
            "update_id": 1,
            "message": {
                "message_id": 7,
                "chat": {"id": -100},
                "from": {"id": 42},
                "text": "/comments show tsk_comments",
            },
        }
        channel._on_message(update["message"])
        texts = [payload.get("text") for method, payload in api_calls if method == "sendMessage"]
        self.assertTrue(any("Thanks Ann!" in str(text) for text in texts), texts)

    # ---------------------------------------------------------------- notifier
    def test_blocked_card_offers_approve_for_comment_review(self):
        task_id = insert_task(self.conn, self.cfg, task_id="tsk_comments", agent="comment-reply", state="blocked_human")
        self.conn.execute(
            "INSERT INTO approvals(id, task_id, reason, requested_at, expires_at, decision) "
            "VALUES('ap_review', ?, 'comment_reply_review:artifacts/x/drafts.json:3_replies_pending', "
            "'2026-01-01T09:00:00Z', '2026-01-02T09:00:00Z', NULL)",
            (task_id,),
        )
        notifier = TelegramNotifier(self.conn, None, self.cfg, FakeClock())
        task = self.conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        text, keyboard = notifier._render(task, "blocked")
        self.assertIn("comment_reply_review:", text)
        self.assertEqual(keyboard["inline_keyboard"][0][0]["text"], "批准")


if __name__ == "__main__":
    unittest.main()
