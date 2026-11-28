import tempfile
import unittest
from pathlib import Path

from agentcal.prospects import (
    ProspectStore,
    load_claims,
    load_product,
    normalize_url,
    thread_id,
)

from tests.helpers import make_env


class ProspectsTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.cfg, self.conn = make_env(self.dir)
        self.store = ProspectStore(self.cfg.core.db_path)

    def test_thread_id_and_url_normalization(self):
        self.assertEqual(
            thread_id("https://www.reddit.com/r/chrome/comments/abc123/too_many_tabs/"),
            "rd_abc123",
        )
        self.assertTrue(thread_id("https://news.ycombinator.com/item?id=98765").startswith("hn_"))
        self.assertEqual(thread_id("https://dev.to/a/a-post"), thread_id("https://dev.to/a/a-post"))
        self.assertIsNone(normalize_url("ftp://example.com/x"))
        self.assertIsNone(normalize_url("not a url"))

    def test_insert_is_idempotent_per_product_domain_thread(self):
        items = [
            {"url": "https://dev.to/someone/question", "title": "Q", "snippet": "help"},
            {"url": "https://dev.to/someone/question?utm=1", "title": "Q2", "snippet": "same thread"},
        ]
        first = self.store.insert("spotrecall", items, "prospects:spotrecall:seeds")
        second = self.store.insert("spotrecall", items, "prospects:spotrecall:seeds")
        self.assertEqual(first, 1)
        self.assertEqual(second, 0)
        self.assertEqual(len(self.store.pending(product_id="spotrecall")), 1)
        # A different product may independently discover the same URL.
        self.assertEqual(self.store.insert("mcporb", items, "prospects:mcporb:seeds"), 1)

    def test_mark_only_allows_declared_transitions(self):
        self.store.insert("spotrecall", ["https://dev.to/someone/q"], "test")
        candidate = self.store.pending(product_id="spotrecall")[0]
        self.assertTrue(
            self.store.mark(candidate["id"], "qualified", relevance=0.9, intent="question")
        )
        self.assertFalse(self.store.mark(candidate["id"], "qualified"))
        self.assertTrue(self.store.mark(candidate["id"], "drafted"))
        self.assertFalse(self.store.mark(candidate["id"], "skipped"))
        row = self.store.get(candidate["id"])
        self.assertEqual(row["state"], "drafted")
        self.assertEqual(row["relevance"], 0.9)

    def test_suppress_marks_a_candidate_skipped(self):
        self.store.insert("spotrecall", ["https://dev.to/someone/q"], "test")
        candidate = self.store.pending(product_id="spotrecall")[0]
        self.assertTrue(self.store.suppress(candidate["id"]))
        self.assertEqual(self.store.pending(product_id="spotrecall"), [])
        self.assertEqual(self.store.list(state="skipped")[0]["reason"], "human_suppressed")

    def test_reply_ledger_is_unique_per_domain_thread(self):
        kwargs = dict(
            domain="dev.to",
            thread_id_value=thread_id("https://dev.to/someone/q"),
            product_id="spotrecall",
            task_id="tsk_1",
            draft_sha256="abc",
            disclosure_ok=True,
        )
        self.assertIsNotNone(self.store.add_post(**kwargs))
        self.assertIsNone(self.store.add_post(**kwargs))
        self.assertTrue(self.store.already_replied("dev.to", kwargs["thread_id_value"]))
        self.assertEqual(self.store.recent_post_count("dev.to", "2000-01-01T00:00:00Z"), 1)

    def test_claims_parser_reads_ids_and_facts(self):
        path = self.dir / "claims.md"
        path.write_text(
            "# Facts\n\n## claim: local-only\n- 事实: 不上传数据。\n- 来源: README.md\n\n"
            "## claim: offline\n- 事实: 离线可用。\n- 来源: README.md\n",
            encoding="utf-8",
        )
        claims = load_claims(path)
        self.assertEqual(set(claims), {"local-only", "offline"})
        self.assertEqual(claims["local-only"]["fact"], "不上传数据。")
        self.assertEqual(claims["offline"]["source"], "README.md")

    def test_load_product_reads_profile(self):
        products = self.dir / "products"
        products.mkdir()
        (products / "spotrecall.toml").write_text(
            'id = "spotrecall"\nname = "SpotRecall"\nclaims_file = "claims.md"\n',
            encoding="utf-8",
        )
        product = load_product(products, "spotrecall")
        self.assertEqual(product["name"], "SpotRecall")
        with self.assertRaises(ValueError):
            load_product(products, "unknown")


if __name__ == "__main__":
    unittest.main()
