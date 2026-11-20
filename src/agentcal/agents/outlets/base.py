"""Outlet contract: a publishing target used by role agents, never an agent itself."""
from __future__ import annotations

import re

from ...runner.protocol import Step

DEFAULT_LANGUAGE = "en"
OUTLET_LANGUAGES = {"note": "ja", "note.com": "ja"}

_HEADING = re.compile(r"^#{1,6}\s+")


def first_line_title(text: str, *, max_len: int = 0) -> tuple[str, str]:
    """Split an article whose first line is its own title into (title, body).

    A blank line after the first line is required, so a hard-wrapped first
    paragraph is never mistaken for a heading. Returns ("", text) otherwise.
    """
    parts = re.split(r"\n\s*\n", text or "", maxsplit=1)
    if len(parts) != 2:
        return "", text
    head, body = parts[0].strip(), parts[1].strip()
    head = _HEADING.sub("", head).strip()
    if "\n" in head or not head or not body or (max_len and len(head) > max_len):
        return "", text
    return head, body


def outlet_language(name: str, spec: dict | None = None) -> str:
    configured = str((spec or {}).get("language") or "").strip()
    if configured:
        return configured
    return OUTLET_LANGUAGES.get(str(name or "").lower(), DEFAULT_LANGUAGE)


class Outlet:
    name = "abstract"
    needs_profile = False
    max_chars = 20000
    content_format = "plain"
    length_note = ""

    def measure(self, text: str) -> int:
        return len(text)

    def steps(self, task: dict) -> list[Step]:
        raise NotImplementedError

    def perform(self, step: Step, ctx: dict) -> str | None:
        raise NotImplementedError
