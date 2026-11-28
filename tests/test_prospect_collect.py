import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from agentcal.clock import iso, utcnow
from agentcal.config import AppConfig
from agentcal.prospect_collect import collect_prospects, parse_answer
from agentcal.prospects import ProspectStore

from tests.helpers import make_env


class FakeBridge:
    def __init__(self, answer=None, error=None):
        self.answer = answer
        self.error = error
        self.calls = []

    def ask(self, prompt, out_path):
        self.calls.append((prompt, str(out_path)))
        if self.error:
            raise self.error("bridge_down")
        return self.answer or ""


ANSWER = (
    "some preamble\nGemini の回答\n"
    '[{"url":"https://dev.to/someone/too-many-tabs","title":"Tab overload","why":"relevant"}]'
)


class ProspectCollectTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.cfg, self.conn = make_env(self.dir)
        self.store = ProspectStore(self.cfg.core.db_path)

    def _cfg(self, *, sources=("seeds",), budget=2, enabled=True, bridge_error=None):
        self.cfg = replace(
            self.cfg,
            prospects=replace(
                self.cfg.prospects,
                products={
                    "spotrecall": {
                        "name": "SpotRecall",
                        "positioning": "local page recall",
                        "icp": "knowledge workers",
                        "keywords": ["too many tabs"],
                        "seeds": ["https://dev.to/someone/too-many-tabs"],
                    }
                },
                collect={
                    "enabled": enabled,
                    "sources": list(sources),
                    "gemini_daily_budget": budget,
                    "gemini_ttl_days": 7,
                    "gemini_timeout_s": 30,
                },
            ),
        )
        return FakeBridge(ANSWER, error=bridge_error)

    def test_parse_answer_requires_a_complete_section(self):
        self.assertEqual(len(parse_answer(ANSWER)), 1)
        with self.assertRaises(ValueError):
            parse_answer("no answer section")
        with self.assertRaises(ValueError):
            parse_answer("Gemini の回答\n…")
        with self.assertRaises(ValueError):
            parse_answer("Gemini の回答\nnot json")

    def test_seed_collection_is_idempotent(self):
        bridge = self._cfg()
        first = collect_prospects(self.conn, self.cfg, "spotrecall", bridge=bridge)
        second = collect_prospects(self.conn, self.cfg, "spotrecall", bridge=bridge)
        self.assertEqual(first["inserted"], 1)
        self.assertEqual(second["inserted"], 0)
        self.assertEqual(len(self.store.pending(product_id="spotrecall")), 1)
        self.assertEqual(bridge.calls, [])

    def test_gemini_source_is_budgeted_and_ttl_gated(self):
        bridge = self._cfg(sources=("gemini",), budget=1, enabled=True)
        first = collect_prospects(self.conn, self.cfg, "spotrecall", bridge=bridge)
        second = collect_prospects(self.conn, self.cfg, "spotrecall", bridge=bridge)
        self.assertEqual(first["inserted"], 1)
        self.assertEqual(second["sources"]["gemini"], {"skipped": "budget_or_ttl"})
        self.assertEqual(len(bridge.calls), 1)

    def test_provider_failure_is_contained(self):
        bridge = self._cfg(sources=("gemini",), bridge_error=RuntimeError)
        report = collect_prospects(self.conn, self.cfg, "spotrecall", bridge=bridge)
        self.assertEqual(report["sources"]["gemini"], {"error": "RuntimeError"})
        self.assertEqual(report["inserted"], 0)

    def test_disabled_collector_does_nothing(self):
        bridge = self._cfg(enabled=False)
        self.assertEqual(
            collect_prospects(self.conn, self.cfg, "spotrecall", bridge=bridge),
            {"skipped": "disabled"},
        )


if __name__ == "__main__":
    unittest.main()
