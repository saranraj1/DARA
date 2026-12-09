"""
DARA — Patch Applier (Temp-Dir Safe Mode)
==========================================
Applies unified diffs strictly to a copy of source files in a temp directory
with canonical path-containment validation (`safe_join`).
"""
from __future__ import annotations

import asyncio
import json as _json
import logging
import py_compile
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from monitoring import metrics
from patch.workspace_manager import safe_join

logger = logging.getLogger(__name__)


@dataclass
class PatchResult:
    success: bool
    temp_dir: Optional[str]
    files_modified: list[str]
    validation_passed: bool
    ruff_errors: list[dict]
    error: Optional[str] = None
    original_backup: Optional[str] = None


class PatchApplier:
    """Applies unified diffs to a temporary directory with strict path safety."""

    def __init__(self, repo_path: str = ".") -> None:
        self._repo = Path(repo_path).resolve()

    async def apply(self, patches: list, repo_path: str | None = None) -> PatchResult:
        repo = Path(repo_path).resolve() if repo_path else self._repo
        t0 = time.perf_counter()

        if not patches:
            metrics.patch_apply_total.labels(outcome="apply_failed").inc()
            return PatchResult(
                success=False,
                temp_dir=None,
                files_modified=[],
                validation_passed=False,
                ruff_errors=[],
                error="No patches provided",
            )

        full_diff, files_in_diff = self._preflight(patches)
        if not full_diff:
            metrics.patch_apply_total.labels(outcome="apply_failed").inc()
            return PatchResult(
                success=False,
                temp_dir=None,
                files_modified=[],
                validation_passed=False,
                ruff_errors=[],
                error="All patches have empty diffs",
            )

        temp_dir, backup_dir = await asyncio.to_thread(self._copy_to_temp, repo, files_in_diff)
        if temp_dir is None:
            metrics.patch_apply_total.labels(outcome="apply_failed").inc()
            return PatchResult(
                success=False,
                temp_dir=None,
                files_modified=[],
                validation_passed=False,
                ruff_errors=[],
                error="Failed to create temp directory or rejected unsafe path",
            )

        try:
            ok, apply_error = await asyncio.to_thread(self._apply_diff, temp_dir, full_diff)
            if not ok:
                metrics.patch_apply_total.labels(outcome="apply_failed").inc()
                self._cleanup(temp_dir)
                self._cleanup(backup_dir)
                return PatchResult(
                    success=False,
                    temp_dir=None,
                    files_modified=[],
                    validation_passed=False,
                    ruff_errors=[],
                    error=apply_error,
                    original_backup=None,
                )

            val_passed, ruff_errors = await asyncio.to_thread(
                self._validate, temp_dir, files_in_diff
            )
            metrics.patch_apply_duration.observe(time.perf_counter() - t0)

            if val_passed:
                metrics.patch_apply_total.labels(outcome="success").inc()
            else:
                metrics.patch_apply_total.labels(outcome="validation_failed").inc()

            logger.info(
                "PatchApplier: applied %d files to %s validation=%s",
                len(files_in_diff),
                temp_dir,
                val_passed,
            )
            return PatchResult(
                success=True,
                temp_dir=str(temp_dir),
                files_modified=files_in_diff,
                validation_passed=val_passed,
                ruff_errors=ruff_errors,
                original_backup=str(backup_dir),
            )

        except Exception as exc:
            logger.error("PatchApplier: unexpected error: %s", exc, exc_info=True)
            metrics.patch_apply_total.labels(outcome="apply_failed").inc()
            self._cleanup(temp_dir)
            self._cleanup(backup_dir)
            return PatchResult(
                success=False,
                temp_dir=None,
                files_modified=[],
                validation_passed=False,
                ruff_errors=[],
                error=str(exc),
                original_backup=None,
            )

    def _preflight(self, patches: list) -> tuple[str, list[str]]:
        diffs: list[str] = []
        files: list[str] = []

        for p in patches:
            diff_text = getattr(p, "unified_diff", "") or ""
            if not diff_text.strip():
                continue
            diffs.append(diff_text)

            for m in re.finditer(r"^\+\+\+ b/(.+)$", diff_text, re.MULTILINE):
                fp = m.group(1).strip()
                if fp not in files:
                    files.append(fp)

        if not files:
            for p in patches:
                fp = getattr(p, "file_path", "") or ""
                if fp and fp not in files:
                    files.append(fp)

        return "\n".join(diffs), files

    def _copy_to_temp(self, repo: Path, files: list[str]) -> tuple[Path | None, Path | None]:
        tmp: Path | None = None
        backup: Path | None = None
        try:
            tmp = Path(tempfile.mkdtemp(prefix="dara_patch_")).resolve()
            backup = Path(tempfile.mkdtemp(prefix="dara_backup_")).resolve()

            for rel_path in files:
                src = safe_join(repo, rel_path)
                dst = safe_join(tmp, rel_path)
                bak = safe_join(backup, rel_path)
                dst.parent.mkdir(parents=True, exist_ok=True)
                bak.parent.mkdir(parents=True, exist_ok=True)

                if src.exists():
                    shutil.copy2(src, dst)
                    shutil.copy2(src, bak)
                else:
                    dst.touch()
                    logger.debug("PatchApplier: %s not in repo, creating empty", rel_path)

            return tmp, backup
        except Exception as e:
            logger.error("PatchApplier: temp copy failed: %s", e)
            self._cleanup(tmp)
            self._cleanup(backup)
            return None, None

    def _apply_diff(self, temp_dir: Path, diff: str) -> tuple[bool, str]:
        """Apply unified diff strictly via `git apply` or `python-patch` (no EOF append fallback)."""
        diff_file = temp_dir / "_dara.patch"
        diff_file.write_text(diff, encoding="utf-8")

        try:
            if shutil.which("git"):
                check = subprocess.run(
                    ["git", "apply", "--check", str(diff_file)],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    cwd=str(temp_dir),
                )
                if check.returncode == 0:
                    proc = subprocess.run(
                        ["git", "apply", "--whitespace=fix", str(diff_file)],
                        capture_output=True,
                        text=True,
                        timeout=30,
                        cwd=str(temp_dir),
                    )
                    if proc.returncode == 0:
                        return True, ""
                    return False, f"git apply failed: {proc.stderr[:500]}"
                git_err = check.stderr[:500]
            else:
                git_err = "git unavailable"

            try:
                import patch as patch_lib  # type: ignore[import]

                pset = patch_lib.fromstring(diff.encode())
                if not pset:
                    return False, f"Diff apply failed ({git_err}) and patch_lib parse failed"
                ok = pset.apply(root=str(temp_dir))
                return bool(ok), "" if ok else f"patch_lib apply failed ({git_err})"
            except ImportError:
                return False, f"Patch apply failed cleanly ({git_err})"
        finally:
            diff_file.unlink(missing_ok=True)

    def _validate(self, temp_dir: Path, files: list[str]) -> tuple[bool, list[dict]]:
        all_passed = True
        all_findings: list[dict] = []

        py_files = [safe_join(temp_dir, f) for f in files if f.endswith(".py")]
        if not py_files:
            return True, []

        if shutil.which("ruff"):
            try:
                proc = subprocess.run(
                    ["ruff", "check", "--output-format=json", "--select=S,E9,F", "--exit-zero"]
                    + [str(fp) for fp in py_files if fp.exists()],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                findings = _json.loads(proc.stdout) if proc.stdout.strip() else []
                blocking = [f for f in findings if f.get("code", "").startswith(("E9", "S"))]
                all_findings.extend(findings)
                if blocking:
                    all_passed = False
                    logger.warning("PatchApplier: ruff blocking issues: %d", len(blocking))
            except Exception as e:
                logger.warning("PatchApplier: ruff error (fail-closed): %s", e)
                all_passed = False
                all_findings.append({"code": "E998", "message": f"ruff failed: {e}"})

        for fp in py_files:
            if not fp.exists():
                continue
            try:
                py_compile.compile(str(fp), doraise=True)
            except py_compile.PyCompileError as e:
                all_passed = False
                all_findings.append({"code": "E999", "message": str(e), "file": str(fp)})
                logger.warning("PatchApplier: syntax error in %s: %s", fp.name, e)

        return all_passed, all_findings

    def _cleanup(self, temp_dir: Path | None) -> None:
        if temp_dir and temp_dir.exists():
            try:
                shutil.rmtree(temp_dir)
            except Exception as e:
                logger.warning("PatchApplier: cleanup failed: %s", e)

    def get_patched_content(self, result: PatchResult, file_path: str) -> str | None:
        if not result.success or not result.temp_dir:
            return None
        patched = safe_join(Path(result.temp_dir), file_path)
        if patched.exists():
            return patched.read_text(encoding="utf-8")
        return None
