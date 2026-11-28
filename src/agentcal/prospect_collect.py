"""Budgeted collection of public question/thread URLs for the prospect-reply agent.

GeminiChat is one source among seeds and a local file; every URL is still an
unverified hint until ``prospect-reply`` qualifies it. Collection is idempotent
on (product, domain, thread) and records runs in the shared ``source_runs`` table.
"""
from __future__ import annotations

import csv
import io
import json
import re
from pathlib import Path

from .candidates import CandidateStore
from .clock import iso, utcnow
from .gemini_bridge import GeminiBridge
from .prospects import ProspectStore, normalize_url


def parse_answer(raw: str) -> list[dict]:
    """Strictly extract the JSON array of URL hints from a GeminiChat answer."""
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
        if isinstance(item, dict) and normalize_url(item.get("url") or item.get("link"))
    ]


def build_prompt(product: dict, keywords) -> str:
    words = ", ".join(str(word) for word in (keywords or ())) or "the product's pain points"
    return (
        "请用联网检索，找出 8 条真实存在的公开帖子/提问，用户正在抱怨或询问与下面产品要解决的问题"
        "相关的话题（Reddit、Hacker News、dev.to、Medium、StackExchange、论坛等）。"
        "只输出一个 JSON 数组，不要任何解释文字；每项形如 "
        '{"url": "https://...", "title": "标题", "why": "为什么相关", "posted_at": "2026-11-20"}。'
        "不要编造 URL，只列你在公开页面确认存在的帖子；不要列广告页、产品官网或聚合首页。"
        f"\n产品：{str(product.get('name') or '')} — {str(product.get('positioning') or '')}"
        f"\n目标用户：{str(product.get('icp') or '')}"
        f"\n相关关键词：{words}"
    )


class Source:
    name = "abstract"

    def collect(self) -> list[dict]:
        raise NotImplementedError


class SeedSource(Source):
    name = "seeds"

    def __init__(self, seeds):
        self.seeds = tuple(seeds or ())

    def collect(self) -> list[dict]:
        return [{"url": seed, "why": "config/prospects.seeds"} for seed in self.seeds]


class FileSource(Source):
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
                    out.append({"url": item, "why": str(self.path)})
                elif isinstance(item, dict):
                    out.append(dict(item))
            return out
        rows = []
        for row in csv.DictReader(io.StringIO(text)):
            url = row.get("url") or row.get("URL") or row.get("link")
            if url:
                rows.append(
                    {
                        "url": url,
                        "title": row.get("title") or "",
                        "why": str(self.path),
                    }
                )
        return rows


class GeminiSource(Source):
    name = "gemini"

    def __init__(self, bridge, prompt: str, out_path: str | Path):
        self.bridge = bridge
        self.prompt = prompt
        self.out_path = Path(out_path)

    def collect(self) -> list[dict]:
        raw = self.bridge.ask(self.prompt, self.out_path)
        self.out_path.parent.mkdir(parents=True, exist_ok=True)
        self.out_path.write_text(raw or "", encoding="utf-8")
        return parse_answer(raw)


def _sources(cfg, product: dict, product_id: str, bridge, answer_path: Path, names) -> list[Source]:
    product_cfg = (getattr(cfg, "prospects", None) and cfg.prospects.products.get(product_id)) or {}
    collect_cfg = (getattr(cfg, "prospects", None) and cfg.prospects.collect) or {}
    keywords = product_cfg.get("keywords") or []
    prompt = product_cfg.get("gemini_prompt") or build_prompt(product, keywords)
    out: list[Source] = []
    for name in names or ("seeds", "file", "gemini"):
        if name == "seeds":
            out.append(SeedSource(product_cfg.get("seeds") or []))
        elif name == "file":
            path = product_cfg.get("file_path") or collect_cfg.get("file_path")
            out.append(FileSource(path))
        elif name == "gemini":
            out.append(GeminiSource(bridge, prompt, answer_path))
    return out


def collect_prospects(
    conn,
    cfg,
    product_id: str,
    *,
    bridge=None,
    force: bool = False,
    now_s: str | None = None,
    artifacts_dir: str | None = None,
    product: dict | None = None,
) -> dict:
    """Refresh one product's candidate URLs. Provider failures are contained."""
    prospects_cfg = getattr(cfg, "prospects", None)
    if prospects_cfg is None:
        return {"skipped": "not_configured"}
    collect_cfg = prospects_cfg.collect or {}
    if not collect_cfg.get("enabled", False) and not force:
        return {"skipped": "disabled"}
    product_cfg = prospects_cfg.products.get(product_id) or {}
    if not product and not product_cfg:
        return {"skipped": "unknown_product"}
    product = product or {
        "id": product_id,
        "name": product_cfg.get("name") or product_id,
        "positioning": product_cfg.get("positioning") or "",
        "icp": product_cfg.get("icp") or "",
    }
    now = now_s or iso(utcnow())
    root = Path(artifacts_dir or cfg.core.artifacts_dir) / "prospect-reply" / "collect" / now[:10]
    root.mkdir(parents=True, exist_ok=True)
    active_bridge = bridge or GeminiBridge(
        skill_dir=collect_cfg.get("skill_dir") or None,
        instance_id=str(collect_cfg.get("gemini_instance_id") or ""),
        timeout_s=int(collect_cfg.get("gemini_timeout_s") or 300),
    )
    store = ProspectStore(cfg.core.db_path)
    runs = CandidateStore(cfg.core.db_path)
    report: dict = {"product": product_id, "sources": {}, "inserted": 0}
    names = collect_cfg.get("sources") or ("seeds", "file", "gemini")
    for source in _sources(cfg, product, product_id, active_bridge, root / "gemini-answer.txt", names):
        source_name = f"prospects:{product_id}:{source.name}"
        query = source.prompt if source.name == "gemini" else source.name
        if (
            source.name == "gemini"
            and not force
            and (
                runs.today_successes(source_name, now) >= int(collect_cfg.get("gemini_daily_budget", 2))
                or (
                    runs.last_success(source_name, query=query) is not None
                    and _days_since(runs.last_success(source_name, query=query), now)
                    < float(collect_cfg.get("gemini_ttl_days", 7))
                )
            )
        ):
            report["sources"][source.name] = {"skipped": "budget_or_ttl"}
            continue
        try:
            items = source.collect()
        except Exception as exc:  # noqa: BLE001 - one provider must not break the run
            runs.record_run(source=source_name, query=query, status="failed", domains=0, detail=type(exc).__name__)
            report["sources"][source.name] = {"error": type(exc).__name__}
            continue
        inserted = store.insert(product_id, items, source_name, now_s=now)
        path = root / f"{product_id}-{source.name}.json"
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps({"product": product_id, "source": source.name, "items": items, "inserted": inserted},
                       ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp.replace(path)
        runs.record_run(
            source=source_name,
            query=query,
            status="ok",
            domains=inserted,
            artifact_path=str(path),
            now_s=now,
        )
        report["sources"][source.name] = {"items": len(items), "inserted": inserted}
        report["inserted"] += inserted
    return report


def _days_since(earlier: str, now: str) -> float:
    from .clock import parse_iso

    try:
        return (parse_iso(now) - parse_iso(earlier)).total_seconds() / 86400.0
    except (ValueError, TypeError):
        return 0.0
