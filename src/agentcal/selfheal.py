"""Failure monitor that asks an LLM to repair the agent that caused a failure.

This is a control-plane component, not a role agent: it never executes tasks and
never writes task state directly (only through :class:`Fsm`). Failures are grouped
by root cause, a schema-constrained LLM answer produces an exact search/replace
patch plus regression tests, and the patch is applied only after the tests pass.
Git commits and task reschedules happen exclusively after a human decision.
"""
from __future__ import annotations

import ast
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path, PurePosixPath
from typing import Callable

from .clock import iso, parse_iso
from .config import AppConfig
from .db import tx
from .fsm import Fsm, new_id

log = logging.getLogger(__name__)

ACTIVE_STATES = frozenset({"proposing", "ready", "await_instruction", "revising"})
COOLDOWN_STATES = frozenset({"committed", "scheduled", "failed", "canceled", "superseded"})
FAILED_STATES = frozenset({"failed", "blocked_human"})
# A process killed mid-LLM-call leaves a `proposing` row behind. After this long
# it is evidence of an interrupted diagnosis, not an active one.
STALE_ACTIVE_MINUTES = 15

_PROPOSAL_SCHEMA = {
    "type": "object",
    "required": ["diagnosis", "summary", "target_file", "find", "replace", "tests"],
    "properties": {
        "diagnosis": {"type": "string"},
        "summary": {"type": "string"},
        "target_file": {"type": "string"},
        "find": {"type": "string"},
        "replace": {"type": "string"},
        "confidence": {"type": "number"},
        "suggested_delay_minutes": {"type": "number"},
        "tests": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["path", "content"],
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
            },
        },
    },
}

_SYSTEM = """你是 AgentCal 的维修工程师。给定失败任务、错误分类、失败步骤和相关源码，输出一个最小化的修复补丁。
只返回一个 JSON 对象，严格匹配提供的 format schema。规则：
1. target_file 必须是输入 context.allowed_files 中的相对路径，不得越界，不得修改含密钥的文件。
2. find 必须是目标文件中逐字出现且只出现一次的原始代码片段（至少 16 字符）；replace 是替换后的片段。
   不要整文件替换；改动越小越好。
3. tests 至少包含一个新测试用例文件路径与完整 Python 源码，必须继承 unittest.TestCase 且至少有一个 test_ 方法，
   能稳定复现该失败并验证修复。测试不得访问网络、系统调用或真实凭据。
4. diagnosis 说明根因；summary 用一句中文概括改动；suggested_delay_minutes 是建议的重跑等待分钟数。
5. 回归测试统一放在 tests/；若用 __file__ 定位仓库根目录，请用 parents[1]，因为提交后的测试文件就在 tests/ 下。
不要编造未出现的路径或 API。"""

_DEFER_DETAIL = re.compile(r"^(?:defer|publish_blocked):retry_after_s=\d+")
_DANGEROUS_TEST = ("os.system", "subprocess", "eval(", "exec(", "__import__", "shutil.rmtree")


class HealError(RuntimeError):
    """A proposal that cannot be safely applied or verified."""


@dataclass(frozen=True)
class FailureGroup:
    signature: str
    agent: str
    error_class: str
    step_kind: str
    detail: str
    task_ids: tuple[str, ...]
    outlets: tuple[str, ...]
    latest_at: str
    exit_reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class TestResult:
    ok: bool
    output: str = ""


@dataclass(frozen=True)
class PatchSet:
    changed: tuple[str, ...]
    created: tuple[str, ...]
    backups: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ValidatedProposal:
    target_file: str
    find: str
    replace: str
    tests: dict[str, str]
    diagnosis: str
    summary: str
    confidence: float
    delay_minutes: float


def normalize_detail(detail: str) -> str:
    """Collapse volatile detail (retry seconds, outlet names) into a stable key."""
    text = (detail or "").strip()
    if _DEFER_DETAIL.match(text):
        return "defer"
    text = re.sub(r"waiting_for_[a-z0-9_]+", "waiting_for_*", text)
    text = re.sub(r"\d+", "#", text)
    return text[:160] or "unknown"


def failure_signature(agent: str, error_class: str, step_kind: str, detail: str) -> str:
    """Outlets are deliberately excluded: 8 sibling failures share one fix."""
    raw = json.dumps(
        [agent or "", error_class or "", step_kind or "", normalize_detail(detail)],
        sort_keys=True,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


class LlmProposalProvider:
    """Adapter from :class:`LlmRouter` to the repair-proposal contract."""

    def __init__(self, router, model: str | None = None):
        self.router = router
        self.model = model
        self.contexts: list[dict] = []

    def propose(self, context: dict) -> dict:
        self.contexts.append(context)
        messages = [
            {"role": "system", "content": _SYSTEM},
            {"role": "user", "content": json.dumps(context, ensure_ascii=False)},
        ]
        obj, _confidence = self.router.generate(
            messages, _PROPOSAL_SCHEMA, route="self_heal_fix", model=self.model
        )
        return obj


class SubprocessTestRunner:
    """py_compile + targeted unittest modules, run against the patched tree."""

    def __init__(self, repo_root: Path, cfg: AppConfig, timeout_s: int | None = None):
        self.repo_root = Path(repo_root)
        self.cfg = cfg
        self.timeout_s = int(timeout_s or cfg.self_heal.test_timeout_s)

    def run(self, source_files: list[str], test_files: list[str]) -> TestResult:
        py_files = [path for path in source_files if path.endswith(".py")]
        if py_files:
            proc = self._execute([sys.executable, "-m", "py_compile", *py_files], timeout=60)
            if proc.returncode != 0:
                return TestResult(False, f"py_compile failed:\n{proc.stdout[-2000:]}")

        modules: list[str] = []
        for path in source_files:
            if not path.startswith("src/agentcal/agents/") or not path.endswith(".py"):
                continue
            stem = Path(path).stem
            candidates = [f"tests/test_{stem}.py"]
            if "/outlets/" in path:
                candidates.append("tests/test_publisher.py")
            for candidate in candidates:
                if (self.repo_root / candidate).is_file():
                    module = candidate.removesuffix(".py").replace("/", ".")
                    if module not in modules:
                        modules.append(module)
        for path in test_files:
            module = path.removesuffix(".py").replace("/", ".")
            if module not in modules:
                modules.append(module)
        if not modules:
            return TestResult(False, "no_test_modules: LLM must propose a regression test")

        env = dict(os.environ)
        env["PYTHONPATH"] = "src:."
        proc = self._execute(
            [sys.executable, "-m", "unittest", *modules], env=env, timeout=self.timeout_s
        )
        output = (proc.stdout + proc.stderr)[-4000:]
        return TestResult(proc.returncode == 0, output)

    def _execute(self, command: list[str], *, timeout: int, env: dict | None = None):
        return subprocess.run(
            command,
            cwd=str(self.repo_root),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )


class GitCommitter:
    """Stage and commit only the files named by a verified proposal. Never pushes."""

    def __init__(self, repo_root: Path, timeout_s: int = 30):
        self.repo_root = Path(repo_root)
        self.timeout_s = timeout_s
        self.calls: list[list[str]] = []

    def commit(self, files: list[str], message: str) -> tuple[bool, str]:
        if not files:
            return False, "no_files"
        clean = [f for f in files if _safe_relative(f) is not None]
        if len(clean) != len(files):
            return False, "unsafe_path"
        one_line = " ".join(str(message).split())[:300]
        add = self._run(["git", "-C", str(self.repo_root), "add", "--", *clean])
        if not add[0]:
            return add
        commit = self._run(["git", "-C", str(self.repo_root), "commit", "-m", one_line])
        return commit

    def _run(self, command: list[str]) -> tuple[bool, str]:
        self.calls.append(command)
        try:
            proc = subprocess.run(
                command,
                cwd=str(self.repo_root),
                capture_output=True,
                text=True,
                timeout=self.timeout_s,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, f"{type(exc).__name__}: {exc}"
        if proc.returncode != 0:
            return False, (proc.stdout + proc.stderr)[-2000:]
        return True, (proc.stdout + proc.stderr)[-1000:]


def _safe_relative(value: str) -> str | None:
    """Reject absolute paths, traversal and drive/UNC tricks; return POSIX relpath."""
    if not isinstance(value, str) or not value or "\x00" in value:
        return None
    path = PurePosixPath(value.replace("\\", "/"))
    if path.is_absolute() or any(part in ("..", "") for part in path.parts):
        return None
    return str(path)


def _rebase_relocated_test(content: str, old_rel: str, new_rel: str) -> str:
    """Keep ``__file__.parents[N]`` pointed at the repo root after test relocation."""
    old_root = len(PurePosixPath(old_rel).parts) - 1
    new_root = len(PurePosixPath(new_rel).parts) - 1
    shift = old_root - new_root
    if shift <= 0:
        return content

    def rebase(match: re.Match[str]) -> str:
        index = int(match.group("index"))
        return match.group(0) if index < old_root else f"parents[{index - shift}]"

    return re.sub(r"\bparents\[(?P<index>\d+)\]", rebase, content)


class SelfHealAgent:
    def __init__(
        self,
        conn,
        cfg: AppConfig,
        fsm: Fsm,
        clock: Callable,
        provider=None,
        notifier=None,
        tests=None,
        committer=None,
        repo_root: Path | None = None,
    ):
        self.conn = conn
        self.cfg = cfg
        self.fsm = fsm
        self.clock = clock
        self.provider = provider
        self.notifier = notifier
        self.tests = tests
        self.committer = committer
        self.repo_root = Path(repo_root or (cfg.path.parent if cfg.path else Path.cwd())).resolve()

    # ---------------------------------------------------------------- detection
    def detect_failures(self, limit: int = 20) -> list[FailureGroup]:
        states = ("failed", "blocked_human") if self.cfg.self_heal.include_blocked else ("failed",)
        since = iso(self.clock() - timedelta(hours=self.cfg.self_heal.lookback_hours))
        rows = self.conn.execute(
            "SELECT id, agent, outlet, title, updated_at FROM tasks "
            f"WHERE state IN ({','.join('?' for _ in states)}) AND updated_at>=? "
            "ORDER BY updated_at DESC LIMIT ?",
            (*states, since, limit * 12),
        ).fetchall()
        grouped: dict[str, FailureGroup] = {}
        for task in rows:
            run = self.conn.execute(
                "SELECT id, exit_reason FROM runs WHERE task_id=? ORDER BY attempt_no DESC LIMIT 1",
                (task["id"],),
            ).fetchone()
            if run is None:
                continue
            exit_reason = run["exit_reason"] or ""
            step = self.conn.execute(
                "SELECT kind FROM steps WHERE run_id=? AND state='failed' ORDER BY idx DESC LIMIT 1",
                (run["id"],),
            ).fetchone()
            step_kind = step["kind"] if step is not None else ""
            detail = exit_reason.split(":", 1)[1] if ":" in exit_reason else exit_reason
            error_class = exit_reason.split(":", 1)[0] if ":" in exit_reason else "unknown"
            signature = failure_signature(task["agent"] or "", error_class, step_kind, detail)
            group = grouped.get(signature)
            if group is None:
                grouped[signature] = FailureGroup(
                    signature=signature,
                    agent=task["agent"] or "",
                    error_class=error_class,
                    step_kind=step_kind,
                    detail=detail,
                    task_ids=(task["id"],),
                    outlets=(task["outlet"],) if task["outlet"] else (),
                    latest_at=task["updated_at"],
                    exit_reasons=(exit_reason,),
                )
            else:
                outlets = group.outlets + ((task["outlet"],) if task["outlet"] else ())
                grouped[signature] = FailureGroup(
                    signature=group.signature,
                    agent=group.agent,
                    error_class=group.error_class,
                    step_kind=group.step_kind,
                    detail=group.detail,
                    task_ids=group.task_ids + (task["id"],),
                    outlets=tuple(dict.fromkeys(outlets)),
                    latest_at=max(group.latest_at, task["updated_at"]),
                    exit_reasons=group.exit_reasons + (exit_reason,),
                )
        return list(grouped.values())[:limit]

    def _already_handled(self, signature: str) -> bool:
        row = self.conn.execute(
            "SELECT state, updated_at FROM self_heal_runs WHERE signature=? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (signature,),
        ).fetchone()
        if row is None:
            return False
        if row["state"] in ACTIVE_STATES:
            if row["state"] in ("proposing", "revising") and self._is_stale(row):
                return False
            return True
        if row["state"] in COOLDOWN_STATES:
            try:
                return parse_iso(row["updated_at"]) > self.clock() - timedelta(
                    hours=self.cfg.self_heal.cooldown_hours
                )
            except (TypeError, ValueError):
                return True
        return False

    def _is_stale(self, row) -> bool:
        try:
            return parse_iso(row["updated_at"]) < self.clock() - timedelta(
                minutes=STALE_ACTIVE_MINUTES
            )
        except (TypeError, ValueError):
            return False

    def expire_stale(self) -> int:
        """Turn interrupted diagnoses into terminal rows so their signature is reusable."""
        cutoff = iso(self.clock() - timedelta(minutes=STALE_ACTIVE_MINUTES))
        rows = self.conn.execute(
            "SELECT id FROM self_heal_runs WHERE state IN ('proposing','revising') "
            "AND updated_at<=?",
            (cutoff,),
        ).fetchall()
        for row in rows:
            # Keep the old timestamp: bumping it would put the signature into
            # cooldown and starve the retry this expiry is meant to unlock.
            with tx(self.conn):
                self.conn.execute(
                    "UPDATE self_heal_runs SET state='interrupted', error='diagnosis_interrupted' "
                    "WHERE id=?",
                    (row["id"],),
                )
        return len(rows)

    def _candidate_files(self, group: FailureGroup) -> list[str]:
        candidates: list[str] = []
        agent_file = f"src/agentcal/agents/{group.agent}.py"
        if (self.repo_root / agent_file).is_file():
            candidates.append(agent_file)
        for outlet in group.outlets:
            outlet_file = f"src/agentcal/agents/outlets/{outlet}.py"
            if (self.repo_root / outlet_file).is_file() and outlet_file not in candidates:
                candidates.append(outlet_file)
        for prefix in self.cfg.self_heal.allowed_config_prefixes:
            directory = self.repo_root / prefix
            if directory.is_dir():
                for path in sorted(directory.rglob("*")):
                    if path.is_file() and str(path.relative_to(self.repo_root)) not in candidates:
                        candidates.append(str(path.relative_to(self.repo_root)))
        return candidates[:12]

    def _context(self, group: FailureGroup, instruction: str) -> dict:
        allowed = [
            *list(self.cfg.self_heal.allowed_source_prefixes),
            *list(self.cfg.self_heal.allowed_config_prefixes),
        ]
        sources = {}
        for rel in self._candidate_files(group):
            try:
                sources[rel] = (self.repo_root / rel).read_text(encoding="utf-8")[:12000]
            except OSError:
                continue
        return {
            "allowed_files": allowed,
            "failures": {
                "task_ids": list(group.task_ids),
                "outlets": list(group.outlets),
                "agent": group.agent,
                "error_class": group.error_class,
                "detail": group.detail,
                "step_kind": group.step_kind,
                "exit_reasons": list(group.exit_reasons[:8]),
                "count": len(group.task_ids),
            },
            "candidate_sources": sources,
            "operator_instruction": instruction,
            "rules": [
                "测试必须离线、可重复，能证明该失败不再出现。",
                "只能修改 allowed_files 中的文件，且 find 必须唯一命中。",
                "不得修改 config/agentcal.toml、密钥、凭据或 migrations。",
            ],
        }

    # --------------------------------------------------------------- validation
    def _validate(
        self, proposal: dict, _context: dict | None = None, heal_id: str = ""
    ) -> ValidatedProposal:
        if not isinstance(proposal, dict):
            raise HealError("proposal_not_object")
        target = _safe_relative(str(proposal.get("target_file", "")))
        if target is None or not self._allowed(target):
            raise HealError(f"target_not_allowed:{proposal.get('target_file')!r}")
        if _context is not None:
            candidates = set((_context.get("candidate_sources") or {}).keys())
            if candidates and target not in candidates:
                raise HealError(f"target_not_in_context:{target}")
        find = str(proposal.get("find") or "")
        replace = str(proposal.get("replace") or "")
        if not (16 <= len(find) <= 20000):
            raise HealError("find_bad_length")
        if not replace or replace == find or len(replace) > 200000:
            raise HealError("replace_bad")
        tests: dict[str, str] = {}
        entries = proposal.get("tests") or []
        if not isinstance(entries, list) or not entries:
            raise HealError("no_tests")
        for item in entries:
            if not isinstance(item, dict):
                raise HealError("test_not_object")
            rel = _safe_relative(str(item.get("path") or ""))
            original_rel = rel
            # Models sometimes place the regression test beside the source.
            # Relocate any test_*.py into tests/ instead of rejecting it.
            relocated = False
            if (
                rel is not None
                and not rel.startswith("tests/")
                and rel.endswith(".py")
                and PurePosixPath(rel).name.startswith("test_")
            ):
                rel = f"tests/{PurePosixPath(rel).name}"
                relocated = True
            if (
                rel is None
                or not rel.startswith("tests/")
                or not rel.endswith(".py")
                or not PurePosixPath(rel).name.startswith("test_")
            ):
                raise HealError(f"test_path_not_allowed:{item.get('path')!r}")
            content = str(item.get("content") or "")
            if relocated and original_rel is not None:
                content = _rebase_relocated_test(content, original_rel, rel)
            if not (80 <= len(content) <= 50000):
                raise HealError("test_bad_length")
            if "unittest.TestCase" not in content or "def test_" not in content:
                raise HealError("test_missing_case")
            if any(token in content for token in _DANGEROUS_TEST):
                raise HealError("test_dangerous_call")
            try:
                ast.parse(content)
            except SyntaxError as exc:
                raise HealError(f"test_syntax:{exc.lineno}") from exc
            if (self.repo_root / rel).exists() and heal_id:
                # Two distinct fixes in one repo must not fight over a test file.
                stem = rel[:-3]
                suffix = heal_id.replace("heal_", "")[:8]
                candidate = f"{stem}_{suffix}.py"
                counter = 1
                while (self.repo_root / candidate).exists():
                    candidate = f"{stem}_{suffix}_{counter}.py"
                    counter += 1
                rel = candidate
            if rel in tests:
                raise HealError("duplicate_test_path")
            tests[rel] = content
        diagnosis = str(proposal.get("diagnosis") or "").strip()
        summary = str(proposal.get("summary") or "").strip()
        if not diagnosis or not summary:
            raise HealError("missing_explanation")
        try:
            confidence = float(proposal.get("confidence") or 0.0)
        except (TypeError, ValueError):
            confidence = 0.0
        try:
            delay = float(proposal.get("suggested_delay_minutes") or 0)
        except (TypeError, ValueError):
            delay = 0.0
        delay = min(
            max(delay or self.cfg.self_heal.retry_delay_hours * 60, self.cfg.self_heal.min_delay_minutes),
            self.cfg.self_heal.max_delay_minutes,
        )
        return ValidatedProposal(
            target_file=target,
            find=find,
            replace=replace,
            tests=tests,
            diagnosis=diagnosis[:4000],
            summary=summary[:500],
            confidence=confidence,
            delay_minutes=delay,
        )

    def _allowed(self, rel: str) -> bool:
        for prefix in (
            *self.cfg.self_heal.allowed_source_prefixes,
            *self.cfg.self_heal.allowed_config_prefixes,
        ):
            if rel.startswith(prefix) and PurePosixPath(rel).suffix in (".py", ".toml", ".md"):
                return True
        return False

    # ------------------------------------------------------------------ patching
    def _apply(self, proposal: ValidatedProposal, heal_id: str) -> PatchSet:
        path = self.repo_root / proposal.target_file
        try:
            original = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise HealError(f"target_unreadable:{type(exc).__name__}") from exc
        if original.count(proposal.find) != 1:
            raise HealError(f"find_count={original.count(proposal.find)}")
        candidate = original.replace(proposal.find, proposal.replace, 1)
        if proposal.target_file.endswith(".py"):
            try:
                ast.parse(candidate)
            except SyntaxError as exc:
                raise HealError(f"patched_syntax:{exc.lineno}") from exc
        elif proposal.target_file.endswith(".toml"):
            try:
                tomllib.loads(candidate)
            except tomllib.TOMLDecodeError as exc:
                raise HealError(f"patched_toml:{exc}") from exc

        backups = {proposal.target_file: original}
        backup_dir = Path(self.cfg.core.artifacts_dir) / "selfheal" / heal_id
        if not backup_dir.is_absolute():
            backup_dir = self.repo_root / backup_dir
        backup_dir.mkdir(parents=True, exist_ok=True)
        (backup_dir / "original.bak").write_text(original, encoding="utf-8")

        self._atomic_write(path, candidate)
        created: list[str] = []
        try:
            for rel, content in proposal.tests.items():
                test_path = self.repo_root / rel
                if test_path.exists():
                    raise HealError(f"test_path_exists:{rel}")
                self._atomic_write(test_path, content)
                backups[rel] = ""  # empty marks a newly created file
                created.append(rel)
        except Exception:
            self._restore(backups, created)
            raise
        return PatchSet(changed=(proposal.target_file,), created=tuple(created), backups=backups)

    @staticmethod
    def _atomic_write(path: Path, content: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".selfheal.tmp")
        tmp.write_text(content, encoding="utf-8")
        os.replace(str(tmp), str(path))

    def _restore(self, backups: dict[str, str], created: list[str] | tuple[str, ...]) -> None:
        for rel in created:
            try:
                (self.repo_root / rel).unlink(missing_ok=True)
            except OSError:
                log.exception("selfheal rollback failed for %s", rel)
        for rel, original in backups.items():
            if original == "":
                continue
            try:
                (self.repo_root / rel).write_text(original, encoding="utf-8")
            except OSError:
                log.exception("selfheal rollback failed for %s", rel)

    # --------------------------------------------------------------- ledger I/O
    def _insert(self, group: FailureGroup, instruction: str) -> str:
        heal_id = new_id("heal")
        now = iso(self.clock())
        previous = self.conn.execute(
            "SELECT COUNT(*) AS n FROM self_heal_runs WHERE signature=?", (group.signature,)
        ).fetchone()["n"]
        with tx(self.conn):
            self.conn.execute(
                """INSERT INTO self_heal_runs(
                     id, signature, attempt_no, task_ids, target_agent, outlets, error_class,
                     detail, step_kind, instruction, state, created_at, updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,'proposing',?,?)""",
                (
                    heal_id,
                    group.signature,
                    previous + 1,
                    json.dumps(list(group.task_ids)),
                    group.agent,
                    json.dumps(list(group.outlets)),
                    group.error_class,
                    group.detail[:2000],
                    group.step_kind,
                    instruction,
                    now,
                    now,
                ),
            )
        return heal_id

    def _update(self, heal_id: str, **fields) -> None:
        fields["updated_at"] = iso(self.clock())
        columns = ", ".join(f"{key}=?" for key in fields)
        with tx(self.conn):
            self.conn.execute(
                f"UPDATE self_heal_runs SET {columns} WHERE id=?",
                (*fields.values(), heal_id),
            )

    def row(self, heal_id: str):
        return self.conn.execute("SELECT * FROM self_heal_runs WHERE id=?", (heal_id,)).fetchone()

    def list_rows(self, limit: int = 20):
        return self.conn.execute(
            "SELECT * FROM self_heal_runs ORDER BY created_at DESC, rowid DESC LIMIT ?", (limit,)
        ).fetchall()

    def _group_from_row(self, row) -> FailureGroup:
        return FailureGroup(
            signature=row["signature"],
            agent=row["target_agent"],
            error_class=row["error_class"],
            step_kind=row["step_kind"] or "",
            detail=row["detail"],
            task_ids=tuple(json.loads(row["task_ids"])),
            outlets=tuple(json.loads(row["outlets"] or "[]")),
            latest_at=row["updated_at"],
        )

    # ------------------------------------------------------------------ reports
    def _chat_id(self) -> str | None:
        return next(iter(self.cfg.policy.allowed_chats), None) or None

    def _report(self, row, detail_lines: list[str] | None = None, failure: bool = False) -> str:
        lines = [
            ("🛠" if not failure else "⚠️") + " 失败自愈报告 " + row["id"],
            f"root: {row['signature']} | attempt={row['attempt_no']} | state={row['state']}",
            f"agent: {row['target_agent']} | outlets: {', '.join(json.loads(row['outlets'] or '[]')) or '-'}",
            f"error: {row['error_class']} | detail: {row['detail'][:240]}",
            f"tasks: {', '.join(json.loads(row['task_ids']))[:300]}",
        ]
        if row["diagnosis"]:
            lines.append("诊断: " + row["diagnosis"][:700])
        if detail_lines:
            lines.extend(detail_lines)
        if row["suggested_at"]:
            lines.append("建议重跑: " + row["suggested_at"])
        if row["error"]:
            lines.append("失败原因: " + row["error"][:700])
        if row["instruction"]:
            lines.append("我的指示: " + row["instruction"][:300])
        if failure:
            lines.append("可直接回复调整方向，或用 /heal <id> <指示> 重试。")
        return "\n".join(lines)[:3500]

    def _notify(self, row, *, failure: bool = False, detail_lines: list[str] | None = None) -> None:
        text = self._report(row, detail_lines, failure)
        if self.notifier is None:
            return
        try:
            self.notifier.selfheal_report(row["id"], text, failure=failure)
        except Exception:  # noqa: BLE001 - Telegram is best effort, never blocks healing
            log.exception("selfheal report failed")

    # -------------------------------------------------------------------- flows
    def tick(self, limit: int | None = None) -> dict:
        report = {"detected": 0, "proposed": 0, "ready": 0, "failed": 0, "skipped": 0, "expired": 0}
        if self.provider is None:
            report["skipped"] = -1
            return report
        limit = limit if limit is not None else self.cfg.self_heal.max_per_tick
        report["expired"] = self.expire_stale()
        handled = 0
        # Fetch more groups than the per-tick budget: the newest group may be in
        # cooldown while an older failure still needs a repair.
        for group in self.detect_failures(limit=max(limit * 8, 16)):
            if handled >= limit:
                break
            report["detected"] += 1
            if self._already_handled(group.signature):
                report["skipped"] += 1
                continue
            row = self.propose(group)
            handled += 1
            report["proposed" if row["state"] == "ready" else "failed"] += 1
            if row["state"] == "ready":
                report["ready"] += 1
        return report

    def propose(self, group: FailureGroup, instruction: str = "") -> object:
        heal_id = self._insert(group, instruction)
        patch: PatchSet | None = None
        validated: ValidatedProposal | None = None
        try:
            context = self._context(group, instruction)
            try:
                validated = self._validate(self.provider.propose(context), context, heal_id)
            except HealError as exc:
                # Semantic rejections (bad target, non-unique find) get one
                # repair round with the exact reason fed back to the LLM.
                retry_context = dict(context)
                retry_context["operator_instruction"] = (
                    str(instruction or "")
                    + "\n上次补丁被拒绝：" + str(exc)
                    + "。请重新生成：target_file 必须来自 candidate_sources，find 必须唯一命中。"
                ).strip()
                validated = self._validate(
                    self.provider.propose(retry_context), retry_context, heal_id
                )
            patch = self._apply(validated, heal_id)
            runner = self.tests or SubprocessTestRunner(self.repo_root, self.cfg)
            result = runner.run(list(patch.changed), list(patch.created))
            if not result.ok:
                raise HealError(f"tests_failed:{result.output[-500:]}")
            suggested_at = iso(self.clock() + timedelta(minutes=validated.delay_minutes))
            self._update(
                heal_id,
                state="ready",
                proposal_json=json.dumps(
                    {
                        "target_file": validated.target_file,
                        "find": validated.find,
                        "replace": validated.replace,
                        "diagnosis": validated.diagnosis,
                        "summary": validated.summary,
                        "confidence": validated.confidence,
                    },
                    ensure_ascii=False,
                ),
                backup_json=json.dumps(patch.backups, ensure_ascii=False),
                tests_json=json.dumps(list(patch.created), ensure_ascii=False),
                diagnosis=validated.diagnosis,
                report=result.output[-3000:],
                suggested_at=suggested_at,
                chat_id=self._chat_id(),
                error="",
            )
        except Exception as exc:  # noqa: BLE001 - every failure must be reported, not fatal
            if patch is not None:
                self._restore(patch.backups, patch.created)
            message = f"{type(exc).__name__}: {exc}"[:1000]
            self._update(
                heal_id,
                state="failed",
                diagnosis=(validated.diagnosis if validated else "")[:4000],
                error=message,
                chat_id=self._chat_id(),
            )
        row = self.row(heal_id)
        failure = row["state"] == "failed"
        detail_lines = []
        if not failure and validated is not None:
            detail_lines = [
                "改动文件: " + validated.target_file,
                "新增测试: " + ", ".join(sorted(validated.tests)),
                "测试: 通过（py_compile + 定向 unittest）",
            ]
        self._notify(row, failure=failure, detail_lines=detail_lines)
        return row

    def decide(self, heal_id: str, action: str, actor: str = "human", instruction: str = "") -> bool:
        row = self.row(heal_id)
        if row is None:
            return False
        if action == "c":
            if row["state"] in ("committed", "scheduled", "superseded"):
                return False
            if instruction:
                if row["state"] in ("ready", "await_instruction", "revising", "proposing"):
                    # The previous patch is still uncommitted on disk. Revert it
                    # so the LLM sees the original file plus the new direction.
                    backups = json.loads(row["backup_json"] or "{}")
                    if backups:
                        self._restore(backups, json.loads(row["tests_json"] or "[]"))
                self._update(heal_id, state="superseded")
                self.propose(self._group_from_row(row), instruction)
                return True
            if row["state"] not in ("ready", "failed", "await_instruction"):
                return False
            self._update(heal_id, state="await_instruction")
            waiting = self.row(heal_id)
            self._notify(waiting, detail_lines=["请直接回复你的指示，我会带着它重新调用 LLM。"])
            return True
        if row["state"] != "ready" or action not in ("a", "b"):
            return False
        proposal = json.loads(row["proposal_json"] or "{}")
        files = [proposal.get("target_file", "")]
        files.extend(json.loads(row["tests_json"] or "[]"))
        files = [path for path in files if path]
        committer = self.committer or GitCommitter(self.repo_root)
        message = f"{self.cfg.self_heal.commit_prefix} {proposal.get('summary', row['diagnosis'])} [{heal_id}]"
        ok, output = committer.commit(files, message)
        if not ok:
            self._update(heal_id, state="failed", error=f"git_commit_failed:{output[-500:]}")
            self._notify(self.row(heal_id), failure=True)
            return False
        if action == "a":
            state = "scheduled"
            retried = 0
            for task_id in json.loads(row["task_ids"]):
                if self.fsm.retry_at(task_id, row["suggested_at"], actor):
                    retried += 1
            detail = [f"Git 已提交：{output[-300:]}", f"已重排 {retried} 个任务 → {row['suggested_at']}"]
        else:
            state = "committed"
            detail = [f"Git 已提交：{output[-300:]}", "按你的选择未修改任务时间。"]
        self._update(heal_id, state=state)
        self._notify(self.row(heal_id), detail_lines=detail)
        return True

    def retry_with_instruction(self, heal_id: str, instruction: str, actor: str = "human") -> bool:
        return self.decide(heal_id, "c", actor, instruction)

    def pending_instruction(self, chat_id: str | None = None):
        """Latest row awaiting operator guidance; used to interpret free text."""
        sql = (
            "SELECT * FROM self_heal_runs WHERE state IN ('await_instruction','failed') "
            "AND chat_id IS NOT NULL"
        )
        params: list = []
        if chat_id is not None:
            sql += " AND chat_id=?"
            params.append(str(chat_id))
        sql += " ORDER BY updated_at DESC, rowid DESC LIMIT 1"
        return self.conn.execute(sql, params).fetchone()


__all__ = [
    "SelfHealAgent",
    "LlmProposalProvider",
    "SubprocessTestRunner",
    "GitCommitter",
    "FailureGroup",
    "PatchSet",
    "TestResult",
    "HealError",
    "failure_signature",
    "normalize_detail",
]
