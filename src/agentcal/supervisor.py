"""Supervisor loop: reconcile -> poll -> apply -> execute -> project."""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field

from .clock import utcnow
from .config import AppConfig
from .executor import Executor
from .fsm import Fsm
from .poller import CalendarPoller
from .projector import CalendarProjector
from .scheduler import Scheduler

log = logging.getLogger(__name__)


@dataclass
class TickReport:
    reconcile: dict = field(default_factory=dict)
    poll: dict | None = None
    applied: int = 0
    executed: int = 0
    projected: int = 0
    notified: int = 0
    campaign: dict = field(default_factory=dict)
    forms: dict = field(default_factory=dict)
    prospects: dict = field(default_factory=dict)
    selfheal: dict = field(default_factory=dict)


class Supervisor:
    def __init__(
        self,
        conn,
        cfg: AppConfig,
        fsm: Fsm,
        scheduler: Scheduler,
        executor: Executor,
        projector: CalendarProjector,
        poller: CalendarPoller | None = None,
        notifier=None,
        clock=utcnow,
        campaign=None,
        forms=None,
        prospects=None,
        selfheal=None,
    ):
        self.conn = conn
        self.cfg = cfg
        self.fsm = fsm
        self.scheduler = scheduler
        self.executor = executor
        self.projector = projector
        self.poller = poller
        self.notifier = notifier
        self.campaign = campaign
        self.forms = forms
        self.prospects = prospects
        self.selfheal = selfheal
        self.clock = clock

    def tick_once(self) -> TickReport:
        report = TickReport(reconcile=self.fsm.reconcile().__dict__)
        if self.poller is not None:
            stats = self.poller.tick()
            report.poll = stats.__dict__
            if stats.error == "auth_expired":
                log.error("calendar auth expired: run agentcal auth login")
                if self.notifier is not None:
                    self.notifier.system(
                        "日历授权失效：请在本机运行 agentcal auth login", key="auth_expired"
                    )
        report.applied = self.scheduler.apply_commands()
        report.executed = self.executor.run_due(limit=2)
        if self.campaign is not None:
            report.campaign = self._campaign_tick()
        if self.forms is not None:
            report.forms = self._forms_tick()
        if self.prospects is not None:
            report.prospects = self._prospects_tick()
        if self.selfheal is not None and getattr(self.cfg, "self_heal", None) and self.cfg.self_heal.enabled:
            report.selfheal = self.selfheal.tick()
        report.projected = self.projector.flush()
        if self.notifier is not None:
            report.notified = self.notifier.flush()
        return report

    def _campaign_tick(self) -> dict:
        """Sync results, ingest plans, dispatch approved requests, materialise commands."""
        result = {
            "synced": self.campaign.sync_results(),
            "ingested": self.campaign.ingest_plans(),
            "dispatched": self.campaign.dispatch_due(),
        }
        result["applied"] = self.scheduler.apply_commands()
        pending = self.campaign.pending_requests()
        if pending and self.notifier is not None:
            sent = self.notifier.campaign_summary(pending)
            if sent:
                self.campaign.mark_notified(sent)
                result["summary_sent"] = len(sent)
        return result

    def _forms_tick(self) -> dict:
        """Refresh candidates when due, then send one review card per batch."""
        report: dict = {}
        if self.cfg.collect.enabled:
            from .candidates import collect_candidates

            report["collect"] = collect_candidates(
                self.conn, self.cfg, artifacts_dir=self.cfg.core.artifacts_dir
            )
        if self.notifier is None:
            return report
        pending = self.forms.pending_review(limit=8)
        sent = self.notifier.forms_summary(pending)
        if sent:
            self.forms.mark_notified(sent)
        report.update({"pending": len(pending), "notified": len(sent)})
        return report

    def _prospects_tick(self) -> dict:
        """Refresh candidate questions when the collection phase is enabled."""
        cfg = getattr(self.cfg, "prospects", None)
        if cfg is None:
            return {"skipped": "not_configured"}
        if not (cfg.collect or {}).get("enabled", False):
            return {"skipped": "disabled"}
        from .prospect_collect import collect_prospects
        from .prospects import load_product

        report: dict = {}
        for product_id in cfg.products:
            try:
                product = load_product(cfg.products_dir, product_id)
            except (OSError, ValueError):
                product = None
            report[product_id] = collect_prospects(
                self.conn, self.cfg, product_id, product=product
            )
        return report

    def run_forever(self) -> None:
        while True:
            try:
                self.tick_once()
            except Exception:  # noqa: BLE001 - the loop must survive one bad tick
                log.exception("tick failed")
            time.sleep(self.cfg.core.poll_interval_s)
