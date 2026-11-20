"""Agent registry: role agents only. Publishing targets live in agents/outlets/."""
from __future__ import annotations

from ..runner.protocol import AgentError
from .marketing import MarketingAgent
from .noop import NullAgent
from .security_scan import SecurityScanAgent

REGISTRY = {
    "noop": NullAgent,
    "security-scan": SecurityScanAgent,
    "marketing": MarketingAgent,
}


def build_agent(name: str, settings: dict):
    cls = REGISTRY.get(name)
    if cls is None:
        raise AgentError("policy", f"unknown_agent:{name}")
    return cls(settings)
