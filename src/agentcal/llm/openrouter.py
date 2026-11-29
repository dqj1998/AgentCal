"""OpenRouter transport for LLM calls that must return schema-valid JSON.

Implements the same `generate(messages, schema, ...)` contract as
:class:`agentcal.llm.router.LlmRouter`, so the failure monitor can use either
backend without changing its proposal provider.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import timedelta
from pathlib import Path
from typing import Callable

import httpx

from ..clock import iso, parse_iso, utcnow
from ..config import AppConfig
from ..llm.schemas import validate
from ..secrets import get_text
from .router import LlmUnavailable

log = logging.getLogger(__name__)

_TOP_MODEL = re.compile(
    r"^\s*\d+\.\s+\[[^\]]+\]\(https://openrouter\.ai/"
    r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.:-]+)\)",
    re.M,
)
_JSON_ONLY = "只输出一个 JSON 对象，必须是合法 JSON，不要 Markdown 代码块或解释文字。"


def strict_schema(schema: dict) -> dict:
    """OpenRouter strict mode requires every property in `required`."""
    out = dict(schema)
    if out.get("type") == "object":
        props = out.get("properties") or {}
        out["required"] = list(props)
        out["additionalProperties"] = False
        out["properties"] = {key: strict_schema(value) for key, value in props.items()}
    if out.get("type") == "array" and "items" in out:
        out["items"] = strict_schema(out["items"])
    return out


class OpenRouterRouter:
    def __init__(
        self,
        client: httpx.Client,
        cfg: AppConfig,
        conn=None,
        clock: Callable = utcnow,
        *,
        base_url: str = "https://openrouter.ai/api/v1",
        key_name: str = "copywrite_key",
        model: str = "deepseek/deepseek-v4.1-flash-1017",
        auto_select_top: bool = True,
        top_model_url: str = "https://openrouter.ai/rankings.md",
        cache_hours: int = 24,
        timeout_s: float = 120.0,
        app_title: str = "AgentCal-SelfHeal",
    ):
        self.client = client
        self.cfg = cfg
        self.conn = conn
        self.clock = clock
        self.base_url = base_url.rstrip("/")
        self.key_name = key_name
        self.default_model = model
        self.auto_select_top = auto_select_top
        self.top_model_url = top_model_url
        self.cache_hours = cache_hours
        self.timeout_s = timeout_s
        self.app_title = app_title
        self._model: str | None = None
        self._pricing: dict[str, dict] = {}

    # ------------------------------------------------------------------ model
    @property
    def _cache_path(self) -> Path:
        root = Path(self.cfg.core.artifacts_dir)
        if not root.is_absolute():
            root = Path.cwd() / root
        return root / "selfheal" / "top_model.json"

    def selected_model(self) -> str:
        if self._model is not None:
            return self._model
        if self.auto_select_top:
            cached = self._cached_model()
            if cached:
                self._model = cached
                return cached
            try:
                ranked = self._ranked_models()
                supported = self._supported_models()
                for model_id in ranked:
                    params = set(supported.get(model_id) or ())
                    if "response_format" in params or "structured_outputs" in params:
                        self._model = model_id
                        self._write_cache(model_id)
                        return model_id
            except Exception:  # noqa: BLE001 - ranking is optional, default wins
                log.warning("OpenRouter top-model discovery failed", exc_info=True)
        self._model = self.default_model
        return self._model

    def _cached_model(self) -> str | None:
        try:
            payload = json.loads(self._cache_path.read_text(encoding="utf-8"))
            saved_at = parse_iso(payload["at"])
        except (OSError, ValueError, KeyError, TypeError):
            return None
        if saved_at < self.clock() - timedelta(hours=self.cache_hours):
            return None
        model = str(payload.get("model") or "")
        return model or None

    def _write_cache(self, model: str) -> None:
        path = self._cache_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"model": model, "at": iso(self.clock())}, ensure_ascii=False),
            encoding="utf-8",
        )

    def _ranked_models(self) -> list[str]:
        response = self.client.get(self.top_model_url, timeout=self.timeout_s)
        response.raise_for_status()
        return _TOP_MODEL.findall(response.text)

    def _supported_models(self) -> dict[str, list[str]]:
        response = self.client.get(
            f"{self.base_url}/models", headers=self._headers(), timeout=self.timeout_s
        )
        response.raise_for_status()
        data = response.json().get("data") or []
        out: dict[str, list[str]] = {}
        for item in data:
            model_id = item.get("id")
            if not model_id:
                continue
            out[model_id] = list(item.get("supported_parameters") or [])
            self._pricing[model_id] = dict(item.get("pricing") or {})
        return out

    # ------------------------------------------------------------------- call
    def _headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "HTTP-Referer": "https://github.com/dqj1998/AgentCal",
            "X-Title": self.app_title,
        }
        key = get_text(self.key_name)
        if key:
            headers["Authorization"] = f"Bearer {key}"
        return headers

    def generate(
        self,
        messages: list[dict],
        schema: dict,
        *,
        route: str = "self_heal_fix",
        model: str | None = None,
        repair: int = 1,
    ) -> tuple[dict, float]:
        chosen = model or self.selected_model()
        schema_strict = strict_schema(schema)
        current = list(messages)
        if not any(message.get("role") == "system" for message in current):
            current.insert(0, {"role": "system", "content": _JSON_ONLY})

        reason = "unknown"
        for _ in range(max(repair, 0) + 1):
            payload = {
                "model": chosen,
                "messages": current,
                "stream": False,
                "temperature": 0,
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {
                        "name": "agentcal_structured_output",
                        "strict": True,
                        "schema": schema_strict,
                    },
                },
                "provider": {"require_parameters": True},
            }
            try:
                response = self.client.post(
                    f"{self.base_url}/chat/completions",
                    json=payload,
                    headers=self._headers(),
                    timeout=self.timeout_s,
                )
            except httpx.HTTPError as exc:
                raise LlmUnavailable(f"{type(exc).__name__}") from exc
            if response.status_code >= 400:
                raise LlmUnavailable(f"http_{response.status_code}:{response.text[:200]}")
            data = response.json()
            content = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
            try:
                obj = json.loads(content)
            except (TypeError, json.JSONDecodeError):
                obj = {}
            ok, reason = validate(obj, schema)
            self._record(chosen, route, data.get("usage") or {})
            if ok:
                return obj, 1.0
            current = current + [
                {"role": "user", "content": f"输出不符合 schema（{reason}）。请严格按 schema 重新输出 JSON。"}
            ]
        raise LlmUnavailable(f"schema_rejected:{reason}")

    def _record(self, model: str, route: str, usage: dict) -> None:
        if self.conn is None:
            return
        import uuid

        prompt = int(usage.get("prompt_tokens") or 0)
        completion = int(usage.get("completion_tokens") or 0)
        pricing = self._pricing.get(model) or {}
        try:
            cost = prompt / 1000 * float(pricing.get("prompt") or 0) + completion / 1000 * float(
                pricing.get("completion") or 0
            )
        except (TypeError, ValueError):
            cost = 0.0
        self.conn.execute(
            "INSERT INTO llm_calls(id, run_id, route, model, prompt_tokens, completion_tokens, "
            "cost_usd, latency_ms, schema_ok, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                uuid.uuid4().hex[:16],
                None,
                route,
                model,
                prompt,
                completion,
                cost,
                None,
                1,
                iso(self.clock()),
            ),
        )
        self.conn.commit()


__all__ = ["OpenRouterRouter", "strict_schema"]
