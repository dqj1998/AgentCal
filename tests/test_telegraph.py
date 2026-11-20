import json
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs

import httpx

import agentcal.agents.outlets.telegraph as telegraph
from agentcal.agents.outlets.telegraph import TelegraphOutlet
from agentcal.runner.protocol import AgentError


class TelegraphTest(unittest.TestCase):
    def setUp(self):
        self.outlet = TelegraphOutlet("telegraph", {"telegraph_token": "tok", "author_name": "Dqj"}, {})
        self.task = {"title": "Bottleneck", "prompt": "hello world"}

    def _patch(self, handler):
        client = httpx.Client(transport=httpx.MockTransport(handler))
        original = telegraph._http_client
        telegraph._http_client = lambda: client
        self.addCleanup(setattr, telegraph, "_http_client", original)

    def test_missing_token_is_policy_error(self):
        outlet = TelegraphOutlet("telegraph", {"telegraph_token": "tok"}, {})
        outlet.token = None
        with self.assertRaises(AgentError) as ctx:
            outlet.steps(self.task)
        self.assertEqual(ctx.exception.error_class, "policy")

    def test_article_title_becomes_the_page_title(self):
        captured = {}

        def handler(request):
            captured["body"] = request.content.decode()
            return httpx.Response(200, json={"ok": True, "result": {"url": "https://telegra.ph/x"}})

        self._patch(handler)
        step = self.outlet.steps(self.task)[0]
        self.outlet.perform(
            step,
            {
                "task": self.task,
                "content": "A Sign Is Not a Fence\n\nFirst paragraph.\n\nSecond paragraph.",
            },
        )
        fields = parse_qs(captured["body"])
        self.assertEqual(fields["title"][0], "A Sign Is Not a Fence")
        nodes = json.loads(fields["content"][0])
        self.assertEqual(
            [node["children"][0] for node in nodes], ["First paragraph.", "Second paragraph."]
        )

    def test_create_page_returns_url(self):
        captured = {}

        def handler(request):
            captured["body"] = request.content.decode()
            return httpx.Response(200, json={"ok": True, "result": {"url": "https://telegra.ph/x"}})

        self._patch(handler)
        step = self.outlet.steps(self.task)[0]
        result = self.outlet.perform(step, {"task": self.task, "content": "hello world"})
        self.assertEqual(result, "https://telegra.ph/x")
        self.assertIn("Bottleneck", captured["body"])
        self.assertIn("hello+world", captured["body"])

    def test_empty_content_is_policy(self):
        self._patch(lambda request: httpx.Response(200, json={"ok": True, "result": {"url": "https://x"}}))
        step = self.outlet.steps(self.task)[0]
        with self.assertRaises(AgentError) as ctx:
            self.outlet.perform(step, {"task": self.task, "content": "  "})
        self.assertEqual(ctx.exception.error_class, "policy")

    def test_api_error_is_policy(self):
        self._patch(lambda request: httpx.Response(200, json={"ok": False, "error": "TITLE_REQUIRED"}))
        step = self.outlet.steps(self.task)[0]
        with self.assertRaises(AgentError) as ctx:
            self.outlet.perform(step, {"task": self.task, "content": "hello world"})
        self.assertEqual(ctx.exception.error_class, "policy")
        self.assertIn("TITLE_REQUIRED", str(ctx.exception))

    def test_5xx_is_transient(self):
        self._patch(lambda request: httpx.Response(503, json={}))
        step = self.outlet.steps(self.task)[0]
        with self.assertRaises(AgentError) as ctx:
            self.outlet.perform(step, {"task": self.task, "content": "hello world"})
        self.assertEqual(ctx.exception.error_class, "transient")

    def test_images_are_uploaded_and_embedded(self):
        bodies = []
        urls = []

        def handler(request):
            urls.append(str(request.url))
            if request.url.path.endswith("/upload"):
                return httpx.Response(200, json={"ok": True, "result": [{"src": "/file/abc.jpg"}]})
            bodies.append(request.content.decode())
            return httpx.Response(200, json={"ok": True, "result": {"url": "https://telegra.ph/x"}})

        self._patch(handler)
        with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as fh:
            fh.write(b"img")
            path = fh.name
        self.addCleanup(lambda: Path(path).unlink(missing_ok=True))
        step = self.outlet.steps(self.task)[0]
        self.outlet.perform(
            step,
            {
                "task": self.task,
                "content": "hello world",
                "images": [{"path": path, "mime": "image/jpeg", "title": "cover"}],
            },
        )
        self.assertEqual(urls[0], "https://telegra.ph/upload")
        nodes = json.loads(parse_qs(bodies[0])["content"][0])
        self.assertEqual(nodes[0]["tag"], "figure")
        self.assertEqual(nodes[0]["children"][0]["attrs"]["src"], "https://telegra.ph/file/abc.jpg")

    def _image(self):
        with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as fh:
            fh.write(b"img")
            path = fh.name
        self.addCleanup(lambda: Path(path).unlink(missing_ok=True))
        return {"path": path, "mime": "image/jpeg", "title": "cover"}

    def test_non_object_error_body_is_policy_with_detail(self):
        self._patch(lambda request: httpx.Response(400, json="Unknown error"))
        step = self.outlet.steps(self.task)[0]
        with self.assertRaises(AgentError) as ctx:
            self.outlet.perform(
                step, {"task": self.task, "content": "hello", "images": [self._image()]}
            )
        self.assertEqual(ctx.exception.error_class, "policy")
        self.assertIn("Unknown error", str(ctx.exception))

    def test_non_object_success_body_is_transient(self):
        self._patch(lambda request: httpx.Response(200, json="weird"))
        step = self.outlet.steps(self.task)[0]
        with self.assertRaises(AgentError) as ctx:
            self.outlet.perform(step, {"task": self.task, "content": "hello"})
        self.assertEqual(ctx.exception.error_class, "transient")
        self.assertIn("telegraph_bad_response", str(ctx.exception))

    def test_upload_failure_falls_back_to_text(self):
        bodies = []

        def handler(request):
            if request.url.path.endswith("/upload"):
                return httpx.Response(400, json="Unknown error")
            bodies.append(request.content.decode())
            return httpx.Response(200, json={"ok": True, "result": {"url": "https://telegra.ph/y"}})

        self._patch(handler)
        step = self.outlet.steps(self.task)[0]
        result = self.outlet.perform(
            step, {"task": self.task, "content": "hello", "images": [self._image()]}
        )
        self.assertTrue(result.startswith("https://telegra.ph/y"))
        self.assertIn("images skipped", result)
        self.assertNotIn("figure", bodies[0])

    def test_upload_failure_can_be_required(self):
        outlet = TelegraphOutlet(
            "telegraph", {"telegraph_token": "tok", "image_fallback": "required"}, {}
        )
        self._patch(lambda request: httpx.Response(400, json="Unknown error"))
        step = outlet.steps(self.task)[0]
        with self.assertRaises(AgentError) as ctx:
            outlet.perform(
                step, {"task": self.task, "content": "hello", "images": [self._image()]}
            )
        self.assertEqual(ctx.exception.error_class, "policy")
        self.assertIn("Unknown error", str(ctx.exception))

    def test_upload_accepts_the_classic_list_answer(self):
        bodies = []

        def handler(request):
            if request.url.path.endswith("/upload"):
                return httpx.Response(200, json=[{"src": "/file/abc.jpg"}])
            bodies.append(request.content.decode())
            return httpx.Response(200, json={"ok": True, "result": {"url": "https://telegra.ph/x"}})

        self._patch(handler)
        step = self.outlet.steps(self.task)[0]
        result = self.outlet.perform(
            step, {"task": self.task, "content": "hello", "images": [self._image()]}
        )
        self.assertEqual(result, "https://telegra.ph/x")
        nodes = json.loads(parse_qs(bodies[0])["content"][0])
        self.assertEqual(nodes[0]["children"][0]["attrs"]["src"], "https://telegra.ph/file/abc.jpg")

    def test_api_url_override_is_used(self):
        seen = {}

        def handler(request):
            seen["url"] = str(request.url)
            return httpx.Response(200, json={"ok": True, "result": {"url": "https://telegra.ph/x"}})

        self._patch(handler)
        outlet = TelegraphOutlet(
            "telegraph", {"telegraph_token": "tok", "api_url": "http://127.0.0.1:9999"}, {}
        )
        step = outlet.steps(self.task)[0]
        outlet.perform(step, {"task": self.task, "content": "hello world"})
        self.assertTrue(seen["url"].startswith("http://127.0.0.1:9999/createPage"))
