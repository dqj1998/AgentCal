"""Normalise the `ac` marker that identifies AgentCal calendar items."""
from __future__ import annotations

import re

_MARKER = re.compile(
    r"^\s*(?:"
    r"[\[\{<\(（【［]\s*ac\s*[\]\}>\)）】］]"
    r"|ac\s*[:：)\]}>】）］\-–—·|/,.]"
    r"|ac(?=\s|$)"
    r")\s*",
    re.IGNORECASE,
)

CANONICAL = "ac: "


def has_marker(text: str) -> bool:
    return bool(_MARKER.match(text or ""))


def strip_marker(text: str) -> str:
    raw = text or ""
    match = _MARKER.match(raw)
    if match is None:
        return raw.strip()
    return raw[match.end() :].strip()


def canonical_title(text: str) -> str:
    clean = strip_marker(text)
    return (CANONICAL + clean) if clean else CANONICAL.rstrip()
