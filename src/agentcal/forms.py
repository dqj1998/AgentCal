"""Public contact-form discovery and the one-copy-per-site submission ledger.

Discovery reads public pages only. Nothing in this module posts a form: the agent
writes a review packet, and a human submits it and records that fact. The ledger
enforces that the same copy is never proposed to the same site twice, and that a
site receives at most one proposal per cooldown window.
"""
from __future__ import annotations

import json
import re
import uuid
from datetime import timedelta
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import httpx

from .clock import iso, parse_iso, utcnow
from .db import connect, tx

ROBOTS_AGENT = "AgentCalBot"
USER_AGENT = "AgentCalBot/1.0 (public contact-form discovery)"
CAPTCHA_MARKERS = (
    "g-recaptcha",
    "recaptcha/api",
    "hcaptcha",
    "cf-turnstile",
    "turnstile",
    "data-sitekey",
)
EMAIL_HINTS = ("email", "e-mail", "mail")
MESSAGE_HINTS = (
    "message",
    "comment",
    "content",
    "body",
    "text",
    "inquiry",
    "enquiry",
    "question",
    "detail",
    "description",
)
SKIP_INPUT_TYPES = {"submit", "button", "reset", "image", "file", "hidden"}
CONTACT_PATHS = ("/contact", "/contact-us", "/about", "/support", "/partners")

_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)


def _clean(value: str | None) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


class _FormParser(HTMLParser):
    """Collect forms and their named controls from messy real-world HTML."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: list[dict] = []
        self._open: list[dict] = []

    def handle_starttag(self, tag, attrs):
        attrs = {key.lower(): (value or "") for key, value in attrs}
        if tag == "form":
            # A nested/unclosed form ends the previous one; browsers do the same.
            if self._open:
                self.forms.append(self._open.pop())
            self._open.append(
                {
                    "action": attrs.get("action", ""),
                    "method": (attrs.get("method") or "get").lower(),
                    "fields": [],
                }
            )
            return
        if tag not in ("input", "textarea", "select") or not self._open:
            return
        kind = (attrs.get("type") or ("textarea" if tag == "textarea" else "text")).lower()
        if tag == "input" and kind in SKIP_INPUT_TYPES:
            return
        name = attrs.get("name") or attrs.get("id") or ""
        if not name:
            return
        self._open[-1]["fields"].append(
            {
                "name": name,
                "tag": tag,
                "type": kind,
                "placeholder": _clean(attrs.get("placeholder"))[:120],
            }
        )

    def handle_endtag(self, tag):
        if tag == "form" and self._open:
            self.forms.append(self._open.pop())

    def finish(self) -> None:
        while self._open:
            self.forms.append(self._open.pop())


def detect_forms(html: str, base_url: str) -> list[dict]:
    parser = _FormParser()
    parser.feed(html or "")
    parser.close()
    parser.finish()
    out: list[dict] = []
    for form in parser.forms:
        action = urljoin(base_url, form["action"]) if form["action"] else base_url
        if not action.startswith(("http://", "https://")):
            continue
        out.append(
            {
                "action": action,
                "method": form["method"] or "post",
                "fields": form["fields"],
            }
        )
    return out


def _is_email_field(field: dict) -> bool:
    name = (field.get("name") or "").lower()
    return (field.get("type") or "").lower() == "email" or any(h in name for h in EMAIL_HINTS)


def _is_message_field(field: dict) -> bool:
    name = (field.get("name") or "").lower()
    if field.get("tag") == "textarea":
        return True
    return any(hint in name for hint in MESSAGE_HINTS)


def pick_contact_form(forms: list[dict]) -> dict | None:
    """A contact form needs a reachable address and a free-text body.

    Newsletter/search forms carry an email input but no message body; submitting
    promotional copy there is not a contact request, so they are ignored.
    """
    for form in forms:
        fields = form.get("fields") or []
        if any(_is_email_field(field) for field in fields) and any(
            _is_message_field(field) for field in fields
        ):
            return form
    return None


def has_captcha(html: str) -> bool:
    lowered = (html or "").lower()
    return any(marker in lowered for marker in CAPTCHA_MARKERS)


def page_title(html: str) -> str:
    match = _TITLE_RE.search(html or "")
    return _clean(match.group(1))[:200] if match else ""


class FormDiscoverer:
    """Fetch public pages and report which ones expose a usable contact form."""

    def __init__(
        self,
        *,
        contact_paths=CONTACT_PATHS,
        max_pages: int = 3,
        timeout_s: float = 10.0,
        client: httpx.Client | None = None,
    ):
        self.contact_paths = tuple(contact_paths) if contact_paths else tuple(CONTACT_PATHS)
        self.max_pages = max(1, int(max_pages))
        self._robots: dict[str, RobotFileParser | None] = {}
        self._client = client or httpx.Client(
            timeout=timeout_s,
            follow_redirects=True,
            trust_env=False,
            headers={"User-Agent": USER_AGENT},
        )

    def close(self) -> None:
        self._client.close()

    # ------------------------------------------------------------------ public
    def crawl(self, url: str) -> list[dict]:
        records: list[dict] = []
        seen: set[str] = set()
        for page in self._pages(url):
            key = page.split("#", 1)[0]
            if key in seen:
                continue
            seen.add(key)
            domain = (urlparse(key).hostname or "").lower()
            if not self.allowed_by_robots(key):
                records.append(
                    {
                        "domain": domain,
                        "page_url": key,
                        "status": "robots_denied",
                        "note": "robots.txt disallows this path",
                    }
                )
                continue
            html, error = self._get(key)
            if html is None:
                records.append(
                    {"domain": domain, "page_url": key, "status": "error", "note": error}
                )
                continue
            form = pick_contact_form(detect_forms(html, key))
            if form is None:
                continue
            blocked = has_captcha(html)
            records.append(
                {
                    "domain": domain,
                    "page_url": key,
                    "form_url": form["action"],
                    "method": form["method"],
                    "fields": form["fields"],
                    "title": page_title(html),
                    "status": "blocked_captcha" if blocked else "open",
                    "note": "captcha present; never automated" if blocked else "",
                }
            )
        return records

    def allowed_by_robots(self, url: str) -> bool:
        parsed = urlparse(url)
        host = parsed.netloc.lower()
        if host not in self._robots:
            self._robots[host] = self._load_robots(parsed)
        robots = self._robots[host]
        return True if robots is None else robots.can_fetch(ROBOTS_AGENT, url)

    # ----------------------------------------------------------------- internals
    def pages(self, url: str) -> list[str]:
        """Public view of the bounded page list, shared with the CDP renderer."""
        return self._pages(url)

    def _pages(self, url: str) -> list[str]:
        base = url if "://" in url else f"https://{url}"
        parsed = urlparse(base)
        if parsed.path in ("", "/"):
            pages = [base] + [urljoin(base, path) for path in self.contact_paths]
        else:
            pages = [base]
        unique: list[str] = []
        for page in pages:
            if page not in unique:
                unique.append(page)
        return unique[: self.max_pages]

    def _load_robots(self, parsed) -> RobotFileParser | None:
        robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
        try:
            response = self._client.get(robots_url)
        except httpx.HTTPError:
            return self._deny_all()
        if response.status_code == 404:
            return None
        if response.status_code in (401, 403):
            return self._deny_all()
        if response.status_code >= 400:
            return self._deny_all()
        parser = RobotFileParser()
        parser.set_url(robots_url)
        try:
            parser.parse(response.text.splitlines())
        except (ValueError, UnicodeError):
            return self._deny_all()
        return parser

    @staticmethod
    def _deny_all() -> RobotFileParser:
        parser = RobotFileParser()
        parser.parse(["User-agent: *", "Disallow: /"])
        return parser

    def _get(self, url: str) -> tuple[str | None, str]:
        try:
            response = self._client.get(url)
        except httpx.HTTPError as exc:
            return None, f"http_error:{type(exc).__name__}"
        if response.status_code >= 400:
            return None, f"http_{response.status_code}"
        ctype = (response.headers.get("content-type") or "").lower()
        if ctype and "html" not in ctype:
            return None, f"not_html:{ctype.split(';')[0]}"
        return response.text, ""


class FormStore:
    """SQLite ledger: discovered sites, proposed submissions, and suppressions."""

    def __init__(self, db_path):
        self.db_path = str(db_path)

    def upsert_sites(self, records: list[dict], now_s: str | None = None) -> list[str]:
        now = now_s or iso(utcnow())
        ids: list[str] = []
        conn = connect(self.db_path)
        try:
            with tx(conn):
                for record in records:
                    if record.get("status") not in ("open", "blocked_captcha"):
                        continue
                    fields = record.get("fields") or []
                    if not record.get("form_url") or not fields:
                        continue
                    domain = record.get("domain") or (urlparse(record["form_url"]).hostname or "")
                    row = conn.execute(
                        "SELECT id FROM form_sites WHERE domain=? AND form_url=?",
                        (domain, record["form_url"]),
                    ).fetchone()
                    if row is not None:
                        conn.execute(
                            "UPDATE form_sites SET page_url=?, title=?, method=?, fields_json=?, "
                            "status=?, note=?, last_seen_at=? WHERE id=?",
                            (
                                record.get("page_url") or "",
                                record.get("title") or "",
                                record.get("method") or "post",
                                _json(fields),
                                record["status"],
                                record.get("note") or "",
                                now,
                                row["id"],
                            ),
                        )
                        ids.append(row["id"])
                        continue
                    site_id = "frm_" + uuid.uuid4().hex[:16]
                    conn.execute(
                        "INSERT INTO form_sites(id, domain, form_url, page_url, title, method, "
                        "fields_json, status, note, first_seen_at, last_seen_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            site_id,
                            domain,
                            record["form_url"],
                            record.get("page_url") or "",
                            record.get("title") or "",
                            record.get("method") or "post",
                            _json(fields),
                            record["status"],
                            record.get("note") or "",
                            now,
                            now,
                        ),
                    )
                    ids.append(site_id)
        finally:
            conn.close()
        return ids

    def candidates(
        self,
        copy_hash: str,
        *,
        limit: int,
        cooldown_days: int,
        now_s: str | None = None,
    ) -> list[dict]:
        """Open sites not suppressed, not carrying this copy, and off cooldown."""
        params: list = [copy_hash]
        cooldown = ""
        if cooldown_days > 0:
            anchor = parse_iso(now_s) if now_s else utcnow()
            cutoff = iso(anchor - timedelta(days=cooldown_days))
            cooldown = (
                " AND NOT EXISTS (SELECT 1 FROM form_submissions x "
                "JOIN form_sites sx ON sx.id=x.site_id "
                "WHERE sx.domain=s.domain AND x.created_at>=?)"
            )
            params.append(cutoff)
        sql = (
            "SELECT s.* FROM form_sites s WHERE s.status='open' "
            "AND NOT EXISTS (SELECT 1 FROM form_suppressions p WHERE p.domain=s.domain) "
            "AND NOT EXISTS (SELECT 1 FROM form_submissions x "
            "WHERE x.domain=s.domain AND x.copy_hash=?)"
            + cooldown
            + " ORDER BY s.last_seen_at DESC"
        )
        conn = connect(self.db_path)
        try:
            rows = conn.execute(sql, params).fetchall()
        finally:
            conn.close()
        out: list[dict] = []
        seen: set[str] = set()
        for row in rows:
            if row["domain"] in seen:
                continue
            seen.add(row["domain"])
            out.append(dict(row))
            if len(out) >= limit:
                break
        return out

    def add_submission(
        self,
        *,
        site_id: str,
        domain: str,
        task_id: str,
        copy_hash: str,
        copy_text: str,
        values: dict,
        artifact_path: str,
        now_s: str | None = None,
    ) -> str | None:
        now = now_s or iso(utcnow())
        submission_id = "sub_" + uuid.uuid4().hex[:16]
        conn = connect(self.db_path)
        try:
            cur = conn.execute(
                "INSERT OR IGNORE INTO form_submissions(id, site_id, domain, task_id, copy_hash, "
                "copy_text, values_json, artifact_path, state, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,'proposed',?,?)",
                (
                    submission_id,
                    site_id,
                    domain,
                    task_id,
                    copy_hash,
                    copy_text,
                    _json(values),
                    artifact_path,
                    now,
                    now,
                ),
            )
        finally:
            conn.close()
        return submission_id if cur.rowcount == 1 else None

    def suppress(self, domain: str, reason: str, now_s: str | None = None) -> bool:
        domain = (domain or "").strip().lower().lstrip(".")
        if not domain:
            return False
        conn = connect(self.db_path)
        try:
            conn.execute(
                "INSERT INTO form_suppressions(domain, reason, created_at) VALUES(?,?,?) "
                "ON CONFLICT(domain) DO UPDATE SET reason=excluded.reason",
                (domain, (reason or "manual")[:200], now_s or iso(utcnow())),
            )
            conn.execute(
                "UPDATE form_candidates SET state='skipped' "
                "WHERE domain=? AND state='pending'",
                (domain,),
            )
        finally:
            conn.close()
        return True

    def mark(self, submission_id: str, state: str, actor: str = "cli", note: str = "") -> bool:
        if state not in ("approved", "submitted", "skipped"):
            return False
        now = iso(utcnow())
        conn = connect(self.db_path)
        try:
            if state == "approved":
                cur = conn.execute(
                    "UPDATE form_submissions SET state='approved', approved_by=?, approved_at=?, "
                    "updated_at=? WHERE id=? AND state='proposed'",
                    (actor, now, now, submission_id),
                )
            elif state == "submitted":
                cur = conn.execute(
                    "UPDATE form_submissions SET state='submitted', submitted_at=?, updated_at=?, "
                    "note=COALESCE(NULLIF(?, ''), note) "
                    "WHERE id=? AND state IN ('proposed','approved')",
                    (now, now, note, submission_id),
                )
            else:
                cur = conn.execute(
                    "UPDATE form_submissions SET state='skipped', updated_at=?, "
                    "note=COALESCE(NULLIF(?, ''), note) WHERE id=? AND state IN ('proposed','approved')",
                    (now, note, submission_id),
                )
        finally:
            conn.close()
        return cur.rowcount == 1

    def pending_review(self, limit: int = 8) -> list[dict]:
        """Proposals that still need a human decision and have not been notified."""
        conn = connect(self.db_path)
        try:
            rows = conn.execute(
                "SELECT x.*, s.form_url, s.page_url FROM form_submissions x "
                "JOIN form_sites s ON s.id=x.site_id "
                "WHERE x.state IN ('proposed','approved') AND x.notified_at IS NULL "
                "ORDER BY x.created_at LIMIT ?",
                (int(limit),),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def mark_notified(self, submission_ids: list[str], now_s: str | None = None) -> int:
        if not submission_ids:
            return 0
        now = now_s or iso(utcnow())
        placeholders = ",".join("?" for _ in submission_ids)
        conn = connect(self.db_path)
        try:
            cur = conn.execute(
                f"UPDATE form_submissions SET notified_at=?, updated_at=? "
                f"WHERE id IN ({placeholders}) AND notified_at IS NULL",
                (now, now, *submission_ids),
            )
            return cur.rowcount
        finally:
            conn.close()

    def summary_lines(self, limit: int = 10) -> list[str]:
        rows = self.list_submissions(limit=limit)
        if not rows:
            return ["暂无表单提案"]
        lines = [f"表单提案：{len(rows)} 条"]
        for row in rows:
            copy = str(row.get("copy_text") or "").replace("\n", " ")[:80]
            lines.append(f"{row['id']} | {row['state']} | {row['domain']} | {copy}")
        return lines

    def list_submissions(self, state: str | None = None, limit: int = 20) -> list[dict]:
        sql = (
            "SELECT x.*, s.form_url, s.page_url, s.title AS site_title "
            "FROM form_submissions x JOIN form_sites s ON s.id=x.site_id"
        )
        params: list = []
        if state:
            sql += " WHERE x.state=?"
            params.append(state)
        sql += " ORDER BY x.created_at DESC LIMIT ?"
        params.append(int(limit))
        conn = connect(self.db_path)
        try:
            return [dict(row) for row in conn.execute(sql, params)]
        finally:
            conn.close()

    def get_submission(self, submission_id: str) -> dict | None:
        conn = connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT x.*, s.form_url, s.page_url, s.title AS site_title "
                "FROM form_submissions x JOIN form_sites s ON s.id=x.site_id WHERE x.id=?",
                (submission_id,),
            ).fetchone()
        finally:
            conn.close()
        return dict(row) if row is not None else None


def field_values(
    fields: list[dict],
    *,
    copy: str,
    title: str,
    owner_email: str,
    owner_name: str,
) -> dict:
    """Prefill values for a human to review; the agent never posts them."""
    values: dict = {}
    for field in fields:
        name = field.get("name") or ""
        if not name:
            continue
        key = name.lower()
        kind = (field.get("type") or "").lower()
        if kind == "email" or any(hint in key for hint in EMAIL_HINTS):
            values[name] = owner_email
        elif "name" in key:
            values[name] = owner_name
        elif "subject" in key or key in ("title", "topic"):
            values[name] = title
        elif field.get("tag") == "textarea" or any(hint in key for hint in MESSAGE_HINTS):
            values[name] = copy
        else:
            values[name] = ""
    return values


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False)
