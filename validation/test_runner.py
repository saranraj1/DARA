from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from patch.workspace_manager import safe_join

logger = logging.getLogger(__name__)

_SECRET_ENV_PREFIXES = (
    "GROQ_",
    "GOOGLE_",
    "HUGGINGFACE_",
    "POSTGRES_",
    "REDIS_",
    "NEO4J_",
    "MINIO_",
    "GITHUB_",
    "SLACK_",
    "JWT_",
    "ADMIN_",
    "API_SECRET",
    "OPENAI_",
)


@dataclass
class TestRunResult:
    passed: bool
    test_count: int
    tests_passed: int
    tests_failed: int
    coverage_pct: float | None
    duration_ms: int
    failures: list[dict] = field(default_factory=list)
    raw_output: str = ""

    @property
    def summary(self) -> str:
        status = "PASS" if self.passed else "FAIL"
        return (
            f"Tests: {status} | {self.tests_passed}/{self.test_count} passed"
            f" | coverage={self.coverage_pct}%"
        )


class TestRunner:
    """
    Applies patches to a temp copy of a repository and runs pytest.
    Enforces canonical path containment, strips host secrets from subprocess env,
    and fails closed on errors/timeouts/missing JSON reports.
    """

    __test__ = False

    def __init__(self, repo_path: str = ".") -> None:
        self.repo_path = Path(repo_path).resolve()

    async def run(self, patches: list[dict], timeout_seconds: int = 60) -> TestRunResult:
        if not shutil.which("pytest"):
            logger.warning("TestRunner: pytest not found (fail-closed)")
            return TestRunResult(
                passed=False,
                test_count=0,
                tests_passed=0,
                tests_failed=0,
                coverage_pct=None,
                duration_ms=0,
                raw_output="pytest not installed",
            )
        if not patches:
            return TestRunResult(
                passed=True,
                test_count=0,
                tests_passed=0,
                tests_failed=0,
                coverage_pct=None,
                duration_ms=0,
                raw_output="No patches to test",
            )

        t0 = time.perf_counter()
        sandbox = None
        try:
            sandbox = tempfile.mkdtemp(prefix="dara_sandbox_")
            return await self._run_in_sandbox(sandbox, patches, timeout_seconds)
        except Exception as e:
            logger.error("TestRunner failed (fail-closed): %s", e, exc_info=True)
            return TestRunResult(
                passed=False,
                test_count=0,
                tests_passed=0,
                tests_failed=0,
                coverage_pct=None,
                duration_ms=int((time.perf_counter() - t0) * 1000),
                raw_output=f"TestRunner error: {e}",
            )
        finally:
            if sandbox:
                shutil.rmtree(sandbox, ignore_errors=True)

    async def _run_in_sandbox(
        self, sandbox: str, patches: list[dict], timeout: int
    ) -> TestRunResult:
        t0 = time.perf_counter()
        sb = Path(sandbox).resolve()

        skip = {".git", "__pycache__", ".venv", "node_modules", ".mypy_cache"}
        for item in self.repo_path.iterdir():
            if item.name in skip:
                continue
            dest = sb / item.name
            if item.is_dir():
                shutil.copytree(item, dest, ignore=shutil.ignore_patterns(*skip))
            else:
                shutil.copy2(item, dest)

        for patch in patches:
            if not self._apply_patch(sb, patch):
                return TestRunResult(
                    passed=False,
                    test_count=0,
                    tests_passed=0,
                    tests_failed=0,
                    coverage_pct=None,
                    duration_ms=int((time.perf_counter() - t0) * 1000),
                    raw_output="Failed to apply patch cleanly",
                )

        test_files = list(sb.rglob("test_*.py")) + list(sb.rglob("*_test.py"))
        if not test_files:
            logger.info("TestRunner: no test files found in sandbox")
            return TestRunResult(
                passed=True,
                test_count=0,
                tests_passed=0,
                tests_failed=0,
                coverage_pct=None,
                duration_ms=int((time.perf_counter() - t0) * 1000),
                raw_output="No test files found",
            )

        report_path = sb / "pytest_report.json"
        test_target = str(sb / "tests") if (sb / "tests").exists() else str(sb)
        cmd = [
            "python",
            "-m",
            "pytest",
            "--json-report",
            f"--json-report-file={report_path}",
            "--tb=short",
            "-x",
            "--timeout=30",
            test_target,
        ]
        safe_env = {
            k: v
            for k, v in os.environ.items()
            if not any(k.upper().startswith(prefix) for prefix in _SECRET_ENV_PREFIXES)
        }
        safe_env["PYTHONPATH"] = str(sb)
        proc = await asyncio.to_thread(
            subprocess.run,
            cmd,
            capture_output=True,
            text=True,
            cwd=str(sb),
            timeout=timeout,
            env=safe_env,
        )
        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        return self._parse_report(
            report_path, elapsed_ms, proc.stdout + proc.stderr, proc.returncode
        )

    def _parse_report(
        self,
        report_path: Path,
        elapsed_ms: int,
        raw: str,
        returncode: int = 0,
    ) -> TestRunResult:
        if not report_path.exists():
            return TestRunResult(
                passed=False,
                test_count=0,
                tests_passed=0,
                tests_failed=0,
                coverage_pct=None,
                duration_ms=elapsed_ms,
                raw_output=raw[:2000] or "Missing pytest_report.json",
            )
        try:
            data = json.loads(report_path.read_text(encoding="utf-8"))
            summary = data.get("summary", {})
            passed = int(summary.get("passed", 0))
            failed = int(summary.get("failed", 0))
            total = int(summary.get("total", 0))
            failures = [
                {"nodeid": t["nodeid"], "message": t.get("call", {}).get("longrepr", "")}
                for t in data.get("tests", [])
                if t.get("outcome") == "failed"
            ]
            return TestRunResult(
                passed=(returncode == 0 and failed == 0),
                test_count=total,
                tests_passed=passed,
                tests_failed=failed,
                coverage_pct=None,
                duration_ms=elapsed_ms,
                failures=failures,
                raw_output=raw[:2000],
            )
        except Exception as e:
            logger.warning("TestRunner: could not parse report (fail-closed): %s", e)
            return TestRunResult(
                passed=False,
                test_count=0,
                tests_passed=0,
                tests_failed=0,
                coverage_pct=None,
                duration_ms=elapsed_ms,
                raw_output=raw[:2000],
            )

    @staticmethod
    def _apply_patch(sb_root: Path, patch: Any) -> bool:
        """Apply a patch strictly inside `sb_root` (with path-traversal protection)."""
        fp = patch.file_path if hasattr(patch, "file_path") else patch.get("file_path", "")
        if not fp:
            return False

        target = safe_join(sb_root, fp)
        target.parent.mkdir(parents=True, exist_ok=True)

        fixed = (
            getattr(patch, "fixed_content", None)
            if hasattr(patch, "fixed_content")
            else patch.get("fixed_content")
        )
        if fixed is not None:
            target.write_text(fixed, encoding="utf-8")
            return True

        diff = (
            getattr(patch, "unified_diff", None)
            if hasattr(patch, "unified_diff")
            else patch.get("unified_diff")
        )
        if not diff or not diff.strip():
            return False

        if not target.exists():
            target.touch()

        if shutil.which("git"):
            proc = subprocess.run(
                ["git", "apply", "-"],
                input=diff,
                capture_output=True,
                text=True,
                cwd=str(sb_root),
                timeout=10,
            )
            if proc.returncode == 0:
                return True

        if shutil.which("patch"):
            original_text = target.read_text(encoding="utf-8", errors="replace")
            proc = subprocess.run(
                ["patch", "-p1", "--output=-"],
                input=original_text + "\n" + diff,
                capture_output=True,
                text=True,
                timeout=10,
            )
            if proc.returncode == 0:
                target.write_text(proc.stdout, encoding="utf-8")
                return True

        return False
