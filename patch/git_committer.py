"""
DARA — Git Committer
=====================
Creates a feature branch, commits patched files from temp dir using strict
path containment and `--` argument separation, and pushes with explicit timeout.
"""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from patch.workspace_manager import safe_join

logger = logging.getLogger(__name__)


@dataclass
class CommitResult:
    success: bool
    branch: str | None
    commit_sha: str | None
    pushed: bool
    error: str | None = None


class GitCommitter:
    """Creates a git branch, copies patched files from temp dir, commits, pushes."""

    def __init__(self, repo_path: str = ".") -> None:
        self._repo = Path(repo_path).resolve()

    async def commit_and_push(
        self,
        fix_id: str,
        error_class: str,
        temp_dir: str,
        files_modified: list[str],
        fix_explanation: str,
        base_branch: str = "main",
    ) -> CommitResult:
        return await asyncio.to_thread(
            self._commit_and_push_sync,
            fix_id,
            error_class,
            temp_dir,
            files_modified,
            fix_explanation,
            base_branch,
        )

    def _commit_and_push_sync(
        self,
        fix_id: str,
        error_class: str,
        temp_dir: str,
        files_modified: list[str],
        fix_explanation: str,
        base_branch: str = "main",
    ) -> CommitResult:
        safe_cls = re.sub(r"[^a-z0-9\-]", "-", error_class.lower())[:32].strip("-") or "fix"
        branch = f"dara/fix-{safe_cls}-{fix_id[:8]}"

        if not self._git_available():
            return CommitResult(
                success=False,
                branch=None,
                commit_sha=None,
                pushed=False,
                error="git not available in PATH",
            )

        if not (self._repo / ".git").exists():
            return CommitResult(
                success=False,
                branch=None,
                commit_sha=None,
                pushed=False,
                error=f"Not a git repo: {self._repo}",
            )

        current: str | None = None
        try:
            current = self._git("rev-parse", "--abbrev-ref", "HEAD").strip()

            # Create branch from origin/<base_branch> or fallback to local HEAD
            try:
                self._git("checkout", "-b", branch, f"origin/{base_branch}")
            except RuntimeError:
                self._git("checkout", "-B", branch)

            self._copy_temp_to_repo(temp_dir, files_modified)

            for fp in files_modified:
                safe_join(self._repo, fp)
                self._git("add", "--", fp)

            diff_out = self._git("diff", "--cached", "--name-only")
            if not diff_out.strip():
                raise RuntimeError("No staged changes after patch copy — refusing empty commit")

            commit_msg = self._build_commit_message(
                fix_id, error_class, fix_explanation, files_modified
            )
            self._git("commit", "-m", commit_msg)
            sha = self._git("rev-parse", "HEAD").strip()

            push_result = subprocess.run(
                ["git", "push", "--set-upstream", "origin", branch],
                capture_output=True,
                text=True,
                cwd=str(self._repo),
                timeout=60,
            )
            pushed = push_result.returncode == 0
            if not pushed:
                logger.warning("GitCommitter: push failed: %s", push_result.stderr[:300])

            if current:
                self._git("checkout", current, check=False)

            logger.info("GitCommitter: committed sha=%s branch=%s pushed=%s", sha, branch, pushed)
            return CommitResult(success=True, branch=branch, commit_sha=sha, pushed=pushed)

        except Exception as exc:
            logger.error("GitCommitter: failed: %s", exc, exc_info=True)
            if current:
                try:
                    self._git("checkout", current, check=False)
                except Exception:
                    pass
            return CommitResult(
                success=False, branch=branch, commit_sha=None, pushed=False, error=str(exc)
            )

    def _copy_temp_to_repo(self, temp_dir: str, files: list[str]) -> None:
        tmp = Path(temp_dir).resolve()
        for rel_path in files:
            src = safe_join(tmp, rel_path)
            dst = safe_join(self._repo, rel_path)
            if src.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
            else:
                logger.warning("GitCommitter: patched file not found in temp: %s", rel_path)

    def _build_commit_message(
        self, fix_id: str, error_class: str, explanation: str, files: list[str]
    ) -> str:
        short_exp = explanation[:120] if explanation else "DARA auto-generated fix"
        files_str = ", ".join(Path(f).name for f in files[:3])
        if len(files) > 3:
            files_str += f" (+{len(files) - 3} more)"
        return (
            f"fix({error_class.lower()}): {short_exp}\n\n"
            f"Files: {files_str}\n"
            f"Fix-ID: {fix_id}\n"
            f"Source: DARA Autonomous Debugger\n"
            f"Co-authored-by: DARA-AI <dara@autonomous-debugger>"
        )

    def _git(self, *args: str, check: bool = True) -> str:
        result = subprocess.run(
            ["git", *args],
            capture_output=True,
            text=True,
            cwd=str(self._repo),
            timeout=60,
        )
        if check and result.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr[:300]}")
        return result.stdout

    def _git_available(self) -> bool:
        try:
            subprocess.run(["git", "--version"], capture_output=True, timeout=5)
            return True
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return False
