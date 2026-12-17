"""
DARA — Admin REST API
======================
Internal API for dashboard, operations, and Grafana.
All endpoints require the X-Admin-Token header.

Endpoints:
  GET  /api/v1/admin/stats                     — pipeline KPIs
  GET  /api/v1/admin/errors                    — paginated errors list (filterable)
  GET  /api/v1/admin/fixes                     — paginated fixes list (filterable)
  GET  /api/v1/admin/patterns                  — active pattern library entries
  POST /api/v1/admin/reindex                   — trigger Qdrant re-indexing
  GET  /api/v1/admin/pipeline/{error_id}       — full pipeline state for one error
  GET  /api/v1/admin/audit                     — last N audit events
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
import uuid
from datetime import UTC
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, Field

from config.settings import get_settings
from storage.postgres import get_postgres
from storage.redis_client import get_redis

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/admin", tags=["admin"])

_admin_key_header = APIKeyHeader(name="X-Admin-Token", auto_error=False)
_background_tasks: set[asyncio.Task] = set()


def _parse_uuid(raw_id: str, field_name: str = "id") -> uuid.UUID:
    """Validate and parse a UUID string, raising HTTP 422 on malformed input."""
    try:
        return uuid.UUID(str(raw_id))
    except (ValueError, TypeError, AttributeError) as exc:
        raise HTTPException(
            status_code=getattr(status, "HTTP_422_UNPROCESSABLE_CONTENT", 422),
            detail=f"Invalid {field_name}: must be a valid UUID",
        ) from exc


def _extract_fix_telemetry(fix_row: Any | None, run_row: Any | None = None) -> dict[str, Any]:
    """Build normalized verification telemetry dict from Fix and PipelineRun rows."""
    tr = getattr(fix_row, "test_results", None) or {}
    sr = getattr(fix_row, "semgrep_results", None) or {}
    sb = tr.get("sandbox") if isinstance(tr.get("sandbox"), dict) else {}
    run_meta = getattr(run_row, "run_metadata", None) or {}

    raw_guard = sr.get("guard_findings")
    if not isinstance(raw_guard, list):
        raw_guard = sr.get("findings") if isinstance(sr.get("findings"), list) else []

    raw_durations = tr.get("stage_durations")
    if not isinstance(raw_durations, dict):
        raw_durations = (
            run_meta.get("stage_durations")
            if isinstance(run_meta.get("stage_durations"), dict)
            else {}
        )

    sandbox_iterations = sb.get("iterations")
    if sandbox_iterations is None and run_row is not None:
        sandbox_iterations = getattr(run_row, "sandbox_iterations", 0)

    return {
        "sandbox_used_docker": bool(sb.get("used_docker", False)),
        "repro_verified": bool(sb.get("repro_verified", False)),
        "sandbox_iterations": int(sandbox_iterations or 0),
        "guard_findings": list(raw_guard),
        "stage_durations": dict(raw_durations),
        "pr_url": getattr(fix_row, "pr_url", None) if fix_row is not None else None,
    }


async def _require_admin(
    request: Request,
    token: str | None = Depends(_admin_key_header),
) -> None:
    """
    Accepts either:
      a) A valid X-Admin-Token header (Swagger UI / legacy scripts), or
      b) A JWT Bearer token already validated by verify_token middleware
         (request.state.jwt_user is set in that case).
    """
    if getattr(request.state, "jwt_user", None):
        return  # JWT already validated by middleware — allow

    settings = get_settings()
    expected = (getattr(settings, "admin_api_key", "") or "").strip()
    if not expected or not token or not hmac.compare_digest(token, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing X-Admin-Token",
        )


def _get_org_id(request: Request) -> str:
    """
    Extract the active org_id for multi-tenant DB scoping.
    Priority: verified JWT org claim -> X-Org-Id header -> default.
    """
    org = getattr(request.state, "jwt_org", "").strip()
    if org:
        return org
    header_org = request.headers.get("X-Org-Id", "").strip()
    if header_org:
        return header_org
    return get_settings().default_org_id


# ── Helpers ────────────────────────────────────────────────────


async def _cached_stats(redis, postgres) -> dict:
    """Try Redis cache first, fall back to DB query."""
    import json

    try:
        raw = await redis.client.get("dara:stats:cache")
        if raw:
            return json.loads(raw)
    except Exception:
        pass
    return await postgres.get_pipeline_stats()


# ── Endpoints ──────────────────────────────────────────────────


@router.get("/stats", summary="Pipeline KPI stats", dependencies=[Depends(_require_admin)])
async def admin_stats() -> dict:
    """Returns total errors, fixes, accepted fixes, avg confidence, and active patterns."""
    postgres = get_postgres()
    redis = get_redis()
    stats = await _cached_stats(redis, postgres)

    # Add pattern count
    from sqlalchemy import func, select

    from storage.models import PatternLibrary

    async with postgres.session() as sess:
        pattern_count = await sess.scalar(
            select(func.count(PatternLibrary.id)).where(PatternLibrary.is_active.is_(True))
        )
    stats["active_patterns"] = pattern_count or 0
    return stats


@router.get("/errors", summary="List errors (paginated)", dependencies=[Depends(_require_admin)])
async def admin_errors(
    status_filter: str | None = Query(None, alias="status"),
    service: str | None = Query(None),
    severity: str | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
) -> dict:
    """Paginated errors list with optional filtering and verification telemetry."""
    from sqlalchemy import func, select

    from storage.models import Error, Fix, PipelineRun

    postgres = get_postgres()
    offset = (page - 1) * page_size

    async with postgres.session() as sess:
        q = select(Error).order_by(Error.created_at.desc())
        if status_filter:
            q = q.where(Error.status == status_filter)
        if service:
            q = q.where(Error.service == service)
        if severity:
            q = q.where(Error.severity == severity)

        total_q = select(Error)
        if status_filter:
            total_q = total_q.where(Error.status == status_filter)
        if service:
            total_q = total_q.where(Error.service == service)
        if severity:
            total_q = total_q.where(Error.severity == severity)

        total = await sess.scalar(select(func.count()).select_from(total_q.subquery()))
        rows = (await sess.execute(q.offset(offset).limit(page_size))).scalars().all()

        latest_fix_by_err: dict[str, Fix] = {}
        latest_run_by_err: dict[str, PipelineRun] = {}
        err_ids = [r.id for r in rows]
        if err_ids:
            try:
                fix_rows = (
                    (
                        await sess.execute(
                            select(Fix)
                            .where(Fix.error_id.in_(err_ids))
                            .order_by(Fix.created_at.desc())
                        )
                    )
                    .scalars()
                    .all()
                )
                for f_row in fix_rows:
                    eid = str(getattr(f_row, "error_id", ""))
                    if eid and eid not in latest_fix_by_err:
                        latest_fix_by_err[eid] = f_row

                run_rows = (
                    (
                        await sess.execute(
                            select(PipelineRun)
                            .where(PipelineRun.error_id.in_(err_ids))
                            .order_by(PipelineRun.started_at.desc())
                        )
                    )
                    .scalars()
                    .all()
                )
                for run_row in run_rows:
                    eid = str(getattr(run_row, "error_id", ""))
                    if eid and eid not in latest_run_by_err:
                        latest_run_by_err[eid] = run_row
            except Exception as meta_exc:
                logger.debug("admin_errors telemetry enrichment skipped: %s", meta_exc)

    items: list[dict] = []
    for r in rows:
        eid = str(r.id)
        telem = _extract_fix_telemetry(latest_fix_by_err.get(eid), latest_run_by_err.get(eid))
        items.append(
            {
                "id": eid,
                "error_class": r.error_class,
                "message": r.message[:200],
                "service": r.service,
                "severity": r.severity,
                "status": r.status,
                "created_at": r.created_at.isoformat(),
                "signature": r.signature,
                # XAI & verification telemetry fields
                "file_path": r.file_path,
                "line_number": r.line_number,
                "stack_trace": (r.stack_trace or "")[:1500],
                "environment": r.environment,
                "source": r.source,
                "commit_sha": r.commit_sha,
                "branch": r.branch,
                **telem,
            }
        )

    return {
        "total": total or 0,
        "page": page,
        "page_size": page_size,
        "items": items,
    }


@router.get(
    "/errors/{error_id}", summary="Full error detail", dependencies=[Depends(_require_admin)]
)
async def admin_error_detail(error_id: str) -> dict:
    """Returns the complete error record including stack trace and verification telemetry."""
    from sqlalchemy import func, select

    from storage.models import Error, Fix, PipelineRun

    parsed_id = _parse_uuid(error_id, "error_id")
    postgres = get_postgres()
    async with postgres.session() as sess:
        e = await sess.get(Error, parsed_id)
        if not e:
            raise HTTPException(status_code=404, detail="Error not found")
        # Count linked fixes
        fix_count = await sess.scalar(select(func.count(Fix.id)).where(Fix.error_id == e.id))
        fixes = (
            (
                await sess.execute(
                    select(Fix).where(Fix.error_id == e.id).order_by(Fix.created_at.desc()).limit(5)
                )
            )
            .scalars()
            .all()
        )
        run_row = (
            await sess.execute(
                select(PipelineRun)
                .where(PipelineRun.error_id == e.id)
                .order_by(PipelineRun.started_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
    top_fix = fixes[0] if fixes else None
    telem = _extract_fix_telemetry(top_fix, run_row)
    return {
        "id": str(e.id),
        "error_class": e.error_class,
        "message": e.message,
        "service": e.service,
        "severity": e.severity,
        "status": e.status,
        "signature": e.signature,
        "environment": e.environment,
        "source": e.source,
        "file_path": e.file_path,
        "line_number": e.line_number,
        "stack_trace": e.stack_trace or "",
        "commit_sha": e.commit_sha,
        "branch": e.branch,
        "deploy_id": e.deploy_id,
        "created_at": e.created_at.isoformat(),
        "fix_count": fix_count or 0,
        **telem,
        "fixes": [
            {
                "id": str(f.id),
                "strategy": f.strategy,
                "confidence": f.confidence,
                "outcome": f.outcome,
                "created_at": f.created_at.isoformat(),
                **_extract_fix_telemetry(f, run_row),
            }
            for f in fixes
        ],
    }


@router.get("/fixes", summary="List fixes (paginated)", dependencies=[Depends(_require_admin)])
async def admin_fixes(
    outcome: str | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
) -> dict:
    """Paginated fixes list with optional outcome filter."""
    from sqlalchemy import func, select

    from storage.models import Error, Fix, PipelineRun

    postgres = get_postgres()
    offset = (page - 1) * page_size

    async with postgres.session() as sess:
        q = (
            select(Fix, Error.error_class, Error.service)
            .outerjoin(Error, Fix.error_id == Error.id)
            .order_by(Fix.created_at.desc())
        )
        count_q = select(func.count(Fix.id))
        if outcome:
            q = q.where(Fix.outcome == outcome)
            count_q = count_q.where(Fix.outcome == outcome)

        total = await sess.scalar(count_q)
        rows = (await sess.execute(q.offset(offset).limit(page_size))).all()

        latest_run_by_err: dict[str, PipelineRun] = {}
        err_ids = list({r.error_id for r, _, _ in rows if getattr(r, "error_id", None)})
        if err_ids:
            try:
                run_rows = (
                    (
                        await sess.execute(
                            select(PipelineRun)
                            .where(PipelineRun.error_id.in_(err_ids))
                            .order_by(PipelineRun.started_at.desc())
                        )
                    )
                    .scalars()
                    .all()
                )
                for run_row in run_rows:
                    eid = str(getattr(run_row, "error_id", ""))
                    if eid and eid not in latest_run_by_err:
                        latest_run_by_err[eid] = run_row
            except Exception as run_exc:
                logger.debug("admin_fixes run lookup skipped: %s", run_exc)

    return {
        "total": total or 0,
        "page": page,
        "page_size": page_size,
        "items": [
            {
                "id": str(r.id),
                "error_id": str(r.error_id),
                "error_class": err_class or "unknown_class",
                "service": service or "",
                "strategy": r.strategy,
                "confidence": r.confidence,
                "outcome": r.outcome,
                "files_changed": r.files_changed,
                "created_at": r.created_at.isoformat(),
                # XAI & verification telemetry fields
                "lines_changed": r.lines_changed,
                "validation_pass": r.validation_pass,
                "reviewer_notes": r.reviewer_notes or "",
                "llm_provider": r.llm_provider_used or "",
                "coverage_delta": r.coverage_delta,
                "patch_preview": (r.patch_content or "")[:800],
                "test_results": r.test_results or {},
                "semgrep_results": getattr(r, "semgrep_results", None) or {},
                **_extract_fix_telemetry(r, latest_run_by_err.get(str(r.error_id))),
            }
            for r, err_class, service in rows
        ],
    }


@router.get(
    "/fixes/{fix_id}", summary="Full fix detail with XAI", dependencies=[Depends(_require_admin)]
)
async def admin_fix_detail(fix_id: str) -> dict:
    """Returns the complete fix record including patch content and validation results."""
    from sqlalchemy import select

    from storage.models import AuditLog, Error, Fix, PipelineRun

    parsed_id = _parse_uuid(fix_id, "fix_id")
    postgres = get_postgres()
    async with postgres.session() as sess:
        f = await sess.get(Fix, parsed_id)
        if not f:
            raise HTTPException(status_code=404, detail="Fix not found")
        # Linked error
        error = await sess.get(Error, f.error_id)
        run_row = (
            await sess.execute(
                select(PipelineRun)
                .where(PipelineRun.error_id == f.error_id)
                .order_by(PipelineRun.started_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        # Audit entries for this fix
        audit_rows = (
            (
                await sess.execute(
                    select(AuditLog)
                    .where(AuditLog.resource_id == fix_id)
                    .order_by(AuditLog.created_at.desc())
                    .limit(10)
                )
            )
            .scalars()
            .all()
        )
    # Build confidence breakdown heuristic
    conf = f.confidence or 0
    strategy_weights = {
        "llm_single_file": {
            "context_match": round(conf * 0.4, 2),
            "pattern_match": round(conf * 0.35, 2),
            "syntax_valid": round(conf * 0.25, 2),
        },
        "llm_multi_file": {
            "context_match": round(conf * 0.35, 2),
            "cross_file_consistency": round(conf * 0.4, 2),
            "test_pass": round(conf * 0.25, 2),
        },
        "pattern_match": {
            "pattern_hit": round(conf * 0.6, 2),
            "similarity_score": round(conf * 0.4, 2),
        },
    }
    breakdown = strategy_weights.get(f.strategy or "", {"overall": round(conf, 2)})
    telem = _extract_fix_telemetry(f, run_row)
    return {
        "id": str(f.id),
        "error_id": str(f.error_id),
        "strategy": f.strategy,
        "confidence": f.confidence,
        "outcome": f.outcome,
        "files_changed": f.files_changed or [],
        "lines_changed": f.lines_changed,
        "validation_pass": f.validation_pass,
        "coverage_delta": f.coverage_delta,
        "reviewer_notes": f.reviewer_notes or "",
        "llm_provider": f.llm_provider_used or "",
        "patch_content": f.patch_content or "",
        "test_results": f.test_results or {},
        "semgrep_results": f.semgrep_results or {},
        "created_at": f.created_at.isoformat(),
        "approved_at": f.approved_at.isoformat() if f.approved_at else None,
        # XAI + verification telemetry
        **telem,
        "confidence_breakdown": breakdown,
        "strategy_rationale": _strategy_rationale(f.strategy, f.confidence),
        "error_context": {
            "class": error.error_class if error else "",
            "service": error.service if error else "",
            "message": error.message[:200] if error else "",
        }
        if error
        else {},
        "decision_trail": [
            {
                "action": a.action,
                "actor": a.actor,
                "comment": (a.extra_data or {}).get("comment", ""),
                "at": a.created_at.isoformat(),
            }
            for a in audit_rows
        ],
    }


def _strategy_rationale(strategy: str | None, confidence: float | None) -> str:
    conf = int((confidence or 0) * 100)
    rationales = {
        "llm_single_file": (
            f"The LLM analysed the error stack trace and identified a single-file root cause. "
            f"Confidence {conf}% reflects the model's certainty that the fix is complete within "
            f"the identified file without cross-module side effects."
        ),
        "llm_multi_file": (
            f"The error required coordinated changes across multiple files. The LLM performed "
            f"cross-file dependency analysis and generated consistent patches. "
            f"Confidence {conf}% accounts for the higher complexity of multi-file changes."
        ),
        "pattern_match": (
            f"A known error pattern in the Pattern Library matched this error class with "
            f"{conf}% similarity. The fix is derived from a previously validated resolution "
            f"that succeeded on structurally identical errors."
        ),
        "rollback_diff": (
            f"No confident LLM fix was generated. The system fell back to identifying the "
            f"last known-good commit and generating a targeted rollback diff. "
            f"Confidence {conf}% reflects rollback applicability."
        ),
        "human_escalation": "This error exceeded the confidence threshold for autonomous resolution and was escalated to a human reviewer.",
    }
    return rationales.get(strategy or "", f"Strategy '{strategy}' applied with {conf}% confidence.")


@router.get("/patterns", summary="List active patterns", dependencies=[Depends(_require_admin)])
async def admin_patterns() -> dict:
    """Lists all active pattern library entries sorted by success rate."""
    from sqlalchemy import select

    from storage.models import PatternLibrary

    postgres = get_postgres()
    async with postgres.session() as sess:
        rows = (
            (
                await sess.execute(
                    select(PatternLibrary)
                    .where(PatternLibrary.is_active.is_(True))
                    .order_by(PatternLibrary.success_rate.desc())
                    .limit(100)
                )
            )
            .scalars()
            .all()
        )

    return {
        "count": len(rows),
        "items": [
            {
                "id": str(r.id),
                "error_class": r.error_class,
                "language": r.language,
                "success_rate": r.success_rate,
                "times_used": r.times_used,
                "last_used_at": r.last_used_at.isoformat() if r.last_used_at else None,
            }
            for r in rows
        ],
    }


@router.post("/reindex", summary="Trigger Qdrant re-index", dependencies=[Depends(_require_admin)])
async def admin_reindex(
    service: str = Query("dara-self"),
    repo_path: str = Query("."),
) -> dict:
    """Enqueue a repo re-index task via Celery."""
    from pathlib import Path

    from patch.workspace_manager import safe_join

    try:
        workspace_root = Path(os.path.abspath(get_settings().workspace_mirror_dir or os.getcwd()))
        cwd_root = Path(os.getcwd()).resolve()
        if repo_path in (".", "./"):
            validated_path = str(cwd_root)
        else:
            try:
                validated_path = str(safe_join(cwd_root, repo_path))
            except ValueError:
                validated_path = str(safe_join(workspace_root, repo_path))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid repo_path: {exc}") from exc

    try:
        from workers.tasks import index_repository

        task = index_repository.delay(validated_path, service, [".py"])
        logger.info("admin_reindex: enqueued task_id=%s service=%s", task.id, service)
        return {"task_id": task.id, "status": "enqueued", "service": service}
    except Exception as e:
        logger.warning("admin_reindex: Celery unavailable: %s", e)
        raise HTTPException(status_code=503, detail=f"Celery not available: {e}") from e


@router.get(
    "/pipeline/{error_id}", summary="Full pipeline state", dependencies=[Depends(_require_admin)]
)
async def admin_pipeline(error_id: str) -> dict:
    """Returns error + pipeline run + associated fix for a given error_id."""
    parsed_id = _parse_uuid(error_id, "error_id")
    postgres = get_postgres()
    redis = get_redis()

    error = await postgres.get_error(str(parsed_id))
    if not error:
        raise HTTPException(status_code=404, detail="Error not found")

    # Get Redis pipeline state
    redis_state = {}
    try:
        redis_state = await redis.get_pipeline_state(error_id) or {}
    except Exception:
        pass

    return {
        "error": {
            "id": str(error.id),
            "error_class": error.error_class,
            "message": error.message,
            "service": error.service,
            "severity": error.severity,
            "status": error.status,
            "created_at": error.created_at.isoformat(),
            "signature": error.signature,
        },
        "redis_state": redis_state,
    }


@router.get("/audit", summary="Recent audit log events", dependencies=[Depends(_require_admin)])
async def admin_audit(
    limit: int = Query(50, ge=1, le=200),
    action: str | None = Query(None),
) -> dict:
    """Returns the most recent audit log entries."""
    from sqlalchemy import select

    from storage.models import AuditLog

    postgres = get_postgres()
    async with postgres.session() as sess:
        q = select(AuditLog).order_by(AuditLog.created_at.desc()).limit(limit)
        if action:
            q = q.where(AuditLog.action == action)
        rows = (await sess.execute(q)).scalars().all()

    return {
        "count": len(rows),
        "items": [
            {
                "id": str(r.id),
                "action": r.action,
                "fix_id": r.resource_id or "",
                "error_class": (r.extra_data or {}).get("error_class", ""),
                "reviewer": r.actor or "system",
                "comment": (r.extra_data or {}).get("comment")
                or (r.after_state or {}).get("reviewer_notes", ""),
                "resource_type": r.resource_type or "",
                "created_at": r.created_at.isoformat(),
                # XAI fields
                "confidence": (r.extra_data or {}).get("confidence")
                or (r.after_state or {}).get("confidence"),
                "strategy": (r.extra_data or {}).get("strategy")
                or (r.after_state or {}).get("strategy", ""),
                "pr_url": (r.after_state or {}).get("pr_url", ""),
                "before_outcome": (r.before_state or {}).get("outcome", ""),
                "after_outcome": (r.after_state or {}).get("outcome", ""),
                "decision_factors": _decision_factors(
                    r.action, r.extra_data or {}, r.after_state or {}
                ),
            }
            for r in rows
        ],
    }


def _decision_factors(action: str, extra: dict, after: dict) -> list[dict]:
    """Synthesise human-readable decision factors from stored state for XAI."""
    factors = []
    conf = extra.get("confidence") or after.get("confidence")
    strategy = extra.get("strategy") or after.get("strategy", "")
    if conf is not None:
        pct = int(float(conf) * 100) if float(conf) <= 1 else int(float(conf))
        threshold = "above" if pct >= 70 else "below"
        factors.append(
            {
                "label": "AI Confidence",
                "value": f"{pct}%",
                "note": f"{threshold} 70% auto-merge threshold",
            }
        )
    if strategy:
        factors.append(
            {
                "label": "Strategy Used",
                "value": strategy,
                "note": "Model selected based on error class & pattern history",
            }
        )
    if action == "fix_approved":
        factors.append(
            {
                "label": "Human Decision",
                "value": "Approved",
                "note": "Reviewer accepted patch — triggers PR creation",
            }
        )
    elif action == "fix_rejected":
        factors.append(
            {
                "label": "Human Decision",
                "value": "Rejected",
                "note": "Reviewer rejected — fix returned to pending queue",
            }
        )
    comment = extra.get("comment") or after.get("reviewer_notes", "")
    if comment:
        factors.append(
            {"label": "Reviewer Note", "value": comment, "note": "Explicit rationale logged"}
        )
    return factors


@router.get(
    "/strategies",
    summary="Strategy variants (synthesized from fixes)",
    dependencies=[Depends(_require_admin)],
)
async def admin_strategies() -> dict:
    """
    Returns strategy variant performance synthesized from Fix records.
    Groups fixes by (error_class, strategy) and computes acceptance rate.
    """
    from sqlalchemy import case as sa_case
    from sqlalchemy import func, select

    from storage.models import Error, Fix

    postgres = get_postgres()
    async with postgres.session() as sess:
        # Join Fix → Error to get error_class per fix
        rows = (
            await sess.execute(
                select(
                    Fix.strategy,
                    Error.error_class,
                    func.count(Fix.id).label("total_uses"),
                    func.sum(
                        sa_case((Fix.outcome.in_(("accepted", "auto_merged")), 1), else_=0)
                    ).label("accepted"),
                    func.avg(Fix.confidence).label("avg_confidence"),
                    func.max(Fix.created_at).label("last_used"),
                )
                .join(Error, Fix.error_id == Error.id, isouter=True)
                .group_by(Fix.strategy, Error.error_class)
                .order_by(func.count(Fix.id).desc())
                .limit(50)
            )
        ).all()

    items = []
    for i, r in enumerate(rows):
        total = r.total_uses or 0
        accepted = int(r.accepted or 0)
        rate = round((accepted / total * 100) if total > 0 else 0, 1)
        items.append(
            {
                "id": f"strat-{i}",
                "error_class": r.error_class or "unknown",
                "variant_name": r.strategy or "unknown",
                "status": "active" if rate >= 50 else "testing",
                "acceptance_rate": rate,
                "total_uses": total,
                "success_rate": round(float(r.avg_confidence or 0) * 100, 1),
                "generated_by": "llm",
                "created_at": r.last_used.isoformat() if r.last_used else "",
            }
        )

    return {"total": len(items), "items": items}


@router.get(
    "/throughput",
    summary="Pipeline throughput (last 60min, 5min buckets)",
    dependencies=[Depends(_require_admin)],
)
async def admin_throughput() -> dict:
    """
    Returns 12 five-minute buckets covering the last 60 minutes.
    Each bucket has: label (HH:MM), ingested (error count), fixed (accepted fix count).
    Derived from real Error and Fix rows in Postgres.
    """
    from datetime import datetime, timedelta

    from sqlalchemy import func, select

    from storage.models import Error, Fix

    postgres = get_postgres()
    now = datetime.now(UTC)
    since = now - timedelta(minutes=60)
    bucket_starts = [now - timedelta(minutes=(i + 1) * 5) for i in range(11, -1, -1)]
    ingested_counts = [0] * 12
    fixed_counts = [0] * 12

    def _bucket_index(ts: datetime) -> int | None:
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
        delta_min = (now - ts).total_seconds() / 60.0
        if delta_min < 0 or delta_min > 60:
            return None
        idx_from_end = min(int(delta_min // 5), 11)
        return 11 - idx_from_end

    async with postgres.session() as sess:
        try:
            err_rows = (
                await sess.execute(
                    select(
                        func.date_trunc("minute", Error.created_at).label("minute"),
                        func.count(Error.id).label("cnt"),
                    )
                    .where(Error.created_at >= since)
                    .group_by(func.date_trunc("minute", Error.created_at))
                )
            ).all()
            fix_rows = (
                await sess.execute(
                    select(
                        func.date_trunc("minute", Fix.approved_at).label("minute"),
                        func.count(Fix.id).label("cnt"),
                    )
                    .where(
                        Fix.outcome.in_(("accepted", "auto_merged")),
                        Fix.approved_at >= since,
                    )
                    .group_by(func.date_trunc("minute", Fix.approved_at))
                )
            ).all()
            for r in err_rows:
                if r.minute is not None:
                    b = _bucket_index(r.minute)
                    if b is not None:
                        ingested_counts[b] += int(r.cnt or 0)
            for r in fix_rows:
                if r.minute is not None:
                    b = _bucket_index(r.minute)
                    if b is not None:
                        fixed_counts[b] += int(r.cnt or 0)
        except Exception:
            await sess.rollback()
            err_ts_rows = (
                (await sess.execute(select(Error.created_at).where(Error.created_at >= since)))
                .scalars()
                .all()
            )
            fix_ts_rows = (
                (
                    await sess.execute(
                        select(Fix.approved_at).where(
                            Fix.outcome.in_(("accepted", "auto_merged")),
                            Fix.approved_at >= since,
                        )
                    )
                )
                .scalars()
                .all()
            )
            for ts in err_ts_rows:
                if ts is not None:
                    b = _bucket_index(ts)
                    if b is not None:
                        ingested_counts[b] += 1
            for ts in fix_ts_rows:
                if ts is not None:
                    b = _bucket_index(ts)
                    if b is not None:
                        fixed_counts[b] += 1

    buckets = [
        {
            "label": bucket_starts[i].strftime("%H:%M"),
            "ingested": ingested_counts[i],
            "fixed": fixed_counts[i],
        }
        for i in range(12)
    ]

    return {"buckets": buckets}


@router.get(
    "/errors-by-class",
    summary="Error count grouped by error_class",
    dependencies=[Depends(_require_admin)],
)
async def admin_errors_by_class() -> dict:
    """
    Returns error counts grouped by error_class, sorted descending.
    Used for the 'errors by class' bar chart on the dashboard.
    """
    from sqlalchemy import func, select

    from storage.models import Error

    postgres = get_postgres()
    async with postgres.session() as sess:
        rows = (
            await sess.execute(
                select(Error.error_class, func.count(Error.id).label("count"))
                .group_by(Error.error_class)
                .order_by(func.count(Error.id).desc())
            )
        ).all()

    return {"items": [{"class": r.error_class or "unknown", "count": r.count} for r in rows]}


# ═════════════════════════════════════════════════════════════════════
# PHASE 2 ENDPOINTS
# ═════════════════════════════════════════════════════════════════════


@router.get("/anomalies", summary="Active anomaly alerts", dependencies=[Depends(_require_admin)])
async def admin_anomalies(hours: int = Query(4, ge=1, le=48)) -> dict:
    """
    Returns unresolved anomaly alerts from the last N hours.
    Fallback: if no alerts exist (AnomalyDetector hasn't run yet), computes
    a live rate-spike check by comparing the last-10-min error rate to
    the rolling 1-hour baseline — no TimescaleDB required.
    """
    from datetime import datetime as dt
    from datetime import timedelta

    from sqlalchemy import func, select, text

    from storage.models import Error

    postgres = get_postgres()
    cutoff = dt.now(UTC) - timedelta(hours=hours)

    stored = []
    async with postgres.session() as sess:
        # Try to read from anomaly_alerts table (may not exist yet)
        try:
            rows = (
                (
                    await sess.execute(
                        text("""
                    SELECT id, service_name, alert_type, metric_name,
                           current_value, baseline_value, z_score,
                           severity, triggered_at
                    FROM anomaly_alerts
                    WHERE triggered_at >= :cutoff
                      AND resolved_at IS NULL
                    ORDER BY triggered_at DESC
                    LIMIT 20
                """),
                        {"cutoff": cutoff},
                    )
                )
                .mappings()
                .all()
            )
            stored = [
                {
                    "id": str(r["id"]),
                    "service_name": r["service_name"],
                    "alert_type": r["alert_type"],
                    "severity": r["severity"],
                    "current_value": float(r["current_value"]),
                    "baseline_value": float(r["baseline_value"])
                    if r["baseline_value"] is not None
                    else None,
                    "z_score": float(r["z_score"]) if r["z_score"] is not None else None,
                    "triggered_at": r["triggered_at"].isoformat(),
                    "message": f"{r['alert_type']} on {r['service_name']}",
                }
                for r in rows
            ]
        except Exception as tbl_err:
            await sess.rollback()
            logger.debug("anomaly_alerts table not available: %s", tbl_err)

        # Live rate-spike fallback (always runs)
        live_anomalies = []
        now = dt.now(UTC)
        window_start = now - timedelta(minutes=10)
        baseline_start = now - timedelta(hours=1)
        baseline_end = now - timedelta(minutes=10)

        recent_count = (
            await sess.scalar(select(func.count(Error.id)).where(Error.created_at >= window_start))
            or 0
        )
        baseline_count = (
            await sess.scalar(
                select(func.count(Error.id)).where(
                    Error.created_at >= baseline_start,
                    Error.created_at < baseline_end,
                )
            )
            or 0
        )

        recent_rate = recent_count / 10.0
        baseline_rate = baseline_count / 50.0

        if baseline_rate > 0 and recent_rate >= baseline_rate * 2.0:
            live_anomalies.append(
                {
                    "id": "live-rate-spike",
                    "service_name": "all",
                    "alert_type": "error_rate_surge",
                    "severity": "critical" if recent_rate >= baseline_rate * 3 else "warning",
                    "current_value": round(recent_rate, 2),
                    "baseline_value": round(baseline_rate, 2),
                    "z_score": round((recent_rate - baseline_rate) / max(baseline_rate, 0.01), 2),
                    "triggered_at": now.isoformat(),
                    "message": f"Error rate {recent_rate:.1f}/min is {recent_rate / max(baseline_rate, 0.01):.1f}x the 1h baseline ({baseline_rate:.1f}/min)",
                }
            )

    all_alerts = stored + live_anomalies
    return {
        "count": len(all_alerts),
        "has_anomalies": len(all_alerts) > 0,
        "items": all_alerts,
    }


@router.get(
    "/confidence-trend",
    summary="Weekly acceptance rate trend",
    dependencies=[Depends(_require_admin)],
)
async def admin_confidence_trend(weeks: int = Query(8, ge=2, le=26)) -> dict:
    """
    Returns per-ISO-week acceptance rate and average confidence for the last N weeks.
    Used for the trend line chart on the Strategy page.
    """
    from datetime import datetime as dt
    from datetime import timedelta

    from sqlalchemy import case as sa_case
    from sqlalchemy import func, select

    from storage.models import Fix

    postgres = get_postgres()
    since = dt.now(UTC) - timedelta(weeks=weeks)

    buckets = []
    async with postgres.session() as sess:
        try:
            rows = (
                await sess.execute(
                    select(
                        func.date_trunc("week", Fix.created_at).label("week"),
                        func.count(Fix.id).label("total"),
                        func.sum(
                            sa_case((Fix.outcome.in_(("accepted", "auto_merged")), 1), else_=0)
                        ).label("accepted"),
                        func.avg(Fix.confidence).label("avg_confidence"),
                    )
                    .where(Fix.created_at >= since)
                    .group_by(func.date_trunc("week", Fix.created_at))
                    .order_by(func.date_trunc("week", Fix.created_at))
                )
            ).all()

            for r in rows:
                total = r.total or 1
                accepted = int(r.accepted or 0)
                buckets.append(
                    {
                        "week": r.week.strftime("%Y-W%V") if r.week else "",
                        "week_start": r.week.isoformat() if r.week else "",
                        "total": total,
                        "accepted": accepted,
                        "acceptance_rate": round(accepted / total * 100, 1),
                        "avg_confidence": round(float(r.avg_confidence or 0) * 100, 1),
                    }
                )
        except Exception as e:
            await sess.rollback()
            logger.warning("confidence-trend query failed: %s — returning empty", e)
            # Fallback: return a simple approved/total count without week grouping
            try:
                total = (
                    await sess.scalar(select(func.count(Fix.id)).where(Fix.created_at >= since))
                    or 0
                )
                accepted = (
                    await sess.scalar(
                        select(func.count(Fix.id)).where(
                            Fix.created_at >= since, Fix.outcome.in_(("accepted", "auto_merged"))
                        )
                    )
                    or 0
                )
                if total > 0:
                    from datetime import datetime as dt2

                    buckets.append(
                        {
                            "week": dt2.now(UTC).strftime("%Y-W%V"),
                            "week_start": since.isoformat(),
                            "total": total,
                            "accepted": accepted,
                            "acceptance_rate": round(accepted / total * 100, 1),
                            "avg_confidence": 0,
                        }
                    )
            except Exception:
                pass

    return {"weeks": weeks, "buckets": buckets}


@router.get(
    "/export/fine-tuning", summary="Fine-tuning data export", dependencies=[Depends(_require_admin)]
)
async def admin_export_fine_tuning(
    dry_run: bool = Query(True),
    days: int = Query(30, ge=1, le=365),
) -> dict:
    """
    Triggers the FineTuningExporter to build an OpenAI-format JSONL
    dataset from approved, high-confidence fix pairs.
    dry_run=True previews the export without writing to MinIO.
    """
    from datetime import datetime as dt
    from datetime import timedelta

    try:
        from export.fine_tuning_exporter import FineTuningExporter

        postgres = get_postgres()
        exporter = FineTuningExporter(postgres=postgres)
        since = dt.now(UTC) - timedelta(days=days)
        result = await exporter.export(since_timestamp=since, dry_run=dry_run)
        return {
            "status": result.status if result else "error",
            "run_id": result.run_id if result else None,
            "triple_count": result.triple_count if result else 0,
            "skipped_count": result.skipped_count if result else 0,
            "minio_path": result.minio_path if result else None,
            "dry_run": dry_run,
            "days": days,
            "error_message": result.error_message if result else "Export failed",
        }
    except Exception as e:
        logger.error("Fine-tuning export error: %s", e)
        return {
            "status": "error",
            "triple_count": 0,
            "skipped_count": 0,
            "dry_run": dry_run,
            "error_message": str(e),
        }


@router.post(
    "/errors/{error_id}/analyse",
    status_code=202,
    summary="Trigger on-demand pipeline analysis",
    dependencies=[Depends(_require_admin)],
)
async def admin_analyse_error(error_id: str) -> dict:
    """
    Enqueue an error through the full DARA pipeline immediately.
    Returns 202 with a task_id. Poll GET /admin/errors/{error_id}
    for status — 'analyzing' → 'fixed' | 'escalated'.
    """
    parsed_id = str(_parse_uuid(error_id, "error_id"))
    postgres = get_postgres()

    claimed = await postgres.claim_error_for_analysis(parsed_id)
    if not claimed:
        error = await postgres.get_error(parsed_id)
        if not error:
            raise HTTPException(status_code=404, detail="Error not found")
        return {
            "status": "skipped",
            "reason": f"Error is already in state '{error.status}'",
            "error_id": parsed_id,
        }

    # Try Celery first (non-blocking), fall back to tracked background run
    task_id = None
    try:
        from workers.tasks import analyze_error

        result = analyze_error.delay(parsed_id, priority="P1")
        task_id = result.id
        logger.info("Queued via Celery: task_id=%s error_id=%s", task_id, parsed_id)
    except Exception as celery_err:
        logger.warning("Celery unavailable (%s), running inline", celery_err)

        async def _run_inline():
            try:
                from agents.orchestrator import Orchestrator
                from api.events.broadcaster import get_broadcaster
                from config.llm_router import get_llm_router
                from storage.redis_client import get_redis

                redis = get_redis()
                llm = get_llm_router(redis_client=redis.client)
                orch = Orchestrator(postgres=postgres, redis=redis, llm_router=llm, repo_path=".")
                res = await orch.run(parsed_id)
                await get_broadcaster().publish(
                    {
                        "type": "fix.new",
                        "error_id": parsed_id,
                        "status": res.status,
                        "fix_id": res.fix_id,
                    }
                )
                logger.info("Inline pipeline done: %s → %s", parsed_id, res.status)
            except Exception as e:
                logger.error("Inline pipeline failed for %s: %s", parsed_id, e)
                try:
                    await postgres.update_error_status(parsed_id, "failed")
                except Exception as reset_err:
                    logger.warning("Could not reset error %s to failed: %s", parsed_id, reset_err)

        bg_task = asyncio.create_task(_run_inline())
        _background_tasks.add(bg_task)
        bg_task.add_done_callback(_background_tasks.discard)
        task_id = f"inline-{parsed_id[:8]}"

    # Publish SSE event — client knows analysis started
    try:
        from api.events.broadcaster import get_broadcaster

        await get_broadcaster().publish(
            {
                "type": "error.analyzing",
                "error_id": parsed_id,
                "task_id": task_id,
            }
        )
    except Exception:
        pass

    return {
        "status": "queued",
        "error_id": parsed_id,
        "task_id": task_id,
        "poll": f"/api/v1/admin/errors/{parsed_id}",
    }


# ═════════════════════════════════════════════════════════════════════
# PHASE 3 ENDPOINTS
# ═════════════════════════════════════════════════════════════════════


@router.get("/workers", summary="Celery worker status", dependencies=[Depends(_require_admin)])
async def admin_workers() -> dict:
    """
    Returns live Celery worker status, active tasks, and queue lengths.
    Uses celery inspect.
    """
    try:
        # Make the blocking Celery calls async-friendly
        import asyncio

        from workers.main import celery_app

        loop = asyncio.get_running_loop()

        # We use a timeout to prevent hanging if Celery is down
        def _get_stats():
            i = celery_app.control.inspect(timeout=1.0)
            return {
                "active": i.active() or {},
                "reserved": i.reserved() or {},
                "stats": i.stats() or {},
                "ping": i.ping() or {},
            }

        data = await loop.run_in_executor(None, _get_stats)

        workers = []
        for worker_name, stats in data["stats"].items():
            active_tasks = data["active"].get(worker_name, [])
            workers.append(
                {
                    "name": worker_name,
                    "status": "online" if worker_name in data["ping"] else "offline",
                    "concurrency": stats.get("pool", {}).get("max-concurrency", 0),
                    "active_tasks": len(active_tasks),
                    "processed": stats.get("total", {}).get("workers.tasks.analyze_error", 0),
                    "tasks": [
                        {
                            "id": t.get("id"),
                            "name": t.get("name"),
                            "args": t.get("args"),
                            "time_start": t.get("time_start"),
                        }
                        for t in active_tasks
                    ],
                }
            )

        return {
            "status": "ok",
            "workers": workers,
            "total_active": sum(w["active_tasks"] for w in workers),
            "total_processed": sum(w["processed"] for w in workers),
        }
    except Exception as e:
        logger.error("Failed to fetch worker stats: %s", e)
        return {"status": "error", "error": str(e), "workers": []}


@router.get(
    "/search",
    summary="Global search across errors/fixes/audit",
    dependencies=[Depends(_require_admin)],
)
async def admin_search(q: str = Query(..., min_length=2, max_length=200)) -> dict:
    """
    Searches errors (message, error_class, service), fixes (strategy, outcome),
    and audit logs (action, actor) for the given query string.
    Returns up to 25 results grouped by type.
    """
    from sqlalchemy import func, or_, select

    from storage.models import AuditLog, Error, Fix

    postgres = get_postgres()
    term = f"%{q.lower()}%"
    results = []

    async with postgres.session() as sess:
        # Errors
        err_rows = (
            await sess.execute(
                select(
                    Error.id,
                    Error.error_class,
                    Error.message,
                    Error.service,
                    Error.status,
                    Error.created_at,
                )
                .where(
                    or_(
                        func.lower(Error.message).like(term),
                        func.lower(Error.error_class).like(term),
                        func.lower(Error.service).like(term),
                    )
                )
                .order_by(Error.created_at.desc())
                .limit(10)
            )
        ).all()

        for r in err_rows:
            results.append(
                {
                    "type": "error",
                    "id": str(r.id),
                    "title": r.error_class or "unknown",
                    "subtitle": (r.message or "")[:120],
                    "href": f"/errors?highlight={r.id}",
                    "meta": r.status,
                }
            )

        # Fixes
        from sqlalchemy import String as SAString

        fix_rows = (
            await sess.execute(
                select(
                    Fix.id, Fix.error_id, Fix.strategy, Fix.outcome, Fix.confidence, Fix.created_at
                )
                .where(
                    or_(
                        func.lower(Fix.strategy).like(term),
                        func.lower(Fix.outcome).like(term),
                        func.lower(Fix.error_id.cast(SAString)).like(term),
                    )
                )
                .order_by(Fix.created_at.desc())
                .limit(10)
            )
        ).all()

        for r in fix_rows:
            results.append(
                {
                    "type": "fix",
                    "id": str(r.id),
                    "title": f"fix · {r.strategy}",
                    "subtitle": f"error: {str(r.error_id)[:14]}… | outcome: {r.outcome or 'pending'}",
                    "href": f"/fixes?highlight={r.id}",
                    "meta": f"{int((r.confidence or 0) * 100)}%" if r.confidence else None,
                }
            )

        # Audit log
        try:
            audit_rows = (
                await sess.execute(
                    select(
                        AuditLog.id,
                        AuditLog.action,
                        AuditLog.actor,
                        AuditLog.resource_id,
                        AuditLog.created_at,
                    )
                    .where(
                        or_(
                            func.lower(AuditLog.action).like(term),
                            func.lower(AuditLog.actor).like(term),
                        )
                    )
                    .order_by(AuditLog.created_at.desc())
                    .limit(5)
                )
            ).all()

            for r in audit_rows:
                results.append(
                    {
                        "type": "audit",
                        "id": str(r.id),
                        "title": r.action or "audit event",
                        "subtitle": f"by {r.actor or 'system'} · resource: {str(r.resource_id or '')[:14]}",
                        "href": "/audit",
                        "meta": None,
                    }
                )
        except Exception:
            pass  # AuditLog may not exist yet

    return {"query": q, "total": len(results), "results": results}


@router.get(
    "/rate-limits", summary="Redis rate-limit counters", dependencies=[Depends(_require_admin)]
)
async def admin_rate_limits() -> dict:
    """
    Reads all rate-limit keys from Redis (pattern: ratelimit:*).
    Returns hit counts, limits, TTL, and blocked status.
    Falls back gracefully if no keys exist.
    """
    redis = get_redis()
    entries = []

    try:
        client = redis.client
        keys = []
        async for key in client.scan_iter(match="ratelimit:*", count=100):
            keys.append(key)
            if len(keys) >= 100:
                break

        if keys:
            async with client.pipeline(transaction=False) as pipe:
                for key in keys:
                    pipe.get(key)
                    pipe.ttl(key)
                results = await pipe.execute()

            settings = get_settings()
            limit = getattr(settings, "rate_limit_per_minute", 100)
            window = 60

            for idx, key in enumerate(keys):
                key_str = key.decode() if isinstance(key, bytes) else key
                try:
                    val = results[idx * 2]
                    ttl = results[idx * 2 + 1]
                    hits = int(val or 0)

                    # Parse key: ratelimit:<endpoint>:<identifier>
                    parts = key_str.split(":", 2)
                    endpoint = parts[1] if len(parts) > 1 else ""
                    identifier = parts[2] if len(parts) > 2 else key_str

                    entries.append(
                        {
                            "key": key_str,
                            "endpoint": endpoint,
                            "identifier": identifier,
                            "hits": hits,
                            "limit": limit,
                            "window_seconds": window,
                            "blocked": hits >= limit,
                            "ttl_seconds": max(int(ttl or 0), 0),
                        }
                    )
                except Exception:
                    continue

        blocked = sum(1 for e in entries if e["blocked"])
        return {
            "status": "ok",
            "total_keys": len(entries),
            "blocked_count": blocked,
            "entries": sorted(entries, key=lambda e: e["hits"], reverse=True),
        }

    except Exception as exc:
        logger.error("rate-limits error: %s", exc)
        return {
            "status": "error",
            "error": str(exc),
            "total_keys": 0,
            "blocked_count": 0,
            "entries": [],
        }


# ── Pattern Auto-Promotion (Feature 16) ───────────────────────────────────────

_PROMO_THRESHOLD_TIMES_USED = 3  # minimum times_used to be eligible
_PROMO_THRESHOLD_SUCCESS_RATE = 0.75  # minimum success_rate (0-1) to be eligible


@router.get(
    "/patterns/promotion-candidates",
    summary="Patterns eligible for auto-promotion",
    dependencies=[Depends(_require_admin)],
)
async def pattern_promotion_candidates() -> dict:
    """
    Returns inactive PatternLibrary entries that meet both promotion thresholds:
      • times_used >= 3
      • success_rate >= 0.75
    These are "pending" patterns that can be promoted to is_active=True.
    """
    from sqlalchemy import select

    from storage.models import PatternLibrary

    postgres = get_postgres()
    async with postgres.session() as sess:
        rows = (
            (
                await sess.execute(
                    select(PatternLibrary)
                    .where(
                        PatternLibrary.is_active == False,  # noqa: E712
                        PatternLibrary.times_used >= _PROMO_THRESHOLD_TIMES_USED,
                        PatternLibrary.success_rate >= _PROMO_THRESHOLD_SUCCESS_RATE,
                    )
                    .order_by(PatternLibrary.success_rate.desc())
                )
            )
            .scalars()
            .all()
        )

    candidates = [
        {
            "id": str(r.id),
            "error_class": r.error_class,
            "language": r.language,
            "times_used": r.times_used,
            "success_rate": round(r.success_rate, 3),
            "created_at": r.created_at.isoformat() if r.created_at else None,
            "last_used_at": r.last_used_at.isoformat() if r.last_used_at else None,
            "fix_template_preview": (r.fix_template or "")[:200],
        }
        for r in rows
    ]

    return {
        "thresholds": {
            "min_times_used": _PROMO_THRESHOLD_TIMES_USED,
            "min_success_rate": _PROMO_THRESHOLD_SUCCESS_RATE,
        },
        "candidate_count": len(candidates),
        "candidates": candidates,
    }


@router.post(
    "/patterns/auto-promote",
    summary="Auto-promote eligible patterns to active",
    dependencies=[Depends(_require_admin)],
)
async def pattern_auto_promote(dry_run: bool = Query(default=False)) -> dict:
    """
    Promotes all eligible inactive patterns (times_used >= 3, success_rate >= 0.75)
    to is_active=True.  Writes one AuditLog entry per promoted pattern.
    Returns the list of promoted pattern IDs.

    Pass ?dry_run=true to preview without writing.
    """
    from sqlalchemy import select

    from storage.models import AuditLog, PatternLibrary

    postgres = get_postgres()
    promoted = []

    async with postgres.session() as sess:
        rows = (
            (
                await sess.execute(
                    select(PatternLibrary).where(
                        PatternLibrary.is_active == False,  # noqa: E712
                        PatternLibrary.times_used >= _PROMO_THRESHOLD_TIMES_USED,
                        PatternLibrary.success_rate >= _PROMO_THRESHOLD_SUCCESS_RATE,
                    )
                )
            )
            .scalars()
            .all()
        )

        if not dry_run:
            for pattern in rows:
                pattern.is_active = True
                sess.add(pattern)

                # Write audit entry
                try:
                    audit = AuditLog(
                        action="pattern_auto_promoted",
                        actor="dara-system",
                        resource_type="pattern_library",
                        resource_id=str(pattern.id),
                        before_state={"is_active": False},
                        after_state={
                            "is_active": True,
                            "times_used": pattern.times_used,
                            "success_rate": pattern.success_rate,
                        },
                        extra_data={
                            "error_class": pattern.error_class,
                            "threshold_times_used": _PROMO_THRESHOLD_TIMES_USED,
                            "threshold_success_rate": _PROMO_THRESHOLD_SUCCESS_RATE,
                        },
                    )
                    sess.add(audit)
                except Exception as audit_exc:
                    logger.warning(
                        "Could not write audit for pattern %s: %s", pattern.id, audit_exc
                    )

        promoted = [
            {
                "id": str(p.id),
                "error_class": p.error_class,
                "times_used": p.times_used,
                "success_rate": round(p.success_rate, 3),
            }
            for p in rows
        ]

    logger.info("Pattern auto-promote: dry_run=%s promoted=%d patterns", dry_run, len(promoted))

    # Broadcast SSE event so the live stream picks it up
    if not dry_run and promoted:
        try:
            from api.events.broadcaster import get_broadcaster

            await get_broadcaster().publish(
                {
                    "type": "patterns.promoted",
                    "count": len(promoted),
                    "pattern_ids": [p["id"] for p in promoted],
                }
            )
        except Exception:
            pass

    return {
        "status": "dry_run" if dry_run else "promoted",
        "promoted_count": len(promoted),
        "promoted": promoted,
    }


@router.get(
    "/patterns/stats",
    summary="Pattern library aggregate stats",
    dependencies=[Depends(_require_admin)],
)
async def pattern_stats() -> dict:
    """
    Returns aggregate stats for the pattern library:
    active count, inactive count, avg success rate, top error classes.
    """
    from sqlalchemy import case as sa_case
    from sqlalchemy import func, select

    from storage.models import PatternLibrary

    postgres = get_postgres()
    async with postgres.session() as sess:
        totals = (
            await sess.execute(
                select(
                    func.count().label("total"),
                    func.sum(
                        sa_case((PatternLibrary.is_active == True, 1), else_=0)  # noqa: E712
                    ).label("active_raw"),
                    func.sum(
                        sa_case(
                            (
                                (PatternLibrary.is_active == False)  # noqa: E712
                                & (PatternLibrary.times_used >= _PROMO_THRESHOLD_TIMES_USED)
                                & (PatternLibrary.success_rate >= _PROMO_THRESHOLD_SUCCESS_RATE),
                                1,
                            ),
                            else_=0,
                        )
                    ).label("promo_raw"),
                    func.avg(PatternLibrary.success_rate).label("avg_success_rate"),
                    func.avg(PatternLibrary.times_used).label("avg_times_used"),
                )
            )
        ).one()

        # Top 5 error classes by pattern count
        top_rows = (
            await sess.execute(
                select(PatternLibrary.error_class, func.count().label("cnt"))
                .group_by(PatternLibrary.error_class)
                .order_by(func.count().desc())
                .limit(5)
            )
        ).all()

    total = totals.total or 0
    try:
        active = int(totals.active_raw or 0)
    except Exception:
        active = 0
    try:
        candidates = int(totals.promo_raw or 0)
    except Exception:
        candidates = 0

    return {
        "total_patterns": total,
        "active_patterns": active,
        "inactive_patterns": total - active,
        "promotion_candidates": candidates,
        "avg_success_rate": round(float(totals.avg_success_rate or 0), 3),
        "avg_times_used": round(float(totals.avg_times_used or 0), 1),
        "top_error_classes": [
            {"error_class": r.error_class, "pattern_count": r.cnt} for r in top_rows
        ],
    }


# ── Multi-Repo Policy Management ──────────────────────────────────────────────


class RepoPolicyRequest(BaseModel):
    repo_full_name: str = Field(..., min_length=3, description="GitHub owner/repo slug")
    default_branch: str = Field(default="main", min_length=1)
    language: str = Field(default="python", min_length=1)
    repair_mode: str = Field(default="draft_only", pattern="^(draft_only|auto_pr|auto_merge)$")
    test_command: str | None = Field(default=None)
    auto_merge_min_confidence: float = Field(default=0.88, ge=0.0, le=1.0)
    require_repro_test: bool = Field(default=True)
    attach_repro_test: bool = Field(default=True)
    is_active: bool = Field(default=True)


@router.get(
    "/policies",
    summary="List configured repo repair policies",
    dependencies=[Depends(_require_admin)],
)
async def admin_list_policies() -> dict:
    """List all repository repair policies controlling workspace execution & PR modes."""
    postgres = get_postgres()
    items = await postgres.list_repo_policies()
    return {"count": len(items), "items": items}


@router.put(
    "/policies/{service_name}",
    summary="Create or update a service repo policy",
    dependencies=[Depends(_require_admin)],
)
async def admin_upsert_policy(service_name: str, body: RepoPolicyRequest) -> dict:
    """Create or update a service's repository mapping and PR repair mode policy."""
    postgres = get_postgres()
    saved = await postgres.upsert_repo_policy(
        {
            "service_name": service_name,
            **body.model_dump(),
        }
    )
    return {"status": "saved", "policy": saved}
