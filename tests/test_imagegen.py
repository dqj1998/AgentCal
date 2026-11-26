import base64
import json
import tempfile
import unittest
from pathlib import Path

import httpx

from agentcal.llm.imagegen import ImageGenerator
from agentcal.runner.protocol import AgentError

PNG = b"\x89PNG\r\n\x1a\n" + b"cover-bytes"


class ImagegenTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.dest = self.tmp / "covers" / "evt-cover.png"

    def _generate(self, handler):
        client = httpx.Client(transport=httpx.MockTransport(handler))
        return ImageGenerator(
            {"base_url": "http://llm/v1", "model": "img-model", "key_name": ""}, client
        ).generate(title="A title", brief="A brief", dest=self.dest)

    def test_images_endpoint_restores_a_base64_cover(self):
        seen = []

        def handler(request):
            seen.append(request)
            return httpx.Response(
                200,
                json={"data": [{"b64_json": base64.b64encode(PNG).decode()}]},
            )

        path = self._generate(handler)
        self.assertEqual(path, self.dest)
        self.assertEqual(path.read_bytes(), PNG)
        self.assertEqual(json.loads(seen[0].content)["model"], "img-model")

    def test_chat_transport_is_used_when_images_endpoint_is_unsupported(self):
        uri = "data:image/png;base64," + base64.b64encode(PNG).decode()
        seen = []

        def handler(request):
            seen.append(request.url.path)
            if request.url.path.endswith("/images/generations"):
                return httpx.Response(404, json={})
            return httpx.Response(
                200,
                json={"choices": [{"message": {"images": [{"image_url": {"url": uri}}]}}]},
            )

        path = self._generate(handler)
        self.assertEqual(path.read_bytes(), PNG)
        self.assertEqual(seen, ["/v1/images/generations", "/v1/chat/completions"])

    def test_chat_transport_sends_image_modality(self):
        captured = {}

        def handler(request):
            captured["payload"] = json.loads(request.content)
            return httpx.Response(404, json={})

        with self.assertRaises(AgentError) as ctx:
            self._generate(handler)
        self.assertEqual(ctx.exception.error_class, "transient")
        self.assertEqual(captured["payload"]["modalities"], ["image", "text"])

    def test_no_model_fails_closed(self):
        generator = ImageGenerator({"base_url": "http://llm/v1", "model": ""})
        with self.assertRaises(AgentError) as ctx:
            generator.generate(title="t", brief="b", dest=self.dest)
        self.assertEqual(ctx.exception.error_class, "policy")
        self.assertFalse(self.dest.exists())

    def test_non_image_payload_is_rejected(self):
        def handler(request):
            return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(b"nope").decode()}]})

        with self.assertRaises(AgentError) as ctx:
            self._generate(handler)
        self.assertEqual(ctx.exception.error_class, "transient")
        self.assertIn("bad_image", str(ctx.exception))
        self.assertFalse(self.dest.exists())
