"""Outlet registry: publishing targets are tools for role agents, not agents themselves."""
from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlparse

from ...runner.protocol import AgentError
from .base import Outlet, outlet_language
from .bluesky import BlueskyOutlet
from .blogger import BloggerOutlet
from .declarative import BUILTIN_SITES, DeclarativeOutlet
from .devto import DevtoOutlet
from .hashnode import HashnodeOutlet
from .note import NoteOutlet
from .substack import SubstackOutlet
from .telegraph import TelegraphOutlet

CODE_OUTLETS = {
    "bluesky": BlueskyOutlet,
    "blogger": BloggerOutlet,
    "devto": DevtoOutlet,
    "note": NoteOutlet,
    "telegraph": TelegraphOutlet,
    "hashnode": HashnodeOutlet,
    "substack": SubstackOutlet,
}

MARKDOWN_OUTLETS = frozenset({"medium"})


@dataclass(frozen=True, slots=True)
class CopyContract:
    content_format: str
    require_structure: bool
    source_as_copy: bool


DEFAULT_DOMAINS = {
    "bluesky": ("bsky.app",),
    "blogger": ("blogger.com", "blogspot.com"),
    "devto": ("dev.to",),
    "note": ("note.com", "editor.note.com"),
    "telegraph": ("api.telegra.ph",),
    "hashnode": ("gql.hashnode.com",),
    "substack": ("substack.com",),
}


def outlet_names() -> tuple[str, ...]:
    return tuple(sorted(set(BUILTIN_SITES) | set(CODE_OUTLETS)))


def build_outlet(name: str, spec: dict | None = None, settings: dict | None = None) -> Outlet:
    if name in BUILTIN_SITES:
        return DeclarativeOutlet(name, spec, settings)
    cls = CODE_OUTLETS.get(name)
    if cls is None:
        raise AgentError("policy", f"unknown_outlet:{name}")
    return cls(name, spec, settings)


def outlet_domains(name: str, spec: dict | None = None) -> tuple[str, ...]:
    spec = spec or {}
    if spec.get("domains"):
        return tuple(str(d) for d in spec["domains"])
    if name in DEFAULT_DOMAINS:
        return DEFAULT_DOMAINS[name]
    if name in BUILTIN_SITES:
        merged = {**BUILTIN_SITES[name], **spec}
        host = urlparse(merged.get("compose_url", "")).hostname or ""
        return (host[4:] if host.startswith("www.") else host,) if host else ()
    return ()


def outlet_copy_contract(name: str, spec: dict | None = None) -> CopyContract:
    merged = {**(BUILTIN_SITES.get(name) or {}), **(spec or {})}
    markdown = name in MARKDOWN_OUTLETS
    return CopyContract(
        content_format=str(merged.get("content_format") or ("markdown" if markdown else "plain")),
        require_structure=bool(merged.get("require_structure", markdown)),
        source_as_copy=bool(merged.get("source_as_copy") or False),
    )


def outlet_needs_profile(name: str) -> bool:
    if name in BUILTIN_SITES:
        return True
    cls = CODE_OUTLETS.get(name)
    return bool(cls and cls.needs_profile)


def outlet_max_chars(name: str, spec: dict | None = None) -> int:
    if name in CODE_OUTLETS:
        return int((spec or {}).get("max_chars") or CODE_OUTLETS[name].max_chars)
    merged = {**(BUILTIN_SITES.get(name) or {}), **(spec or {})}
    return int(merged.get("max_chars") or 20000)


__all__ = [
    "BUILTIN_SITES",
    "Outlet",
    "build_outlet",
    "outlet_copy_contract",
    "outlet_domains",
    "outlet_language",
    "outlet_max_chars",
    "outlet_names",
    "outlet_needs_profile",
]
