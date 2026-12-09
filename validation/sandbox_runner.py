"""
validation/sandbox_runner.py
============================
Ephemeral fail-closed Docker sandbox for fix verification.

Runs tests inside an isolated container (`network_mode="none"`, `cap_drop=["ALL"]`,
`no-new-privileges`, sanitized environment, memory/CPU/PID caps) against a temp
worktree copy of the repo. Never falls back to executing untrusted patches on the host.
"""
from __future__ import annotations

import asyncio
import json
import logging
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from api.models.agent_schemas import Fix, RootCauseResult
from config.settings import get_settings
from patch.workspace_manager import safe_join
from validation.test_runner import TestRunResult

logger = logging.getLogger(__name__)

MAX_ITERATIONS = 3
CONTAINER_WORKDIR = "/app"
PYTEST_CMD = [
    "python",
    "-m",
    "pytest",
    "tests/",
    "-x",
    "--tb=short",
    "--json-report",
    "--json-report-file=/app/pytest_report.json",
    "--timeout=30",
    "-q",
]


@dataclass
class SandboxResult:
    passed: bool
    failure_log: str = ""
    iterations: int = 1
    used_docker: bool = False
    final_fix: Fix | None = None
    test_result: TestRunResult | None = None
    repro_verified: bool = False


class SandboxRunner:
    """
    Fail-closed ephemeral Docker sandbox.
    If Docker is unavailable or container execution fails, returns `passed=False`
    with `sandbox_unavailable` so the caller escalates to human review.
    """

    def __init__(self, repo_path: str = ".") -> None:
        self.repo_path = Path(repo_path).resolve()
        self._docker_available: bool | None = None

    async def run(
        self,
        fix: Fix,
        debugger=None,
        fixer=None,
        bundle=None,
        error: dict | None = None,
        repro_test_code: str | None = None,
    ) -> SandboxResult:
        """
        Run the sandbox loop. If `repro_test_code` is supplied, first confirms
        the test fails on the unpatched repo and then passes after patching (Fail-to-Pass).
        """
        error = error or {}
        current_fix = fix
        last_failure = ""
        settings = get_settings()
        max_iter = MAX_ITERATIONS if settings.enable_self_healing else 1
        actual_iterations = 0

        if not await self._docker_ok():
            return SandboxResult(
                passed=False,
                failure_log="sandbox_unavailable: Docker daemon is not reachable",
                iterations=0,
                used_docker=False,
                final_fix=current_fix,
                repro_verified=False,
            )

        for iteration in range(1, max_iter + 1):
            actual_iterations = iteration
            logger.info("SandboxRunner: iteration %d/%d", iteration, max_iter)

            result = await self._run_in_docker(current_fix, repro_test_code=repro_test_code)
            result.iterations = iteration

            if result.passed:
                result.final_fix = current_fix
                logger.info("SandboxRunner: PASSED on iteration %d", iteration)
                return result

            last_failure = result.failure_log
            logger.warning(
                "SandboxRunner: iteration %d FAILED. log=%s",
                iteration,
                last_failure[:300],
            )

            if not (debugger and fixer and bundle) or iteration == max_iter:
                break

            logger.info("SandboxRunner: triggering internal DebuggerAgent->FixerAgent cycle")
            try:
                refined_rc = await self._analyze_failure(
                    debugger, bundle, error, last_failure, current_fix
                )
                current_fix = await fixer.generate(refined_rc, bundle, error)
            except Exception as exc:
                logger.error("SandboxRunner: internal iteration failed: %s", exc, exc_info=True)
                break

        return SandboxResult(
            passed=False,
            failure_log=last_failure,
            iterations=actual_iterations,
            used_docker=True,
            final_fix=current_fix,
            repro_verified=False,
        )

    async def _run_in_docker(
        self, fix: Fix, repro_test_code: str | None = None
    ) -> SandboxResult:
        """Spin up an isolated container, verify Fail-to-Pass if requested, and run pytest."""
        t0 = time.perf_counter()
        sandbox_dir = tempfile.mkdtemp(prefix="dara_docker_sandbox_")
        try:
            # Optional Fail-to-Pass pre-patch check
            repro_pre_failed = False
            if repro_test_code:
                await asyncio.to_thread(
                    self._prepare_sandbox, sandbox_dir, None, repro_test_code
                )
                pre_res = await asyncio.to_thread(
                    self._exec_docker,
                    sandbox_dir,
                    ["python", "-m", "pytest", "_dara_repro_test.py", "-q", "--timeout=30"],
                )
                if pre_res.passed:
                    return SandboxResult(
                        passed=False,
                        failure_log="Fail-to-Pass aborted: reproduction test already passed before patch",
                        used_docker=True,
                        repro_verified=False,
                    )
                repro_pre_failed = True
                shutil.rmtree(sandbox_dir, ignore_errors=True)
                sandbox_dir = tempfile.mkdtemp(prefix="dara_docker_sandbox_")

            await asyncio.to_thread(
                self._prepare_sandbox, sandbox_dir, fix, repro_test_code
            )
            cmd = list(PYTEST_CMD)
            if repro_test_code:
                cmd = [
                    "python",
                    "-m",
                    "pytest",
                    "_dara_repro_test.py",
                    "tests/",
                    "-x",
                    "--tb=short",
                    "--json-report",
                    "--json-report-file=/app/pytest_report.json",
                    "--timeout=30",
                    "-q",
                ]
            result = await asyncio.to_thread(self._exec_docker, sandbox_dir, cmd)
            result.used_docker = True
            if repro_test_code and repro_pre_failed and result.passed:
                result.repro_verified = True
            logger.info(
                "SandboxRunner[docker]: passed=%s repro=%s duration=%.1fs",
                result.passed,
                result.repro_verified,
                time.perf_counter() - t0,
            )
            return result
        except Exception as exc:
            logger.error("SandboxRunner[docker]: error (fail-closed): %s", exc, exc_info=True)
            return SandboxResult(
                passed=False,
                failure_log=f"sandbox_execution_error: {exc}",
                used_docker=False,
                repro_verified=False,
            )
        finally:
            shutil.rmtree(sandbox_dir, ignore_errors=True)

    def _exec_docker(self, sandbox_dir: str, cmd: list[str] | None = None) -> SandboxResult:
        """Synchronous isolated Docker run (called via asyncio.to_thread)."""
        try:
            from testcontainers.core.container import DockerContainer  # type: ignore[import]
        except ImportError as exc:
            raise RuntimeError("testcontainers not installed") from exc

        settings = get_settings()
        docker_image = getattr(settings, "sandbox_image", "dara-sandbox:latest")
        timeout_sec = getattr(settings, "sandbox_timeout_seconds", 120)
        report_path = Path(sandbox_dir) / "pytest_report.json"

        container = (
            DockerContainer(docker_image)
            .with_volume_mapping(sandbox_dir, CONTAINER_WORKDIR, "rw")
            .with_env("PYTHONPATH", CONTAINER_WORKDIR)
            .with_env("PYTHONDONTWRITEBYTECODE", "1")
            .with_command(" ".join(cmd or PYTEST_CMD))
            .with_kwargs(network_mode="none")
            .with_kwargs(mem_limit="512m", nano_cpus=500_000_000, pids_limit=128)
            .with_kwargs(cap_drop=["ALL"])
            .with_kwargs(security_opt=["no-new-privileges:true"])
        )

        container.start()
        try:
            wrapped = container.get_wrapped_container()
            exit_info = wrapped.wait(timeout=timeout_sec)
            exit_code = int(exit_info.get("StatusCode", 1))
            raw_logs = container.get_logs()
            stdout = raw_logs[0].decode("utf-8", errors="replace") if raw_logs[0] else ""
            stderr = raw_logs[1].decode("utf-8", errors="replace") if raw_logs[1] else ""
            full_log = (stdout + stderr)[:4000]
        finally:
            try:
                container.stop()
            except Exception:
                pass

        return self._parse_report(report_path, full_log, exit_code=exit_code)

    def _prepare_sandbox(
        self,
        sandbox_dir: str,
        fix: Fix | None,
        repro_test_code: str | None = None,
    ) -> None:
        """Copy repo into sandbox_dir with strict path containment and apply patches."""
        sb = Path(sandbox_dir).resolve()
        skip = {
            ".git",
            "__pycache__",
            ".venv",
            "node_modules",
            ".mypy_cache",
            "admin_ui",
            "artisan-admin",
        }
        for item in self.repo_path.iterdir():
            if item.name in skip:
                continue
            dest = sb / item.name
            if item.is_dir():
                shutil.copytree(item, dest, ignore=shutil.ignore_patterns(*skip))
            else:
                shutil.copy2(item, dest)

        if repro_test_code:
            (sb / "_dara_repro_test.py").write_text(repro_test_code, encoding="utf-8")

        if fix is None:
            return

        for patch in fix.patches:
            if not patch.unified_diff or not patch.unified_diff.strip():
                continue
            target = safe_join(sb, patch.file_path)
            if not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                target.touch()

            applied = self._apply_diff_in_dir(sb, target, patch.unified_diff)
            if not applied:
                raise RuntimeError(f"Failed to cleanly apply patch to {patch.file_path}")

    @staticmethod
    def _apply_diff_in_dir(sb_root: Path, target: Path, unified_diff: str) -> bool:
        """Apply a unified diff strictly via git apply or patch CLI (never append-to-EOF)."""
        if shutil.which("git"):
            proc = subprocess.run(
                ["git", "apply", "--check", "-"],
                input=unified_diff,
                capture_output=True,
                text=True,
                cwd=str(sb_root),
                timeout=10,
            )
            if proc.returncode == 0:
                proc2 = subprocess.run(
                    ["git", "apply", "-"],
                    input=unified_diff,
                    capture_output=True,
                    text=True,
                    cwd=str(sb_root),
                    timeout=10,
                )
                return proc2.returncode == 0

        if shutil.which("patch"):
            original = target.read_text(encoding="utf-8", errors="replace")
            proc = subprocess.run(
                ["patch", "-p1", "--output=-"],
                input=original + "\n" + unified_diff,
                capture_output=True,
                text=True,
                timeout=10,
            )
            if proc.returncode == 0:
                target.write_text(proc.stdout, encoding="utf-8")
                return True
        return False

    def _parse_report(
        self, report_path: Path, raw_log: str, exit_code: int = 0
    ) -> SandboxResult:
        if not report_path.exists():
            # Fail closed when no JSON report was generated
            return SandboxResult(
                passed=False,
                failure_log=raw_log[:2000] or f"Missing pytest_report.json (exit={exit_code})",
            )
        try:
            data = json.loads(report_path.read_text(encoding="utf-8"))
            summary = data.get("summary", {})
            passed_cnt = int(summary.get("passed", 0))
            failed_cnt = int(summary.get("failed", 0))
            total_cnt = int(summary.get("total", 0))
            failures = [
                {
                    "nodeid": t["nodeid"],
                    "message": str(t.get("call", {}).get("longrepr", ""))[:300],
                }
                for t in data.get("tests", [])
                if t.get("outcome") == "failed"
            ]
            failure_text = "\n".join(
                f"{f['nodeid']}: {f['message']}" for f in failures
            )[:3000]
            tr = TestRunResult(
                passed=(exit_code == 0 and failed_cnt == 0),
                test_count=total_cnt,
                tests_passed=passed_cnt,
                tests_failed=failed_cnt,
                coverage_pct=None,
                duration_ms=0,
                failures=failures,
                raw_output=raw_log[:2000],
            )
            return SandboxResult(
                passed=(exit_code == 0 and failed_cnt == 0),
                failure_log=failure_text or (raw_log[:1000] if exit_code != 0 else ""),
                test_result=tr,
            )
        except Exception as exc:
            logger.warning("SandboxRunner: could not parse report (fail-closed): %s", exc)
            return SandboxResult(
                passed=False,
                failure_log=f"Corrupt pytest_report.json: {exc}",
            )

    async def _docker_ok(self) -> bool:
        """Check if Docker daemon is reachable."""
        if self._docker_available is not None:
            return self._docker_available
        try:
            proc = await asyncio.create_subprocess_exec(
                "docker",
                "info",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(proc.wait(), timeout=5)
            self._docker_available = proc.returncode == 0
        except Exception:
            self._docker_available = False
        logger.info("SandboxRunner: docker_available=%s", self._docker_available)
        return self._docker_available

    async def _analyze_failure(
        self,
        debugger,
        bundle,
        error: dict,
        failure_log: str,
        current_fix: Fix,
    ) -> RootCauseResult:
        augmented_error = {
            **error,
            "message": f"[SANDBOX FAILURE] {failure_log[:500]}",
            "stack_trace": failure_log[:2000],
            "error_class": error.get("error_class", "test_failure"),
        }
        return await debugger.analyze(bundle, augmented_error)
