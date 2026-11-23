"""Optional LLM campaign planner.

The deterministic planner in :mod:`agentcal.campaign` is the fallback.  This
client only turns a product profile and a playbook into a list of plan items;
the service still validates and ingests the resulting artifact.
"""
from __future__ import annotations

import json
import time
from typing import Any

import httpx

from .. import secrets
from ..campaign import validate_llm_items
from ..clock import iso

SYSTEM = """You are a marketing campaign planner. Return one JSON object and nothing else.
The object has "summary" (string) and "items" (array). Each item has:
"key" (stable string), "channel" (one id from the playbook), "stage" (string),
"kind" ("publish" or "assist"), "title" (string), "brief" (string),
"due_at" (ISO-8601 UTC), "priority" (integer, 1 is highest), and "publish" (array).
For "publish", each entry has "outlet" (one outlet allowed by that channel),
"language", "source_refs" (array), "media_refs" (array), and "canonical_from"
(optional outlet id). For "assist", add "checklist" (array of strings).
Use only channels and outlets present in the playbook. Do not invent URLs, prices,
customer names, or metrics. Keep the total item count at or below max_items.
"""


class PlanningClient:
    def __init__(self, settings: dict):
        campaign = settings.get("campaign") or {}
        copywrite = settings.get("copywrite") or {}
        self.base_url = str(campaign.get("planner_base_url") or copywrite.get("base_url") or "").rstrip("/")
        self.model = str(campaign.get("planner_model") or copywrite.get("model") or "")
        self.key_name = campaign.get("planner_key") or copywrite.get("key_name") or "copywrite_key"
        self.timeout_s = float(campaign.get("planner_timeout_s") or copywrite.get("timeout_s") or 120.0)
        self.usage: dict[str, Any] = {}

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.model)

    def plan(
        self,
        product: dict,
        playbook: dict,
        *,
        now,
        horizon_days: int,
        max_items: int,
        mode: str,
        human_note: str = "",
    ) -> dict:
        if not self.configured:
            raise RuntimeError("planner_not_configured")
        prompt = {
            "now": iso(now),
            "horizon_days": horizon_days,
            "max_items": max_items,
            "mode": mode,
            "human_note": human_note,
            "product": product,
            "playbook": playbook,
        }
        started = time.monotonic()
        response = httpx.post(
            f"{self.base_url}/chat/completions",
            headers=self._headers(),
            json={
                "model": self.model,
                "messages": [
                    {"role": "system", "content": SYSTEM},
                    {"role": "user", "content": json.dumps(prompt, ensure_ascii=False)},
                ],
                "temperature": 0.2,
                "response_format": {"type": "json_object"},
            },
            timeout=self.timeout_s,
        )
        if response.status_code >= 400:
            raise RuntimeError(f"planner_http_{response.status_code}")
        payload = response.json()
        content = payload["choices"][0]["message"]["content"]
        parsed = _extract_json(content)
        items = validate_llm_items(
            parsed.get("items"),
            product,
            playbook,
            now=now,
            horizon_days=horizon_days,
            max_items=max_items,
        )
        usage = payload.get("usage") or {}
        self.usage = {
            "model": str(payload.get("model") or self.model),
            "prompt_tokens": int(usage.get("prompt_tokens") or payload.get("prompt_eval_count") or 0),
            "completion_tokens": int(usage.get("completion_tokens") or payload.get("eval_count") or 0),
            "latency_ms": int((time.monotonic() - started) * 1000),
        }
        return {"items": items, "summary": str(parsed.get("summary") or "")}

    def _headers(self) -> dict:
        key = secrets.get_text(str(self.key_name)) if self.key_name else ""
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        return headers


def _extract_json(content: str) -> dict:
    text = str(content or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:].lstrip()
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("planner_output_not_json")
    parsed = json.loads(text[start : end + 1])
    if not isinstance(parsed, dict):
        raise ValueError("planner_output_not_object")
    return parsed
