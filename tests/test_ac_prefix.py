import unittest

from agentcal.ac_prefix import canonical_title, has_marker, strip_marker


class AcPrefixTest(unittest.TestCase):
    def test_supported_variants_are_stripped(self):
        variants = [
            "[ac] weekly note",
            "(ac) weekly note",
            "ac: weekly note",
            "ac) weekly note",
            "ac] weekly note",
            "ac - weekly note",
            "ac. weekly note",
            "ac weekly note",
            "【ac】weekly note",
            "（ac） weekly note",
            "[AC] weekly note",
            "AC: weekly note",
            "[ac]weekly note",
            "  [ac]   weekly note  ",
        ]
        for raw in variants:
            with self.subTest(raw=raw):
                self.assertTrue(has_marker(raw))
                self.assertEqual(strip_marker(raw), "weekly note")
                self.assertEqual(canonical_title(raw), "ac: weekly note")

    def test_ordinary_words_are_untouched(self):
        for raw in ("accounting plan", "acme launch", "reactor test"):
            with self.subTest(raw=raw):
                self.assertEqual(strip_marker(raw), raw)
        self.assertFalse(has_marker("accounting plan"))
        self.assertEqual(canonical_title("accounting plan"), "ac: accounting plan")

    def test_marker_only_title_collapses_to_canonical(self):
        for raw in ("[ac]", "ac", "ac:"):
            with self.subTest(raw=raw):
                self.assertEqual(strip_marker(raw), "")
                self.assertEqual(canonical_title(raw), "ac:")
        self.assertEqual(canonical_title(""), "ac:")

    def test_canonical_is_idempotent(self):
        once = canonical_title("weekly note")
        self.assertEqual(once, "ac: weekly note")
        self.assertEqual(canonical_title(once), once)
