"""Campaign planning agent: writes plan.json and plan.md, never publishes."""
from __future__ import annotations

from ..campaign import (
    build_plan,
    load_playbook,
    load_product,
    product_playbook_id,
    review_context,
    write_plan,
)
from ..clock import utcnow
from ..llm.planning import PlanningClient
from ..runner.protocol import Agent, AgentError, Step


def _int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class CampaignAgent(Agent):
    name = "campaign"

    def __init__(self, settings: dict | None = None):
        self.settings = settings or {}

    def steps(self, task: dict) -> list[Step]:
        intent = task.get("intent") or {}
        product_id = str(intent.get("campaign") or intent.get("product_id") or "").strip()
        if not product_id:
            raise AgentError("policy", "no_campaign_product")
        return [Step("plan", product_id)]

    def perform(self, step: Step, ctx: dict) -> str:
        settings = ctx.get("settings") or self.settings
        task = ctx.get("task") or {}
        intent = task.get("intent") or {}
        product_id = str(intent.get("campaign") or intent.get("product_id") or "").strip()
        if not product_id:
            raise AgentError("policy", "no_campaign_product")
        beat = str(intent.get("beat") or "plan").strip().lower()
        if beat not in ("plan", "review"):
            raise AgentError("policy", "invalid_beat")
        horizon_days = _int(intent.get("horizon_days"), 7)
        window_days = _int(intent.get("window_days"), 30)
        max_items = _int(intent.get("max_items"), 8)
        mode = str(intent.get("mode") or "propose")
        human_note = str(task.get("prompt") or intent.get("prompt") or "")

        campaign_settings = settings.get("campaign") or {}
        products_dir = campaign_settings.get("products_dir") or "config/products"
        playbooks_dir = campaign_settings.get("playbooks_dir") or "config/playbooks"
        try:
            product = load_product(products_dir, product_id)
            playbook = load_playbook(playbooks_dir, product_playbook_id(product))
        except (OSError, ValueError) as exc:
            raise AgentError("policy", f"campaign_config:{type(exc).__name__}") from exc

        now = utcnow()
        context = {}
        if beat == "review":
            context = review_context(settings.get("db_path"), product_id, window_days)
        plan = build_plan(
            product,
            playbook,
            beat=beat,
            horizon_days=window_days if beat == "review" else horizon_days,
            max_items=max_items,
            now=now,
            mode=mode,
            context=context,
            human_note=human_note,
        )
        plan["task_id"] = task.get("id")

        if beat == "plan":
            planner = PlanningClient(settings)
            if planner.configured:
                try:
                    result = planner.plan(
                        product,
                        playbook,
                        now=now,
                        horizon_days=horizon_days,
                        max_items=max_items,
                        mode=mode,
                        human_note=human_note,
                    )
                    plan["items"] = result["items"]
                    plan["summary"] = result.get("summary") or plan["summary"]
                    plan["usage"] = planner.usage
                    plan["planner"] = "llm"
                except Exception as exc:  # noqa: BLE001 - deterministic fallback is the contract
                    plan["warnings"].append(f"planner_fallback:{type(exc).__name__}")
                    plan["planner"] = "deterministic"

        path = write_plan(
            settings.get("artifacts_dir") or "artifacts",
            task.get("id") or "campaign",
            plan,
        )
        return str(path)
