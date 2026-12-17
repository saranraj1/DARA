from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from config.settings import get_settings

logger = logging.getLogger(__name__)

_SAFE_REPO_RE = re.compile(r"^[a-zA-Z0-9_.\-]+/[a-zA-Z0-9_.\-]+$")


def _sanitize_segment(raw: str, max_len: int = 32) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_\-]", "-", (raw or "").lower()).strip("-")
    return cleaned[:max_len] or "fix"


def _validate_rel_path(fp: str) -> str:
    clean = (fp or "").replace("\\", "/").lstrip("/")
    if not clean or ".." in clean.split("/") or any(c in clean for c in ("?", "#", "\x00")):
        raise ValueError(f"Unsafe patch file_path rejected: {fp!r}")
    return clean


def split_unified_diff_by_file(diff_text: str) -> list[dict]:
    """Split a single- or multi-file unified diff into per-file patch dictionaries."""
    if not diff_text or not diff_text.strip():
        return []

    chunks: list[list[str]] = []
    current: list[str] = []
    for line in diff_text.splitlines():
        if line == "---" and current:
            chunks.append(current)
            current = []
            continue
        if line.startswith("--- ") and any(ln.startswith("+++ ") for ln in current):
            chunks.append(current)
            current = [line]
            continue
        current.append(line)
    if current:
        chunks.append(current)

    parsed: list[dict] = []
    for chunk in chunks:
        cleaned = [ln for ln in chunk if ln.strip() or len(chunk) > 1]
        if not cleaned:
            continue
        file_path = ""
        for ln in cleaned:
            if ln.startswith("+++ "):
                candidate = ln[4:].strip().split("\t")[0]
                if candidate.startswith(("b/", "a/")):
                    candidate = candidate[2:]
                if candidate and candidate != "/dev/null":
                    file_path = candidate
                    break
        if not file_path:
            for ln in cleaned:
                if ln.startswith("--- "):
                    candidate = ln[4:].strip().split("\t")[0]
                    if candidate.startswith(("a/", "b/")):
                        candidate = candidate[2:]
                    if candidate and candidate != "/dev/null":
                        file_path = candidate
                        break
        lines_changed = sum(
            1
            for ln in cleaned
            if (ln.startswith("+") and not ln.startswith("+++ "))
            or (ln.startswith("-") and not ln.startswith("--- "))
        )
        raw_chunk = "\n".join(cleaned)
        if not raw_chunk.endswith("\n"):
            raw_chunk += "\n"
        parsed.append(
            {
                "file_path": file_path,
                "unified_diff": raw_chunk,
                "lines_changed": max(1, lines_changed),
            }
        )
    return parsed


def _regression_test_path(fix_id: str, language: str = "python") -> str:
    """Return deterministic regression test path inside the target repository."""
    short = _sanitize_segment(fix_id[:8], 8)
    lang = (language or "python").strip().lower()
    if lang in ("node", "javascript", "js", "typescript", "ts"):
        return f"tests/regressions/dara_{short}.test.mjs"
    if lang in ("go", "golang"):
        return f"regressions/dara_{short}_test.go"
    return f"tests/regressions/test_dara_{short}.py"


def _compute_diff_sha256(patches: list[dict]) -> str:
    """Compute canonical SHA-256 digest across unified diffs or fixed payloads."""
    h = hashlib.sha256()
    for p in patches:
        h.update((p.get("file_path") or "").encode("utf-8"))
        h.update(b"\n")
        h.update((p.get("unified_diff") or p.get("fixed_content") or "").encode("utf-8"))
        h.update(b"\n---\n")
    return h.hexdigest()


def build_verification_dossier(
    *,
    patches: list[dict],
    verification_summary: dict | None,
    base_sha: str = "",
    draft: bool = True,
    attached_repro_path: str | None = None,
) -> str:
    """Render Proof-Carrying Verification Dossier markdown shared by PRs and Lite CLI."""
    if not verification_summary:
        return ""
    summary_sha = verification_summary.get("commit_sha") or base_sha
    diff_sha = _compute_diff_sha256(patches[:5])
    sandbox_img = verification_summary.get("sandbox_image", "dara-sandbox:latest")
    test_lock = verification_summary.get("test_lock", "verified")
    repro_flag = bool(verification_summary.get("repro_verified", False))
    tests_passed = verification_summary.get("tests_passed", 0)
    test_count = verification_summary.get("test_count", 0)
    blast_risk = verification_summary.get("blast_risk", "unknown")
    llm_provider = verification_summary.get("llm_provider", "unknown")
    duration_s = verification_summary.get("duration_s")
    cost_usd = verification_summary.get("cost_usd")
    repair_mode_label = "draft_only" if draft else "auto_merge"

    dossier_lines = [
        "",
        "### Verification Dossier",
        f"- **Repair Mode:** `{repair_mode_label}`",
        f"- **Base Commit SHA:** `{summary_sha}`",
        f"- **Patch Diff SHA-256:** `{diff_sha[:16]}`",
        f"- **Sandbox Image:** `{sandbox_img}` (Docker: `{verification_summary.get('used_docker', False)}`)",
        f"- **Immutable Test Lock:** `{test_lock}`",
        (
            f"- **Fail-to-Pass Verified:** `{repro_flag}`"
            + (" (pre-patch repro failed -> post-patch suite passed)" if repro_flag else "")
        ),
        f"- **Tests Passed:** `{tests_passed}/{test_count}`",
        f"- **Blast Radius Risk:** `{blast_risk}`",
        f"- **LLM Provider:** `{llm_provider}`",
    ]
    if duration_s is not None:
        dossier_lines.append(f"- **Pipeline Duration:** `{float(duration_s):.2f}s`")
    if cost_usd is not None:
        dossier_lines.append(f"- **Attributed Cost:** `${float(cost_usd):.6f}`")
    if attached_repro_path:
        dossier_lines.append(f"- **Attached Regression Test:** `{attached_repro_path}`")
    return "\n".join(dossier_lines) + "\n"


class GitHubPRCreator:
    """
    Creates GitHub Pull Requests using Git Data API (atomic multi-file tree/commit)
    from either `fixed_content` or `unified_diff`.
    Defaults to opening Draft PRs (`draft=True`) unless explicitly overridden by policy.
    """

    def __init__(self) -> None:
        self._settings = get_settings()

    async def _get_token(self) -> str | None:
        pat = getattr(self._settings, "github_pat", None)
        if pat and pat.strip():
            logger.debug("GitHubPR: using GITHUB_PAT")
            return pat.strip()
        return await self._get_installation_token()

    @staticmethod
    def _apply_unified_diff_to_text(
        original: str,
        unified_diff: str,
        file_path: str,
        *,
        file_exists: bool | None = None,
    ) -> str | None:
        """Apply unified_diff to remote file content in an isolated temp dir."""
        if not unified_diff or not unified_diff.strip():
            return None
        tmp_dir = Path(tempfile.mkdtemp(prefix="dara_gh_diff_"))
        try:
            rel_path = _validate_rel_path(file_path)
            target = tmp_dir / rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            is_new_file = (
                "--- /dev/null" in unified_diff if file_exists is None else not file_exists
            )
            if not is_new_file:
                target.write_text(original, encoding="utf-8")

            if shutil.which("git"):
                for git_args in (
                    ["git", "apply", "--whitespace=fix", "-"],
                    ["git", "apply", "-p0", "--whitespace=fix", "-"],
                ):
                    p1 = subprocess.run(
                        git_args,
                        input=unified_diff,
                        capture_output=True,
                        text=True,
                        cwd=str(tmp_dir),
                        timeout=10,
                    )
                    if p1.returncode == 0 and target.exists():
                        return target.read_text(encoding="utf-8")

            if shutil.which("patch"):
                for p_level in ("-p1", "-p0"):
                    p2 = subprocess.run(
                        ["patch", "-d", str(tmp_dir), p_level, "--forward", "-s"],
                        input=unified_diff,
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    if p2.returncode == 0 and target.exists():
                        return target.read_text(encoding="utf-8")
            return None
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    async def create_pr(
        self,
        repo_full_name: str,
        fix_id: str,
        error_class: str,
        patches: list[dict],
        fix_explanation: str,
        branch_name: str | None = None,
        draft: bool = True,
        verification_summary: dict | None = None,
        repro_test_code: str | None = None,
        attach_repro_test: bool = False,
    ) -> dict | None:
        if not _SAFE_REPO_RE.match(repo_full_name or "") or ".." in repo_full_name:
            logger.error("GitHubPR: unsafe repo_full_name rejected: %r", repo_full_name)
            return None

        token = await self._get_token()
        if not token:
            logger.warning(
                "GitHubPR: no token available (set GITHUB_PAT or GitHub App), skipping PR"
            )
            return None

        import httpx

        safe_err = _sanitize_segment(error_class, 28)
        branch = branch_name or f"dara/fix-{safe_err}-{fix_id[:8]}"
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        base_url = f"https://api.github.com/repos/{repo_full_name}"

        async with httpx.AsyncClient(headers=headers, timeout=30) as client:
            repo_resp = await client.get(base_url)
            if repo_resp.status_code != 200:
                logger.error("GitHubPR: cannot fetch repo: %s", repo_resp.text[:200])
                return None
            default_branch = repo_resp.json().get("default_branch", "main")

            ref_resp = await client.get(f"{base_url}/git/refs/heads/{default_branch}")
            if ref_resp.status_code != 200:
                logger.error("GitHubPR: cannot fetch ref: %s", ref_resp.text[:200])
                return None
            base_sha = ref_resp.json()["object"]["sha"]

            commit_resp = await client.get(f"{base_url}/git/commits/{base_sha}")
            if commit_resp.status_code != 200:
                logger.error("GitHubPR: cannot fetch base commit: %s", commit_resp.text[:200])
                return None
            base_tree_sha = commit_resp.json()["tree"]["sha"]

            # Ensure branch exists
            br_resp = await client.post(
                f"{base_url}/git/refs",
                json={"ref": f"refs/heads/{branch}", "sha": base_sha},
            )
            if br_resp.status_code not in (200, 201, 422):
                logger.error("GitHubPR: branch creation failed: %s", br_resp.text[:200])
                return None

            # Build atomic Git blobs + tree entries
            tree_items: list[dict] = []
            for patch in patches[:5]:
                try:
                    fp = _validate_rel_path(patch.get("file_path", ""))
                except ValueError as exc:
                    logger.warning("GitHubPR: %s", exc)
                    continue

                fixed_content = patch.get("fixed_content")
                if not fixed_content and patch.get("unified_diff"):
                    orig_resp = await client.get(
                        f"{base_url}/contents/{fp}",
                        params={"ref": default_branch},
                    )
                    file_exists = orig_resp.status_code == 200
                    original_text = ""
                    if file_exists:
                        b64 = orig_resp.json().get("content", "")
                        if b64:
                            original_text = base64.b64decode(b64).decode("utf-8", errors="replace")
                    fixed_content = await asyncio.to_thread(
                        self._apply_unified_diff_to_text,
                        original_text,
                        patch["unified_diff"],
                        fp,
                        file_exists=file_exists,
                    )

                if not fixed_content:
                    logger.warning("GitHubPR: could not resolve patched content for %s", fp)
                    continue

                blob_resp = await client.post(
                    f"{base_url}/git/blobs",
                    json={"content": fixed_content, "encoding": "utf-8"},
                )
                if blob_resp.status_code not in (200, 201):
                    logger.error(
                        "GitHubPR: blob creation failed for %s: %s", fp, blob_resp.text[:200]
                    )
                    return None
                tree_items.append(
                    {
                        "path": fp,
                        "mode": "100644",
                        "type": "blob",
                        "sha": blob_resp.json()["sha"],
                    }
                )

            if not tree_items:
                logger.error("GitHubPR: zero valid patched blobs — aborting empty PR")
                return None

            summary = verification_summary or {}
            attached_repro_path: str | None = None
            if (
                attach_repro_test
                and repro_test_code
                and repro_test_code.strip()
                and summary.get("repro_verified")
            ):
                repro_rel = _validate_rel_path(
                    _regression_test_path(fix_id, str(summary.get("language", "python")))
                )
                repro_blob = await client.post(
                    f"{base_url}/git/blobs",
                    json={"content": repro_test_code, "encoding": "utf-8"},
                )
                if repro_blob.status_code in (200, 201):
                    tree_items.append(
                        {
                            "path": repro_rel,
                            "mode": "100644",
                            "type": "blob",
                            "sha": repro_blob.json()["sha"],
                        }
                    )
                    attached_repro_path = repro_rel
                else:
                    logger.warning(
                        "GitHubPR: repro test blob skipped (%s): %s",
                        repro_rel,
                        repro_blob.text[:150],
                    )

            tree_resp = await client.post(
                f"{base_url}/git/trees",
                json={"base_tree": base_tree_sha, "tree": tree_items},
            )
            if tree_resp.status_code not in (200, 201):
                logger.error("GitHubPR: tree creation failed: %s", tree_resp.text[:200])
                return None

            new_commit_resp = await client.post(
                f"{base_url}/git/commits",
                json={
                    "message": f"fix({safe_err}): {fix_explanation[:120]}",
                    "tree": tree_resp.json()["sha"],
                    "parents": [base_sha],
                },
            )
            if new_commit_resp.status_code not in (200, 201):
                logger.error("GitHubPR: commit creation failed: %s", new_commit_resp.text[:200])
                return None

            upd_ref_resp = await client.patch(
                f"{base_url}/git/refs/heads/{branch}",
                json={"sha": new_commit_resp.json()["sha"], "force": True},
            )
            if upd_ref_resp.status_code not in (200, 201):
                logger.error("GitHubPR: branch ref update failed: %s", upd_ref_resp.text[:200])
                return None

            dossier = build_verification_dossier(
                patches=patches,
                verification_summary=verification_summary,
                base_sha=base_sha,
                draft=draft,
                attached_repro_path=attached_repro_path,
            )

            pr_body = (
                f"## DARA Automated Fix\n\n"
                f"**Fix ID:** `{fix_id}`\n\n"
                f"**Summary:** {fix_explanation}\n"
                f"{dossier}\n"
                f"---\n*Generated by DARA — Distributed Architecture Root-cause Agent*"
            )
            pr_resp = await client.post(
                f"{base_url}/pulls",
                json={
                    "title": f"fix: {error_class} (DARA)",
                    "body": pr_body,
                    "head": branch,
                    "base": default_branch,
                    "draft": draft,
                },
            )
            if pr_resp.status_code == 422:
                owner = repo_full_name.split("/", 1)[0]
                existing_resp = await client.get(
                    f"{base_url}/pulls",
                    params={"head": f"{owner}:{branch}", "state": "open"},
                )
                if existing_resp.status_code == 200:
                    existing_prs = existing_resp.json()
                    if isinstance(existing_prs, list) and existing_prs:
                        pr_data = existing_prs[0]
                        logger.info(
                            "GitHubPR: reusing existing open PR #%s: %s",
                            pr_data.get("number"),
                            pr_data.get("html_url"),
                        )
                        return {
                            "pr_url": pr_data.get("html_url"),
                            "pr_number": pr_data.get("number"),
                            "branch": branch,
                            "draft": bool(pr_data.get("draft", draft)),
                        }
            if pr_resp.status_code not in (200, 201):
                logger.error("GitHubPR: PR creation failed: %s", pr_resp.text[:200])
                return None

            pr_data = pr_resp.json()
            logger.info(
                "GitHubPR: created PR #%s: %s", pr_data.get("number"), pr_data.get("html_url")
            )
            try:
                from monitoring import metrics

                metrics.pr_outcomes_total.labels(
                    mode="draft_only" if draft else "auto_merge",
                    outcome="opened",
                ).inc()
            except Exception:
                pass
            return {
                "pr_url": pr_data.get("html_url"),
                "pr_number": pr_data.get("number"),
                "branch": branch,
                "draft": draft,
            }

    async def _get_installation_token(self) -> str | None:
        try:
            import time

            import jwt

            pem_content = ""
            pem_path = getattr(self._settings, "resolved_pem_path", "")
            if pem_path:
                p = Path(pem_path)
                if p.exists():
                    pem_content = await asyncio.to_thread(p.read_text, encoding="utf-8")
            if not pem_content:
                pem_content = (getattr(self._settings, "github_private_key", "") or "").strip()
            if not pem_content:
                return None
            payload = {
                "iat": int(time.time()) - 60,
                "exp": int(time.time()) + 540,
                "iss": str(self._settings.github_app_id).strip(),
            }
            jwt_token = jwt.encode(payload, pem_content, algorithm="RS256")
            import httpx

            async with httpx.AsyncClient(timeout=15) as client:
                resp = await client.post(
                    f"https://api.github.com/app/installations/{self._settings.github_installation_id}/access_tokens",
                    headers={
                        "Authorization": f"Bearer {jwt_token}",
                        "Accept": "application/vnd.github+json",
                        "X-GitHub-Api-Version": "2022-11-28",
                    },
                )
                if resp.status_code == 201:
                    return resp.json().get("token")
                logger.warning("GitHubPR: token request failed %d", resp.status_code)
                return None
        except Exception as e:
            logger.warning("GitHubPR: install token error: %s", e)
            return None

    async def create_distributed_pr(
        self,
        fault_cascade,
        fix_per_service: dict[str, dict],
    ) -> list[dict]:
        trace_short = _sanitize_segment(fault_cascade.trace_id[:8], 8)
        total_services = len(fix_per_service)
        created_prs: list[dict] = []

        pr_results: dict[str, dict | None] = {}
        for service_name, fix_info in fix_per_service.items():
            repo = fix_info.get("repo_full_name", "")
            if not repo:
                logger.warning(
                    "create_distributed_pr: no repo for service %s, skipping", service_name
                )
                pr_results[service_name] = None
                continue

            safe_svc = _sanitize_segment(service_name, 12)
            branch = f"dara/distributed-fix-{trace_short}-{safe_svc}"
            explanation = fix_info.get("fix_explanation", "Distributed bug fix")

            error_class_val = (
                getattr(fault_cascade, "root_error_class", None)
                or getattr(fault_cascade, "root_operation", None)
                or "distributed_error"
            )
            res = await self.create_pr(
                repo_full_name=repo,
                fix_id=trace_short,
                error_class=error_class_val,
                patches=fix_info.get("patches", []),
                fix_explanation=explanation,
                branch_name=branch,
            )
            pr_results[service_name] = res
            if res:
                created_prs.append({"service": service_name, **res})

        if len(created_prs) > 1:
            token = await self._get_token()
            if token:
                import httpx

                headers = {
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                }
                async with httpx.AsyncClient(headers=headers, timeout=15) as client:
                    for pr in created_prs:
                        svc = pr["service"]
                        pr_num = pr.get("pr_number")
                        repo = fix_per_service[svc].get("repo_full_name", "")
                        if not pr_num or not repo or not _SAFE_REPO_RE.match(repo):
                            continue
                        others = [
                            f"- `{o['service']}`: {o['pr_url']}"
                            for o in created_prs
                            if o["service"] != svc
                        ]
                        comment = (
                            f"### Distributed Fault Cascade Fix ({total_services} services)\n"
                            f"**Trace ID:** `{fault_cascade.trace_id}`\n"
                            f"**Root Cause Service:** `{fault_cascade.root_service}`\n\n"
                            f"**Related PRs:**\n" + "\n".join(others)
                        )
                        try:
                            await client.post(
                                f"https://api.github.com/repos/{repo}/issues/{pr_num}/comments",
                                json={"body": comment},
                            )
                        except Exception as exc:
                            logger.warning("Cross-ref comment failed for %s: %s", svc, exc)

        return created_prs
