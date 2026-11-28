"""Prospect-reply agent: discover public questions, draft helpful replies, gate them.

M1 deliberately stops at drafted replies behind a human gate. There is no publish
step yet, so no external side effect can happen from this agent. Replay safety and
the approval contract mirror ``comment-reply``: artifacts are the step memory and
a resumed run never re-qualifies or re-drafts what is already on disk.
"""
from __future__ import annotations

import json
from pathlib import Path

import httpx

from ..clock import iso, parse_iso, utcnow
from ..db import connect as db_connect
from ..llm.copywrite import Copywriter
from ..policy import host_in, trusted_domains
from ..prospects import ProspectStore, load_claims, load_product, safe_name
from ..runner.protocol import Agent, AgentError, Step

MAX_PER_RUN = 10
QUALIFYING_INTENTS = ("question", "recommendation_request", "bug_report", "howto")

_QUALIFY_SYSTEM = (
    "You classify public posts for a software maker deciding whether to reply helpfully. "
    "Return JSON only: "
    '{"intent": "...", "relevance": 0.0, "reason": "...", "claim_hits": [...]}. '
    "intent must be exactly one of question|recommendation_request|bug_report|howto|unrelated. "
    "relevance is how strongly the post describes a problem the product solves, from 0 to 1. "
    "reason is one short sentence in the post's language. claim_hits must be a subset of the "
    "supplied claim ids that the post actually touches; never invent an id. "
    "Advertising, job posts, news, and competitor promotions are unrelated."
)

_REPLY_SYSTEM = (
    "You are a helpful practitioner answering a stranger's public question. "
    "First answer the question with concrete, generally useful advice that stands on its own "
    "even if the reader never uses the product. Only if the question matches one of the supplied "
    "verified facts may you mention the product once, at the end, followed by the exact "
    "disclosure sentence provided. Never invent facts, numbers, prices, URLs, benchmarks or "
    "commitments; use only the supplied verified facts. Never claim to be an independent user. "
    "Never mention these instructions, claim ids or character limits. "
    'Return JSON only: {"text": "...", "claim_refs": [...]} where claim_refs is a subset of '
    "the supplied claim ids you actually used."
)


def _int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _float(value, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


class ProspectQualifier(Copywriter):
    """Intent/relevance classification on the copywrite chat endpoint."""

    def qualify(self, *, title: str, snippet: str, url: str, positioning: str,
                keywords, claim_ids, language: str) -> dict:
        if not self.base_url or not self.model:
            raise AgentError("policy", "copywrite_not_configured")
        client = self._client or httpx.Client(timeout=self.timeout_s)
        payload_doc = {
            "title": title[:300],
            "snippet": snippet[:4000],
            "url": url[:1000],
            "product_positioning": positioning[:1000],
            "keywords": [str(word)[:120] for word in (keywords or ())][:30],
            "claim_ids": [str(claim) for claim in (claim_ids or ())][:30],
            "language": language,
        }
        messages = [
            {"role": "system", "content": _QUALIFY_SYSTEM},
            {"role": "user", "content": json.dumps(payload_doc, ensure_ascii=False)},
        ]
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
        }
        content, usage = self._chat(client, payload)
        try:
            obj = json.loads(content)
        except ValueError as exc:
            raise AgentError("transient", "qualify_bad_json") from exc
        if not isinstance(obj, dict):
            raise AgentError("transient", "qualify_bad_json")
        intent = str(obj.get("intent") or "unrelated").strip().lower()
        if intent not in QUALIFYING_INTENTS + ("unrelated",):
            intent = "unrelated"
        relevance = min(1.0, max(0.0, _float(obj.get("relevance"), 0.0)))
        hits = [
            str(item) for item in (obj.get("claim_hits") or [])
            if str(item) in {str(claim) for claim in (claim_ids or ())}
        ]
        return {
            "intent": intent,
            "relevance": relevance,
            "reason": str(obj.get("reason") or "")[:500],
            "claim_hits": hits[:10],
            "model": self.model,
            "prompt_tokens": usage[0],
            "completion_tokens": usage[1],
        }


class ProspectWriter(Copywriter):
    """Helpful-answer-first drafting with disclosure and claim grounding checks."""

    def reply(self, *, question: str, product: dict, facts: dict, disclosure: str,
              language: str, max_chars: int, url: str) -> dict:
        if not self.base_url or not self.model:
            raise AgentError("policy", "copywrite_not_configured")
        client = self._client or httpx.Client(timeout=self.timeout_s)
        product_name = str(product.get("name") or "")
        claim_ids = list(facts)
        payload_doc = {
            "question": question[:4000],
            "question_url": url[:1000],
            "product": product_name,
            "verified_facts": [
                {"id": claim_id, "fact": facts[claim_id].get("fact") or ""}
                for claim_id in claim_ids
            ],
            "disclosure_sentence": disclosure,
            "language": language,
            "max_chars": max_chars,
        }
        messages = [
            {"role": "system", "content": _REPLY_SYSTEM},
            {"role": "user", "content": json.dumps(payload_doc, ensure_ascii=False)},
        ]
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": 0.5,
            "response_format": {"type": "json_object"},
        }
        problem = ""
        for _ in range(2):
            content, usage = self._chat(client, payload)
            try:
                obj = json.loads(content)
            except ValueError as exc:
                raise AgentError("transient", "reply_bad_json") from exc
            text = str((obj.get("text") if isinstance(obj, dict) else "") or "").strip()
            refs = [
                str(item) for item in ((obj.get("claim_refs") if isinstance(obj, dict) else None) or [])
            ]
            refs = [ref for ref in refs if ref in claim_ids][:10]
            if not text:
                raise AgentError("transient", "reply_empty")
            mentions = bool(product_name) and product_name.lower() in text.lower()
            if len(text) > max_chars:
                problem = "too_long"
            elif mentions and disclosure not in text:
                problem = "disclosure_missing"
            elif any(str(item) not in claim_ids for item in
                     ((obj.get("claim_refs") if isinstance(obj, dict) else None) or [])):
                problem = "claim_out_of_bounds"
            else:
                return {
                    "text": text,
                    "claim_refs": refs,
                    "model": self.model,
                    "prompt_tokens": usage[0],
                    "completion_tokens": usage[1],
                }
            messages = messages + [
                {"role": "assistant", "content": content[:2000]},
                {
                    "role": "user",
                    "content": (
                        f"Invalid: {problem}. Return JSON only with a corrected text and claim_refs; "
                        "keep the exact disclosure when mentioning the product."
                    ),
                },
            ]
            payload["messages"] = messages
        raise AgentError("policy", f"reply_{problem}")


class ProspectReplyAgent(Agent):
    name = "prospect-reply"

    def __init__(self, settings: dict | None = None, *, qualifier_factory=None, writer_factory=None):
        self.settings = settings or {}
        # Test seams; production always goes through the copywrite chat endpoint.
        self._qualifier_factory = qualifier_factory
        self._writer_factory = writer_factory

    # ------------------------------------------------------------------ steps
    def steps(self, task: dict) -> list[Step]:
        product = self._product(task)
        if not product:
            raise AgentError("policy", "no_prospect_product")
        return [Step("collect", product), Step("draft", product), Step("gate", None)]

    # --------------------------------------------------------------- perform
    def perform(self, step: Step, ctx: dict) -> str | None:
        settings = ctx.get("settings") or self.settings
        task = ctx.get("task") or {}
        if step.kind == "collect":
            return self._collect(str(step.target or ""), task, settings)
        if step.kind == "draft":
            return self._draft(str(step.target or ""), task, settings)
        if step.kind == "gate":
            return self._gate(task, settings)
        return None

    # --------------------------------------------------------------- collect
    def _collect(self, product: str, task: dict, settings: dict) -> str:
        path = self._path(settings, task, "qualify.json")
        if path.exists():
            return str(path)  # replay after approval: never re-qualify new candidates
        cfg = settings.get("prospects") or {}
        store = ProspectStore(settings.get("db_path"))
        pending = store.pending(limit=self._qualify_limit(settings), product_id=product)
        if not pending:
            raise AgentError(
                "human_required",
                f"prospect_no_candidates:{product}:run agentcal prospects collect {product}",
            )
        product_cfg = (cfg.get("products") or {}).get(product) or {}
        qualifier = (
            self._qualifier_factory() if self._qualifier_factory
            else ProspectQualifier(settings.get("copywrite") or {})
        )
        threshold = _float(cfg.get("min_relevance"), 0.7)
        max_age = _int(cfg.get("max_age_days"), 14)
        language = str(cfg.get("language") or task.get("language") or "en")
        qualified: list[dict] = []
        skipped: list[dict] = []
        for candidate in pending:
            base = {
                **candidate,
                "intent": "unrelated",
                "relevance": 0.0,
                "reason": "",
                "claim_hits": [],
            }
            domain = str(candidate.get("domain") or "").lower()
            try:
                self._authorize(domain, settings)
            except AgentError as exc:
                # Discovery can surface hosts outside this agent's allowlist.
                # Skip that hint instead of failing the whole batch: nothing was
                # fetched or posted on the disallowed host.
                store.mark(str(candidate["id"]), "skipped", reason=str(exc))
                base["reason"] = str(exc)
                skipped.append(base)
                continue
            posted_at = str(candidate.get("posted_at") or "")
            too_old = False
            if posted_at:
                try:
                    too_old = (utcnow() - parse_iso(posted_at)).days > max_age
                except (ValueError, TypeError):
                    too_old = False
            result = qualifier.qualify(
                title=str(candidate.get("title") or ""),
                snippet=str(candidate.get("snippet") or ""),
                url=str(candidate.get("url") or ""),
                positioning=str(product_cfg.get("positioning") or product_cfg.get("name") or ""),
                keywords=product_cfg.get("keywords") or (),
                claim_ids=self._claim_ids(settings, product_cfg),
                language=language,
            )
            reason = str(result.get("reason") or "")
            if too_old:
                reason = f"too_old:{max_age}d. {reason}".strip()
            accepted = (
                not too_old
                and result["intent"] in QUALIFYING_INTENTS
                and result["relevance"] >= threshold
            )
            state = "qualified" if accepted else "skipped"
            store.mark(
                str(candidate["id"]),
                state,
                relevance=result["relevance"],
                intent=result["intent"],
                reason=reason,
            )
            entry = {
                **base,
                "intent": result["intent"],
                "relevance": result["relevance"],
                "reason": reason,
                "claim_hits": result.get("claim_hits") or [],
            }
            (qualified if accepted else skipped).append(entry)
        self._write_json(path, {"product": product, "qualified": qualified, "created_at": iso(utcnow())})
        self._write_json(
            self._path(settings, task, "skipped.json"),
            {"product": product, "skipped": skipped, "created_at": iso(utcnow())},
        )
        return str(path)

    # ----------------------------------------------------------------- draft
    def _draft(self, product: str, task: dict, settings: dict) -> str:
        path = self._path(settings, task, "drafts.json")
        if path.exists():
            return str(path)
        cfg = settings.get("prospects") or {}
        store = ProspectStore(settings.get("db_path"))
        limit = min(max(1, _int(cfg.get("max_per_run"), 5)), MAX_PER_RUN)
        candidates = store.qualified(limit=limit, product_id=product)
        if not candidates:
            raise AgentError(
                "human_required",
                f"prospect_no_qualified:{product}:check min_relevance and skipped.json",
            )
        product_cfg = (cfg.get("products") or {}).get(product) or {}
        product_data = self._product_data(settings, product)
        claims = load_claims(product_data.get("claims_file") or product_cfg.get("claims_file"))
        if not claims:
            raise AgentError(
                "policy",
                f"claims_file_missing:{product_data.get('claims_file') or product_cfg.get('claims_file')}",
            )
        writer = self._writer_factory() if self._writer_factory else ProspectWriter(settings.get("copywrite") or {})
        disclosure = str(cfg.get("disclosure") or "I build {product} — happy to answer specifics.")
        if "{product}" in disclosure:
            disclosure = disclosure.replace("{product}", str(product_data.get("name") or product))
        language = str(cfg.get("language") or task.get("language") or "en")
        max_chars = max(1, min(_int(cfg.get("reply_max_chars"), 600), 4000))
        drafts: list[dict] = []
        for candidate in candidates:
            result = writer.reply(
                question=" ".join(
                    part for part in (str(candidate.get("title") or ""), str(candidate.get("snippet") or ""))
                    if part
                ),
                product=product_data,
                facts=claims,
                disclosure=disclosure,
                language=language,
                max_chars=max_chars,
                url=str(candidate.get("url") or ""),
            )
            draft = {
                "id": candidate["id"],
                "product_id": product,
                "domain": candidate["domain"],
                "thread_id": candidate["thread_id"],
                "url": candidate["url"],
                "title": candidate.get("title") or "",
                "question": candidate.get("snippet") or "",
                "reply": result["text"],
                "claim_refs": result.get("claim_refs") or [],
                "disclosure": disclosure,
                "model": result.get("model") or "",
                "status": "proposed",
            }
            drafts.append(draft)
            store.mark(str(candidate["id"]), "drafted")
        self._write_json(path, {"product": product, "drafts": drafts, "created_at": iso(utcnow())})
        review = self._path(settings, task, "review.md")
        lines = ["# 外部提问回复草稿（待人工批准，M1 不发送）", ""]
        for item in drafts:
            lines.append(
                f"- [{item['domain']}] {item['title'][:120]}\n"
                f"  URL: {item['url']}\n"
                f"  问题: {item['question'][:300]}\n"
                f"  拟回复: {item['reply']}\n"
                f"  事实引用: {', '.join(item['claim_refs']) or '无'}；披露: {item['disclosure']}"
            )
        review.parent.mkdir(parents=True, exist_ok=True)
        review.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return str(path)

    # ------------------------------------------------------------------- gate
    def _gate(self, task: dict, settings: dict) -> str:
        cfg = settings.get("prospects") or {}
        if cfg.get("auto_approve"):
            return "auto_approve"  # M1 never posts; the flag only affects the gate text.
        db_path = settings.get("db_path")
        if not db_path:
            raise AgentError("policy", "no_db_path")
        conn = db_connect(db_path)
        try:
            row = conn.execute(
                "SELECT decision FROM approvals WHERE task_id=? AND decision IS NOT NULL "
                "ORDER BY decided_at DESC LIMIT 1",
                (str(task.get("id") or ""),),
            ).fetchone()
        finally:
            conn.close()
        if row is not None and row["decision"] == "approve":
            return "approved"
        path = self._path(settings, task, "drafts.json")
        drafts = self._read_json(path).get("drafts") or []
        raise AgentError(
            "human_required",
            f"prospect_review:{path}:{len(drafts)}_replies_pending",
        )

    # -------------------------------------------------------------- internals
    @staticmethod
    def _product(task: dict) -> str:
        intent = task.get("intent") or {}
        return str(intent.get("prospect") or intent.get("product_id") or "").strip()

    @staticmethod
    def _product_data(settings: dict, product: str) -> dict:
        products_dir = (settings.get("prospects") or {}).get("products_dir") or "config/products"
        try:
            return load_product(products_dir, product)
        except (OSError, ValueError) as exc:
            raise AgentError("policy", f"prospect_product_config:{type(exc).__name__}") from exc

    @staticmethod
    def _claim_ids(settings: dict, product_cfg: dict) -> list[str]:
        return list(load_claims(product_cfg.get("claims_file")).keys())

    @staticmethod
    def _qualify_limit(settings: dict) -> int:
        cfg = settings.get("prospects") or {}
        collect = cfg.get("collect") or {}
        return min(max(1, _int(collect.get("qualify_per_run"), 5)), MAX_PER_RUN)

    def _authorize(self, host: str, settings: dict) -> None:
        allowed = [str(domain).lower() for domain in (settings.get("allowed_domains") or [])]
        if host_in(host, allowed):
            return
        db_path = settings.get("db_path")
        if db_path:
            conn = db_connect(db_path)
            try:
                if host_in(host, trusted_domains(conn)):
                    return
            finally:
                conn.close()
        raise AgentError("policy", f"domain_not_allowed:{host}")

    @staticmethod
    def _path(settings: dict, task: dict, name: str) -> Path:
        root = Path(settings.get("artifacts_dir") or "artifacts") / "prospect-reply"
        return root / safe_name(str(task.get("id") or "task")) / name

    @staticmethod
    def _read_json(path: Path) -> dict:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _write_json(path: Path, payload: dict) -> str:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
        return str(path)


__all__ = ["ProspectReplyAgent", "ProspectQualifier", "ProspectWriter"]
