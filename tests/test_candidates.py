import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from agentcal.candidates import (
    CandidateStore,
    FileSource,
    GeminiSource,
    SeedSource,
    build_sources,
    collect_candidates,
    normalize_domain,
    parse_answer,
)
from agentcal.forms import FormStore

from tests.helpers import make_env

ANSWER = """Gemini
チャットを新規作成
Gemini との会話
あなたのプロンプト 请列出公司域名
Gemini の回答
JSON
[
  {"domain": "obsidian.md", "company": "Dynalist Inc.", "source_url": "https://obsidian.md/about"},
  {"domain": "continuedev.com", "company": "Continue Dev", "source_url": "https://www.continue.dev"}
]
Gemini は AI であり、不正確な情報を表示することがあります。"""


class FakeBridge:
    def __init__(self, answer=ANSWER, error=None):
        self.answer = answer
        self.error = error
        self.calls = 0

    def ask(self, prompt, out_path):
        self.calls += 1
        if self.error:
            raise self.error
        return self.answer


class CollectConfigTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.cfg, self.conn = make_env(self.dir)
        self.cfg = replace(
            self.cfg,
            forms=replace(self.cfg.forms, seeds=("a.example",)),
            collect=replace(
                self.cfg.collect,
                enabled=True,
                sources=("seeds",),
                max_candidates=20,
                verify_per_run=3,
            ),
        )

    def test_normalize_domain(self):
        self.assertEqual(normalize_domain("https://WWW.Example.com/contact"), "example.com")
        self.assertEqual(normalize_domain("logseq.com"), "logseq.com")
        self.assertIsNone(normalize_domain("127.0.0.1:8099"))
        self.assertIsNone(normalize_domain("not a domain"))
        self.assertIsNone(normalize_domain("user@example.com"))

    def test_parse_answer_requires_a_complete_section(self):
        items = parse_answer(ANSWER)
        self.assertEqual([i["domain"] for i in items], ["obsidian.md", "continuedev.com"])
        for bad in ("", "no answer section", ANSWER.rstrip() + "…"):
            with self.assertRaises(ValueError):
                parse_answer(bad)

    def test_store_dedupes_and_respects_suppressions(self):
        store = CandidateStore(self.cfg.core.db_path)
        self.assertEqual(store.insert(["a.example", "https://www.a.example/"], source="test"), 1)
        FormStore(self.cfg.core.db_path).suppress("a.example", "asked to stop")
        self.assertEqual(store.insert(["a.example"], source="test"), 0)
        self.assertEqual(store.pending(), [])

    def test_pending_and_mark(self):
        store = CandidateStore(self.cfg.core.db_path)
        store.insert(["a.example", "b.example"], source="test")
        rows = store.pending(limit=1)
        self.assertEqual([r["domain"] for r in rows], ["a.example"])
        self.assertTrue(store.mark("a.example", "verified"))
        self.assertFalse(store.mark("a.example", "verified"))
        self.assertEqual([r["domain"] for r in store.pending()], ["b.example"])

    def test_file_source_json_and_csv(self):
        j = self.dir / "candidates.json"
        j.write_text(json.dumps(["x.example", {"domain": "y.example", "evidence": "manual"}]))
        self.assertEqual(len(FileSource(j).collect()), 2)
        c = self.dir / "candidates.csv"
        c.write_text("domain,note\nz.example,hi\n")
        self.assertEqual([i["domain"] for i in FileSource(c).collect()], ["z.example"])

    def test_seed_and_gemini_sources(self):
        self.assertEqual(SeedSource(("a.example",)).collect()[0]["domain"], "a.example")
        bridge = FakeBridge()
        items = GeminiSource(bridge, "prompt", self.dir / "answer.txt").collect()
        self.assertEqual([i["domain"] for i in items], ["obsidian.md", "continuedev.com"])
        self.assertEqual(bridge.calls, 1)

    def test_collect_is_idempotent_within_ttl(self):
        first = collect_candidates(
            self.conn, self.cfg, artifacts_dir=str(self.dir / "art"), bridge=FakeBridge(),
            now_s="2026-01-01T09:00:00Z",
        )
        self.assertEqual(first["inserted"], 1)
        second = collect_candidates(
            self.conn, self.cfg, artifacts_dir=str(self.dir / "art"), bridge=FakeBridge(),
            now_s="2026-01-01T10:00:00Z",
        )
        self.assertEqual(second["sources"]["seeds"], "skipped:ttl")
        self.assertEqual(second["inserted"], 0)

    def test_provider_failure_does_not_block_other_sources(self):
        cfg = replace(
            self.cfg,
            collect=replace(self.cfg.collect, sources=("gemini", "seeds")),
        )
        from agentcal.gemini_bridge import GeminiUnavailable

        report = collect_candidates(
            self.conn, cfg, artifacts_dir=str(self.dir / "art"),
            bridge=FakeBridge(error=GeminiUnavailable("bridge_not_ready")),
            now_s="2026-01-01T09:00:00Z",
        )
        self.assertEqual(report["sources"]["gemini"], "failed:GeminiUnavailable")
        self.assertEqual(report["sources"]["seeds"], 1)
        self.assertEqual(report["inserted"], 1)

    def test_gemini_daily_budget_and_ttl(self):
        cfg = replace(
            self.cfg,
            collect=replace(self.cfg.collect, sources=("gemini",), gemini_daily_budget=1),
        )
        out = self.dir / "answer.txt"
        bridge = FakeBridge()
        first = collect_candidates(
            self.conn, cfg, artifacts_dir=str(self.dir / "art"), bridge=bridge,
            now_s="2026-01-01T09:00:00Z",
        )
        self.assertEqual(first["sources"]["gemini"], 2)
        second = collect_candidates(
            self.conn, cfg, artifacts_dir=str(self.dir / "art"), bridge=bridge,
            now_s="2026-01-01T10:00:00Z",
        )
        self.assertEqual(second["sources"]["gemini"], "skipped:daily_budget")
        self.assertEqual(bridge.calls, 1)

    def test_build_sources_only_uses_configured_names(self):
        bridge = FakeBridge()
        sources = build_sources(self.cfg, bridge, self.dir / "a.txt")
        self.assertEqual([s.name for s in sources], ["seeds"])
