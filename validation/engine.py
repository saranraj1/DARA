"""
validation/engine.py
====================
Orchestrates all validation steps for a generated fix:
  1. Static analysis   — Ruff security/lint across all patched files
  2. Sandbox loop      — Fail-closed Docker-isolated pytest run (with optional Fail-to-Pass)
  3. Post-healing gate — Re-runs StaticAnalyzer on any sandbox-refined final_fix
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field

from api.models.agent_schemas import Fix
from monitoring.metrics import patch_guard_blocks_total
from validation.sandbox_runner import SandboxResult, SandboxRunner
from validation.static_analyzer import (
    StaticAnalysisResult,
    StaticAnalyzer,
    analyze_diff_for_spec_gaming,
)
from validation.test_runner import TestRunResult

logger = logging.getLogger(__name__)


@dataclass
class ValidationReport:
    fix_id: str
    passed: bool
    static_analysis: StaticAnalysisResult | None = None
    test_results: TestRunResult | None = None
    total_duration_ms: int = 0
    blocking_issues: list[str] = field(default_factory=list)

    sandbox_passed: bool = True
    sandbox_iterations: int = 0
    sandbox_failure_log: str = ""
    sandbox_used_docker: bool = False
    repro_verified: bool = False
    final_fix: Fix | None = None

    def as_dict(self) -> dict:
        return {
            "fix_id": self.fix_id,
            "passed": self.passed,
            "blocking_issues": self.blocking_issues,
            "total_duration_ms": self.total_duration_ms,
            "static": {
                "passed": self.static_analysis.passed if self.static_analysis else True,
                "tool": self.static_analysis.tool if self.static_analysis else "none",
                "error_count": self.static_analysis.error_count if self.static_analysis else 0,
                "findings": (self.static_analysis.findings if self.static_analysis else [])[:10],
            },
            "tests": {
                "passed": self.test_results.passed if self.test_results else False,
                "total": self.test_results.test_count if self.test_results else 0,
                "passed_count": self.test_results.tests_passed if self.test_results else 0,
                "failed_count": self.test_results.tests_failed if self.test_results else 0,
                "failures": (self.test_results.failures if self.test_results else [])[:3],
            },
            "sandbox": {
                "passed": self.sandbox_passed,
                "iterations": self.sandbox_iterations,
                "used_docker": self.sandbox_used_docker,
                "repro_verified": self.repro_verified,
                "failure_log": self.sandbox_failure_log[:500] if self.sandbox_failure_log else "",
            },
        }


class ValidationEngine:
    """Orchestrates static analysis and Docker sandbox validation."""

    def __init__(self, repo_path: str = ".") -> None:
        self._static = StaticAnalyzer()
        self._sandbox = SandboxRunner(repo_path=repo_path)
        self._debugger = None
        self._fixer = None

    def wire_agents(self, debugger, fixer) -> None:
        """Called by Orchestrator to inject agents for the sandbox iteration loop."""
        self._debugger = debugger
        self._fixer = fixer

    async def _run_static_for_fix(
        self, fix: Fix, report: ValidationReport, language: str = "python"
    ) -> None:
        """Aggregate static analysis across all patches in `fix`."""
        from config.settings import get_settings

        sec_enabled = get_settings().enable_security_validation
        block_prefixes = ("S", "E9") if sec_enabled else ("E9",)

        all_findings: list[dict] = []
        total_errors = 0
        total_warnings = 0
        sa_results: list[StaticAnalysisResult] = []
        all_passed = True

        for patch in fix.patches:
            if not patch.unified_diff:
                continue
            spec_findings = analyze_diff_for_spec_gaming(
                patch.unified_diff, file_path=patch.file_path
            )
            for sf in spec_findings:
                all_findings.append(sf)
                if sf.get("severity") == "error":
                    total_errors += 1
                    all_passed = False
                    patch_guard_blocks_total.labels(reason=sf.get("reason", "spec_gaming")).inc()
                    report.blocking_issues.append(
                        f"[{sf['code']}] {sf['message']} ({patch.file_path}:{sf['line']})"
                    )
                else:
                    total_warnings += 1

            patched_content = self._extract_patched_content(patch.unified_diff)
            if not patched_content:
                continue
            sa = await (
                self._static.analyze(patch.file_path, patched_content)
                if language == "python"
                else self._static.analyze(patch.file_path, patched_content, language=language)
            )
            sa_results.append(sa)
            all_findings.extend(sa.findings)
            total_errors += sa.error_count
            total_warnings += sa.warning_count
            if not sa.passed:
                all_passed = False
                blocking = [f for f in sa.findings if f.get("code", "").startswith(block_prefixes)]
                if blocking:
                    report.blocking_issues.extend(
                        [f"[{f['code']}] {f['message']} (line {f['line']})" for f in blocking]
                    )
                elif sa.raw_output:
                    report.blocking_issues.append(sa.raw_output[:200])

        has_spec_findings = any(f.get("code", "").startswith("SPEC") for f in all_findings)
        if len(sa_results) == 1 and not has_spec_findings:
            report.static_analysis = sa_results[0]
        elif len(sa_results) == 1:
            report.static_analysis = StaticAnalysisResult(
                passed=all_passed and sa_results[0].passed,
                tool=sa_results[0].tool,
                findings=all_findings,
                error_count=total_errors,
                warning_count=total_warnings,
                duration_ms=sa_results[0].duration_ms,
                raw_output=sa_results[0].raw_output,
            )
        elif len(sa_results) > 1 or all_findings:
            tools = sorted(
                {s.tool for s in sa_results} | ({"spec_guard"} if all_findings else set())
            )
            report.static_analysis = StaticAnalysisResult(
                passed=all_passed,
                tool=",".join(tools),
                findings=all_findings,
                error_count=total_errors,
                warning_count=total_warnings,
            )

    async def validate(
        self,
        fix: Fix,
        fix_id: str,
        bundle=None,
        error: dict | None = None,
        repro_test_code: str | None = None,
        language: str = "python",
        test_command: str | None = None,
        max_iterations: int | None = None,
    ) -> ValidationReport:
        t0 = time.perf_counter()
        report = ValidationReport(fix_id=fix_id, passed=True)
        report.final_fix = fix

        if not fix.patches:
            logger.info("ValidationEngine: no patches, skipping validation")
            return report

        # Step 1: Static analysis on initial patches (Python Ruff/Bandit or regex security scan)
        await self._run_static_for_fix(fix, report, language=language)

        # Step 2: Sandbox loop
        sandbox_result: SandboxResult = await self._sandbox.run(
            fix=fix,
            debugger=self._debugger,
            fixer=self._fixer,
            bundle=bundle,
            error=error,
            repro_test_code=repro_test_code,
            language=language,
            test_command=test_command,
            max_iterations=max_iterations,
        )

        report.sandbox_passed = sandbox_result.passed
        report.sandbox_iterations = sandbox_result.iterations
        report.sandbox_failure_log = sandbox_result.failure_log
        report.sandbox_used_docker = sandbox_result.used_docker
        report.repro_verified = bool(getattr(sandbox_result, "repro_verified", False))

        # Step 3: If sandbox self-healed to a new fix, re-run static analysis on the final fix
        if sandbox_result.final_fix is not None and sandbox_result.final_fix is not fix:
            report.final_fix = sandbox_result.final_fix
            report.blocking_issues.clear()
            await self._run_static_for_fix(sandbox_result.final_fix, report, language=language)
        elif sandbox_result.final_fix is not None:
            report.final_fix = sandbox_result.final_fix

        if sandbox_result.test_result:
            report.test_results = sandbox_result.test_result

        if not sandbox_result.passed:
            report.blocking_issues.append(
                f"Sandbox failed after {sandbox_result.iterations} iteration(s): "
                f"{sandbox_result.failure_log[:200]}"
            )
            logger.warning(
                "ValidationEngine: sandbox BLOCKED fix=%s after %d iteration(s)",
                fix_id,
                sandbox_result.iterations,
            )

        report.passed = len(report.blocking_issues) == 0
        report.total_duration_ms = int((time.perf_counter() - t0) * 1000)
        logger.info(
            "ValidationEngine: fix=%s passed=%s sandbox_passed=%s repro=%s "
            "sandbox_iter=%d issues=%d duration=%dms",
            fix_id,
            report.passed,
            report.sandbox_passed,
            report.repro_verified,
            report.sandbox_iterations,
            len(report.blocking_issues),
            report.total_duration_ms,
        )
        return report

    @staticmethod
    def _extract_patched_content(unified_diff: str) -> str:
        """Reconstruct patched snippet from a unified diff."""
        lines: list[str] = []
        for line in unified_diff.splitlines():
            if line.startswith(("---", "+++", "@@")):
                continue
            if line.startswith("-"):
                continue
            lines.append(line[1:] if line.startswith("+") else line)
        return "\n".join(lines)
