"""Execution of one claimed run through a runner (subprocess by default)."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import uuid
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path

from .browser.profile import ProfileBusy, ProfileLease
from .clock import iso
from .config import AppConfig
from .fsm import Fsm
from .policy import domains_for
from .runner.protocol import AgentError
from .runner.rpc import LocalRunner, RunnerError, WorkerRunner

log = logging.getLogger(__name__)

# Any agent may report a time-based refusal; `publish_blocked:` is the pre-rename alias.
_DEFER_RETRY = re.compile(r"(?:defer|publish_blocked):retry_after_s=(\d+)")
MAX_DEFER_S = 7 * 86400

# A brief that asks for a cover gets one even when the calendar event has no Drive
# attachment. The same cached file is shared by every sibling outlet of the event.
_COVER_REQUEST = re.compile(
    r"(封面|配图|插图|cover image|featured image|hero image|generate (?:an )?image|create (?:an )?image)",
    re.I,
)
_MEDIA_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
}
_MAX_IMAGE_BYTES = 20 * 1024 * 1024
_MAX_VIDEO_BYTES = 100 * 1024 * 1024


def defer_retry_until(detail: str, now: datetime) -> datetime | None:
    """`defer:retry_after_s=N` becomes a concrete wall-clock retry time."""
    match = _DEFER_RETRY.search(detail or "")
    if match is None:
        return None
    seconds = min(max(int(match.group(1)), 60), MAX_DEFER_S)
    return now + timedelta(seconds=seconds)


class Executor:
    def __init__(
        self,
        conn: sqlite3.Connection,
        cfg: AppConfig,
        fsm: Fsm,
        clock,
        runner=None,
        vault=None,
        attachment_fetcher=None,
        image_generator=None,
    ):
        self.conn = conn
        self.cfg = cfg
        self.fsm = fsm
        self.clock = clock
        self.runner = runner or WorkerRunner()
        self.vault = vault
        self.attachment_fetcher = attachment_fetcher
        self.image_generator = image_generator
        self.artifacts_dir = Path(cfg.core.artifacts_dir)

    # ------------------------------------------------------------------ public
    def run_due(self, limit: int = 1) -> int:
        done = 0
        for _ in range(max(limit, 0)):
            runs = self.fsm.claim_due(1)
            if not runs:
                break
            self._run(runs[0])
            done += 1
        return done

    def local_runner(self) -> LocalRunner:
        return LocalRunner()

    # ----------------------------------------------------------------- internals
    def _local_media(self, intent: dict) -> list[dict]:
        """Materialise ``local_media`` paths, confined to the artifacts tree."""
        root = self.artifacts_dir.resolve()
        out: list[dict] = []
        for entry in intent.get("local_media") or []:
            value = entry.get("path") if isinstance(entry, dict) else entry
            if not value:
                continue
            path = Path(str(value))
            if path.is_absolute() or ".." in path.parts:
                raise AgentError("policy", "local_media_path")
            resolved = (root / path).resolve()
            if resolved != root and root not in resolved.parents:
                raise AgentError("policy", "local_media_path")
            if resolved.is_symlink() or not resolved.is_file():
                raise AgentError("policy", "local_media_missing")
            mime = _MEDIA_MIME.get(resolved.suffix.lower(), "application/octet-stream")
            cap = _MAX_VIDEO_BYTES if mime.startswith("video/") else _MAX_IMAGE_BYTES
            if resolved.stat().st_size > cap:
                raise AgentError("policy", "local_media_too_large")
            title = str(entry.get("title") or resolved.name) if isinstance(entry, dict) else resolved.name
            out.append({"path": str(resolved), "mime": mime, "title": title})
        return out

    def _ensure_cover(
        self, materialized: dict, intent: dict, title: str, event_key: str
    ) -> None:
        """Generate one cover per event when the brief asks for it and none was supplied."""
        if materialized.get("images") or materialized.get("media"):
            return
        brief = str(intent.get("prompt") or "")
        explicit = intent.get("cover") or intent.get("cover_prompt") or intent.get("image_prompt")
        if not explicit and not (_COVER_REQUEST.search(brief) or _COVER_REQUEST.search(title or "")):
            return
        if not self.cfg.llm.image_model:
            log.warning("cover requested but [llm] image_model is empty; publishing without one")
            return
        dest = self.artifacts_dir / "covers" / f"{event_key}-cover.png"
        if not dest.exists():
            from .llm.imagegen import ImageGenerator

            generator = self.image_generator or ImageGenerator(
                {
                    "base_url": self.cfg.llm.image_base_url or self.cfg.llm.copywrite_base_url,
                    "model": self.cfg.llm.image_model,
                    "key_name": self.cfg.llm.image_key_name,
                    "timeout_s": self.cfg.llm.image_timeout_s,
                    "size": self.cfg.llm.image_size,
                }
            )
            generator.generate(
                title=title or "",
                brief=str(explicit or brief),
                dest=dest,
            )
        item = {"path": str(dest), "mime": "image/png", "title": "cover"}
        materialized.setdefault("images", []).append(item)
        materialized.setdefault("media", []).append(item)

    def _needs_profile(self, task: sqlite3.Row) -> bool:
        from .agents.outlets import outlet_needs_profile

        agent = task["agent"] or ""
        if agent == "comment-reply":
            # Comment collection/replies always drive the signed-in Chrome; serialise
            # with publishing tasks so the two never fight over the shared profile.
            return True
        if agent != "marketing":
            return False
        return outlet_needs_profile(task["outlet"] or "")

    def _run(self, run: sqlite3.Row) -> None:
        task = self.conn.execute("SELECT * FROM tasks WHERE id=?", (run["task_id"],)).fetchone()
        if task is None:
            self.fsm.fail(run["id"], "policy", "task_missing")
            return
        if not self.fsm.start(run["id"]):
            return

        lease = None
        if self._needs_profile(task):
            lease = ProfileLease(
                self.cfg.browser.profile_dir,
                wait_s=getattr(self.cfg.core, "profile_wait_s", 30.0),
            )
            try:
                lease.acquire()
            except ProfileBusy as exc:
                self.fsm.fail(run["id"], "transient", str(exc))
                return

        try:
            self._consume(run, task)
        finally:
            if lease is not None:
                lease.release()

    def _consume(self, run: sqlite3.Row, task: sqlite3.Row) -> None:
        intent = {}
        if self.vault is not None:
            try:
                intent = self.vault.open(task["intent_enc"])
            except Exception:  # noqa: BLE001 - undecryptable intent must fail closed
                self.fsm.fail(run["id"], "policy", "intent_unreadable")
                return

        materialized = {"source_text": "", "source_text_verbatim": "", "images": [], "skipped": []}
        attachments = intent.get("attachments") or []
        if attachments and self.attachment_fetcher is not None:
            try:
                materialized = self.attachment_fetcher.materialize(attachments, run["id"])
            except AgentError as exc:
                self.fsm.fail(run["id"], exc.error_class, str(exc))
                return
            except Exception as exc:  # noqa: BLE001 - an attachment failure must fail only this run
                self.fsm.fail(run["id"], "transient", f"attachment:{type(exc).__name__}")
                return
        try:
            local = self._local_media(intent)
            if local:
                materialized.setdefault("images", []).extend(local)
                materialized.setdefault("media", []).extend(local)
            event_key = re.sub(
                r"[^A-Za-z0-9_.-]",
                "_",
                str(intent.get("event_id") or task["event_id"] or task["id"]),
            )[:100]
            if task["agent"] == "marketing":
                self._ensure_cover(materialized, intent, task["title"], event_key)
        except AgentError as exc:
            self.fsm.fail(run["id"], exc.error_class, str(exc))
            return
        except Exception as exc:  # noqa: BLE001 - a cover failure must fail only this run
            self.fsm.fail(run["id"], "transient", f"cover:{type(exc).__name__}")
            return

        agent_name = task["agent"] or "noop"
        outlet = task["outlet"] if "outlet" in task.keys() else None
        if agent_name == "marketing" and outlet:
            from .agents.outlets import outlet_domains

            outlet_spec = dict(self.cfg.outlets.get(outlet) or {})
            domains = list(outlet_domains(outlet, outlet_spec))
        else:
            outlet_spec = {}
            domains = list(domains_for(agent_name, self.cfg))

        request = {
            "run_id": run["id"],
            "agent": agent_name,
            "task": {
                "id": task["id"],
                "title": task["title"],
                "agent": task["agent"],
                "outlet": outlet,
                "event_id": task["event_id"],
                "prompt": intent.get("prompt", ""),
                "intent": intent,
                "source_text": materialized["source_text"], "source_text_verbatim": materialized["source_text_verbatim"],
                "images": materialized["images"],
                "media": materialized.get("media") or materialized["images"],
            },
            "settings": {
                "allowed_domains": domains,
                "outlet": {"name": outlet, "spec": outlet_spec} if outlet else None,
                "outlets": {name: dict(spec) for name, spec in self.cfg.outlets.items()},
                "marketing": {
                    "primary_outlet": str(
                        getattr(self.cfg.agents.get("marketing"), "primary_outlet", "") or ""
                    ),
                    "primary_wait_s": int(
                        getattr(self.cfg.agents.get("marketing"), "primary_wait_s", 600) or 600
                    ),
                },
                "copywrite": {
                    "base_url": self.cfg.llm.copywrite_base_url,
                    "model": self.cfg.llm.copywrite_model,
                    "key_name": self.cfg.llm.copywrite_key_name,
                    "timeout_s": self.cfg.llm.copywrite_timeout_s,
                },
                "image": {
                    "base_url": self.cfg.llm.image_base_url or self.cfg.llm.copywrite_base_url,
                    "model": self.cfg.llm.image_model,
                    "key_name": self.cfg.llm.image_key_name,
                    "timeout_s": self.cfg.llm.image_timeout_s,
                    "size": self.cfg.llm.image_size,
                },
                "max_actions_per_min_per_domain": self.cfg.policy.max_actions_per_min_per_domain,
                "owner_email": self.cfg.core.owner_email,
                "forms": asdict(self.cfg.forms),
                "artifacts_dir": str(self.artifacts_dir),
                "db_path": self.cfg.core.db_path,
                "campaign": asdict(self.cfg.campaign),
                "collect": asdict(self.cfg.collect),
                "prospects": asdict(self.cfg.prospects),
                "comment_reply": asdict(self.cfg.comment_reply),
                "browser": {
                    "mode": self.cfg.browser.mode,
                    "cdp_endpoint": self.cfg.browser.cdp_endpoint,
                    "profile_dir": self.cfg.browser.profile_dir,
                },
            },
        }

        inserted = 0
        try:
            for event in self.runner.run(request):
                kind = event.get("event")
                if kind == "steps":
                    for idx, spec in enumerate(event.get("steps", [])):
                        self._insert_step(run["id"], idx, spec)
                        inserted += 1
                elif kind == "step":
                    idx = int(event.get("idx", -1))
                    state = event.get("state")
                    if state == "started":
                        self.fsm.heartbeat(run["id"])
                        self._mark_started(run["id"], idx)
                        if self._step_kind(run["id"], idx) == "publish":
                            payload = json.dumps(
                                {"run_id": run["id"], "task_id": task["id"], "step": idx},
                                sort_keys=True,
                            ).encode()
                            self._artifact(run["id"], "publish_intent", payload)
                    elif state == "done":
                        self._finish_step(run["id"], idx, "done", output_ref=event.get("output_ref"))
                        if event.get("output_ref") and self._step_kind(run["id"], idx) == "generate":
                            self._record_copywrite(run["id"], str(event["output_ref"]))
                    elif state == "failed":
                        self._finish_step(
                            run["id"], idx, "failed", error_class=event.get("error_class")
                        )
                elif kind == "done":
                    if event.get("ok"):
                        self.fsm.succeed(run["id"])
                    else:
                        detail = event.get("detail", "")
                        retry_at = defer_retry_until(detail, self.clock())
                        if retry_at is not None:
                            self.fsm.defer(run["id"], iso(retry_at), detail)
                        else:
                            self.fsm.fail(
                                run["id"],
                                event.get("error_class") or "transient",
                                detail,
                            )
                    return
        except RunnerError as exc:
            log.error("runner failed: %s", exc)
            self.fsm.fail(run["id"], "transient", str(exc))
            return

    def _step_kind(self, run_id: str, idx: int) -> str | None:
        row = self.conn.execute(
            "SELECT kind FROM steps WHERE run_id=? AND idx=?", (run_id, idx)
        ).fetchone()
        return row["kind"] if row else None

    def _insert_step(self, run_id: str, idx: int, spec: dict) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO steps(id, run_id, idx, kind, target, state, started_at) "
            "VALUES(?,?,?,?,?,'pending',?)",
            (
                f"stp_{uuid.uuid4().hex[:16]}",
                run_id,
                idx,
                spec.get("kind", "unknown"),
                spec.get("target"),
                iso(self.clock()),
            ),
        )

    def _mark_started(self, run_id: str, idx: int) -> None:
        self.conn.execute(
            "UPDATE steps SET state='started' WHERE run_id=? AND idx=? AND state='pending'",
            (run_id, idx),
        )

    def _finish_step(
        self,
        run_id: str,
        idx: int,
        state: str,
        *,
        output_ref: str | None = None,
        error_class: str | None = None,
    ) -> None:
        if idx < 0:
            return
        self.conn.execute(
            "UPDATE steps SET state=?, output_ref=COALESCE(?, output_ref), error_class=?, ended_at=? "
            "WHERE run_id=? AND idx=?",
            (state, output_ref, error_class, iso(self.clock()), run_id, idx),
        )

    def _record_copywrite(self, run_id: str, path: str) -> None:
        artifact = Path(path)
        try:
            payload = json.loads(artifact.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            log.warning("copywrite artifact unreadable: %s", path)
            return
        if payload.get("usage_recorded"):
            return
        prompt_tokens = int(payload.get("prompt_tokens") or 0)
        completion_tokens = int(payload.get("completion_tokens") or 0)
        cost = (
            prompt_tokens / 1000 * self.cfg.llm.copywrite_price_in_per_1k
            + completion_tokens / 1000 * self.cfg.llm.copywrite_price_out_per_1k
        )
        self.conn.execute(
            "INSERT INTO llm_calls(id, run_id, route, model, prompt_tokens, completion_tokens, "
            "cost_usd, latency_ms, schema_ok, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                uuid.uuid4().hex[:16],
                run_id,
                "copywrite",
                str(payload.get("model") or ""),
                prompt_tokens,
                completion_tokens,
                cost,
                int(payload.get("latency_ms") or 0),
                1,
                iso(self.clock()),
            ),
        )
        payload["usage_recorded"] = True
        try:
            artifact.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            log.warning("copywrite artifact not annotated: %s", path)

    def _artifact(self, run_id: str, kind: str, payload: bytes) -> str:
        directory = self.artifacts_dir / run_id
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{kind}.json"
        path.write_bytes(payload)
        self.conn.execute(
            "INSERT INTO artifacts(id, run_id, kind, path, bytes, sha256, created_at) VALUES(?,?,?,?,?,?,?)",
            (
                f"art_{uuid.uuid4().hex[:16]}",
                run_id,
                kind,
                str(path),
                len(payload),
                hashlib.sha256(payload).hexdigest(),
                iso(self.clock()),
            ),
        )
        return str(path)


__all__ = ["Executor", "AgentError"]
