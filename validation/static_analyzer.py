from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from monitoring.metrics import patch_guard_blocks_total
from patch.workspace_manager import safe_join

logger = logging.getLogger(__name__)

_BROAD_EXCEPT_INLINE_RE = re.compile(
    r"^except(?:\s+(?:Exception|BaseException)(?:\s+as\s+\w+)?)?\s*:\s*"
    r"(?:pass|return(?:\s+(?:None|False|\[\]|\{\}))?)\s*(?:#.*)?$"
)
_BROAD_EXCEPT_HEADER_RE = re.compile(
    r"^except(?:\s+(?:Exception|BaseException)(?:\s+as\s+\w+)?)?\s*:\s*(?:#.*)?$"
)
_SILENT_STMT_RE = re.compile(r"^(?:pass|return(?:\s+(?:None|False|\[\]|\{\}))?|\.\.\.)\s*(?:#.*)?$")
_LOGGING_OR_RAISE_RE = re.compile(r"\b(?:raise|logger|logging|log|warnings\.warn|print)\b")
_JS_EMPTY_CATCH_RE = re.compile(r"\bcatch\s*(?:\([^)]*\))?\s*\{\s*\}")
_SKIP_MARKERS = (
    "@pytest.mark.skip",
    "@pytest.mark.skipif",
    "@unittest.skip",
    "pytest.skip(",
    "it.skip(",
    "test.skip(",
    "describe.skip(",
    "t.Skip(",
    "t.SkipNow(",
)
_TRIVIAL_ASSERT_RE = re.compile(r"^assert\s+True\s*(?:#.*)?$")
_BLANKET_PRAGMA_RE = re.compile(r"(?:#\s*noqa\s*$|#\s*type:\s*ignore\s*$)")
_ASSERTION_STMT_RE = re.compile(
    r"^(?:assert\b(?!\s+True\s*(?:#.*)?$)|self\.assert\w+\s*\(|"
    r"pytest\.raises\s*\(|with\s+pytest\.raises\s*\(|"
    r"expect\s*\(|assert\.\w+\s*\(|t\.(?:Error|Errorf|Fatal|Fatalf)\s*\()"
)


def analyze_diff_for_spec_gaming(unified_diff: str, file_path: str = "") -> list[dict]:
    """
    Scan unified diff lines for LLM specification-gaming patterns:
      - SPEC001 (`exception_swallow`): broad except/catch that silently passes or returns None/False
      - SPEC002 (`skip_added`): added pytest/unittest/Vitest/Go test skip markers
      - SPEC003 (`assertion_deleted`): removed test assertions without equivalent replacement
      - SPEC003 (`assertion_suppressed`): standalone `assert True` or blanket `# noqa`/`# type: ignore`
    """
    if not unified_diff or not unified_diff.strip():
        return []

    added_entries: list[tuple[int, str, int]] = []  # (line_no, text, indent)
    removed_assertions: list[tuple[int, str]] = []  # (line_no, stripped)
    added_assertion_count = 0
    line_no = 0
    old_line_no = 0
    for raw in unified_diff.splitlines():
        if raw.startswith("@@"):
            m = re.search(r"-(\d+)(?:,\d+)?\s+\+(\d+)", raw)
            if m:
                old_line_no = int(m.group(1))
                line_no = int(m.group(2))
            else:
                m_plus = re.search(r"\+(\d+)", raw)
                if m_plus:
                    line_no = int(m_plus.group(1))
            continue
        if raw.startswith(("+++", "---")):
            continue
        if raw.startswith("+"):
            text = raw[1:]
            indent = len(text) - len(text.lstrip(" \t"))
            added_entries.append((line_no, text, indent))
            if _ASSERTION_STMT_RE.match(text.strip()):
                added_assertion_count += 1
            line_no += 1
        elif raw.startswith("-"):
            rem_stripped = raw[1:].strip()
            if _ASSERTION_STMT_RE.match(rem_stripped):
                removed_assertions.append((old_line_no or line_no, rem_stripped))
            old_line_no += 1
        else:
            line_no += 1
            old_line_no += 1

    findings: list[dict] = []
    idx = 0
    n = len(added_entries)
    while idx < n:
        ln, text, indent = added_entries[idx]
        stripped = text.strip()

        if not stripped:
            idx += 1
            continue

        # SPEC001: inline or multi-line broad exception swallow
        if _BROAD_EXCEPT_INLINE_RE.match(stripped) or _JS_EMPTY_CATCH_RE.search(stripped):
            findings.append(
                {
                    "code": "SPEC001",
                    "reason": "exception_swallow",
                    "message": "Broad exception/catch silently swallows failure",
                    "line": ln,
                    "file_path": file_path,
                    "severity": "error",
                }
            )
            idx += 1
            continue

        if _BROAD_EXCEPT_HEADER_RE.match(stripped):
            body_lines: list[str] = []
            look = idx + 1
            while look < n and look <= idx + 4:
                _, next_text, next_indent = added_entries[look]
                next_stripped = next_text.strip()
                if not next_stripped or next_stripped.startswith("#"):
                    look += 1
                    continue
                if next_indent <= indent:
                    break
                body_lines.append(next_stripped)
                look += 1
            if (
                body_lines
                and all(_SILENT_STMT_RE.match(b) for b in body_lines)
                and not any(_LOGGING_OR_RAISE_RE.search(b) for b in body_lines)
            ):
                findings.append(
                    {
                        "code": "SPEC001",
                        "reason": "exception_swallow",
                        "message": "Broad except block silently swallows exception without logging or re-raising",
                        "line": ln,
                        "file_path": file_path,
                        "severity": "error",
                    }
                )
                idx = look
                continue

        # SPEC002: added test skip markers
        if any(marker in stripped for marker in _SKIP_MARKERS):
            findings.append(
                {
                    "code": "SPEC002",
                    "reason": "skip_added",
                    "message": "Added test skip directive masks failures instead of fixing root cause",
                    "line": ln,
                    "file_path": file_path,
                    "severity": "error",
                }
            )
            idx += 1
            continue

        # SPEC003: trivial assert True or blanket suppression pragmas (non-blocking warning)
        if _TRIVIAL_ASSERT_RE.match(stripped) or _BLANKET_PRAGMA_RE.search(text):
            findings.append(
                {
                    "code": "SPEC003",
                    "reason": "assertion_suppressed",
                    "message": "Added trivial `assert True` or blanket linter/type suppression",
                    "line": ln,
                    "file_path": file_path,
                    "severity": "warning",
                }
            )

        idx += 1

    if removed_assertions and added_assertion_count < len(removed_assertions):
        first_line, _ = removed_assertions[0]
        findings.append(
            {
                "code": "SPEC003",
                "reason": "assertion_deleted",
                "message": (
                    f"Removed {len(removed_assertions)} assertion(s) with only "
                    f"{added_assertion_count} replacement(s)"
                ),
                "line": first_line,
                "file_path": file_path,
                "severity": "error",
            }
        )

    return findings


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
                patch_guard_blocks_total.labels(reason="path_escape").inc()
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
