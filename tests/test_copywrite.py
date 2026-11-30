import json
import unittest

import httpx

from agentcal.llm.copywrite import Copywriter
from agentcal.runner.protocol import AgentError


def client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def settings(**overrides):
    base = {"base_url": "http://llm/v1", "model": "model", "key_name": ""}
    base.update(overrides)
    return base


class CopywriterTest(unittest.TestCase):
    def _write(self, handler, max_chars=280, **overrides):
        return Copywriter(settings(**overrides), client=client(handler)).write(
            brief="launch note",
            title="Launch",
            outlet="x",
            max_chars=max_chars,
            content_format="plain",
        )

    def test_missing_configuration_fails_closed(self):
        with self.assertRaises(AgentError) as ctx:
            Copywriter({"key_name": ""}).write(
                brief="x", title="t", outlet="x", max_chars=280, content_format="plain"
            )
        self.assertEqual(ctx.exception.error_class, "policy")
        self.assertIn("copywrite_not_configured", str(ctx.exception))

    def test_openai_response_is_parsed(self):
        def handler(request):
            payload = json.loads(request.content)
            self.assertEqual(payload["model"], "model")
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": json.dumps({"text": "hello"})}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 4},
                },
            )

        result = self._write(handler)
        self.assertEqual(result["text"], "hello")
        self.assertEqual((result["prompt_tokens"], result["completion_tokens"]), (10, 4))

    def test_structured_title_is_returned(self):
        def handler(request):
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {"message": {"content": json.dumps({"text": "body", "title": "Real Title"})}}
                    ]
                },
            )

        result = self._write(handler)
        self.assertEqual(result["text"], "body")
        self.assertEqual(result["title"], "Real Title")

    def test_ollama_style_response_is_accepted(self):
        def handler(request):
            return httpx.Response(
                200,
                json={
                    "message": {"content": json.dumps({"text": "hello"})},
                    "prompt_eval_count": 3,
                    "eval_count": 2,
                },
            )

        result = self._write(handler)
        self.assertEqual(result["text"], "hello")
        self.assertEqual((result["prompt_tokens"], result["completion_tokens"]), (3, 2))

    def test_too_long_is_repaired_once(self):
        calls = []

        def handler(request):
            calls.append(json.loads(request.content))
            text = "x" * 20 if len(calls) == 1 else "short"
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({"text": text})}}]})

        result = self._write(handler, max_chars=10)
        self.assertEqual(result["text"], "short")
        self.assertEqual(len(calls), 2)

    def test_custom_measure_drives_the_length_repair(self):
        calls = []

        def handler(request):
            calls.append(json.loads(request.content))
            text = "123456" if len(calls) == 1 else "123"
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({"text": text})}}]})

        result = Copywriter(settings(), client=client(handler)).write(
            brief="b",
            title="t",
            outlet="x",
            max_chars=10,
            content_format="plain",
            measure=lambda text: len(text) * 2,
            length_note="double width",
        )
        self.assertEqual(result["text"], "123")
        self.assertEqual(len(calls), 2)
        self.assertEqual(json.loads(calls[0]["messages"][1]["content"])["length_note"], "double width")
        self.assertIn("too_long:12>10", calls[1]["messages"][-1]["content"])

    def test_two_invalid_outputs_are_transient(self):
        def handler(request):
            return httpx.Response(
                200, json={"choices": [{"message": {"content": json.dumps({"text": "x" * 20})}}]}
            )

        with self.assertRaises(AgentError) as ctx:
            self._write(handler, max_chars=10)
        self.assertEqual(ctx.exception.error_class, "transient")
        self.assertIn("invalid_output", str(ctx.exception))

    def test_markdown_format_repairs_a_missing_heading(self):
        calls = []

        def handler(request):
            calls.append(json.loads(request.content))
            text = "Body" if len(calls) == 1 else "## Section\n\nBody"
            return httpx.Response(
                200, json={"choices": [{"message": {"content": json.dumps({"text": text})}}]}
            )

        result = Copywriter(settings(), client=client(handler)).write(
            brief="b", title="t", outlet="medium", max_chars=200, content_format="markdown"
        )
        self.assertEqual(result["text"], "## Section\n\nBody")
        self.assertEqual(len(calls), 2)
        self.assertIn("missing_structure", calls[1]["messages"][-1]["content"])

    def test_two_structureless_markdown_outputs_are_transient(self):
        def handler(request):
            return httpx.Response(
                200, json={"choices": [{"message": {"content": json.dumps({"text": "Body"})}}]}
            )

        with self.assertRaises(AgentError) as ctx:
            Copywriter(settings(), client=client(handler)).write(
                brief="b", title="t", outlet="medium", max_chars=200, content_format="markdown"
            )
        self.assertEqual(ctx.exception.error_class, "transient")
        self.assertIn("missing_structure", str(ctx.exception))

    def test_default_language_is_english(self):
        seen = {}

        def handler(request):
            seen.update(json.loads(request.content))
            return httpx.Response(
                200, json={"choices": [{"message": {"content": json.dumps({"text": "body"})}}]}
            )

        Copywriter(settings(), client=client(handler)).write(
            brief="brief", title="title", outlet="x", max_chars=200, content_format="plain"
        )
        self.assertEqual(json.loads(seen["messages"][1]["content"])["language"], "en")

    def test_explicit_language_reaches_the_payload(self):
        seen = {}

        def handler(request):
            seen.update(json.loads(request.content))
            return httpx.Response(
                200, json={"choices": [{"message": {"content": json.dumps({"text": "body"})}}]}
            )

        Copywriter(settings(), client=client(handler)).write(
            brief="brief", title="title", outlet="x", max_chars=200, content_format="plain", language="ja"
        )
        self.assertEqual(json.loads(seen["messages"][1]["content"])["language"], "ja")

    def test_source_is_sent_in_the_user_payload(self):
        seen = {}

        def handler(request):
            seen.update(json.loads(request.content))
            return httpx.Response(
                200, json={"choices": [{"message": {"content": json.dumps({"text": "body"})}}]}
            )

        Copywriter(settings(), client=client(handler)).write(
            brief="brief",
            title="title",
            outlet="telegraph",
            max_chars=200,
            content_format="plain",
            source="SOURCE MATERIAL",
        )
        user = json.loads(seen["messages"][1]["content"])
        self.assertEqual(user["source"], "SOURCE MATERIAL")

    def test_brief_echo_is_repaired_once(self):
        brief = (
            "* 适当延长附件的文本到阅读时间大约8分钟的Medium投稿\n"
            "* 发布到LinkedIn，XThread等尽可能多的媒体。内容要适合各个媒体的特点\n"
            "*使用附件的图片"
        )
        echo = (
            "为了适应Telegraph的格式和长度限制，适当延长附件的文本到大约8分钟的阅读时间。"
            "发布到LinkedIn、XThread等多平台，并确保内容符合每个媒体的特点。使用附件中的图片增加吸引力。"
        )
        calls = []

        def handler(request):
            calls.append(json.loads(request.content))
            text = echo if len(calls) == 1 else "正文第一段，讲清楚这个产品解决了什么问题。"
            return httpx.Response(
                200, json={"choices": [{"message": {"content": json.dumps({"text": text})}}]}
            )

        result = Copywriter(settings(), client=client(handler)).write(
            brief=brief, title="发布到各个媒体", outlet="telegraph", max_chars=20000, content_format="plain"
        )
        self.assertEqual(result["text"], "正文第一段，讲清楚这个产品解决了什么问题。")
        self.assertEqual(len(calls), 2)
        repair = calls[1]["messages"][-1]["content"]
        self.assertIn("brief_echo", repair)

    def test_two_brief_echoes_are_transient(self):
        brief = "* 适当延长附件的文本到阅读时间大约8分钟的Medium投稿\n* 发布到LinkedIn，XThread等尽可能多的媒体"

        def handler(request):
            return httpx.Response(
                200, json={"choices": [{"message": {"content": json.dumps({"text": brief})}}]}
            )

        with self.assertRaises(AgentError) as ctx:
            Copywriter(settings(), client=client(handler)).write(
                brief=brief, title="t", outlet="telegraph", max_chars=20000, content_format="plain"
            )
        self.assertEqual(ctx.exception.error_class, "transient")
        self.assertIn("brief_echo", str(ctx.exception))

    def test_auth_error_is_policy(self):
        with self.assertRaises(AgentError) as ctx:
            self._write(lambda request: httpx.Response(401, json={}))
        self.assertEqual(ctx.exception.error_class, "policy")

    def test_server_error_is_transient(self):
        with self.assertRaises(AgentError) as ctx:
            self._write(lambda request: httpx.Response(503, json={}))
        self.assertEqual(ctx.exception.error_class, "transient")
