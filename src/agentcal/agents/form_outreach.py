"""Form-outreach agent: discover public contact forms and prepare a review packet.

There is deliberately no submit step. Posting promotional copy into other
companies' contact forms without their consent is spam (and many sites ban it in
their terms), so the agent stops at a human-reviewable packet; a person submits
and records it with `agentcal forms submitted <id>`.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from urllib.parse import urlparse

from ..candidates import CandidateStore
from ..clock import iso, utcnow
from ..db import connect
from ..form_render import HybridFormDiscoverer
from ..forms import FormStore, field_values
from ..policy import RateGate, host_in, trusted_domains
from ..runner.protocol import Agent, AgentError, Step

MAX_COUNT = 20


def _int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def safe_name(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", value or "")[:100]


class FormOutreachAgent(Agent):
    name = "form-outreach"

    def __init__(self, settings: dict | None = None):
        self.settings = settings or {}

    # ------------------------------------------------------------------ steps
    def steps(self, task: dict) -> list[Step]:
        intent = task.get("intent") or {}
        targets = [str(value).strip() for value in (intent.get("targets") or []) if str(value).strip()]
        if not targets:
            seeds = (self.settings.get("forms") or {}).get("seeds") or []
            targets = [f"https://{str(seed).strip()}" for seed in seeds if str(seed).strip()]
        collect_cfg = self.settings.get("collect") or {}
        wants_collect = bool(intent.get("collect")) or bool(collect_cfg.get("enabled"))
        if not targets and not wants_collect:
            raise AgentError("policy", "no_target")
        if len(targets) > 10:
            raise AgentError("policy", "too_many_targets")
        steps: list[Step] = []
        if wants_collect:
            steps.append(Step("collect", None))
        steps.extend(Step("discover", target) for target in targets)
        steps.append(Step("plan", None))
        return steps

    def perform(self, step: Step, ctx: dict) -> str | None:
        settings = ctx.get("settings") or self.settings
        task = ctx.get("task") or {}
        if step.kind == "collect":
            return self._collect(settings, task)
        if step.kind == "discover":
            return self._discover(step.target or "", settings, task)
        if step.kind == "plan":
            return self._plan(settings, task)
        return None

    # --------------------------------------------------------------- discover
    def _discover(self, target: str, settings: dict, task: dict) -> str:
        url = target if "://" in target else f"https://{target}"
        host = (urlparse(url).hostname or "").lower()
        db_path = settings.get("db_path")
        if not db_path:
            raise AgentError("policy", "no_db_path")
        allowed = [str(d).lower() for d in (settings.get("allowed_domains") or [])]
        if not self._host_authorized(host, allowed, db_path):
            raise AgentError("policy", f"domain_not_allowed:{host}")
        self._rate_gate(host, settings, db_path)

        hybrid = HybridFormDiscoverer(settings)
        try:
            records = hybrid.crawl(url)
        finally:
            hybrid.close()
        FormStore(db_path).upsert_sites(records)
        return self._write(
            settings,
            task,
            f"discover-{safe_name(host) or 'site'}.json",
            {
                "task_id": task.get("id"),
                "target": url,
                "fetched_at": iso(utcnow()),
                "records": records,
            },
        )

    # ------------------------------------------------------------------ collect
    def _collect(self, settings: dict, task: dict) -> str:
        """Verify a bounded batch of candidate domains; no provider calls here."""
        db_path = settings.get("db_path")
        if not db_path:
            raise AgentError("policy", "no_db_path")
        collect_cfg = settings.get("collect") or {}
        limit = max(1, min(_int(collect_cfg.get("verify_per_run"), 3), 10))
        store = CandidateStore(db_path)
        pending = store.pending(limit=limit)
        allowed = [str(d).lower() for d in (settings.get("allowed_domains") or [])]
        hybrid = HybridFormDiscoverer(settings)
        results: list[dict] = []
        try:
            for candidate in pending:
                domain = str(candidate["domain"])
                if not self._host_authorized(domain, allowed, db_path):
                    store.mark(domain, "skipped")
                    results.append({"domain": domain, "status": "skipped", "note": "domain_not_allowed"})
                    continue
                url = f"https://{domain}/"
                try:
                    records = hybrid.crawl(url)
                except Exception as exc:  # noqa: BLE001 - one bad domain must not fail the run
                    results.append({"domain": domain, "status": "error", "note": type(exc).__name__})
                    continue
                opened = [r for r in records if r.get("status") == "open"]
                FormStore(db_path).upsert_sites(records)
                state = "verified" if opened else "no_form"
                store.mark(domain, state)
                results.append(
                    {
                        "domain": domain,
                        "status": state,
                        "forms": len(opened),
                        "source": candidate.get("source"),
                    }
                )
        finally:
            hybrid.close()
        return self._write(
            settings,
            task,
            "collect.json",
            {
                "task_id": task.get("id"),
                "verified": len(results),
                "results": results,
                "created_at": iso(utcnow()),
            },
        )

    def _host_authorized(self, host: str, allowed: list[str], db_path: str) -> bool:
        if host_in(host, allowed):
            return True
        conn = connect(db_path)
        try:
            return host_in(host, trusted_domains(conn))
        finally:
            conn.close()

    # ------------------------------------------------------------------- plan
    def _plan(self, settings: dict, task: dict) -> str:
        intent = task.get("intent") or {}
        copy = str(intent.get("copy") or task.get("prompt") or "").strip()
        if not copy:
            raise AgentError("policy", "empty_text")
        db_path = settings.get("db_path")
        if not db_path:
            raise AgentError("policy", "no_db_path")

        forms_cfg = settings.get("forms") or {}
        max_items = max(1, min(_int(forms_cfg.get("max_items_per_run"), 5), MAX_COUNT))
        count = max(1, min(_int(intent.get("count"), max_items), max_items, MAX_COUNT))
        cooldown_days = max(0, _int(forms_cfg.get("cooldown_days"), 90))
        copy_hash = hashlib.sha256(copy.encode("utf-8")).hexdigest()

        store = FormStore(db_path)
        candidates = store.candidates(copy_hash, limit=count, cooldown_days=cooldown_days)
        artifact = self._artifact_path(settings, task)
        title = str(task.get("title") or "").strip()
        owner_email = str(settings.get("owner_email") or "")
        owner_name = str(forms_cfg.get("owner_name") or "")

        items: list[dict] = []
        for site in candidates:
            try:
                fields = json.loads(site.get("fields_json") or "[]")
            except ValueError:
                fields = []
            values = field_values(
                fields,
                copy=copy,
                title=title,
                owner_email=owner_email,
                owner_name=owner_name,
            )
            submission_id = store.add_submission(
                site_id=site["id"],
                domain=site["domain"],
                task_id=str(task.get("id") or ""),
                copy_hash=copy_hash,
                copy_text=copy,
                values=values,
                artifact_path=str(artifact),
            )
            if submission_id is None:
                continue
            items.append(
                {
                    "submission_id": submission_id,
                    "site_id": site["id"],
                    "domain": site["domain"],
                    "form_url": site["form_url"],
                    "page_url": site["page_url"],
                    "title": site.get("title") or "",
                    "values": values,
                    "state": "proposed",
                }
            )

        return self._write(
            settings,
            task,
            "plan.json",
            {
                "task_id": task.get("id"),
                "copy_sha256": copy_hash,
                "copy_chars": len(copy),
                "mode": "manual_submit",
                "count": len(items),
                "cooldown_days": cooldown_days,
                "items": items,
                "note": (
                    "AgentCal 只发现表单并准备预填值，不会提交。人工逐条确认并提交后，"
                    "运行 agentcal forms submitted <submission_id> 记账；"
                    "同一文案对同一网站只会出现一次。"
                ),
                "created_at": iso(utcnow()),
            },
        )

    # -------------------------------------------------------------- internals
    def _rate_gate(self, host: str, settings: dict, db_path: str) -> None:
        limit = _int(settings.get("max_actions_per_min_per_domain"), 6)
        conn = connect(db_path)
        try:
            if not RateGate(conn, utcnow).allow(host, limit):
                raise AgentError("policy", f"rate_limited:{host}")
        finally:
            conn.close()

    def _artifact_path(self, settings: dict, task: dict) -> Path:
        root = Path(settings.get("artifacts_dir") or "artifacts") / "forms"
        return root / (safe_name(str(task.get("id") or "task")) or "task") / "plan.json"

    def _write(self, settings: dict, task: dict, name: str, payload: dict) -> str:
        root = Path(settings.get("artifacts_dir") or "artifacts") / "forms"
        directory = root / (safe_name(str(task.get("id") or "task")) or "task")
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / name
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
        return str(path)
