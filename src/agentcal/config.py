"""TOML configuration (design v4.0 §11)."""
from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class CoreConfig:
    calendar_id: str = "primary"
    # Where agent scheduling notices go; empty means the intake calendar itself
    # (the poller skips anything carrying the notice marker).
    notice_calendar_id: str = ""
    owner_email: str = ""
    db_path: str = "agentcal.db"
    artifacts_dir: str = "artifacts"
    poll_interval_s: int = 60
    missed_policy: str = "run_late"  # run_late | ask
    skip_past_reruns: bool = True
    grace_s: int = 600
    lease_ttl_s: int = 90
    heartbeat_s: int = 15
    max_attempts: int = 3
    calendar_enabled: bool = True
    default_agent: str = ""
    profile_wait_s: float = 30.0


@dataclass(frozen=True)
class PolicyConfig:
    allowed_users: tuple[str, ...] = ()
    allowed_chats: tuple[str, ...] = ()
    allowed_domains: tuple[str, ...] = ()
    max_actions_per_min_per_domain: int = 6


@dataclass(frozen=True)
class AgentConfig:
    """Per-agent allowlist. Absent section => fall back to policy.allowed_domains."""

    domains: tuple[str, ...] = ()
    actions: tuple[str, ...] = ()
    outlets: tuple[str, ...] = ()
    # A marketing primary publishes before its siblings, which then share its
    # link (e.g. Medium first, so other outlets can link to the published story).
    primary_outlet: str = ""
    primary_wait_s: int = 600


@dataclass(frozen=True)
class BrowserConfig:
    mode: str = "cdp"  # cdp | persistent
    cdp_endpoint: str = "http://127.0.0.1:9222"
    profile_dir: str = "profiles/main"


@dataclass(frozen=True)
class LlmConfig:
    proxy: str = "http://127.0.0.1:4000"
    t_auto: float = 0.90
    t_ask: float = 0.60
    daily_cost_alert_usd: float = 10.0
    model_slm: str = "qwen2.5:3b"
    model_vision: str = "qwen2.5vl:7b"
    price_in_per_1k: float = 0.0
    price_out_per_1k: float = 0.0
    copywrite_base_url: str = ""
    copywrite_model: str = ""
    copywrite_key_name: str = "copywrite_key"
    copywrite_timeout_s: float = 60.0
    copywrite_price_in_per_1k: float = 0.0
    copywrite_price_out_per_1k: float = 0.0
    # Cover art for a task whose brief asks for one. Empty model disables it.
    # Defaults to the copywrite endpoint/key so one OpenRouter account covers both.
    image_base_url: str = ""
    image_model: str = ""
    image_key_name: str = "copywrite_key"
    image_timeout_s: float = 180.0
    image_size: str = "1024x1024"


@dataclass(frozen=True)
class CampaignConfig:
    products_dir: str = "config/products"
    playbooks_dir: str = "config/playbooks"
    approval_mode: str = "auto_low_risk"
    auto_outlets: tuple[str, ...] = ("telegraph", "blogger", "substack", "hashnode")
    daily_cap: int = 2
    weekly_cap: int = 8
    outlet_cooldown_h: int = 12
    planner_base_url: str = ""
    planner_model: str = ""
    planner_key: str = "copywrite_key"
    planner_timeout_s: float = 120.0
    planner_price_in_per_1k: float = 0.0
    planner_price_out_per_1k: float = 0.0


@dataclass(frozen=True)
class FormsConfig:
    """Contact-form discovery bounds. Submission itself is always manual."""

    max_items_per_run: int = 5
    cooldown_days: int = 90
    max_pages_per_site: int = 3
    timeout_s: float = 10.0
    owner_name: str = ""
    seeds: tuple[str, ...] = ()
    contact_paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class CollectConfig:
    """Candidate collection: several sources, Gemini is only one of them."""

    enabled: bool = False
    sources: tuple[str, ...] = ("seeds",)
    file_path: str = ""
    gemini_prompt: str = (
        "请用联网检索，列出 12 家做本地优先知识库、MCP 工具或开发者工具的小型软件公司的官网主域名。"
        "只输出一个 JSON 数组，不要任何解释文字；每项形如 "
        "{\"domain\": \"example.com\", \"company\": \"名称\", \"source_url\": \"公开页面 URL\"}。"
        "只列你能在公开页面确认存在的公司；不要编造域名，不要给路径，不要列巨头或聚合站。"
    )
    gemini_instance_id: str = ""
    gemini_ttl_days: int = 7
    gemini_daily_budget: int = 2
    gemini_timeout_s: int = 300
    max_candidates: int = 20
    verify_per_run: int = 3
    renderer_enabled: bool = True
    renderer_wait_ms: int = 2500
    skill_dir: str = ""


@dataclass(frozen=True)
class ProspectsConfig:
    """External question discovery: product keyword sets, bounds and disclosure.

    The default is draft + human approval; there is no publish step in M1.
    """

    products: dict[str, dict] = field(default_factory=dict)
    products_dir: str = "config/products"
    max_per_run: int = 5
    min_relevance: float = 0.7
    max_age_days: int = 14
    max_replies_per_domain_day: int = 2
    disclosure: str = "I build {product} — happy to answer specifics."
    reply_max_chars: int = 600
    language: str = "en"
    auto_approve: bool = False
    collect: dict = field(default_factory=dict)


@dataclass(frozen=True)
class AuthConfig:
    client_id: str = ""
    client_secret: str = ""
    redirect_uri: str = "http://127.0.0.1:8765/callback"


@dataclass(frozen=True)
class CommentReplyConfig:
    """Browser comment collection, reply drafting and the human gate.

    Every platform is declarative: selectors are initial values that must be
    calibrated against the live DOM. Nothing is posted before the gate passes.
    """

    platforms: dict[str, dict] = field(default_factory=dict)
    max_per_platform: int = 5
    max_replies: int = 10
    reply_max_chars: int = 500
    language: str = "en"
    # The default is always draft + human approval; auto_approve is an explicit opt-in.
    auto_approve: bool = False


@dataclass(frozen=True)
class SelfHealConfig:
    """Failure monitor: LLM-proposed, test-verified fixes for failing agents.

    Enabled by default but inert without an LLM router; Git commits always wait
    for a human decision in Telegram.
    """

    enabled: bool = True
    max_per_tick: int = 1
    lookback_hours: int = 168
    cooldown_hours: int = 24
    include_blocked: bool = True
    allowed_source_prefixes: tuple[str, ...] = ("src/agentcal/agents/",)
    allowed_config_prefixes: tuple[str, ...] = ("config/playbooks/", "config/products/")
    retry_delay_hours: int = 12
    min_delay_minutes: int = 60
    max_delay_minutes: int = 10080
    test_timeout_s: int = 180
    commit_prefix: str = "auto(selfheal):"
    # OpenRouter is the default repair backend; fall back to LlmRouter when no
    # OpenRouter key is available or use_openrouter is false.
    use_openrouter: bool = True
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    openrouter_key_name: str = "copywrite_key"
    model: str = "deepseek/deepseek-v4.1-flash-1017"
    auto_select_top: bool = True
    top_model_url: str = "https://openrouter.ai/rankings.md"
    model_refresh_hours: int = 48
    openrouter_timeout_s: float = 90.0
    openrouter_max_tokens: int = 32768


@dataclass(frozen=True)
class AppConfig:
    core: CoreConfig = field(default_factory=CoreConfig)
    policy: PolicyConfig = field(default_factory=PolicyConfig)
    browser: BrowserConfig = field(default_factory=BrowserConfig)
    llm: LlmConfig = field(default_factory=LlmConfig)
    auth: AuthConfig = field(default_factory=AuthConfig)
    campaign: CampaignConfig = field(default_factory=CampaignConfig)
    forms: FormsConfig = field(default_factory=FormsConfig)
    collect: CollectConfig = field(default_factory=CollectConfig)
    prospects: ProspectsConfig = field(default_factory=ProspectsConfig)
    comment_reply: CommentReplyConfig = field(default_factory=CommentReplyConfig)
    self_heal: SelfHealConfig = field(default_factory=SelfHealConfig)
    agents: dict[str, AgentConfig] = field(default_factory=dict)
    outlets: dict[str, dict] = field(default_factory=dict)
    path: Path | None = None

    def to_public_dict(self) -> dict:
        return {
            "core": {"calendar_id": self.core.calendar_id, "missed_policy": self.core.missed_policy},
            "policy": {"allowed_domains": list(self.policy.allowed_domains)},
            "agents": {name: list(cfg.domains) for name, cfg in self.agents.items()},
            "outlets": {name: list(spec.get("domains", ())) for name, spec in self.outlets.items()},
            "browser": {"mode": self.browser.mode},
        }


def _core(raw: dict) -> CoreConfig:
    allowed = {
        "calendar_id", "notice_calendar_id", "owner_email", "db_path", "artifacts_dir", "poll_interval_s",
        "missed_policy", "skip_past_reruns", "grace_s", "lease_ttl_s", "heartbeat_s", "max_attempts",
        "calendar_enabled", "default_agent", "profile_wait_s",
    }
    return CoreConfig(**{k: v for k, v in raw.items() if k in allowed})


def _campaign(raw: dict) -> CampaignConfig:
    allowed = {
        "products_dir", "playbooks_dir", "approval_mode", "auto_outlets",
        "daily_cap", "weekly_cap", "outlet_cooldown_h", "planner_base_url", "planner_model",
        "planner_key", "planner_timeout_s", "planner_price_in_per_1k",
        "planner_price_out_per_1k",
    }
    return CampaignConfig(**{k: v for k, v in raw.items() if k in allowed})


def _collect(raw: dict) -> CollectConfig:
    allowed = {
        "enabled", "sources", "file_path", "gemini_prompt", "gemini_instance_id",
        "gemini_ttl_days", "gemini_daily_budget", "gemini_timeout_s", "max_candidates",
        "verify_per_run", "renderer_enabled", "renderer_wait_ms", "skill_dir",
    }
    values = {key: value for key, value in raw.items() if key in allowed}
    if "sources" in values:
        sources = values["sources"]
        values["sources"] = (sources,) if isinstance(sources, str) else tuple(sources)
    return CollectConfig(**values)


def _forms(raw: dict) -> FormsConfig:
    allowed = {
        "max_items_per_run", "cooldown_days", "max_pages_per_site", "timeout_s",
        "owner_name", "seeds", "contact_paths",
    }
    values = {key: value for key, value in raw.items() if key in allowed}
    if "seeds" in values:
        seeds = values["seeds"]
        values["seeds"] = (seeds,) if isinstance(seeds, str) else tuple(seeds)
    if "contact_paths" in values:
        paths = values["contact_paths"]
        values["contact_paths"] = (paths,) if isinstance(paths, str) else tuple(paths)
    return FormsConfig(**values)


def _prospects(raw: dict) -> ProspectsConfig:
    allowed = {
        "products_dir", "max_per_run", "min_relevance", "max_age_days",
        "max_replies_per_domain_day", "disclosure", "reply_max_chars",
        "language", "auto_approve",
    }
    values = {key: value for key, value in (raw or {}).items() if key in allowed}
    products = (raw or {}).get("products") or {}
    values["products"] = {
        str(name): dict(spec) for name, spec in products.items() if isinstance(spec, dict)
    }
    values["collect"] = dict((raw or {}).get("collect") or {})
    return ProspectsConfig(**values)


def _comment_reply(raw: dict) -> CommentReplyConfig:
    allowed = {
        "max_per_platform", "max_replies", "reply_max_chars", "language", "auto_approve",
    }
    values = {key: value for key, value in (raw or {}).items() if key in allowed}
    platforms = (raw or {}).get("platforms") or {}
    values["platforms"] = {
        str(name): dict(spec) for name, spec in platforms.items() if isinstance(spec, dict)
    }
    return CommentReplyConfig(**values)


def _self_heal(raw: dict) -> SelfHealConfig:
    allowed = {
        "enabled", "max_per_tick", "lookback_hours", "cooldown_hours", "include_blocked",
        "allowed_source_prefixes", "allowed_config_prefixes", "retry_delay_hours",
        "min_delay_minutes", "max_delay_minutes", "test_timeout_s", "commit_prefix",
        "use_openrouter", "openrouter_base_url", "openrouter_key_name", "model",
        "auto_select_top", "top_model_url", "model_refresh_hours", "openrouter_timeout_s",
        "openrouter_max_tokens",
    }
    values = {key: value for key, value in (raw or {}).items() if key in allowed}
    for key in ("allowed_source_prefixes", "allowed_config_prefixes"):
        if key in values:
            item = values[key]
            values[key] = (item,) if isinstance(item, str) else tuple(item)
    return SelfHealConfig(**values)


def _agents(raw: dict) -> dict[str, AgentConfig]:
    out: dict[str, AgentConfig] = {}
    for name, section in (raw or {}).items():
        out[name] = AgentConfig(
            domains=tuple(section.get("domains", ())),
            actions=tuple(section.get("actions", ())),
            outlets=tuple(section.get("outlets", ())),
            primary_outlet=str(section.get("primary_outlet", "") or ""),
            primary_wait_s=int(section.get("primary_wait_s", 600) or 600),
        )
    return out


def load(path: str | Path) -> AppConfig:
    p = Path(path)
    with p.open("rb") as fh:
        raw = tomllib.load(fh)
    return AppConfig(
        core=_core(raw.get("core", {})),
        policy=PolicyConfig(**raw.get("policy", {})),
        browser=BrowserConfig(**raw.get("browser", {})),
        llm=LlmConfig(**raw.get("llm", {})),
        auth=AuthConfig(**raw.get("auth", {})),
        campaign=_campaign(raw.get("campaign", {})),
        forms=_forms(raw.get("forms", {})),
        collect=_collect((raw.get("forms") or {}).get("collect", {})),
        prospects=_prospects(raw.get("prospects", {})),
        comment_reply=_comment_reply(raw.get("comment-reply", {})),
        self_heal=_self_heal(raw.get("self-heal", raw.get("self_heal", {}))),
        agents=_agents(raw.get("agents", {})),
        outlets={name: dict(section) for name, section in (raw.get("outlets") or {}).items()},
        path=p,
    )
