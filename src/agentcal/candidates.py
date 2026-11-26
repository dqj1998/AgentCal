"""Candidate domains for form outreach, from several independent sources.

Gemini is one source among others, never the only one. Every candidate is just an
unverified hint: the discovery layer must fetch/parse the site before it becomes
a form_sites row. Collection runs are budgeted and idempotent.
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from pathlib import Path

from .clock import iso, utcnow
from .db import connect, tx
from .gemini_bridge import GeminiBridge

DOMAIN_RE = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}$")


def normalize_domain(value) -> str | None:
    """Reduce a URL, mailto-ish string or host to a bare registrable-looking host."""
    text = str(value or "").strip().lower()
    if not text or "@" in text or " " in text:
        return None
    if "://" in text:
        from urllib.parse import urlparse

        text = (urlparse(text).hostname or "").lower()
    text = text.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    if ":" in text:  # ports are not supported in the candidate pool
        return None
    if text.startswith("www."):
        text = text[4:]
    if not DOMAIN_RE.match(text):
        return None
    return text


def query_hash(text: str) -> str:
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()[:16]


class CandidateStore:
    def __init__(self, db_path):
        self.db_path = str(db_path)

    def insert(self, domains, *, source: str, evidence: str = "", now_s: str | None = None) -> int:
        now = now_s or iso(utcnow())
        conn = connect(self.db_path)
        inserted = 0
        try:
            with tx(conn):
                for value in domains:
                    evidence_value = evidence
                    if isinstance(value, dict):
                        evidence_value = value.get("evidence") or evidence
                        value = value.get("domain")
                    domain = normalize_domain(value)
                    if domain is None:
                        continue
                    if conn.execute(
                        "SELECT 1 FROM form_suppressions WHERE domain=?", (domain,)
                    ).fetchone() is not None:
                        continue
                    cur = conn.execute(
                        "INSERT OR IGNORE INTO form_candidates(domain, source, evidence, state, created_at) "
                        "VALUES(?,?,?,'pending',?)",
                        (domain, source, str(evidence_value)[:300], now),
                    )
                    inserted += cur.rowcount
        finally:
            conn.close()
        return inserted

    def pending(self, limit: int = 3, *, now_s: str | None = None) -> list[dict]:
        conn = connect(self.db_path)
        try:
            return [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM form_candidates WHERE state='pending' "
                    "ORDER BY created_at LIMIT ?",
                    (int(limit),),
                )
            ]
        finally:
            conn.close()

    def mark(self, domain: str, state: str, now_s: str | None = None) -> bool:
        if state not in ("verified", "no_form", "skipped"):
            return False
        conn = connect(self.db_path)
        try:
            cur = conn.execute(
                "UPDATE form_candidates SET state=?, verified_at=? WHERE domain=? AND state='pending'",
                (state, now_s or iso(utcnow()), domain),
            )
            return cur.rowcount == 1
        finally:
            conn.close()

    def last_success(self, source: str, *, query: str = "") -> str | None:
        conn = connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT created_at FROM source_runs WHERE source=? AND query_hash=? "
                "AND status='ok' ORDER BY created_at DESC LIMIT 1",
                (source, query_hash(query) if query else ""),
            ).fetchone()
            return row["created_at"] if row else None
        finally:
            conn.close()

    def today_successes(self, source: str, now_s: str | None = None) -> int:
        day = (now_s or iso(utcnow()))[:10]
        conn = connect(self.db_path)
        try:
            return conn.execute(
                "SELECT COUNT(*) AS n FROM source_runs WHERE source=? AND status='ok' "
                "AND created_at LIKE ?",
                (source, day + "%"),
            ).fetchone()["n"]
        finally:
            conn.close()

    def record_run(
        self,
        *,
        source: str,
        query: str,
        status: str,
        domains: int,
        detail: str = "",
        artifact_path: str | None = None,
        now_s: str | None = None,
    ) -> str:
        run_id = "src_" + uuid.uuid4().hex[:16]
        conn = connect(self.db_path)
        try:
            conn.execute(
                "INSERT INTO source_runs(id, source, query_hash, status, domains, detail, "
                "artifact_path, created_at) VALUES(?,?,?,?,?,?,?,?)",
                (
                    run_id,
                    source,
                    query_hash(query) if query else "",
                    status,
                    int(domains),
                    detail[:300],
                    artifact_path,
                    now_s or iso(utcnow()),
                ),
            )
        finally:
            conn.close()
        return run_id


class CandidateSource:
    """One provider of unverified domain hints."""

    name = "abstract"

    def collect(self) -> list[dict]:
        raise NotImplementedError


class SeedSource(CandidateSource):
    name = "seeds"

    def __init__(self, seeds):
        self.seeds = tuple(seeds or ())

    def collect(self) -> list[dict]:
        return [{"domain": seed, "evidence": "config/forms.seeds"} for seed in self.seeds]


class FileSource(CandidateSource):
    """A local JSON array (strings or {domain, evidence}) or CSV with a domain column."""

    name = "file"

    def __init__(self, path: str | Path | None):
        self.path = Path(path) if path else None

    def collect(self) -> list[dict]:
        if self.path is None or not self.path.is_file():
            return []
        text = self.path.read_text(encoding="utf-8")
        if self.path.suffix.lower() == ".json":
            data = json.loads(text)
            if not isinstance(data, list):
                return []
            out = []
            for item in data:
                if isinstance(item, str):
                    out.append({"domain": item, "evidence": str(self.path)})
                elif isinstance(item, dict) and item.get("domain"):
                    out.append({"domain": item["domain"], "evidence": str(item.get("evidence") or self.path)})
            return out
        import csv
        import io

        rows = []
        for row in csv.DictReader(io.StringIO(text)):
            domain = row.get("domain") or row.get("url") or row.get("host")
            if domain:
                rows.append({"domain": domain, "evidence": str(self.path)})
        return rows


class GeminiSource(CandidateSource):
    name = "gemini"

    def __init__(self, bridge, prompt: str, out_path: str | Path):
        self.bridge = bridge
        self.prompt = prompt
        self.out_path = Path(out_path)

    def collect(self) -> list[dict]:
        raw = self.bridge.ask(self.prompt, self.out_path)
        items = parse_answer(raw)
        return [
            {
                "domain": item.get("domain"),
                "evidence": str(item.get("source_url") or "gemini"),
            }
            for item in items
        ]


def parse_answer(raw: str) -> list[dict]:
    """Strictly extract the JSON array from a GeminiChat answer."""
    if not raw or "Gemini の回答" not in raw:
        raise ValueError("missing_answer_section")
    if raw.rstrip().endswith("…"):
        raise ValueError("truncated_answer")
    body = raw.split("Gemini の回答", 1)[1]
    match = re.search(r"\[\s*\{.*?\}\s*\]", body, re.S)
    if match is None:
        raise ValueError("no_json_array")
    try:
        items = json.loads(match.group(0))
    except ValueError as exc:
        raise ValueError("invalid_json") from exc
    if not isinstance(items, list):
        raise ValueError("not_a_list")
    return [
        item
        for item in items
        if isinstance(item, dict) and normalize_domain(item.get("domain")) is not None
    ]


def build_sources(cfg, bridge, out_path):
    sources: list[CandidateSource] = []
    for name in cfg.collect.sources:
        if name == "seeds":
            sources.append(SeedSource(cfg.forms.seeds))
        elif name == "file":
            sources.append(FileSource(cfg.collect.file_path))
        elif name == "gemini":
            sources.append(GeminiSource(bridge, cfg.collect.gemini_prompt, out_path))
    return sources


def _days_since(earlier: str, now: str) -> float:
    from .clock import parse_iso

    try:
        return (parse_iso(now) - parse_iso(earlier)).total_seconds() / 86400.0
    except (ValueError, TypeError):
        return 0.0


def collect_candidates(conn, cfg, *, artifacts_dir, bridge=None, force=False, now_s=None) -> dict:
    """Populate form_candidates from every due source. Provider failure is contained."""
    if not cfg.collect.enabled and not force:
        return {"skipped": "disabled"}
    now = now_s or iso(utcnow())
    root = Path(artifacts_dir) / "forms" / "collect" / now[:10]
    root.mkdir(parents=True, exist_ok=True)
    answer_path = root / "gemini-answer.txt"
    active_bridge = bridge or GeminiBridge(
        skill_dir=cfg.collect.skill_dir or None,
        instance_id=cfg.collect.gemini_instance_id,
        timeout_s=cfg.collect.gemini_timeout_s,
    )
    store = CandidateStore(cfg.core.db_path)
    report: dict = {"sources": {}, "inserted": 0}
    for source in build_sources(cfg, active_bridge, answer_path):
        query = cfg.collect.gemini_prompt if source.name == "gemini" else source.name
        ttl = cfg.collect.gemini_ttl_days if source.name == "gemini" else 1
        if (
            source.name == "gemini"
            and not force
            and store.today_successes("gemini", now) >= cfg.collect.gemini_daily_budget
        ):
            report["sources"][source.name] = "skipped:daily_budget"
            continue
        last = store.last_success(source.name, query=query)
        if not force and last and _days_since(last, now) < ttl:
            report["sources"][source.name] = "skipped:ttl"
            continue
        try:
            items = source.collect()
        except Exception as exc:  # noqa: BLE001 - one provider must not block the others
            store.record_run(
                source=source.name, query=query, status="failed",
                domains=0, detail=f"{type(exc).__name__}:{str(exc)[:160]}", now_s=now,
            )
            report["sources"][source.name] = f"failed:{type(exc).__name__}"
            continue
        items = items[: max(1, int(cfg.collect.max_candidates))]
        inserted = store.insert(items, source=source.name, now_s=now)
        artifact = str(answer_path) if source.name == "gemini" and answer_path.exists() else None
        store.record_run(
            source=source.name, query=query, status="ok", domains=len(items),
            detail=f"inserted={inserted}", artifact_path=artifact, now_s=now,
        )
        report["sources"][source.name] = len(items)
        report["inserted"] += inserted
    summary = root / "collect.json"
    summary.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    report["artifact"] = str(summary)
    return report
