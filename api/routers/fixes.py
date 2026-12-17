"""DARA — Fixes router: approve, reject, view validation report."""

from __future__ import annotations

import logging
import uuid as _uuid
from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Request

from api.models.fix_schemas import FixApprovalRequest, FixRejectionRequest, FixResponse
from storage.models import AuditLog
from storage.postgres import get_postgres

logger = logging.getLogger(__name__)
router = APIRouter()


async def _write_audit(
    action: str,
    fix_id: str,
    actor: str,
    before_outcome: str,
    after_outcome: str,
    extra: dict | None = None,
) -> None:
    """Write a row to audit_log after every HITL decision."""
    pg = get_postgres()
    async with pg.session() as sess:
        entry = AuditLog(
            id=_uuid.uuid4(),
            action=action,
            actor=actor,
            resource_type="fix",
            resource_id=fix_id,
            before_state={"outcome": before_outcome},
            after_state={"outcome": after_outcome},
            extra_data=extra or {},
            created_at=datetime.now(UTC),
        )
        sess.add(entry)
    logger.info("Audit written: action=%s fix=%s actor=%s", action, fix_id, actor)


async def _resolve_repo(fix, error) -> str | None:
    """Resolve the allowlisted GitHub repo full name for a fix."""
    try:
        from config.settings import get_settings
        from patch.workspace_manager import RepoWorkspaceManager

        settings = get_settings()
        service = (error.service if error else None) or "default"
        policy = None
        if callable(getattr(type(get_postgres()), "get_repo_policy", None)):
            policy = await get_postgres().get_repo_policy(service)
        mgr = RepoWorkspaceManager()
        repo = mgr.resolve_repo_full_name(service, policy=policy)
        if repo.endswith("/unknown-service") and not settings.github_org:
            return None
        return repo
    except Exception as e:
        logger.warning("_resolve_repo failed: %s", e)
        return None


async def _create_pr(fix_id: str, fix, error, notes: str | None) -> str | None:
    """Create a GitHub PR from stored unified diff using GitHubPRCreator (Git Data API)."""
    try:
        from output.github_pr import GitHubPRCreator, split_unified_diff_by_file

        repo = await _resolve_repo(fix, error)
        if not repo:
            logger.warning("No GitHub repo resolved for fix %s — skipping PR", fix_id)
            return None

        patch_diff = getattr(fix, "patch_content", "") or ""
        files = getattr(fix, "files_changed", []) or []
        error_class = getattr(error, "error_class", "unknown") if error else "unknown"

        split_patches = split_unified_diff_by_file(patch_diff)
        patches = [p for p in split_patches if p.get("file_path")][:5]
        if not patches and files and patch_diff:
            patches = [{"file_path": files[0], "unified_diff": patch_diff}]
        if not patches:
            logger.warning("No files/diff to create PR for fix %s", fix_id)
            return None

        creator = GitHubPRCreator()
        result = await creator.create_pr(
            repo_full_name=repo,
            fix_id=fix_id,
            error_class=error_class,
            patches=patches,
            fix_explanation=notes
            or f"Approved fix for {error_class} (confidence {int((fix.confidence or 0) * 100)}%)",
            draft=False,
        )

        if result:
            pr_url = result.get("pr_url")
            pr_number = result.get("pr_number")
            await get_postgres().update_fix_outcome(
                fix_id, "accepted", notes, pr_url=pr_url, pr_number=pr_number
            )
            return pr_url
    except Exception as e:
        logger.warning("PR creation failed for fix %s: %s", fix_id, e)
    return None


def _resolve_actor(request: Request) -> str:
    jwt_user = getattr(request.state, "jwt_user", None)
    if jwt_user and jwt_user not in ("admin-token", "service-api-key"):
        return str(jwt_user)
    return request.headers.get("X-Reviewer", jwt_user or "hitl-reviewer")


@router.get("/fixes/{fix_id}", response_model=FixResponse, summary="Get fix by ID")
async def get_fix(fix_id: str) -> FixResponse:
    try:
        fix = await get_postgres().get_fix(fix_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=422, detail="Invalid fix_id format (must be a UUID)"
        ) from exc
    if not fix:
        raise HTTPException(status_code=404, detail="Fix not found")
    return FixResponse(
        id=fix.id,
        error_id=fix.error_id,
        confidence=fix.confidence,
        strategy=fix.strategy,
        validation_pass=fix.validation_pass,
        outcome=fix.outcome,
        pr_url=fix.pr_url,
        lines_changed=fix.lines_changed,
        files_changed=fix.files_changed,
        created_at=fix.created_at,
    )


@router.post("/fixes/{fix_id}/approve", status_code=202, summary="Approve a fix")
async def approve_fix(fix_id: str, body: FixApprovalRequest, request: Request) -> dict:
    pg = get_postgres()
    try:
        fix = await pg.get_fix(fix_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=422, detail="Invalid fix_id format (must be a UUID)"
        ) from exc
    if not fix:
        raise HTTPException(status_code=404, detail="Fix not found")

    if fix.outcome in ("accepted", "auto_merged"):
        raise HTTPException(
            status_code=409,
            detail=f"Fix is already '{fix.outcome}'",
        )

    prev_outcome = fix.outcome
    await pg.update_fix_outcome(fix_id, "accepted", body.reviewer_notes)

    error = None
    try:
        error = await pg.get_error(str(fix.error_id))
    except Exception:
        pass

    actor = _resolve_actor(request)

    await _write_audit(
        action="fix_approved",
        fix_id=fix_id,
        actor=actor,
        before_outcome=prev_outcome,
        after_outcome="accepted",
        extra={
            "comment": body.reviewer_notes or "",
            "error_class": getattr(error, "error_class", ""),
            "confidence": fix.confidence,
            "strategy": fix.strategy,
        },
    )

    pr_url = fix.pr_url
    if body.create_pr and not pr_url:
        pr_url = await _create_pr(fix_id, fix, error, body.reviewer_notes)

    try:
        from agents.memory import PatternMemory

        fix_summary = (
            body.reviewer_notes or f"Approved fix for {getattr(error, 'error_class', 'unknown')}"
        )
        await PatternMemory(postgres=pg).record_success(
            error_class=getattr(error, "error_class", "") or "unknown",
            root_cause_str=fix_summary,
            fix_summary=fix_summary,
            fix_id=fix_id,
        )
    except Exception as mem_err:
        logger.debug("PatternMemory success recording skipped: %s", mem_err)

    logger.info("Fix approved fix_id=%s pr_url=%s", fix_id, pr_url)

    try:
        from output.slack_notifier import SlackNotifier

        notifier = SlackNotifier()
        conf = float(fix.confidence or 0)
        await notifier.send_simple(
            f":white_check_mark: *Fix Approved* by `{actor}`\n"
            f"• Fix: `{fix_id[:12]}` | Error: `{getattr(error, 'error_class', 'unknown')}`\n"
            f"• Confidence: {conf:.0%} | Strategy: `{fix.strategy}`\n"
            f"• PR: {pr_url or '_pending_'}"
        )
    except Exception as slack_err:
        logger.debug("Slack notification skipped: %s", slack_err)

    try:
        from api.events.broadcaster import get_broadcaster

        await get_broadcaster().publish(
            {
                "type": "fix.approved",
                "fix_id": fix_id,
                "actor": actor,
                "pr_url": pr_url,
                "error_class": getattr(error, "error_class", ""),
            }
        )
    except Exception:
        pass

    return {"status": "accepted", "fix_id": fix_id, "pr_url": pr_url}


@router.post("/fixes/{fix_id}/reject", status_code=200, summary="Reject a fix")
async def reject_fix(fix_id: str, body: FixRejectionRequest, request: Request) -> dict:
    pg = get_postgres()
    try:
        fix = await pg.get_fix(fix_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=422, detail="Invalid fix_id format (must be a UUID)"
        ) from exc
    if not fix:
        raise HTTPException(status_code=404, detail="Fix not found")

    if fix.outcome == "rejected":
        raise HTTPException(status_code=409, detail="Fix is already 'rejected'")

    error = None
    try:
        error = await pg.get_error(str(fix.error_id))
    except Exception:
        pass

    prev_outcome = fix.outcome
    await pg.update_fix_outcome(fix_id, "rejected", body.reason)

    actor = _resolve_actor(request)

    await _write_audit(
        action="fix_rejected",
        fix_id=fix_id,
        actor=actor,
        before_outcome=prev_outcome,
        after_outcome="rejected",
        extra={
            "comment": body.reason,
            "error_class": getattr(error, "error_class", ""),
            "strategy": fix.strategy,
        },
    )

    try:
        from agents.memory import PatternMemory

        await PatternMemory(postgres=pg).record_failure(
            error_class=getattr(error, "error_class", "") or "unknown",
            root_cause="",
            failure_reason=body.reason,
            fix_id=fix_id,
        )
    except Exception as mem_err:
        logger.debug("PatternMemory failure recording skipped: %s", mem_err)

    logger.info("Fix rejected fix_id=%s", fix_id)

    try:
        from output.slack_notifier import SlackNotifier

        notifier = SlackNotifier()
        await notifier.send_simple(
            f":x: *Fix Rejected* by `{actor}`\n"
            f"• Fix: `{fix_id[:12]}` | Error: `{getattr(error, 'error_class', 'unknown')}`\n"
            f"• Reason: {body.reason}"
        )
    except Exception as slack_err:
        logger.debug("Slack notification skipped: %s", slack_err)

    try:
        from api.events.broadcaster import get_broadcaster

        await get_broadcaster().publish(
            {
                "type": "fix.rejected",
                "fix_id": fix_id,
                "actor": actor,
                "error_class": getattr(error, "error_class", ""),
            }
        )
    except Exception:
        pass

    return {"status": "rejected", "fix_id": fix_id}


@router.get("/fixes/{fix_id}/validation", summary="Get validation report for a fix")
async def get_validation(fix_id: str) -> dict:
    try:
        from storage.redis_client import get_redis

        cached = await get_redis().get_json(f"validation:{fix_id}")
        if cached:
            return cached
    except Exception:
        pass

    try:
        fix = await get_postgres().get_fix(fix_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=422, detail="Invalid fix_id format (must be a UUID)"
        ) from exc
    if not fix:
        raise HTTPException(status_code=404, detail="Fix not found")
    return {
        "fix_id": fix_id,
        "validation_pass": fix.validation_pass,
        "test_results": fix.test_results or {},
        "semgrep_results": fix.semgrep_results or {},
        "coverage_delta": fix.coverage_delta,
    }
