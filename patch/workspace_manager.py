"""
DARA — Managed Repository Workspace Manager
===========================================
Maintains bare Git mirrors for allowlisted service repositories and checks out
ephemeral detached worktrees at the exact failing commit_sha.

All file reads, AST chunking, diff application, and test runs happen inside
an isolated worktree with strict canonical path containment.
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from config.settings import get_settings

logger = logging.getLogger(__name__)

_SAFE_REPO_RE = re.compile(r"^[a-zA-Z0-9_.\-]+/[a-zA-Z0-9_.\-]+$")
_SAFE_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")


def safe_join(root: Path, rel_path: str) -> Path:
    """
    Resolve `rel_path` strictly inside `root`.
    Raises ValueError on absolute paths, NUL bytes, or `..` traversal escapes.
    """
    if not rel_path or "\x00" in rel_path:
        raise ValueError(f"Invalid relative path: {rel_path!r}")
    candidate = Path(rel_path)
    if candidate.is_absolute():
        raise ValueError(f"Absolute paths are not allowed: {rel_path!r}")
    root_resolved = root.resolve()
    target_resolved = (root_resolved / candidate).resolve()
    if not target_resolved.is_relative_to(root_resolved):
        raise ValueError(f"Path traversal rejected: {rel_path!r} escapes {root_resolved}")
    return target_resolved


class RepoWorkspaceManager:
    """
    Resolves service -> allowlisted GitHub repo and manages bare mirrors +
    ephemeral detached worktrees checked out at a target commit SHA.
    """

    def __init__(
        self,
        mirror_root: str | Path | None = None,
        fallback_local_repo: str | Path | None = None,
    ) -> None:
        settings = get_settings()
        self._mirror_root = Path(
            mirror_root or getattr(settings, "workspace_mirror_dir", "/var/lib/dara/repos")
        )
        self._fallback_local = Path(fallback_local_repo).resolve() if fallback_local_repo else None

    def resolve_repo_full_name(self, service_name: str, policy: dict | None = None) -> str:
        """
        Resolve and validate `<owner>/<repo>` from RepoPolicy or settings allowlist.
        """
        if policy and policy.get("repo_full_name"):
            repo = str(policy["repo_full_name"]).strip()
        else:
            settings = get_settings()
            known = settings.known_repos_map
            if service_name in known:
                repo = known[service_name].strip()
            else:
                org = re.sub(
                    r"[^a-zA-Z0-9_.\-]", "", getattr(settings, "github_org", "") or "your-org"
                )
                safe_svc = (
                    re.sub(r"[^a-zA-Z0-9_\-]", "", service_name or "")[:64] or "unknown-service"
                )
                repo = f"{org}/{safe_svc}"

        if not _SAFE_REPO_RE.match(repo) or ".." in repo:
            raise ValueError(f"Invalid or unsafe repository identifier: {repo!r}")
        return repo

    def _mirror_path(self, repo_full_name: str) -> Path:
        safe_name = repo_full_name.replace("/", "__") + ".git"
        return self._mirror_root / safe_name

    def _ensure_mirror(self, repo_full_name: str, token: str | None = None) -> Path:
        """Clone or fetch a bare mirror for `repo_full_name`."""
        mirror = self._mirror_path(repo_full_name)
        self._mirror_root.mkdir(parents=True, exist_ok=True)
        if token:
            remote_url = f"https://x-access-token:{token}@github.com/{repo_full_name}.git"
        else:
            remote_url = f"https://github.com/{repo_full_name}.git"

        if (mirror / "HEAD").exists():
            subprocess.run(
                ["git", "-C", str(mirror), "fetch", "--prune", "origin"],
                capture_output=True,
                text=True,
                timeout=90,
                check=False,
            )
            return mirror

        proc = subprocess.run(
            ["git", "clone", "--bare", remote_url, str(mirror)],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"Failed to clone bare mirror for {repo_full_name}: {proc.stderr[:300]}"
            )
        return mirror

    @contextmanager
    def checkout_worktree(
        self,
        repo_full_name: str | None = None,
        commit_sha: str | None = None,
        default_branch: str = "main",
        token: str | None = None,
    ) -> Iterator[Path]:
        """
        Yield an ephemeral isolated worktree checked out at `commit_sha` (or `default_branch`).
        Falls back to copying `fallback_local_repo` into a tempdir when configured for offline/local runs.
        """
        worktree_dir = Path(tempfile.mkdtemp(prefix="dara_wt_"))
        mirror: Path | None = None

        try:
            if repo_full_name and _SAFE_REPO_RE.match(repo_full_name) and not self._fallback_local:
                mirror = self._ensure_mirror(repo_full_name, token=token)
                ref = (
                    commit_sha
                    if (commit_sha and _SAFE_SHA_RE.match(commit_sha))
                    else default_branch
                )
                proc = subprocess.run(
                    [
                        "git",
                        "-C",
                        str(mirror),
                        "worktree",
                        "add",
                        "--detach",
                        str(worktree_dir),
                        ref,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                if proc.returncode != 0 and ref != default_branch:
                    proc = subprocess.run(
                        [
                            "git",
                            "-C",
                            str(mirror),
                            "worktree",
                            "add",
                            "--detach",
                            str(worktree_dir),
                            default_branch,
                        ],
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                if proc.returncode != 0:
                    raise RuntimeError(f"git worktree add failed: {proc.stderr[:300]}")
            elif self._fallback_local and self._fallback_local.exists():
                skip = {
                    ".git",
                    "__pycache__",
                    ".venv",
                    "node_modules",
                    ".mypy_cache",
                    "artisan-admin",
                }
                for item in self._fallback_local.iterdir():
                    if item.name in skip:
                        continue
                    dest = worktree_dir / item.name
                    if item.is_dir():
                        shutil.copytree(item, dest, ignore=shutil.ignore_patterns(*skip))
                    else:
                        shutil.copy2(item, dest)
            else:
                raise RuntimeError("No repository mirror or fallback_local_repo available")

            yield worktree_dir
        finally:
            if mirror is not None and (mirror / "HEAD").exists():
                subprocess.run(
                    ["git", "-C", str(mirror), "worktree", "remove", "--force", str(worktree_dir)],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
            shutil.rmtree(worktree_dir, ignore_errors=True)
