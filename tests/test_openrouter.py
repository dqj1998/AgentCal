"""OpenRouter repair backend: schema payload, model discovery, cost, fallback."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import httpx

from agentcal.config import SelfHealConfig, load
from agentcal.llm.openrouter import OpenRouterRouter, strict_schema
from agentcal.llm.router import LlmUnavailable

from tests.helpers import FakeClock, make_env

SCHEMA = {
    "type": "object",
    "required": ["summary"],
    "properties": {"summary": {"type": "string"}},
}
VALID = {"summary": "ok"}


class FakeOpenRouter:
    def __init__(self, *, answer=None, answers=None, rankings=None, models=None, fail_rankings=False,
                 finish_reason=None):
        self.answer = answer or VALID
        self.answers = list(answers or [])
        self.rankings = rankings or ""
        self.models = models if models is not None else []
        self.fail_rankings = fail_rankings
        self.finish_reason = finish_reason
        self.calls: list[tuple[str, str, dict]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        payload = json.loads(request.content or b"{}")
        self.calls.append((request.method, path, payload))
        if path.endswith("/chat/completions"):
            content = self.answers.pop(0) if self.answers else self.answer
            if not isinstance(content, str):
                content = json.dumps(content)
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": content}, "finish_reason": self.finish_reason}],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 20},
                },
            )
        if "rankings.md" in path:
            if self.fail_rankings:
                raise httpx.ConnectError("offline")
            return httpx.Response(200, text=self.rankings)
        if path.endswith("/models"):
            return httpx.Response(200, json={"data": self.models})
        return httpx.Response(404, json={})


class OpenRouterTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.cfg, self.conn = make_env(self.dir)
        self.cfg = replace(self.cfg, self_heal=SelfHealConfig(auto_select_top=False))
        self.clock = FakeClock()
        env = patch.dict(os.environ, {"AGENTCAL_COPYWRITE_KEY": "test-key"})
        env.start()
        self.addCleanup(env.stop)

    def _router(self, api, **overrides):
        return OpenRouterRouter(
            httpx.Client(transport=httpx.MockTransport(api)),
            self.cfg,
            self.conn,
            self.clock,
            **overrides,
        )

    # ---------------------------------------------------------------- payload
    def test_generate_uses_openrouter_chat_completions(self):
        api = FakeOpenRouter()
        router = self._router(api)
        obj, confidence = router.generate([{"role": "user", "content": "x"}], SCHEMA)
        self.assertEqual(obj, VALID)
        self.assertEqual(confidence, 1.0)
        method, path, payload = api.calls[-1]
        self.assertEqual((method, path), ("POST", "/api/v1/chat/completions"))
        self.assertEqual(payload["model"], "deepseek/deepseek-v4.1-flash-1017")
        fmt = payload["response_format"]
        self.assertEqual(fmt["type"], "json_schema")
        self.assertTrue(fmt["json_schema"]["strict"])
        self.assertEqual(fmt["json_schema"]["schema"]["required"], ["summary"])
        self.assertFalse(fmt["json_schema"]["schema"]["additionalProperties"])
        self.assertTrue(payload["provider"]["require_parameters"])
        self.assertEqual(payload["max_tokens"], 32768)

    def test_auth_and_attribution_headers_are_sent(self):
        api = FakeOpenRouter()
        seen = {}

        def wrapped(request: httpx.Request):
            seen["auth"] = request.headers.get("authorization")
            seen["title"] = request.headers.get("x-title")
            return api(request)

        router = self._router(wrapped)
        router.generate([{"role": "user", "content": "x"}], SCHEMA)
        self.assertEqual(seen["auth"], "Bearer test-key")
        self.assertEqual(seen["title"], "AgentCal-SelfHeal")

    def test_invalid_json_is_repaired_once(self):
        api = FakeOpenRouter(answers=["not json", VALID])
        router = self._router(api)
        obj, _ = router.generate([{"role": "user", "content": "x"}], SCHEMA)
        self.assertEqual(obj, VALID)
        posts = [call for call in api.calls if call[1].endswith("chat/completions")]
        self.assertEqual(len(posts), 2)
        self.assertIn("不符合 schema", posts[-1][2]["messages"][-1]["content"])

    def test_token_limit_follows_model_completion_ceiling(self):
        api = FakeOpenRouter(
            rankings="1. [X](https://openrouter.ai/tencent/hy4-flash) — 1T\n",
            models=[{
                "id": "tencent/hy4-flash",
                "supported_parameters": ["response_format"],
                "pricing": {},
                "top_provider": {"max_completion_tokens": 1024},
            }],
        )
        router = self._router(api, auto_select_top=True)
        router.generate([{"role": "user", "content": "x"}], SCHEMA)
        post = [call for call in api.calls if call[1].endswith("chat/completions")][-1]
        self.assertEqual(post[2]["max_tokens"], 1024)

    def test_truncated_completion_is_reported_clearly(self):
        api = FakeOpenRouter(answer='{"summary":', finish_reason="length")
        router = self._router(api)
        with self.assertRaises(LlmUnavailable) as ctx:
            router.generate([{"role": "user", "content": "x"}], SCHEMA)
        self.assertIn("max_tokens_exceeded", str(ctx.exception))

    def test_http_error_becomes_llm_unavailable(self):
        def fail(request: httpx.Request):
            return httpx.Response(401, json={"error": "no"})

        router = self._router(fail)
        with self.assertRaises(LlmUnavailable):
            router.generate([{"role": "user", "content": "x"}], SCHEMA)

    # ---------------------------------------------------------- model choice
    def test_auto_selects_cheapest_of_top_three(self):
        rankings = (
            "## Top models\n\n"
            "1. [A](https://openrouter.ai/provider/a) — 1T\n"
            "2. [B](https://openrouter.ai/provider/b) — 2T\n"
            "3. [C](https://openrouter.ai/provider/c) — 3T\n"
            "4. [D](https://openrouter.ai/provider/d) — 4T\n"
        )
        models = [
            {"id": "provider/a", "supported_parameters": ["response_format"],
             "pricing": {"prompt": "0.002", "completion": "0.002"}},
            {"id": "provider/b", "supported_parameters": ["structured_outputs"],
             "pricing": {"prompt": "0.0001", "completion": "0.0002"}},
            {"id": "provider/c", "supported_parameters": ["response_format"],
             "pricing": {"prompt": "0.001", "completion": "0.001"}},
            # Cheaper but outside the top 3: must never be chosen.
            {"id": "provider/d", "supported_parameters": ["response_format"],
             "pricing": {"prompt": "0", "completion": "0"}},
        ]
        api = FakeOpenRouter(rankings=rankings, models=models)
        router = self._router(api, auto_select_top=True)
        router.generate([{"role": "user", "content": "x"}], SCHEMA)
        post = [call for call in api.calls if call[1].endswith("chat/completions")][-1]
        self.assertEqual(post[2]["model"], "provider/b")
        cache = json.loads((self.dir / "artifacts/selfheal/top_model.json").read_text())
        self.assertEqual(cache["criteria"], "cheapest_of_top_3")

    def test_refreshes_selection_after_48_hours(self):
        def model(model_id, price):
            return {"id": model_id, "supported_parameters": ["response_format"],
                    "pricing": {"prompt": price, "completion": price}}

        api = FakeOpenRouter(
            rankings="1. [Old](https://openrouter.ai/provider/old) — 1T\n",
            models=[model("provider/old", "0.0001"), model("provider/new", "0.0002")],
        )
        router = self._router(api, auto_select_top=True)
        self.assertEqual(router.selected_model(), "provider/old")
        self.clock.advance(47 * 3600)
        self.assertEqual(router.selected_model(), "provider/old")
        self.assertFalse(any("rankings" in call[1] for call in api.calls[1:]))

        api.rankings = "1. [New](https://openrouter.ai/provider/new) — 1T\n"
        self.clock.advance(2 * 3600)
        self.assertEqual(router.selected_model(), "provider/new")
        self.assertTrue(any("rankings" in call[1] for call in api.calls[1:]))

    def test_default_model_when_ranking_unavailable(self):
        api = FakeOpenRouter(fail_rankings=True, models=[])
        router = self._router(api, auto_select_top=True)
        router.generate([{"role": "user", "content": "x"}], SCHEMA)
        post = [call for call in api.calls if call[1].endswith("chat/completions")][-1]
        self.assertEqual(post[2]["model"], "deepseek/deepseek-v4.1-flash-1017")

    def test_cached_top_model_is_reused(self):
        cache = self.dir / "artifacts/selfheal/top_model.json"
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(
            json.dumps({"model": "deepseek/deepseek-v4.1-flash-1017", "at": "2026-01-01T09:00:00Z"}),
            encoding="utf-8",
        )
        api = FakeOpenRouter()
        router = self._router(api, auto_select_top=True)
        self.assertEqual(router.selected_model(), "deepseek/deepseek-v4.1-flash-1017")
        self.assertFalse(any("rankings" in call[1] for call in api.calls))

    # ---------------------------------------------------------------- ledger
    def test_usage_and_cost_are_recorded(self):
        api = FakeOpenRouter(
            models=[{"id": "deepseek/deepseek-v4.1-flash-1017", "supported_parameters": [],
                     "pricing": {"prompt": "0.001", "completion": "0.002"}}]
        )
        router = self._router(api, auto_select_top=True)
        router.generate([{"role": "user", "content": "x"}], SCHEMA, route="self_heal_fix")
        row = self.conn.execute("SELECT route, model, prompt_tokens, cost_usd FROM llm_calls").fetchone()
        self.assertEqual(row["route"], "self_heal_fix")
        self.assertEqual(row["prompt_tokens"], 100)
        self.assertAlmostEqual(row["cost_usd"], 0.00014, places=6)

    def test_strict_schema_marks_all_properties_required(self):
        schema = {
            "type": "object",
            "required": ["a"],
            "properties": {
                "a": {"type": "string"},
                "b": {"type": "array", "items": {"type": "object", "properties": {"c": {"type": "string"}}}},
            },
        }
        strict = strict_schema(schema)
        self.assertEqual(set(strict["required"]), {"a", "b"})
        self.assertFalse(strict["additionalProperties"])
        self.assertEqual(strict["properties"]["b"]["items"]["required"], ["c"])
        self.assertFalse(strict["properties"]["b"]["items"]["additionalProperties"])

    def test_toml_round_trip_of_openrouter_settings(self):
        path = self.dir / "agentcal.toml"
        path.write_text(
            "[self-heal]\n"
            'model = "deepseek/deepseek-v4.1-flash-1017"\n'
            "auto_select_top = false\n"
            'top_model_url = "https://openrouter.ai/rankings.md"\n'
            "model_refresh_hours = 12\n"
            "openrouter_timeout_s = 90.0\n"
            "openrouter_max_tokens = 2500\n",
            encoding="utf-8",
        )
        cfg = load(path)
        self.assertEqual(cfg.self_heal.model, "deepseek/deepseek-v4.1-flash-1017")
        self.assertFalse(cfg.self_heal.auto_select_top)
        self.assertEqual(cfg.self_heal.model_refresh_hours, 12)
        self.assertEqual(cfg.self_heal.openrouter_timeout_s, 90.0)
        self.assertEqual(cfg.self_heal.openrouter_max_tokens, 2500)


if __name__ == "__main__":
    unittest.main()
