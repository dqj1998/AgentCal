"""Marketing agent: generate outlet-specific copy once, then publish through one outlet."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from ..clock import iso, utcnow
from ..llm.copywrite import Copywriter
from ..runner.protocol import Agent, AgentError, Step
from .outlets import build_outlet, outlet_copy_contract, outlet_language, outlet_max_chars
from .outlets.base import markdown_has_heading


def safe_name(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", value or "")[:100]


def _event_id(task: dict) -> str:
    return str((task.get("intent") or {}).get("event_id") or task.get("event_id") or "")


def _links_path(settings: dict, task: dict) -> Path:
    """One shared link file per calendar event, read by every sibling outlet."""
    root = Path(settings.get("artifacts_dir") or "artifacts") / "links"
    return root / f"{safe_name(_event_id(task)) or 'none'}.json"


# Outlets that must always rewrite the source rather than publish it verbatim.
# note.com is a Japanese publication, so "publish the attached MD" never applies.
REWRITE_OUTLETS = frozenset({"note"})

FILE_REFERENCE = re.compile(r"(附件|文件|md|markdown|attached|attachment)", re.I)
REWRITE_INTENT = re.compile(
    r"(扩展|扩写|改写|重写|生成|撰写|创作|润色|优化|缩短|精简|总结|摘要|翻译|改编|延长|"
    r"expand|generate|rewrite|revise|polish|summari[sz]e|translate|adapt|shorten)",
    re.I,
)


def _source_copy_flag(value: str | bool | int | None) -> bool | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes"}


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
        result = outlet.perform(step, merged)
        self._remember_link(task, settings, outlet.name, result)
        return result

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

    @staticmethod
    def _read_links(settings: dict, task: dict) -> dict:
        try:
            data = json.loads(_links_path(settings, task).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _remember_link(self, task: dict, settings: dict, outlet_name: str, result) -> None:
        """A published URL is shared with sibling tasks through the event's link file."""
        if not isinstance(result, str) or not result.startswith(("http://", "https://")):
            return
        if not _event_id(task):
            return
        links = self._read_links(settings, task)
        if links.get(outlet_name) == result:
            return
        links[outlet_name] = result
        path = _links_path(settings, task)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(links, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)

    def _with_published_link(
        self, task: dict, settings: dict, outlet, spec: dict, text: str, limit: int
    ) -> str:
        """Add the Medium link when it is already available; skip if it would not fit."""
        url = str(self._read_links(settings, task).get("medium") or "").strip()
        if not url or outlet.name == "medium" or not url.startswith(("http://", "https://")):
            return text
        note = f"Read the full story: {url}"
        outlet_spec = getattr(outlet, "spec", None) or spec or {}
        is_thread = bool(outlet_spec.get("thread") or getattr(outlet, "thread_max_parts", None))
        if is_thread:
            parts = re.split(r"(?m)^[ \t]*---[ \t]*$", text)
            max_parts = int(
                outlet_spec.get("thread_max_parts")
                or getattr(outlet, "thread_max_parts", 0)
                or 8
            )
            # A full thread cannot take a ninth post; put the link in the last one.
            if len(parts) < max_parts:
                candidate = text.rstrip() + "\n\n---\n\n" + note
            else:
                candidate = text.rstrip() + " " + note
                if outlet.measure(candidate) > limit:
                    # No room to extend the final post: replace it with the link
                    # post so the thread stays within both caps and still links.
                    candidate = "\n\n---\n\n".join(
                        [part.strip() for part in parts[:-1]] + [note]
                    )
        else:
            candidate = text.rstrip() + "\n\n" + note
        return candidate if outlet.measure(candidate) <= limit else text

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
        contract = outlet_copy_contract(outlet.name, spec)
        limit = outlet_max_chars(outlet.name, spec)
        language = self._task_language(task) or outlet_language(outlet.name, spec)
        source = str(task.get("source_text") or "")
        verbatim = str(task.get("source_text_verbatim") or "")
        intent = task.get("intent") or {}
        prompt = (task.get("prompt") or "").strip()
        if FILE_REFERENCE.search(prompt) and not verbatim and not source:
            raise AgentError("human_required", "no_source_text")
        explicit_flag = _source_copy_flag(intent.get("source_as_copy", task.get("source_as_copy")))
        if explicit_flag is None and ("source_as_copy" in spec or outlet.name in REWRITE_OUTLETS):
            # A per-outlet setting wins over the prompt heuristic: note.com, for
            # example, always publishes a Japanese rewrite rather than the raw MD.
            explicit_flag = _source_copy_flag(spec.get("source_as_copy", False))
        if explicit_flag is not None:
            source_requested = explicit_flag
        else:
            source_requested = contract.source_as_copy or (
                bool(verbatim) and REWRITE_INTENT.search(prompt) is None
            )
            if source_requested and not contract.source_as_copy:
                # "Publish the attached MD" is implied for a long-form original, not
                # for every outlet. A short-form target (X/Bluesky thread, LinkedIn)
                # cannot hold the raw document, so let the writer adapt it instead of
                # failing at the length gate. An explicit source_as_copy stays strict.
                candidate = verbatim or source.strip()
                if not candidate or outlet.measure(candidate) > limit:
                    source_requested = False
        if source_requested:
            text = verbatim or source.strip()
            if not text:
                raise AgentError("policy", "empty_source_text")
            result = {"text": text, "model": "source"}
        else:
            writer = Copywriter(settings.get("copywrite") or {})
            result = writer.write(
                brief=prompt,
                title=(task.get("title") or "").strip(),
                outlet=outlet.name,
                max_chars=limit,
                content_format=contract.content_format,
                language=language,
                source=source,
                measure=outlet.measure,
                length_note=outlet.length_note,
            )
            text = str(result.get("text") or "").strip()
        if not text:
            raise AgentError("policy", "empty_text")
        if contract.require_structure and not markdown_has_heading(text):
            raise AgentError("policy", "missing_structure")
        text = self._with_published_link(task, settings, outlet, spec, text, limit)
        size = outlet.measure(text)
        if size > limit:
            raise AgentError("policy", f"text_too_long:{size}>{limit}")
        payload = {
            "task_id": task.get("id"),
            "outlet": outlet.name,
            "title": (task.get("title") or "").strip(),
            "language": language,
            "text": text,
            "sha256": hashlib.sha256(text.encode()).hexdigest(),
            "source_chars": len(text) if source_requested else len(source),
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
