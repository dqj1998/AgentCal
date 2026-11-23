"""Campaign planning and control-plane bridge.

The campaign agent plans; the existing marketing agent publishes.  The bridge is
the ordinary commands/tasks queue: a plan artifact is ingested into
``publish_requests`` rows, an approved row becomes one ``commands`` row, and the
scheduler turns that into a normal ``marketing`` task.  No agent calls another
agent and no shared JSON file is used as a handoff channel.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import tomllib
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .clock import iso, parse_iso, utcnow
from .config import AppConfig
from .db import tx
from .fsm import new_id

log = logging.getLogger(__name__)

PLAN_SCHEMA = 1
ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
CADENCE_RE = re.compile(r"(\d+)\s*/\s*(day|week|month)", re.I)
SAFE_NAME = re.compile(r"[^A-Za-z0-9_.-]")

TERMINAL_TASK_STATES = frozenset({"success", "failed", "cancelled", "canceled"})
PUBLISHED_REQUEST_STATES = frozenset({"published", "rejected", "failed"})


def _safe_id(value: str, label: str) -> str:
    text = str(value or "").strip().lower()
    if not ID_RE.match(text):
        raise ValueError(f"invalid_{label}:{value!r}")
    return text


def load_product(products_dir: str | Path, product_id: str) -> dict:
    """Load one product profile from ``config/products/<id>.toml``."""
    product_id = _safe_id(product_id, "product_id")
    path = Path(products_dir) / f"{product_id}.toml"
    with path.open("rb") as handle:
        product = tomllib.load(handle)
    if not isinstance(product, dict):
        raise ValueError(f"product_not_object:{path}")
    product.setdefault("id", product_id)
    return product


def load_playbook(playbooks_dir: str | Path, playbook_id: str) -> dict:
    """Load one channel playbook from ``config/playbooks/<id>.toml``."""
    playbook_id = _safe_id(playbook_id, "playbook_id")
    path = Path(playbooks_dir) / f"{playbook_id}.toml"
    with path.open("rb") as handle:
        playbook = tomllib.load(handle)
    if not isinstance(playbook, dict):
        raise ValueError(f"playbook_not_object:{path}")
    playbook.setdefault("id", playbook_id)
    return playbook


def product_playbook_id(product: dict) -> str:
    return str(product.get("playbook") or product.get("type") or "").strip()


def _channel_id(channel: dict) -> str:
    return str(channel.get("id") or channel.get("name") or "").strip()


def _channel_outlets(channel: dict) -> list[str]:
    raw = channel.get("outlets")
    if raw is None:
        raw = channel.get("outlet")
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for value in raw:
        name = str(value or "").strip().lower()
        if name and name not in out:
            out.append(name)
    return out


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _positive_int(value: Any, default: int) -> int:
    """A cap of 0 means "unset", not "publish nothing" — fall back to the configured default."""
    number = _int(value, 0)
    return number if number > 0 else default


def _cadence_counts(cadence: str | None) -> tuple[int, int]:
    """Return (count, period_days) for a human cadence such as ``3/week``."""
    text = str(cadence or "1/week").strip().lower()
    match = CADENCE_RE.search(text)
    if match:
        count = max(1, _int(match.group(1), 1))
        unit = match.group(2).lower()
        period = {"day": 1, "week": 7, "month": 30}[unit]
        return count, period
    if "month" in text:
        return 1, 30
    if "week" in text:
        return 1, 7
    if "day" in text:
        return 1, 1
    return 1, 30


def _occurrences(cadence: str | None, horizon_days: int) -> int:
    count, period = _cadence_counts(cadence)
    return max(0, horizon_days * count // period)


def _brief(product: dict, channel: dict) -> str:
    notes = str(channel.get("notes") or "").strip()
    positioning = str(product.get("positioning") or "").strip()
    icp = product.get("icp") or ""
    if isinstance(icp, list):
        icp = ", ".join(str(item) for item in icp)
    audience = str(icp or "").strip()
    parts = [notes, positioning]
    if audience:
        parts.append(f"Audience: {audience}.")
    text = " ".join(part for part in parts if part)
    return text[:2000]


def _checklist(channel: dict) -> list[str]:
    notes = str(channel.get("notes") or "").strip()
    if not notes:
        return ["Review the channel manually and record the outcome."]
    return [part.strip() for part in re.split(r"(?<=[.!?])\s+", notes) if part.strip()][:8]


def _metrics(playbook: dict) -> list[str]:
    out: list[str] = []
    for channel in playbook.get("channel") or []:
        for kpi in channel.get("kpi") or []:
            name = str(kpi or "").strip()
            if name and name not in out:
                out.append(name)
    return out


def _languages(product: dict) -> list[str]:
    raw = product.get("languages") or ["en"]
    if isinstance(raw, str):
        raw = [raw]
    out = [str(item).strip() for item in raw if str(item).strip()]
    return out or ["en"]


def build_plan(
    product: dict,
    playbook: dict,
    *,
    beat: str = "plan",
    horizon_days: int = 7,
    max_items: int = 8,
    now: datetime | None = None,
    mode: str = "propose",
    campaign_id: str | None = None,
    context: dict | None = None,
    human_note: str = "",
) -> dict:
    """Build a deterministic plan.  An LLM planner may replace the item list."""
    now = now or utcnow()
    beat = str(beat or "plan").strip().lower()
    if beat not in ("plan", "review"):
        raise ValueError(f"invalid_beat:{beat}")
    horizon_days = max(1, min(_int(horizon_days, 7), 90))
    max_items = max(1, min(_int(max_items, 8), 50))
    languages = _languages(product)
    product_id = str(product.get("id") or "")
    playbook_id = str(playbook.get("id") or product_playbook_id(product) or "")
    approval = str(product.get("approval") or "auto_low_risk").strip().lower()
    if approval not in ("propose", "auto_low_risk"):
        approval = "auto_low_risk"
    plan: dict = {
        "schema_version": PLAN_SCHEMA,
        "product_id": product_id,
        "playbook": playbook_id,
        "beat": beat,
        "mode": mode,
        "horizon_days": horizon_days,
        "max_items": max_items,
        "campaign_id": campaign_id,
        "approval_mode": approval,
        "daily_cap": _int(product.get("daily_cap"), 0),
        "weekly_cap": _int(product.get("weekly_cap"), 0),
        "generated_at": iso(now),
        "summary": "",
        "items": [],
        "metrics_to_watch": _metrics(playbook),
        "assumptions": [],
        "warnings": [],
        "usage": {},
    }
    if human_note:
        plan["human_note"] = human_note[:2000]

    if beat == "review":
        return _review_plan(plan, product, playbook, now, horizon_days, context or {})

    channels = [channel for channel in playbook.get("channel") or [] if isinstance(channel, dict)]
    items: list[dict] = []
    for index, channel in enumerate(channels):
        channel_id = _channel_id(channel)
        if not channel_id:
            continue
        outlets = _channel_outlets(channel)
        kind = "publish" if outlets else "assist"
        count = _occurrences(channel.get("cadence"), horizon_days)
        if count <= 0:
            continue
        for occurrence in range(count):
            due = now + timedelta(days=occurrence * max(1, 7 // max(1, count)), hours=1)
            if due > now + timedelta(days=horizon_days):
                due = now + timedelta(days=horizon_days)
            publish = []
            for outlet in outlets:
                publish.append(
                    {
                        "outlet": outlet,
                        "language": languages[0],
                        "source_refs": [str(product.get("claims_file") or "")] if product.get("claims_file") else [],
                        "media_refs": [],
                        "canonical_from": str(channel.get("canonical_from") or "") or None,
                    }
                )
            item = {
                "key": f"{now.date().isoformat()}-{channel_id}-{occurrence + 1}",
                "channel": channel_id,
                "stage": str(channel.get("stage") or ""),
                "kind": kind,
                "automation": str(channel.get("automation") or ""),
                "title": f"{product.get('name') or product_id} — {channel_id.replace('_', ' ').title()}",
                "brief": _brief(product, channel),
                "due_at": iso(due),
                "priority": index + 1,
                "publish": publish,
            }
            if kind == "assist":
                item["checklist"] = _checklist(channel)
            items.append(item)

    items.sort(key=lambda item: (item["priority"], item["due_at"]))
    items = items[:max_items]
    plan["items"] = items
    plan["summary"] = (
        f"{product.get('name') or product_id}: {len(items)} item(s) over {horizon_days} day(s), "
        f"mode={mode}."
    )
    plan["assumptions"] = [
        "Product facts come from the product profile and its claims file.",
        "Assist channels are executed by a human; publish channels use the existing marketing agent.",
    ]
    if human_note:
        plan["assumptions"].append(f"Human note: {human_note[:500]}")
    if len(items) < len(channels):
        plan["warnings"].append("Some channels were dropped by max_items or cadence.")
    plan["usage"] = {"model": "deterministic", "prompt_tokens": 0, "completion_tokens": 0, "latency_ms": 0}
    return plan


def _review_plan(
    plan: dict,
    product: dict,
    playbook: dict,
    now: datetime,
    horizon_days: int,
    context: dict,
) -> dict:
    counts = context.get("counts") or {}
    plan["summary"] = (
        f"{product.get('name') or product.get('id')}: review of the last {horizon_days} day(s); "
        f"published={counts.get('published', 0)}, proposed={counts.get('proposed', 0)}, "
        f"failed={counts.get('failed', 0)}."
    )
    plan["items"] = []
    plan["review"] = {
        "window_days": horizon_days,
        "counts": counts,
        "recent_results": context.get("recent_results") or [],
        "recommendations": _recommendations(counts),
    }
    plan["metrics_to_watch"] = _metrics(playbook)
    plan["assumptions"] = ["Review reads campaign state only; it does not publish."]
    plan["usage"] = {"model": "deterministic", "prompt_tokens": 0, "completion_tokens": 0, "latency_ms": 0}
    return plan


def _recommendations(counts: dict) -> list[str]:
    out: list[str] = []
    if _int(counts.get("proposed"), 0) > 0:
        out.append("Approve or reject the proposed requests before the next planning beat.")
    if _int(counts.get("failed"), 0) > 0:
        out.append("Inspect failed requests; fix the outlet or copy before retrying.")
    if _int(counts.get("published"), 0) == 0:
        out.append("No published requests in this window; verify outlet connectivity and caps.")
    if _int(counts.get("assist"), 0) > 0:
        out.append("Close the assist checklist items and record their outcomes.")
    return out


def review_context(db_path: str | Path | None, product_id: str, window_days: int) -> dict:
    """Read-only campaign state for the review beat."""
    if not db_path:
        return {"counts": {}, "recent_results": []}
    path = Path(db_path)
    if not path.exists():
        return {"counts": {}, "recent_results": []}
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return {"counts": {}, "recent_results": []}
    try:
        rows = conn.execute(
            "SELECT state, COUNT(*) AS n FROM publish_requests WHERE product_id=? GROUP BY state",
            (product_id,),
        ).fetchall()
        counts = {str(row["state"]): int(row["n"]) for row in rows}
        assist = conn.execute(
            "SELECT COUNT(*) AS n FROM campaign_items WHERE kind='assist' AND state='planned'"
        ).fetchone()
        counts["assist"] = int(assist["n"]) if assist else 0
        recent = conn.execute(
            "SELECT outlet, title, result_url, due_at FROM publish_requests "
            "WHERE product_id=? AND state='published' ORDER BY updated_at DESC LIMIT 10",
            (product_id,),
        ).fetchall()
        return {
            "counts": counts,
            "recent_results": [dict(row) for row in recent],
        }
    except sqlite3.Error:
        return {"counts": {}, "recent_results": []}
    finally:
        conn.close()


def write_plan(artifacts_dir: str | Path, task_id: str, plan: dict) -> Path:
    """Write plan.json and plan.md; return the JSON path."""
    safe = SAFE_NAME.sub("_", str(task_id or "task"))[:100]
    directory = Path(artifacts_dir) / "campaign" / safe
    directory.mkdir(parents=True, exist_ok=True)
    json_path = directory / "plan.json"
    md_path = directory / "plan.md"
    tmp = json_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(json_path)
    md_path.write_text(render_plan_markdown(plan), encoding="utf-8")
    return json_path


def render_plan_markdown(plan: dict) -> str:
    lines = [
        f"# Campaign plan — {plan.get('product_id')}",
        "",
        f"- beat: {plan.get('beat')}",
        f"- mode: {plan.get('mode')}",
        f"- horizon: {plan.get('horizon_days')} day(s)",
        f"- generated: {plan.get('generated_at')}",
        "",
        f"## Summary",
        "",
        str(plan.get("summary") or ""),
        "",
        "## Items",
        "",
    ]
    for item in plan.get("items") or []:
        lines.append(f"### {item.get('title')}")
        lines.append("")
        lines.append(f"- key: {item.get('key')}")
        lines.append(f"- channel: {item.get('channel')} ({item.get('kind')})")
        lines.append(f"- due: {item.get('due_at')}")
        lines.append(f"- brief: {item.get('brief')}")
        for pub in item.get("publish") or []:
            lines.append(f"- outlet: {pub.get('outlet')} ({pub.get('language')})")
        for check in item.get("checklist") or []:
            lines.append(f"- [ ] {check}")
        lines.append("")
    review = plan.get("review")
    if review:
        lines.extend(["## Review", ""])
        lines.append(f"- counts: {review.get('counts')}")
        for rec in review.get("recommendations") or []:
            lines.append(f"- {rec}")
        lines.append("")
    for warning in plan.get("warnings") or []:
        lines.append(f"- warning: {warning}")
    return "\n".join(lines).rstrip() + "\n"


def validate_llm_items(
    items: Any,
    product: dict,
    playbook: dict,
    *,
    now: datetime,
    horizon_days: int,
    max_items: int,
) -> list[dict]:
    """Validate and normalise an LLM item list; raise ValueError on a bad shape."""
    if not isinstance(items, list):
        raise ValueError("items_not_a_list")
    channels = {
        _channel_id(channel): channel
        for channel in playbook.get("channel") or []
        if isinstance(channel, dict) and _channel_id(channel)
    }
    out: list[dict] = []
    seen: set[str] = set()
    for index, raw in enumerate(items):
        if not isinstance(raw, dict):
            continue
        channel_id = str(raw.get("channel") or raw.get("id") or "").strip()
        channel = channels.get(channel_id)
        if channel is None:
            continue
        allowed_outlets = set(_channel_outlets(channel))
        kind = str(raw.get("kind") or ("publish" if allowed_outlets else "assist")).strip().lower()
        if kind not in ("publish", "assist"):
            continue
        publish: list[dict] = []
        if kind == "publish":
            for value in raw.get("publish") or []:
                if isinstance(value, str):
                    value = {"outlet": value}
                if not isinstance(value, dict):
                    continue
                outlet = str(value.get("outlet") or "").strip().lower()
                if outlet not in allowed_outlets:
                    continue
                publish.append(
                    {
                        "outlet": outlet,
                        "language": str(value.get("language") or _languages(product)[0]),
                        "source_refs": value.get("source_refs") or (
                            [str(product.get("claims_file"))] if product.get("claims_file") else []
                        ),
                        "media_refs": value.get("media_refs") or [],
                        "canonical_from": value.get("canonical_from") or channel.get("canonical_from"),
                    }
                )
            if not publish:
                continue
        key = str(raw.get("key") or f"llm-{channel_id}-{index}")[:200]
        if key in seen:
            continue
        seen.add(key)
        try:
            due = parse_iso(str(raw.get("due_at")))
        except (TypeError, ValueError):
            due = now + timedelta(hours=1)
        if due < now:
            due = now + timedelta(hours=1)
        if due > now + timedelta(days=horizon_days):
            due = now + timedelta(days=horizon_days)
        item = {
            "key": key,
            "channel": channel_id,
            "stage": str(raw.get("stage") or channel.get("stage") or ""),
            "kind": kind,
            "automation": str(raw.get("automation") or channel.get("automation") or ""),
            "title": str(raw.get("title") or _channel_id(channel))[:1024],
            "brief": str(raw.get("brief") or _brief(product, channel))[:2000],
            "due_at": iso(due),
            "priority": _int(raw.get("priority"), index + 1),
            "publish": publish,
        }
        if kind == "assist":
            item["checklist"] = raw.get("checklist") or _checklist(channel)
        out.append(item)
    if not out:
        raise ValueError("no_valid_items")
    out.sort(key=lambda item: (item["priority"], item["due_at"]))
    return out[:max_items]


class CampaignService:
    """Control-plane bridge between campaign plans and the marketing agent."""

    def __init__(self, conn: sqlite3.Connection, cfg: AppConfig, clock=utcnow):
        self.conn = conn
        self.cfg = cfg
        self.clock = clock

    def ingest_plans(self, limit: int = 20) -> dict:
        rows = self.conn.execute(
            """SELECT t.id AS task_id, t.updated_at AS updated_at
               FROM tasks t
               WHERE t.agent='campaign' AND t.state='success'
                 AND NOT EXISTS (SELECT 1 FROM campaign_plans p WHERE p.task_id=t.id)
               ORDER BY t.updated_at ASC LIMIT ?""",
            (limit,),
        ).fetchall()
        result = {"plans": 0, "items": 0, "requests": 0, "auto": 0, "proposed": 0}
        for row in rows:
            task_id = row["task_id"]
            artifact = self._plan_artifact(task_id)
            if artifact is None:
                continue
            try:
                plan = json.loads(artifact.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                log.warning("campaign plan unreadable: %s", artifact)
                continue
            try:
                counts = self._ingest_one(task_id, plan, artifact)
            except (ValueError, KeyError, sqlite3.Error) as exc:
                log.warning("campaign plan rejected: %s: %s", task_id, exc)
                continue
            for key in result:
                result[key] += counts.get(key, 0)
        return result

    def _plan_artifact(self, task_id: str) -> Path | None:
        row = self.conn.execute(
            """SELECT s.output_ref FROM steps s JOIN runs r ON r.id=s.run_id
               WHERE r.task_id=? AND s.kind='plan' AND s.state='done' AND s.output_ref IS NOT NULL
               ORDER BY s.ended_at DESC LIMIT 1""",
            (task_id,),
        ).fetchone()
        if row is None or not row["output_ref"]:
            return None
        path = Path(row["output_ref"])
        return path if path.exists() else None

    def _ingest_one(self, task_id: str, plan: dict, artifact: Path) -> dict:
        if _int(plan.get("schema_version"), 0) != PLAN_SCHEMA:
            raise ValueError("unsupported_plan_schema")
        product_id = _safe_id(str(plan.get("product_id") or ""), "product_id")
        beat = str(plan.get("beat") or "plan").strip().lower()
        if beat not in ("plan", "review"):
            raise ValueError("invalid_beat")
        campaign_id = self.ensure_campaign(plan)
        plan_id = new_id("pln")
        now_s = iso(self.clock())
        horizon_start = str(plan.get("generated_at") or now_s)
        horizon_end = iso(parse_iso(horizon_start) + timedelta(days=_int(plan.get("horizon_days"), 7)))
        counts = {"plans": 1, "items": 0, "requests": 0, "auto": 0, "proposed": 0}
        with tx(self.conn):
            cur = self.conn.execute(
                """INSERT OR IGNORE INTO campaign_plans(
                     id, campaign_id, task_id, artifact_path, horizon_start, horizon_end, state, created_at
                   ) VALUES(?,?,?,?,?,?,?,?)""",
                (
                    plan_id,
                    campaign_id,
                    task_id,
                    str(artifact),
                    horizon_start,
                    horizon_end,
                    "review" if beat == "review" else "ingested",
                    now_s,
                ),
            )
            if cur.rowcount != 1:
                return counts
            if beat == "review":
                self._event(campaign_id, None, "campaign", "review_ingested", {"task_id": task_id})
                return counts
            auto_outlets = set(self.cfg.campaign.auto_outlets)
            approval = str(plan.get("approval_mode") or self.cfg.campaign.approval_mode)
            for item in plan.get("items") or []:
                if not isinstance(item, dict):
                    continue
                item_id = self._ingest_item(campaign_id, plan_id, item, now_s)
                if item_id is None:
                    continue
                counts["items"] += 1
                for pub in item.get("publish") or []:
                    if not isinstance(pub, dict):
                        continue
                    state = "approved" if approval == "auto_low_risk" and str(pub.get("outlet") or "") in auto_outlets else "proposed"
                    if self._ingest_request(campaign_id, item_id, product_id, item, pub, state, now_s):
                        counts["requests"] += 1
                        counts["auto" if state == "approved" else "proposed"] += 1
            self._event(campaign_id, None, "campaign", "plan_ingested", {"task_id": task_id, "counts": counts})
        self._record_usage(task_id, plan)
        return counts

    def _ingest_item(self, campaign_id: str, plan_id: str, item: dict, now_s: str) -> str | None:
        key = str(item.get("key") or "").strip()
        channel = str(item.get("channel") or "").strip()
        kind = str(item.get("kind") or "").strip().lower()
        if not key or not channel or kind not in ("publish", "assist"):
            return None
        item_id = new_id("itm")
        cur = self.conn.execute(
            """INSERT OR IGNORE INTO campaign_items(
                 id, campaign_id, plan_id, item_key, channel, stage, kind, title, brief,
                 due_at, priority, state, metadata_json, created_at, updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                item_id,
                campaign_id,
                plan_id,
                key,
                channel,
                str(item.get("stage") or ""),
                kind,
                str(item.get("title") or "")[:1024],
                str(item.get("brief") or "")[:4000],
                str(item.get("due_at") or now_s),
                _int(item.get("priority"), 3),
                "planned",
                json.dumps(
                    {
                        "automation": item.get("automation"),
                        "checklist": item.get("checklist") or [],
                    },
                    ensure_ascii=False,
                ),
                now_s,
                now_s,
            ),
        )
        if cur.rowcount != 1:
            existing = self.conn.execute(
                "SELECT id FROM campaign_items WHERE campaign_id=? AND item_key=?",
                (campaign_id, key),
            ).fetchone()
            return existing["id"] if existing else None
        return item_id

    def _ingest_request(
        self,
        campaign_id: str,
        item_id: str,
        product_id: str,
        item: dict,
        pub: dict,
        state: str,
        now_s: str,
    ) -> bool:
        outlet = str(pub.get("outlet") or "").strip().lower()
        if not outlet:
            return False
        title = str(item.get("title") or "")[:1024]
        brief = str(item.get("brief") or "")[:4000]
        language = str(pub.get("language") or "en")
        content_hash = hashlib.sha256(
            json.dumps(
                {"product": product_id, "outlet": outlet, "title": title, "brief": brief, "language": language},
                sort_keys=True,
                ensure_ascii=False,
            ).encode()
        ).hexdigest()
        request_id = new_id("req")
        cur = self.conn.execute(
            """INSERT OR IGNORE INTO publish_requests(
                 id, campaign_id, item_id, product_id, outlet, language, title, brief,
                 content_hash, canonical_url, canonical_from, depends_on, source_refs_json,
                 local_media_json, source_as_copy, due_at, state, approved_by, approved_at,
                 dispatch_task_id, result_url, error, created_at, updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                request_id,
                campaign_id,
                item_id,
                product_id,
                outlet,
                language,
                title,
                brief,
                content_hash,
                None,
                str(pub.get("canonical_from") or "") or None,
                str(pub.get("depends_on") or "") or None,
                json.dumps(pub.get("source_refs") or [], ensure_ascii=False),
                json.dumps(pub.get("media_refs") or [], ensure_ascii=False),
                1 if pub.get("source_as_copy") else 0,
                str(item.get("due_at") or now_s),
                state,
                "auto" if state == "approved" else None,
                now_s if state == "approved" else None,
                None,
                None,
                None,
                now_s,
                now_s,
            ),
        )
        return cur.rowcount == 1

    def ensure_campaign(self, plan: dict) -> str:
        product_id = _safe_id(str(plan.get("product_id") or ""), "product_id")
        row = self.conn.execute(
            "SELECT id FROM campaigns WHERE product_id=? AND status='active'", (product_id,)
        ).fetchone()
        if row is not None:
            return row["id"]
        campaign_id = new_id("cmp")
        now_s = iso(self.clock())
        with tx(self.conn):
            self.conn.execute(
                """INSERT OR IGNORE INTO campaigns(
                     id, product_id, playbook, stage, status, approval_mode, daily_cap,
                     weekly_cap, config_json, created_at, updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    campaign_id,
                    product_id,
                    str(plan.get("playbook") or ""),
                    "",
                    "active",
                    str(plan.get("approval_mode") or self.cfg.campaign.approval_mode),
                    _positive_int(plan.get("daily_cap"), self.cfg.campaign.daily_cap),
                    _positive_int(plan.get("weekly_cap"), self.cfg.campaign.weekly_cap),
                    json.dumps({"product_id": product_id}, ensure_ascii=False),
                    now_s,
                    now_s,
                ),
            )
            row = self.conn.execute(
                "SELECT id FROM campaigns WHERE product_id=? AND status='active'", (product_id,)
            ).fetchone()
        return row["id"] if row else campaign_id

    def _record_usage(self, task_id: str, plan: dict) -> None:
        usage = plan.get("usage") or {}
        if not isinstance(usage, dict) or str(usage.get("model") or "") in ("", "deterministic"):
            return
        run = self.conn.execute(
            "SELECT id FROM runs WHERE task_id=? ORDER BY attempt_no DESC LIMIT 1", (task_id,)
        ).fetchone()
        if run is None:
            return
        if self.conn.execute(
            "SELECT 1 FROM llm_calls WHERE run_id=? AND route='campaign_planner' LIMIT 1", (run["id"],)
        ).fetchone():
            return
        prompt_tokens = _int(usage.get("prompt_tokens"), 0)
        completion_tokens = _int(usage.get("completion_tokens"), 0)
        cost = (
            prompt_tokens / 1000 * self.cfg.campaign.planner_price_in_per_1k
            + completion_tokens / 1000 * self.cfg.campaign.planner_price_out_per_1k
        )
        self.conn.execute(
            "INSERT INTO llm_calls(id, run_id, route, model, prompt_tokens, completion_tokens, "
            "cost_usd, latency_ms, schema_ok, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                new_id("llm"),
                run["id"],
                "campaign_planner",
                str(usage.get("model") or ""),
                prompt_tokens,
                completion_tokens,
                cost,
                _int(usage.get("latency_ms"), 0),
                1,
                iso(self.clock()),
            ),
        )

    def dispatch_due(self, limit: int = 20) -> int:
        now = self.clock()
        now_s = iso(now)
        rows = self.conn.execute(
            "SELECT * FROM publish_requests WHERE state='approved' AND due_at<=? "
            "ORDER BY due_at ASC LIMIT ?",
            (now_s, limit),
        ).fetchall()
        dispatched = 0
        for row in rows:
            if not self._within_caps(row, now):
                continue
            canonical_url = self._canonical_url(row)
            if row["canonical_from"] and not canonical_url:
                continue
            parsed = {
                "title": row["title"],
                "agent": "marketing",
                "outlets": [row["outlet"]],
                "payload_ref": None,
                "attachments": [],
                "confidence": None,
                "prompt": row["brief"],
                "due_at": row["due_at"],
                "calendar_id": None,
                "event_id": None,
                "language": row["language"],
                "canonical_url": canonical_url,
                "canonical_from": row["canonical_from"],
                "source_refs": json.loads(row["source_refs_json"] or "[]"),
                "local_media": json.loads(row["local_media_json"] or "[]"),
                "source_as_copy": bool(row["source_as_copy"]),
                "campaign_request_id": row["id"],
                "campaign_id": row["campaign_id"],
                "product_id": row["product_id"],
            }
            with tx(self.conn):
                cur = self.conn.execute(
                    """INSERT OR IGNORE INTO commands(
                         id, idem_key, source, actor_id, raw_ref, parsed_json,
                         signature_ok, policy_verdict, received_at, applied_at
                       ) VALUES(?,?,?,?,?,?,?,?,?,NULL)""",
                    (
                        new_id("cmd"),
                        f"campaign:{row['id']}",
                        "campaign",
                        "campaign",
                        row["id"],
                        json.dumps(parsed, ensure_ascii=False),
                        1,
                        "allow",
                        now_s,
                    ),
                )
                if cur.rowcount != 1:
                    continue
                self.conn.execute(
                    "UPDATE publish_requests SET state='dispatched', dispatched_at=?, updated_at=? "
                    "WHERE id=? AND state='approved'",
                    (now_s, now_s, row["id"]),
                )
                self._event(row["campaign_id"], row["id"], "campaign", "request_dispatched", {})
            dispatched += 1
        return dispatched

    def _within_caps(self, row: sqlite3.Row, now: datetime) -> bool:
        campaign = self.conn.execute(
            "SELECT daily_cap, weekly_cap FROM campaigns WHERE id=?", (row["campaign_id"],)
        ).fetchone()
        daily_cap = _positive_int(campaign["daily_cap"], self.cfg.campaign.daily_cap) if campaign else self.cfg.campaign.daily_cap
        weekly_cap = _positive_int(campaign["weekly_cap"], self.cfg.campaign.weekly_cap) if campaign else self.cfg.campaign.weekly_cap
        daily = self.conn.execute(
            "SELECT COUNT(*) AS n FROM publish_requests WHERE campaign_id=? AND dispatched_at>=?",
            (row["campaign_id"], iso(now - timedelta(hours=24))),
        ).fetchone()["n"]
        weekly = self.conn.execute(
            "SELECT COUNT(*) AS n FROM publish_requests WHERE campaign_id=? AND dispatched_at>=?",
            (row["campaign_id"], iso(now - timedelta(days=7))),
        ).fetchone()["n"]
        if daily >= daily_cap or weekly >= weekly_cap:
            return False
        duplicate = self.conn.execute(
            "SELECT 1 FROM publish_requests WHERE product_id=? AND outlet=? AND content_hash=? "
            "AND state IN ('dispatched','published') AND dispatched_at>=? LIMIT 1",
            (row["product_id"], row["outlet"], row["content_hash"], iso(now - timedelta(days=30))),
        ).fetchone()
        if duplicate is not None:
            return False
        cooldown = _int(self.cfg.campaign.outlet_cooldown_h, 0)
        if cooldown > 0:
            recent = self.conn.execute(
                "SELECT 1 FROM publish_requests WHERE campaign_id=? AND outlet=? AND dispatched_at>=? LIMIT 1",
                (row["campaign_id"], row["outlet"], iso(now - timedelta(hours=cooldown))),
            ).fetchone()
            if recent is not None:
                return False
        return True

    def _canonical_url(self, row: sqlite3.Row) -> str | None:
        source = str(row["canonical_from"] or "").strip()
        if not source:
            return None
        if source.startswith("req_"):
            other = self.conn.execute(
                "SELECT state, result_url FROM publish_requests WHERE id=?", (source,)
            ).fetchone()
        else:
            other = self.conn.execute(
                "SELECT state, result_url FROM publish_requests WHERE product_id=? AND outlet=? "
                "AND state='published' ORDER BY updated_at DESC LIMIT 1",
                (row["product_id"], source),
            ).fetchone()
        if other is None or other["state"] != "published" or not other["result_url"]:
            return None
        return str(other["result_url"])

    def sync_results(self, limit: int = 50) -> int:
        rows = self.conn.execute(
            "SELECT * FROM publish_requests WHERE state='dispatched' "
            "ORDER BY dispatched_at ASC LIMIT ?",
            (limit,),
        ).fetchall()
        synced = 0
        for row in rows:
            task = self.conn.execute(
                "SELECT * FROM tasks WHERE idem_key=?",
                (f"campaign:{row['id']}:{row['outlet']}",),
            ).fetchone()
            if task is None:
                continue
            state = str(task["state"] or "")
            if state not in TERMINAL_TASK_STATES:
                continue
            now_s = iso(self.clock())
            if state == "success":
                result_url = self._result_url(task["id"])
                with tx(self.conn):
                    self.conn.execute(
                        "UPDATE publish_requests SET state='published', result_url=?, dispatch_task_id=?, "
                        "updated_at=? WHERE id=? AND state='dispatched'",
                        (result_url, task["id"], now_s, row["id"]),
                    )
                    self._event(row["campaign_id"], row["id"], "campaign", "request_published", {"result_url": result_url})
                self._refresh_item(row["item_id"])
                synced += 1
            else:
                error = self._task_error(task["id"]) or state
                with tx(self.conn):
                    self.conn.execute(
                        "UPDATE publish_requests SET state='failed', error=?, dispatch_task_id=?, "
                        "updated_at=? WHERE id=? AND state='dispatched'",
                        (error[:500], task["id"], now_s, row["id"]),
                    )
                    self._event(row["campaign_id"], row["id"], "campaign", "request_failed", {"error": error})
                self._refresh_item(row["item_id"])
                synced += 1
        return synced

    def _result_url(self, task_id: str) -> str | None:
        row = self.conn.execute(
            """SELECT s.output_ref FROM steps s JOIN runs r ON r.id=s.run_id
               WHERE r.task_id=? AND s.output_ref IS NOT NULL
               ORDER BY s.ended_at DESC LIMIT 1""",
            (task_id,),
        ).fetchone()
        return str(row["output_ref"]) if row and row["output_ref"] else None

    def _task_error(self, task_id: str) -> str | None:
        row = self.conn.execute(
            "SELECT exit_reason FROM runs WHERE task_id=? ORDER BY attempt_no DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        return str(row["exit_reason"]) if row and row["exit_reason"] else None

    def _refresh_item(self, item_id: str) -> None:
        rows = self.conn.execute(
            "SELECT state FROM publish_requests WHERE item_id=?", (item_id,)
        ).fetchall()
        states = {str(row["state"]) for row in rows}
        if not states:
            return
        if states <= {"published"}:
            state = "published"
        elif "failed" in states:
            state = "failed"
        elif "dispatched" in states:
            state = "dispatched"
        elif "approved" in states:
            state = "approved"
        else:
            state = "planned"
        self.conn.execute(
            "UPDATE campaign_items SET state=?, updated_at=? WHERE id=?",
            (state, iso(self.clock()), item_id),
        )

    def decide_request(self, request_id: str, decision: str, actor: str, note: str = "") -> bool:
        state = "approved" if decision == "approve" else "rejected"
        now_s = iso(self.clock())
        with tx(self.conn):
            row = self.conn.execute(
                "SELECT campaign_id, state FROM publish_requests WHERE id=?", (request_id,)
            ).fetchone()
            if row is None or row["state"] != "proposed":
                return False
            cur = self.conn.execute(
                "UPDATE publish_requests SET state=?, approved_by=?, approved_at=?, updated_at=? "
                "WHERE id=? AND state='proposed'",
                (state, actor, now_s, now_s, request_id),
            )
            if cur.rowcount != 1:
                return False
            self._event(row["campaign_id"], request_id, actor, f"request_{state}", {"note": note})
        return True

    def list_requests(self, state: str | None = None, product_id: str | None = None, limit: int = 50) -> list[sqlite3.Row]:
        clauses = []
        params: list[Any] = []
        if state:
            clauses.append("state=?")
            params.append(state)
        if product_id:
            clauses.append("product_id=?")
            params.append(product_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        return self.conn.execute(
            f"SELECT * FROM publish_requests {where} ORDER BY due_at ASC LIMIT ?", params
        ).fetchall()

    def summary_lines(self, limit: int = 10) -> list[str]:
        rows = self.list_requests(state="proposed", limit=limit)
        if not rows:
            return ["No proposed campaign requests."]
        lines = [f"Proposed campaign requests ({len(rows)}):"]
        for row in rows:
            lines.append(f"- {row['id']} | {row['outlet']} | {row['title'][:60]} | due {row['due_at']}")
        lines.append("Approve with /approve <request_id> or reject with /deny <request_id>.")
        return lines

    def pending_requests(self, limit: int = 10) -> list[sqlite3.Row]:
        """Proposed requests not yet surfaced in a Telegram summary."""
        return self.conn.execute(
            "SELECT * FROM publish_requests WHERE state='proposed' AND id NOT IN "
            "(SELECT request_id FROM campaign_events WHERE action='summary_sent' AND request_id IS NOT NULL) "
            "ORDER BY due_at ASC LIMIT ?",
            (limit,),
        ).fetchall()

    def mark_notified(self, request_ids: list[str]) -> None:
        with tx(self.conn):
            for request_id in request_ids:
                row = self.conn.execute(
                    "SELECT campaign_id FROM publish_requests WHERE id=?", (request_id,)
                ).fetchone()
                if row is None:
                    continue
                self._event(row["campaign_id"], request_id, "campaign", "summary_sent", {})

    def defer_request(self, request_id: str, days: int, actor: str) -> bool:
        now = self.clock()
        row = self.conn.execute(
            "SELECT campaign_id, state, due_at FROM publish_requests WHERE id=?", (request_id,)
        ).fetchone()
        if row is None or row["state"] not in ("proposed", "approved"):
            return False
        due = parse_iso(row["due_at"]) + timedelta(days=max(days, 1))
        with tx(self.conn):
            self.conn.execute(
                "UPDATE publish_requests SET due_at=?, updated_at=? WHERE id=?",
                (iso(due), iso(now), request_id),
            )
            self._event(row["campaign_id"], request_id, actor, "request_deferred", {"days": days})
        return True

    def set_status(self, campaign_id: str, status: str, actor: str) -> bool:
        if status not in ("active", "paused"):
            return False
        with tx(self.conn):
            cur = self.conn.execute(
                "UPDATE campaigns SET status=?, updated_at=? WHERE id=?",
                (status, iso(self.clock()), campaign_id),
            )
            if cur.rowcount != 1:
                return False
            self._event(campaign_id, None, actor, f"campaign_{status}", {})
        return True

    def _event(self, campaign_id: str, request_id: str | None, actor: str, action: str, detail: dict) -> None:
        self.conn.execute(
            "INSERT INTO campaign_events(id, campaign_id, request_id, actor, action, detail_json, created_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (new_id("cev"), campaign_id, request_id, actor, action, json.dumps(detail, ensure_ascii=False), iso(self.clock())),
        )
