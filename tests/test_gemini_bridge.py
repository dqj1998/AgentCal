import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from agentcal.gemini_bridge import GeminiBridge, GeminiUnavailable

DOCTOR = json.dumps({"state": "ready", "browsersConnected": [{"instanceId": "inst-1"}]})


class GeminiBridgeTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.calls = []

    def _runner(self, answer="body"):
        def run(argv, timeout):
            self.calls.append(argv)
            if argv[1].endswith("browser-doctor.mjs"):
                return SimpleNamespace(returncode=0, stdout=DOCTOR, stderr="")
            out = Path(argv[argv.index("--out") + 1])
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(answer, encoding="utf-8")
            return SimpleNamespace(returncode=0, stdout="BYTES 10", stderr="")
        return run

    def test_ask_passes_instance_and_reads_answer_file(self):
        bridge = GeminiBridge(
            skill_dir=self.dir, script=self.dir / "collect.mjs", runner=self._runner("answer text")
        )
        (self.dir / "scripts").mkdir(exist_ok=True)
        (self.dir / "scripts" / "browser-doctor.mjs").write_text("", encoding="utf-8")
        (self.dir / "collect.mjs").write_text("", encoding="utf-8")
        out = self.dir / "out" / "answer.txt"
        self.assertEqual(bridge.ask("列出域名", out), "answer text")
        argv = self.calls[-1]
        self.assertIn("--instance", argv)
        self.assertEqual(argv[argv.index("--instance") + 1], "inst-1")
        self.assertIn("--skill-dir", argv)

    def test_explicit_instance_id_skips_lookup(self):
        bridge = GeminiBridge(
            skill_dir=self.dir, script=self.dir / "collect.mjs", instance_id="chosen",
            runner=self._runner("x"),
        )
        (self.dir / "scripts").mkdir(exist_ok=True)
        (self.dir / "scripts" / "browser-doctor.mjs").write_text("", encoding="utf-8")
        (self.dir / "collect.mjs").write_text("", encoding="utf-8")
        bridge.ask("p", self.dir / "a.txt")
        self.assertEqual(self.calls[-1][self.calls[-1].index("--instance") + 1], "chosen")

    def test_bridge_not_ready_is_contained(self):
        def run(argv, timeout):
            return SimpleNamespace(returncode=0, stdout='{"state":"no-extension"}', stderr="")
        bridge = GeminiBridge(skill_dir=self.dir, script=self.dir / "c.mjs", runner=run)
        (self.dir / "scripts").mkdir(exist_ok=True)
        (self.dir / "scripts" / "browser-doctor.mjs").write_text("", encoding="utf-8")
        with self.assertRaises(GeminiUnavailable) as caught:
            bridge.ask("p", self.dir / "a.txt")
        self.assertIn("bridge_not_ready", str(caught.exception))

    def test_empty_answer_is_rejected(self):
        bridge = GeminiBridge(
            skill_dir=self.dir, script=self.dir / "collect.mjs", runner=self._runner("")
        )
        (self.dir / "scripts").mkdir(exist_ok=True)
        (self.dir / "scripts" / "browser-doctor.mjs").write_text("", encoding="utf-8")
        (self.dir / "collect.mjs").write_text("", encoding="utf-8")
        with self.assertRaises(GeminiUnavailable):
            bridge.ask("p", self.dir / "a.txt")
