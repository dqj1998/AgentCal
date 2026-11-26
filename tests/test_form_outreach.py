import json
import tempfile
import threading
import unittest
from unittest import mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from agentcal.agents.form_outreach import FormOutreachAgent
from agentcal.candidates import CandidateStore
from agentcal.db import connect, migrate
from agentcal.forms import FormStore
from agentcal.runner.protocol import AgentError, Step

CONTACT_HTML = """<html><head><title>Contact Us</title></head><body>
<form action="/contact" method="post">
  <input name="full_name" type="text" placeholder="Your name">
  <input name="email" type="email">
  <textarea name="message"></textarea>
  <button type="submit">Send</button>
</form></body></html>"""

CAPTCHA_HTML = CONTACT_HTML + '<script src="https://www.google.com/recaptcha/api.js"></script>'
ROBOTS = "User-agent: *\nDisallow: /blocked\nAllow: /\n"


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/robots.txt":
            body = ROBOTS.encode()
        elif path == "/captcha":
            body = CAPTCHA_HTML.encode()
        elif path in ("/", "/contact", "/contact-us", "/blocked"):
            body = CONTACT_HTML.encode()
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        return


class FormOutreachTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.port = cls.server.server_port
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = str(Path(self.tmp.name) / "agentcal.db")
        conn = connect(self.db)
        migrate(conn)
        conn.close()
        self.base = f"http://127.0.0.1:{self.port}"

    def agent(self, **overrides):
        settings = {
            "allowed_domains": ["127.0.0.1"],
            "artifacts_dir": str(Path(self.tmp.name) / "artifacts"),
            "db_path": self.db,
            "owner_email": "me@example.com",
            "max_actions_per_min_per_domain": 60,
            "forms": {
                "max_items_per_run": 5,
                "cooldown_days": 90,
                "max_pages_per_site": 3,
                "timeout_s": 5.0,
                "owner_name": "Me",
            },
        }
        settings.update(overrides)
        return FormOutreachAgent(settings)

    def ctx(self, *, prompt="We build X", intent=None, task_id="tsk_1", title="Intro"):
        return {
            "run_id": "run_1",
            "task": {
                "id": task_id,
                "title": title,
                "prompt": prompt,
                "intent": intent or {},
            },
        }

    def discover(self, agent, target=None):
        return agent.perform(Step("discover", target or self.base), self.ctx(intent={"targets": [target or self.base]}))

    def plan(self, agent, **kwargs):
        path = agent.perform(Step("plan", None), self.ctx(**kwargs))
        return json.loads(Path(path).read_text(encoding="utf-8"))

    # ------------------------------------------------------------------- steps
    def test_steps_are_discover_then_plan(self):
        steps = self.agent().steps({"intent": {"targets": [self.base]}})
        self.assertEqual([step.kind for step in steps], ["discover", "plan"])

    def test_no_target_is_policy_error(self):
        with self.assertRaises(AgentError) as caught:
            self.agent().steps({"intent": {}})
        self.assertEqual(caught.exception.error_class, "policy")

    def test_target_outside_allowlist_is_policy_error(self):
        with self.assertRaises(AgentError) as caught:
            self.discover(self.agent(), "https://not-allowed.example/contact")
        self.assertEqual(caught.exception.error_class, "policy")

    # --------------------------------------------------------------- discovery
    def test_discovery_records_public_contact_form(self):
        agent = self.agent()
        artifact = self.discover(agent)
        records = json.loads(Path(artifact).read_text(encoding="utf-8"))["records"]
        open_forms = [r for r in records if r["status"] == "open"]
        self.assertTrue(open_forms)
        self.assertTrue(open_forms[0]["form_url"].endswith("/contact"))
        self.assertTrue(any(f["name"] == "email" for f in open_forms[0]["fields"]))

        sites = FormStore(self.db).candidates("no-copy-yet", limit=10, cooldown_days=0)
        self.assertEqual(len(sites), 1)
        self.assertEqual(sites[0]["domain"], "127.0.0.1")

    def test_captcha_form_is_stored_but_never_proposed(self):
        agent = self.agent()
        artifact = self.discover(agent, self.base + "/captcha")
        records = json.loads(Path(artifact).read_text(encoding="utf-8"))["records"]
        self.assertEqual(records[0]["status"], "blocked_captcha")
        self.assertEqual(self.plan(agent)["items"], [])

    def test_robots_disallow_is_respected(self):
        agent = self.agent()
        artifact = self.discover(agent, self.base + "/blocked")
        records = json.loads(Path(artifact).read_text(encoding="utf-8"))["records"]
        self.assertEqual(records[0]["status"], "robots_denied")
        self.assertEqual(FormStore(self.db).candidates("x", limit=10, cooldown_days=0), [])

    # -------------------------------------------------------------------- plan
    def test_plan_prefills_values_and_caps_count(self):
        agent = self.agent()
        self.discover(agent)
        plan = self.plan(agent, prompt="We build X", intent={"count": 1})
        self.assertEqual(plan["count"], 1)
        item = plan["items"][0]
        self.assertEqual(item["values"]["email"], "me@example.com")
        self.assertEqual(item["values"]["full_name"], "Me")
        self.assertEqual(item["values"]["message"], "We build X")
        self.assertEqual(item["state"], "proposed")

    def test_same_copy_is_never_proposed_twice_to_the_same_site(self):
        agent = self.agent()
        self.discover(agent)
        first = self.plan(agent, prompt="Same copy", intent={"count": 5})
        self.assertEqual(first["count"], 1)
        second = self.plan(agent, prompt="Same copy", intent={"count": 5})
        self.assertEqual(second["count"], 0)
        submissions = FormStore(self.db).list_submissions()
        self.assertEqual(len(submissions), 1)

    def test_skipped_submission_keeps_the_dedupe(self):
        agent = self.agent()
        self.discover(agent)
        first = self.plan(agent, prompt="Same copy")
        submission_id = first["items"][0]["submission_id"]
        self.assertTrue(FormStore(self.db).mark(submission_id, "skipped", "cli", "not relevant"))
        self.assertEqual(self.plan(agent, prompt="Same copy")["count"], 0)

    def test_new_copy_waits_for_domain_cooldown(self):
        agent = self.agent()
        self.discover(agent)
        self.assertEqual(self.plan(agent, prompt="First copy")["count"], 1)
        self.assertEqual(self.plan(agent, prompt="Second copy")["count"], 0)

        fresh = self.agent(
            forms={
                "max_items_per_run": 5,
                "cooldown_days": 0,
                "max_pages_per_site": 3,
                "timeout_s": 5.0,
                "owner_name": "Me",
            }
        )
        self.assertEqual(self.plan(fresh, prompt="Second copy")["count"], 1)

    def test_suppression_blocks_the_domain(self):
        agent = self.agent()
        self.discover(agent)
        FormStore(self.db).suppress("127.0.0.1", "asked us to stop")
        self.assertEqual(self.plan(agent, prompt="Fresh copy")["count"], 0)

    # ----------------------------------------------------------- candidate collect
    @staticmethod
    def _candidate_record(domain="candidate.example"):
        return {
            "domain": domain,
            "form_url": f"https://{domain}/contact",
            "page_url": f"https://{domain}/contact",
            "method": "post",
            "fields": [
                {"name": "email", "tag": "input", "type": "email", "placeholder": ""},
                {"name": "message", "tag": "textarea", "type": "textarea", "placeholder": ""},
            ],
            "title": "Contact",
            "status": "open",
            "note": "",
        }

    def test_steps_include_collect_when_enabled(self):
        agent = self.agent(collect={"enabled": True})
        self.assertEqual([s.kind for s in agent.steps({"intent": {}})], ["collect", "plan"])

    def test_collect_verifies_allowed_candidate(self):
        CandidateStore(self.db).insert(["candidate.example"], source="test")

        class FakeHybrid:
            def crawl(self, url):
                return [FormOutreachTest._candidate_record()]

            def close(self):
                return None

        agent = self.agent(
            collect={"enabled": True, "verify_per_run": 2, "renderer_enabled": False},
            allowed_domains=["127.0.0.1", "candidate.example"],
        )
        with mock.patch(
            "agentcal.agents.form_outreach.HybridFormDiscoverer", return_value=FakeHybrid()
        ):
            path = agent.perform(Step("collect", None), self.ctx())
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        self.assertEqual(data["verified"], 1)
        self.assertEqual(data["results"][0]["status"], "verified")
        self.assertEqual(CandidateStore(self.db).pending(), [])
        sites = FormStore(self.db).candidates("x", limit=10, cooldown_days=0)
        self.assertEqual([site["domain"] for site in sites], ["candidate.example"])

    def test_collect_skips_unallowed_candidate_without_fetch(self):
        CandidateStore(self.db).insert(["blocked.example"], source="test")

        class Exploding:
            def crawl(self, url):
                raise AssertionError("must not fetch an unallowed domain")

            def close(self):
                return None

        agent = self.agent(collect={"enabled": True, "verify_per_run": 2})
        with mock.patch(
            "agentcal.agents.form_outreach.HybridFormDiscoverer", return_value=Exploding()
        ):
            path = agent.perform(Step("collect", None), self.ctx())
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        self.assertEqual(data["results"][0]["status"], "skipped")
        self.assertEqual(CandidateStore(self.db).pending(), [])
