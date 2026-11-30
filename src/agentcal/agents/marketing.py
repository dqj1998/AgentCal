"""Marketing agent: generate outlet-specific copy once, then publish through one outlet."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import timedelta
from pathlib import Path

from ..clock import iso, parse_iso, utcnow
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

FILE_REFERENCE = re.compile(r"(附件|上传文件|上传的文件|文件附件|\bmd\b|\bmarkdown\b|attached|attachment)", re.I)
REWRITE_INTENT = re.compile(
    r"(扩展|扩写|改写|重写|生成|撰写|创作|润色|优化|调整|适配|缩短|精简|总结|摘要|翻译|改编|延长|"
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
            # Siblings only start once the primary outlet has published and
            # shared its link; deferring keeps the attempt budget intact.
            self._wait_for_primary(task, settings)
            self._require_primary_link(task, settings)
            return self._generate(task, settings)
        # A sealed copy can predate the primary's URL. Re-link it before the
        # publish step instead of posting the old text without the reference.
        primary_url = self._require_primary_link(task, settings)
        outlet = self._outlet_obj(task, settings)
        content = self._load_copy(task, outlet.name, settings)
        if primary_url and primary_url not in content:
            content = self._relink_copy(task, settings, outlet)
        media = task.get("media") or task.get("images") or []
        merged = {
            **ctx,
            "content": content,
            "title": self._copy_article_title(task, outlet.name, settings) or (task.get("title") or "").strip(),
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

    def _primary_outlet(self, settings: dict) -> str:
        return str(((settings.get("marketing") or {}).get("primary_outlet") or "")).strip().lower()

    def _wait_path(self, settings: dict, task: dict, primary: str) -> Path:
        root = Path(settings.get("artifacts_dir") or "artifacts") / "links"
        key = safe_name(_event_id(task) or str(task.get("id") or "task"))
        return root / f"{key}-{safe_name(primary)}.wait"

    def _wait_for_primary(self, task: dict, settings: dict) -> None:
        """Hold a sibling outlet until the primary publishes, with a deadline.

        The shared links file is the only cross-task signal: the primary writes
        its URL there on success. A deferral is a time-based refusal, so the
        executor requeues the task without spending an attempt. When the
        deadline passes without a URL, the marker is cleared so a later retry
        gets a fresh window; the sibling is then blocked, never published bare.
        """
        primary = self._primary_outlet(settings)
        if not primary or self._outlet_name(task) == primary:
            return
        if self._read_links(settings, task).get(primary):
            return
        spec = settings.get("marketing") or {}
        try:
            wait_s = max(int(spec.get("primary_wait_s", 600)), 30)
        except (TypeError, ValueError):
            wait_s = 600
        path = self._wait_path(settings, task, primary)
        now = utcnow()
        try:
            deadline = parse_iso(path.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            deadline = now + timedelta(seconds=wait_s)
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(iso(deadline), encoding="utf-8")
            except OSError:
                pass
        if now >= deadline:
            try:
                path.unlink()
            except OSError:
                pass
            return
        retry = max(1, min(30, int((deadline - now).total_seconds())))
        raise AgentError(
            "human_required", f"defer:retry_after_s={retry}:waiting_for_{primary}"
        )

    def _require_primary_link(self, task: dict, settings: dict) -> str:
        """A configured sibling cannot publish until the primary has a URL."""
        primary = self._primary_outlet(settings)
        if not primary or self._outlet_name(task) == primary:
            return ""
        url = str(self._read_links(settings, task).get(primary) or "").strip()
        if not url.startswith(("http://", "https://")):
            raise AgentError("human_required", f"primary_link_missing:{primary}")
        return url

    def _relink_copy(self, task: dict, settings: dict, outlet) -> str:
        """Append a newly landed primary URL to an already sealed copy."""
        path = self._copy_path(task, outlet.name, settings)
        text = self._read_copy(path)
        spec = self._outlet_spec(outlet.name)
        linked = self._with_published_link(
            task, settings, outlet, spec, text, outlet_max_chars(outlet.name, spec)
        )
        if linked == text:
            raise AgentError(
                "human_required", f"primary_link_does_not_fit:{self._primary_outlet(settings)}"
            )
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["text"] = linked
        payload["sha256"] = hashlib.sha256(linked.encode()).hexdigest()
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
        return linked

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
        """Add the primary link when available; never drop a required one silently."""
        primary = self._primary_outlet(settings) or "medium"
        url = str(self._read_links(settings, task).get(primary) or "").strip()
        if not url or outlet.name == primary or not url.startswith(("http://", "https://")):
            return text
        required = bool(self._primary_outlet(settings))

        def no_fit() -> str:
            if required:
                raise AgentError("human_required", f"primary_link_does_not_fit:{primary}")
            return text

        full_note = f"Read the full story: {url}"
        short_note = f"Full story: {url}"
        outlet_spec = getattr(outlet, "spec", None) or spec or {}
        is_thread = bool(outlet_spec.get("thread") or getattr(outlet, "thread_max_parts", None))
        if is_thread:
            parts = [part.strip() for part in re.split(r"(?m)^[ \t]*---[ \t]*$", text) if part.strip()]
            if not parts:
                return no_fit()
            max_parts = int(
                outlet_spec.get("thread_max_parts")
                or getattr(outlet, "thread_max_parts", 0)
                or 8
            )
            # X's first post is the one readers see without expanding the thread,
            # so put the link there when it fits instead of hiding it at the end.
            if outlet_spec.get("link_in_first"):
                for note in (full_note, short_note):
                    candidate = parts[0].rstrip() + " " + note
                    if outlet.measure(candidate) <= limit:
                        parts[0] = candidate
                        return "\n\n---\n\n".join(parts)
            # Otherwise the last post carries the link, as in a Bluesky thread.
            if len(parts) < max_parts:
                for note in (full_note, short_note):
                    candidate = text.rstrip() + "\n\n---\n\n" + note
                    if outlet.measure(candidate) <= limit:
                        return candidate
            else:
                for note in (full_note, short_note):
                    candidate = text.rstrip() + " " + note
                    if outlet.measure(candidate) <= limit:
                        return candidate
                # No room to extend the final post: replace it with the link post.
                candidate = "\n\n---\n\n".join(
                    [part.strip() for part in parts[:-1]] + [short_note]
                )
                if outlet.measure(candidate) <= limit:
                    return candidate
            return no_fit()
        notes = (full_note, short_note)
        for note in notes:
            candidate = text.rstrip() + "\n\n" + note
            if outlet.measure(candidate) <= limit:
                return candidate
        # A tight cap must not silently drop the link: make room by trimming
        # trailing sentences, but never gut more than half the article for it.
        body = text.rstrip()
        while body and outlet.measure(body + "\n\n" + short_note) > limit:
            # Search before the final character: cutting at a trailing period
            # would shave nothing and loop forever on a one-sentence body.
            head = body[:-1]
            cut = max(head.rfind("."), head.rfind("!"), head.rfind("?"))
            if cut <= 0 or cut < len(body) // 2:
                return no_fit()
            body = body[: cut + 1].rstrip()
        candidate = body + "\n\n" + short_note if body else no_fit()
        return candidate if outlet.measure(candidate) <= limit else no_fit()

    def _copy_path(self, task: dict, outlet_name: str, settings: dict) -> Path:
        root = Path(settings.get("artifacts_dir") or "artifacts") / "copy"
        return root / f"{safe_name(str(task.get('id') or 'task'))}-{safe_name(outlet_name)}.json"

    def _copy_article_title(self, task: dict, outlet_name: str, settings: dict) -> str:
        path = self._copy_path(task, outlet_name, settings)
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return ""
        return str(payload.get("article_title") or "").strip()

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
        article_title = ""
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
            article_title = str(result.get("title") or "").strip()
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
            "article_title": article_title,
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
