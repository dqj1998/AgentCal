"""Candidate pool for external question replies, plus the product claims fact list.

A candidate is only an unverified URL hint. The ``prospect-reply`` agent qualifies
it (intent + relevance) and drafts a reply before anything is posted. The pool is
idempotent on ``(product_id, domain, thread_id)`` so repeated collection never
creates duplicate work.
"""
from __future__ import annotations

import hashlib
import re
import tomllib
import uuid
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .clock import iso, utcnow
from .db import connect, tx

_CLAIM_RE = re.compile(r"(?m)^##\s+claim:\s*(\S+)\s*$")
_REDDIT_RE = re.compile(r"/comments/([a-zA-Z0-9_-]+)")


def safe_name(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(value or ""))[:100]


def normalize_url(value) -> str | None:
    text = str(value or "").strip()
    if not text or "://" not in text:
        return None
    try:
        parsed = urlparse(text)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    return text[:1000]


def thread_id(url: str) -> str:
    """Stable identity for one discussion thread, across repeated discovery."""
    parsed = urlparse(url)
    path = parsed.path or "/"
    match = _REDDIT_RE.search(path)
    if match:
        return "rd_" + match.group(1)
    host = (parsed.hostname or "").lower()
    if host.endswith("news.ycombinator.com"):
        ids = parse_qs(parsed.query).get("id") or []
        if ids:
            return "hn_" + ids[0][:40]
    # Query strings are mostly tracking parameters; ignore them so the same
    # thread discovered with a different ?utm=... is still one candidate.
    digest = hashlib.sha256(f"{parsed.netloc}{path}".encode()).hexdigest()[:20]
    return "u_" + digest


def load_claims(path) -> dict[str, dict]:
    """Parse ``## claim: <id>`` sections with ``事实:`` / ``来源:`` bullet lines."""
    source = Path(path) if path else None
    if source is None or not source.is_file():
        return {}
    text = source.read_text(encoding="utf-8")
    matches = list(_CLAIM_RE.finditer(text))
    out: dict[str, dict] = {}
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        body = text[match.end():end]

        def field(*names: str) -> str:
            for name in names:
                found = re.search(
                    r"(?m)^[-*]\s*" + re.escape(name) + r"\s*[:：]\s*(.+)$", body
                )
                if found:
                    return found.group(1).strip().strip("`")
            return ""

        claim_id = match.group(1)
        out[claim_id] = {
            "id": claim_id,
            "fact": field("事实", "Fact", "fact"),
            "source": field("来源", "Source", "source"),
        }
    return out


def load_product(products_dir, product_id: str) -> dict:
    path = Path(products_dir) / f"{safe_name(product_id)}.toml"
    if not path.is_file():
        raise ValueError(f"product_not_found:{product_id}")
    with path.open("rb") as handle:
        data = tomllib.load(handle)
    if not isinstance(data, dict) or str(data.get("id") or product_id) != product_id:
        raise ValueError(f"product_id_mismatch:{product_id}")
    return data


class ProspectStore:
    def __init__(self, db_path):
        self.db_path = str(db_path)

    def insert(self, product_id: str, items, source: str, now_s: str | None = None) -> int:
        now = now_s or iso(utcnow())
        inserted = 0
        conn = connect(self.db_path)
        try:
            with tx(conn):
                for item in items:
                    if isinstance(item, str):
                        item = {"url": item}
                    if not isinstance(item, dict):
                        continue
                    url = normalize_url(item.get("url") or item.get("link"))
                    if url is None:
                        continue
                    host = (urlparse(url).hostname or "").lower()
                    cur = conn.execute(
                        "INSERT OR IGNORE INTO reply_candidates("
                        "id, product_id, domain, thread_id, url, title, snippet, "
                        "source, posted_at, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (
                            "rc_" + uuid.uuid4().hex[:16],
                            str(product_id),
                            host,
                            thread_id(url),
                            url,
                            str(item.get("title") or "")[:300],
                            str(item.get("snippet") or item.get("why") or item.get("evidence") or "")[:1000],
                            str(source)[:100],
                            str(item.get("posted_at") or "")[:40],
                            now,
                        ),
                    )
                    inserted += cur.rowcount
        finally:
            conn.close()
        return inserted

    def pending(self, limit: int = 5, product_id: str | None = None) -> list[dict]:
        return self._by_state("pending", limit, product_id)

    def qualified(self, limit: int = 5, product_id: str | None = None) -> list[dict]:
        return self._by_state("qualified", limit, product_id)

    def _by_state(self, state: str, limit: int, product_id: str | None) -> list[dict]:
        conn = connect(self.db_path)
        try:
            if product_id:
                rows = conn.execute(
                    "SELECT * FROM reply_candidates WHERE state=? AND product_id=? "
                    "ORDER BY created_at LIMIT ?",
                    (state, str(product_id), int(limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM reply_candidates WHERE state=? ORDER BY created_at LIMIT ?",
                    (state, int(limit)),
                ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def list(self, state: str | None = None, product_id: str | None = None, limit: int = 50) -> list[dict]:
        clauses: list[str] = []
        params: list[object] = []
        if state:
            clauses.append("state=?")
            params.append(str(state))
        if product_id:
            clauses.append("product_id=?")
            params.append(str(product_id))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        conn = connect(self.db_path)
        try:
            rows = conn.execute(
                f"SELECT * FROM reply_candidates{where} ORDER BY created_at DESC LIMIT ?",
                (*params, int(limit)),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def get(self, candidate_id: str) -> dict | None:
        conn = connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT * FROM reply_candidates WHERE id=?", (str(candidate_id),)
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    _TRANSITIONS = {
        "pending": ("qualified", "skipped"),
        "qualified": ("drafted", "skipped"),
    }

    def mark(
        self,
        candidate_id: str,
        state: str,
        *,
        relevance: float | None = None,
        intent: str | None = None,
        reason: str = "",
        now_s: str | None = None,
    ) -> bool:
        conn = connect(self.db_path)
        try:
            with tx(conn):
                row = conn.execute(
                    "SELECT state FROM reply_candidates WHERE id=?", (str(candidate_id),)
                ).fetchone()
                if row is None or state not in self._TRANSITIONS.get(row["state"], ()):
                    return False
                fields = ["state=?"]
                params: list[object] = [state]
                if relevance is not None:
                    fields.append("relevance=?")
                    params.append(round(float(relevance), 4))
                if intent is not None:
                    fields.append("intent=?")
                    params.append(str(intent)[:80])
                fields.append("reason=?")
                params.append(str(reason)[:500])
                if state == "qualified":
                    fields.append("qualified_at=?")
                    params.append(now_s or iso(utcnow()))
                params.append(str(candidate_id))
                cur = conn.execute(
                    f"UPDATE reply_candidates SET {', '.join(fields)} WHERE id=?", params
                )
                return cur.rowcount == 1
        finally:
            conn.close()

    def suppress(self, candidate_id: str) -> bool:
        conn = connect(self.db_path)
        try:
            cur = conn.execute(
                "UPDATE reply_candidates SET state='skipped', reason='human_suppressed' "
                "WHERE id=? AND state<>'posted'",
                (str(candidate_id),),
            )
            return cur.rowcount == 1
        finally:
            conn.close()

    # The two helpers below are used by the (future) publish step; they live here
    # now so the ledger and its UNIQUE guard are part of the M1 schema.
    def already_replied(self, domain: str, thread_id_value: str) -> bool:
        conn = connect(self.db_path)
        try:
            return conn.execute(
                "SELECT 1 FROM reply_posts WHERE domain=? AND thread_id=?",
                (str(domain).lower(), str(thread_id_value)),
            ).fetchone() is not None
        finally:
            conn.close()

    def recent_post_count(self, domain: str, since: str) -> int:
        conn = connect(self.db_path)
        try:
            return conn.execute(
                "SELECT COUNT(*) AS n FROM reply_posts WHERE domain=? AND posted_at>=?",
                (str(domain).lower(), str(since)),
            ).fetchone()["n"]
        finally:
            conn.close()

    def add_post(
        self,
        *,
        domain: str,
        thread_id_value: str,
        product_id: str,
        task_id: str,
        draft_sha256: str,
        disclosure_ok: bool,
        now_s: str | None = None,
    ) -> str | None:
        post_id = "rp_" + uuid.uuid4().hex[:16]
        conn = connect(self.db_path)
        try:
            cur = conn.execute(
                "INSERT OR IGNORE INTO reply_posts("
                "id, domain, thread_id, product_id, task_id, draft_sha256, disclosure_ok, posted_at"
                ") VALUES(?,?,?,?,?,?,?,?)",
                (
                    post_id,
                    str(domain).lower(),
                    str(thread_id_value),
                    str(product_id),
                    str(task_id),
                    str(draft_sha256),
                    1 if disclosure_ok else 0,
                    now_s or iso(utcnow()),
                ),
            )
            return post_id if cur.rowcount == 1 else None
        finally:
            conn.close()
