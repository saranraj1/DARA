from __future__ import annotations

import asyncio
import json
import logging
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from patch.workspace_manager import safe_join

logger = logging.getLogger(__name__)


@dataclass
class StaticAnalysisResult:
    passed: bool
    tool: str
    findings: list[dict] = field(default_factory=list)
    error_count: int = 0
    warning_count: int = 0
    duration_ms: int = 0
    raw_output: str = ""

    @property
    def summary(self) -> str:
        status = "PASS" if self.passed else "FAIL"
        return f"{self.tool}: {status} | errors={self.error_count} warnings={self.warning_count}"


class StaticAnalyzer:
    """
    Runs Ruff (fast Python linter) on patched code.
    Falls back to regex security scan if ruff is unavailable; fails closed on tool error.
    """

    SECURITY_PATTERNS = [
        ("eval(", "S307", "Use of eval() is a security risk"),
        ("exec(", "S102", "Use of exec() is a security risk"),
        ("__import__", "S108", "Dynamic import"),
        ("subprocess.call(", "S603", "Subprocess call with shell"),
        ("shell=True", "S602", "Subprocess with shell=True"),
        ("pickle.loads", "S301", "Pickle deserialization"),
        ("os.system(", "S605", "OS command execution"),
        ("sql =", "S608", "Possible SQL injection"),
        ("password =", "S105", "Hardcoded password"),
    ]

    async def analyze(
        self, file_path: str, patched_content: str, language: str = "python"
    ) -> StaticAnalysisResult:
        t0 = time.perf_counter()

        if file_path:
            try:
                safe_join(Path(".").resolve(), file_path)
            except ValueError:
                logger.warning("StaticAnalyzer: suspicious file_path rejected: %s", file_path)
                return StaticAnalysisResult(
                    passed=False,
                    tool="security_guard",
                    error_count=1,
                    raw_output="Path traversal rejected",
                )

        suffix = Path(file_path).suffix if file_path else ".py"
        if not suffix:
            suffix = ".py"

        with tempfile.NamedTemporaryFile(
            suffix=suffix,
            mode="w",
            encoding="utf-8",
            delete=False,
            prefix="dara_patch_",
        ) as f:
            f.write(patched_content)
            tmp_path = f.name

        try:
            lang_norm = (language or "python").strip().lower()
            is_python = lang_norm == "python" and suffix in (".py", ".pyi")
            if is_python and shutil.which("ruff"):
                result = await asyncio.to_thread(self._run_ruff, tmp_path)
            else:
                result = self._regex_scan(patched_content)
        except Exception as e:
            logger.warning("StaticAnalyzer error (fail-closed): %s", e)
            result = StaticAnalysisResult(
                passed=False, tool="error", error_count=1, raw_output=str(e)
            )
        finally:
            Path(tmp_path).unlink(missing_ok=True)

        result.duration_ms = int((time.perf_counter() - t0) * 1000)
        logger.debug("StaticAnalyzer: %s in %dms", result.summary, result.duration_ms)
        return result

    def _run_ruff(self, tmp_path: str) -> StaticAnalysisResult:
        proc = subprocess.run(
            ["ruff", "check", "--output-format=json", "--select=S,E9,F", tmp_path],
            capture_output=True,
            text=True,
            timeout=30,
        )
        findings: list[dict] = []
        errors, warnings = 0, 0
        try:
            raw = json.loads(proc.stdout) if proc.stdout.strip() else []
            for item in raw:
                code = item.get("code", "")
                severity = "error" if code.startswith(("E", "F")) else "warning"
                findings.append(
                    {
                        "code": code,
                        "message": item.get("message", ""),
                        "line": item.get("location", {}).get("row", 0),
                        "severity": severity,
                    }
                )
                if severity == "error":
                    errors += 1
                else:
                    warnings += 1
        except json.JSONDecodeError as exc:
            return StaticAnalysisResult(
                passed=False,
                tool="ruff",
                error_count=1,
                raw_output=f"Ruff JSON parse failed (rc={proc.returncode}): {exc}",
            )

        blocking = [f for f in findings if f["code"].startswith(("S", "E9"))]
        return StaticAnalysisResult(
            passed=len(blocking) == 0,
            tool="ruff",
            findings=findings,
            error_count=errors,
            warning_count=warnings,
            raw_output=proc.stdout,
        )

    def _regex_scan(self, content: str) -> StaticAnalysisResult:
        findings = []
        for line_no, line in enumerate(content.splitlines(), 1):
            for pattern, code, msg in self.SECURITY_PATTERNS:
                if pattern in line:
                    findings.append(
                        {"code": code, "message": msg, "line": line_no, "severity": "error"}
                    )
        return StaticAnalysisResult(
            passed=len(findings) == 0,
            tool="regex",
            findings=findings,
            error_count=len(findings),
            raw_output=f"Regex scan: {len(findings)} findings",
        )
