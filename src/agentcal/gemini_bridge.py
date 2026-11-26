"""GeminiChat as an optional candidate source, via the user's own Chrome.

The BrowserSkill bridge carries the login state. Nothing here reads credentials,
cookies, or site data; a session is always stopped so borrowed tabs return.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

DEFAULT_SKILL_DIR = (
    Path.home()
    / ".cache/opencode/packages/oh-my-openagent@latest/node_modules/oh-my-openagent"
    / "dist/skills/browser"
)


class GeminiUnavailable(RuntimeError):
    pass


class GeminiBridge:
    def __init__(
        self,
        *,
        skill_dir: str | Path | None = None,
        script: str | Path | None = None,
        instance_id: str = "",
        timeout_s: int = 300,
        runner=None,
    ):
        self.skill_dir = Path(skill_dir) if skill_dir else DEFAULT_SKILL_DIR
        self.script = Path(script) if script else Path(__file__).resolve().parents[2] / "scripts" / "gemini_collect.mjs"
        self.instance_id = str(instance_id or "")
        self.timeout_s = int(timeout_s)
        self._runner = runner  # injectable for offline tests

    def _run(self, argv: list[str], timeout: int):
        if self._runner is not None:
            return self._runner(argv, timeout)
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)

    def doctor(self) -> dict:
        script = self.skill_dir / "scripts" / "browser-doctor.mjs"
        if not script.is_file():
            raise GeminiUnavailable("doctor_script_missing")
        proc = self._run(["node", str(script), "--json"], 30)
        if proc.returncode != 0:
            raise GeminiUnavailable(f"doctor_failed:{proc.returncode}")
        try:
            data = json.loads(proc.stdout or "{}")
        except ValueError as exc:
            raise GeminiUnavailable("doctor_bad_json") from exc
        if data.get("state") != "ready":
            raise GeminiUnavailable(f"bridge_not_ready:{data.get('state')}")
        return data

    def resolve_instance(self, doctor: dict) -> str:
        if self.instance_id:
            return self.instance_id
        connected = doctor.get("browsersConnected") or []
        if not connected:
            raise GeminiUnavailable("no_browser_connected")
        return str(connected[0].get("instanceId") or "")

    def ask(self, prompt: str, out_path: str | Path) -> str:
        doctor = self.doctor()
        instance = self.resolve_instance(doctor)
        if not instance:
            raise GeminiUnavailable("no_instance_id")
        if not self.script.is_file():
            raise GeminiUnavailable("collect_script_missing")
        out = Path(out_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        argv = [
            "node",
            str(self.script),
            "--instance",
            instance,
            "--skill-dir",
            str(self.skill_dir),
            "--prompt",
            prompt,
            "--out",
            str(out),
            "--timeout-ms",
            str(self.timeout_s * 1000),
        ]
        proc = self._run(argv, self.timeout_s + 30)
        if proc.returncode != 0:
            lines = (proc.stderr or proc.stdout or "").strip().splitlines()
            detail = next(
                (line for line in lines if "Error" in line or "BskRpcError" in line),
                lines[-1] if lines else str(proc.returncode),
            )
            raise GeminiUnavailable(f"collect_failed:{detail[:200]}")
        try:
            raw = out.read_text(encoding="utf-8")
        except OSError as exc:
            raise GeminiUnavailable("answer_unreadable") from exc
        if not raw.strip():
            raise GeminiUnavailable("empty_answer")
        return raw
