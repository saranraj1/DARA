"""
DARA — GitHub & Slack Webhook Router
Handles HMAC-verified webhook payloads from GitHub and Slack.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time

from fastapi import APIRouter, BackgroundTasks, Header, HTTPException, Request, status

from config.settings import get_settings
from ingestion.classifier import ErrorClassifier
from ingestion.deduplicator import ErrorDeduplicator
from ingestion.normalizer import ErrorNormalizer
from ingestion.sources.github import GitHubSourceParser
from storage.postgres import get_postgres
from storage.redis_client import get_redis

logger = logging.getLogger(__name__)
router = APIRouter()
settings = get_settings()

_normalizer = ErrorNormalizer()
_classifier = ErrorClassifier()
_gh_parser = GitHubSourceParser()


@router.post(
    "/webhooks/github",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Receive GitHub App webhook events",
)
async def github_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    x_hub_signature_256: str = Header(None, alias="X-Hub-Signature-256"),
    x_github_event: str = Header(None, alias="X-GitHub-Event"),
) -> dict:
    body = await request.body()

    if not _verify_github_signature(body, x_hub_signature_256):
        logger.warning(
            "GitHub webhook HMAC verification failed",
            extra={"event": x_github_event},
        )
        raise HTTPException(status_code=401, detail="Invalid webhook signature")

    if x_github_event == "ping":
        logger.info("GitHub ping received — webhook connected successfully")
        return {"status": "pong"}

    if not body:
        logger.warning("GitHub webhook received empty body for event=%s", x_github_event)
        return {"status": "ignored", "reason": "Empty body"}

    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        logger.error("GitHub webhook JSON decode failed: %s", exc)
        raise HTTPException(status_code=400, detail="Invalid JSON payload") from exc

    logger.info("GitHub webhook received", extra={"event": x_github_event})

    if x_github_event == "pull_request" and payload.get("action") == "closed":
        from api.routes.webhook_github import _process_pr_event

        background_tasks.add_task(_process_pr_event, payload)
        return {"status": "accepted", "event": x_github_event, "action": "closed"}

    if x_github_event == "pull_request_review" and payload.get("action") == "submitted":
        from api.routes.webhook_github import _process_review_event

        background_tasks.add_task(_process_review_event, payload)
        return {"status": "accepted", "event": x_github_event, "action": "submitted"}

    raw_error: dict | None = None
    if x_github_event == "workflow_run":
        raw_error = _gh_parser.parse_workflow_run(payload)
    elif x_github_event == "push":
        raw_error = _gh_parser.parse_push_event(payload)

    if raw_error is None:
        return {"status": "ignored", "reason": "Non-failure event or succeeded"}

    background_tasks.add_task(_process_github_error, raw_error)
    return {"status": "accepted"}


async def _process_github_error(raw_error: dict) -> None:
    """Background task: normalize, classify, deduplicate, persist, dispatch Celery."""
    try:
        normalized = _normalizer.normalize(raw_error, source="github_actions")
        classified = await _classifier.classify(normalized)
        postgres = get_postgres()

        deduper = ErrorDeduplicator()
        sig = deduper.compute_signature(classified)
        classified["signature"] = sig
        dedup = await deduper.check(classified, postgres)
        if dedup.is_duplicate:
            logger.info(
                "GitHub webhook dedup: skipping duplicate %s -> %s",
                classified["error_class"],
                dedup.existing_error_id,
            )
            return

        error_id = await postgres.save_error(classified)
        await postgres.create_pipeline_run(error_id)

        try:
            from workers.tasks import analyze_error

            analyze_error.apply_async(
                args=[error_id, classified.get("priority", "P1")],
                task_id=f"analyze:{error_id}",
            )
        except Exception as celery_err:
            logger.warning("Celery dispatch failed for GitHub error %s: %s", error_id, celery_err)

        logger.info("GitHub error ingested", extra={"error_id": error_id})
    except Exception as e:
        logger.error("Failed to process GitHub webhook", extra={"error": str(e)}, exc_info=True)


def _verify_github_signature(body: bytes, signature_header: str | None) -> bool:
    """Verify GitHub HMAC-SHA256 webhook signature (fail-closed unless explicit dev opt-in)."""
    active_settings = get_settings()
    secret = active_settings.github_webhook_secret
    if not secret:
        if active_settings.environment == "development" and active_settings.allow_unauth_dev:
            logger.warning("GITHUB_WEBHOOK_SECRET not set — allowing in explicit allow_unauth_dev")
            return True
        return False
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = (
        "sha256="
        + hmac.new(
            secret.encode(),
            body,
            hashlib.sha256,
        ).hexdigest()
    )
    return hmac.compare_digest(expected, signature_header)


@router.post("/slack/events", summary="Slack URL verification and event handler")
async def slack_events(request: Request) -> dict:
    if not await _verify_slack_signature(request):
        raise HTTPException(status_code=401, detail="Invalid Slack signature")
    body = await request.json()
    if body.get("type") == "url_verification":
        return {"challenge": body.get("challenge", "")}
    return {"ok": True}


@router.post("/slack/interactions", summary="Slack interactive component handler")
async def slack_interactions(
    request: Request,
    background_tasks: BackgroundTasks,
) -> dict:
    if not await _verify_slack_signature(request):
        raise HTTPException(status_code=401, detail="Invalid Slack signature")

    form = await request.form()
    payload_str = form.get("payload", "{}")
    payload = json.loads(str(payload_str))

    action = payload.get("actions", [{}])[0]
    action_id = action.get("action_id", "")
    fix_id = action.get("value", "")
    slack_user = payload.get("user", {}).get("username", "unknown")
    response_url = payload.get("response_url", "")

    if not fix_id:
        return {"ok": True}

    if action_id == "approve_fix":
        background_tasks.add_task(_run_approve_pipeline, fix_id, slack_user, response_url)
        return {"ok": True, "text": f"Processing approval for fix `{fix_id[:8]}`..."}

    elif action_id == "reject_fix":
        rejection_reason = (
            action.get("selected_option", {}).get("text", {}).get("text")
            or f"Rejected by @{slack_user} via Slack"
        )
        background_tasks.add_task(
            _run_reject_pipeline, fix_id, slack_user, rejection_reason, response_url
        )
        return {"ok": True, "text": f"Fix `{fix_id[:8]}` marked as rejected."}

    return {"ok": True}


async def _run_approve_pipeline(fix_id: str, slack_user: str, response_url: str) -> None:
    """Load Fix ORM row -> apply diff -> open PR -> record PatternMemory & Audit."""
    from agents.memory import PatternMemory
    from config.llm_router import get_llm_router
    from monitoring import metrics
    from output.github_pr import GitHubPRCreator
    from output.slack_notifier import SlackNotifier
    from patch.workspace_manager import RepoWorkspaceManager
    from storage.audit import get_audit_logger

    postgres = get_postgres()
    notifier = SlackNotifier()
    pr_creator = GitHubPRCreator()
    audit = get_audit_logger(postgres)

    try:
        fix_row = await postgres.get_fix(fix_id)
        if not fix_row:
            logger.error("HITL approve: fix not found: %s", fix_id)
            return

        error_row = await postgres.get_error(str(fix_row.error_id))
        error_class = error_row.error_class if error_row else "error"
        service_name = error_row.service if error_row else ""
        fix_explanation = fix_row.reviewer_notes or f"Approved fix for {error_class}"
        files_changed = fix_row.files_changed or []
        patch_content = fix_row.patch_content or ""

        await postgres.update_fix_outcome(
            fix_id,
            "accepted",
            reviewer_notes=f"Approved by @{slack_user} via Slack",
        )

        from output.github_pr import split_unified_diff_by_file

        split_patches = split_unified_diff_by_file(patch_content)
        patches = [p for p in split_patches if p.get("file_path")][:5]
        if not patches and files_changed and patch_content:
            patches = [{"file_path": files_changed[0], "unified_diff": patch_content}]

        pr_url = fix_row.pr_url
        branch = None
        if patches and not pr_url:
            policy = await postgres.get_repo_policy(service_name or "")
            repo_name = RepoWorkspaceManager().resolve_repo_full_name(
                service_name or "", policy=policy
            )
            pr_result = await pr_creator.create_pr(
                repo_full_name=repo_name,
                fix_id=fix_id,
                error_class=error_class,
                patches=patches,
                fix_explanation=fix_explanation,
                draft=False,
            )
            if pr_result:
                pr_url = pr_result.get("pr_url")
                branch = pr_result.get("branch")
                await postgres.update_fix_outcome(
                    fix_id,
                    "accepted",
                    reviewer_notes=f"Approved @{slack_user} | PR: {pr_url}",
                    pr_url=pr_url,
                    pr_number=pr_result.get("pr_number"),
                )

        try:
            redis = get_redis()
            llm = get_llm_router(redis_client=redis.client)
            memory = PatternMemory(postgres=postgres, llm_router=llm)
            await memory.record_success(
                error_class=error_class,
                root_cause_str=fix_explanation,
                fix_summary=fix_explanation,
                fix_id=fix_id,
            )
        except Exception as mem_err:
            logger.warning("HITL approve: pattern memory failed: %s", mem_err)

        await audit.record(
            action="fix_approved",
            actor=f"@{slack_user}",
            resource_type="fix",
            resource_id=fix_id,
            after_state={"pr_url": pr_url, "branch": branch},
        )
        metrics.hitl_decisions.labels(action="approve", channel="slack").inc()

        msg = f"Fix `{fix_id[:8]}` approved by @{slack_user}.\n"
        msg += (
            f"GitHub PR created: {pr_url}"
            if pr_url
            else "PR creation skipped (no repo/token configured)"
        )
        await notifier.send_simple(msg)
    except Exception as e:
        logger.error("HITL approve pipeline failed for fix %s: %s", fix_id, e, exc_info=True)


async def _run_reject_pipeline(
    fix_id: str, slack_user: str, reason: str, response_url: str
) -> None:
    """Reject pipeline: update DB, record failure pattern, notify Slack."""
    from agents.memory import PatternMemory
    from config.llm_router import get_llm_router
    from monitoring import metrics
    from output.slack_notifier import SlackNotifier
    from storage.audit import get_audit_logger

    postgres = get_postgres()
    notifier = SlackNotifier()

    try:
        await postgres.update_fix_outcome(
            fix_id,
            "rejected",
            reviewer_notes=f"Rejected by @{slack_user} via Slack: {reason}",
        )

        fix_row = await postgres.get_fix(fix_id)
        if fix_row:
            error_row = await postgres.get_error(str(fix_row.error_id))
            error_class = error_row.error_class if error_row else "unknown"
            explanation = fix_row.reviewer_notes or ""
            try:
                redis = get_redis()
                llm = get_llm_router(redis_client=redis.client)
                memory = PatternMemory(postgres=postgres, llm_router=llm)
                await memory.record_failure(
                    error_class=error_class,
                    root_cause=explanation,
                    failure_reason=reason,
                    fix_id=fix_id,
                )
            except Exception as mem_err:
                logger.warning("HITL reject: pattern memory failed: %s", mem_err)

        await notifier.send_simple(
            f"Fix `{fix_id[:8]}` rejected by @{slack_user}. Reason: {reason}"
        )

        audit = get_audit_logger(postgres)
        await audit.record(
            action="fix_rejected",
            actor=f"@{slack_user}",
            resource_type="fix",
            resource_id=fix_id,
            after_state={"reason": reason},
        )
        metrics.hitl_decisions.labels(action="reject", channel="slack").inc()
    except Exception as e:
        logger.error("HITL reject failed for fix %s: %s", fix_id, e, exc_info=True)


async def _verify_slack_signature(request: Request) -> bool:
    """Verify Slack HMAC-SHA256 signature (fail-closed unless explicit dev opt-in)."""
    sig_header = request.headers.get("X-Slack-Signature", "")
    timestamp = request.headers.get("X-Slack-Request-Timestamp", "")

    if not settings.slack_signing_secret:
        if getattr(settings, "environment", "development") == "development" and (
            getattr(settings, "allow_unauth_dev", False) is True
        ):
            logger.warning("SLACK_SIGNING_SECRET not set — allowing in explicit allow_unauth_dev")
            return True
        return False

    try:
        if abs(time.time() - float(timestamp)) > 300:
            logger.warning("Slack request timestamp too old: %s", timestamp)
            return False
    except (ValueError, TypeError):
        return False

    body = await request.body()
    try:
        body_text = body.decode("utf-8")
    except UnicodeDecodeError:
        return False

    base_string = f"v0:{timestamp}:{body_text}"
    expected = (
        "v0="
        + hmac.new(
            settings.slack_signing_secret.encode(),
            base_string.encode(),
            hashlib.sha256,
        ).hexdigest()
    )
    return hmac.compare_digest(expected, sig_header)
