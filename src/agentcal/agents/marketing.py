"""Marketing agent: generate outlet-specific copy once, then publish through one outlet."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from ..clock import iso, utcnow
from ..llm.copywrite import Copywriter
from ..runner.protocol import Agent, AgentError, Step
from .outlets import build_outlet, outlet_language, outlet_max_chars


def safe_name(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", value or "")[:100]


class MarketingAgent(Agent):
    name = "marketing"

    def __init__(self, settings: dict | None = None):
        self.settings = settings or {}
        self._outlet = None

    def steps(self, task: dict) -> list[Step]:
        outlet_name = self._outlet_name(task)
        prompt = (task.get("prompt") or "").strip()
        if not prompt:
            raise AgentError("policy", "empty_text")
        self._outlet = build_outlet(outlet_name, self._outlet_spec(outlet_name), self.settings)
        return [Step("generate", outlet_name), *self._outlet.steps(task)]

    def perform(self, step: Step, ctx: dict) -> str | None:
        settings = ctx.get("settings") or self.settings
        task = ctx.get("task") or {}
        if step.kind == "generate":
            return self._generate(task, settings)
        outlet = self._outlet_obj(task, settings)
        media = task.get("media") or task.get("images") or []
        merged = {
            **ctx,
            "content": self._load_copy(task, outlet.name, settings),
            "title": (task.get("title") or "").strip(),
            "images": task.get("images") or [],
            "media": media,
        }
        return outlet.perform(step, merged)

    def _outlet_name(self, task: dict) -> str:
        configured = (self.settings.get("outlet") or {}).get("name")
        intent = task.get("intent") or {}
        name = configured or intent.get("outlet") or task.get("outlet")
        if not name:
            raise AgentError("policy", "no_outlet")
        return str(name)

    def _outlet_spec(self, name: str) -> dict:
        configured = self.settings.get("outlet") or {}
        if configured.get("name") == name and configured.get("spec"):
            return dict(configured["spec"])
        return dict((self.settings.get("outlets") or {}).get(name) or {})

    def _outlet_obj(self, task: dict, settings: dict):
        if self._outlet is not None:
            return self._outlet
        name = self._outlet_name(task)
        self._outlet = build_outlet(name, self._outlet_spec(name), settings)
        return self._outlet

    def _copy_path(self, task: dict, outlet_name: str, settings: dict) -> Path:
        root = Path(settings.get("artifacts_dir") or "artifacts") / "copy"
        return root / f"{safe_name(str(task.get('id') or 'task'))}-{safe_name(outlet_name)}.json"

    def _generate(self, task: dict, settings: dict) -> str:
        outlet = self._outlet_obj(task, settings)
        path = self._copy_path(task, outlet.name, settings)
        if path.exists():
            self._read_copy(path)
            return str(path)
        spec = self._outlet_spec(outlet.name)
        limit = outlet_max_chars(outlet.name, spec)
        language = self._task_language(task) or outlet_language(outlet.name, spec)
        source = str(task.get("source_text") or "")
        writer = Copywriter(settings.get("copywrite") or {})
        result = writer.write(
            brief=(task.get("prompt") or "").strip(),
            title=(task.get("title") or "").strip(),
            outlet=outlet.name,
            max_chars=limit,
            content_format=outlet.content_format,
            language=language,
            source=source,
            measure=outlet.measure,
            length_note=outlet.length_note,
        )
        if not result.get("text"):
            raise AgentError("policy", "empty_text")
        size = outlet.measure(result["text"])
        if size > limit:
            raise AgentError("policy", f"text_too_long:{size}>{limit}")
        payload = {
            "task_id": task.get("id"),
            "outlet": outlet.name,
            "title": (task.get("title") or "").strip(),
            "language": language,
            "text": result["text"],
            "sha256": hashlib.sha256(result["text"].encode()).hexdigest(),
            "source_chars": len(source),
            "model": result.get("model"),
            "prompt_tokens": result.get("prompt_tokens", 0),
            "completion_tokens": result.get("completion_tokens", 0),
            "latency_ms": result.get("latency_ms", 0),
            "created_at": iso(utcnow()),
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
        return str(path)

    @staticmethod
    def _task_language(task: dict) -> str:
        intent = task.get("intent") or {}
        return str(intent.get("language") or task.get("language") or "").strip()

    def _load_copy(self, task: dict, outlet_name: str, settings: dict) -> str:
        path = self._copy_path(task, outlet_name, settings)
        if not path.exists():
            raise AgentError("transient", "copy_missing")
        return self._read_copy(path)

    @staticmethod
    def _read_copy(path: Path) -> str:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise AgentError("transient", "copy_artifact_unreadable") from exc
        text = str(payload.get("text") or "")
        if not text or hashlib.sha256(text.encode()).hexdigest() != payload.get("sha256"):
            raise AgentError("transient", "copy_artifact_corrupt")
        return text
