"""
DARA — Errors Router
Handles direct error ingestion and error record retrieval.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, BackgroundTasks, HTTPException, status
from fastapi.responses import JSONResponse

from api.events.broadcaster import get_broadcaster
from api.models.error_schemas import (
    ErrorIngestRequest,
    ErrorIngestResponse,
    ErrorResponse,
)
from ingestion.classifier import ErrorClassifier
from ingestion.deduplicator import ErrorDeduplicator
from ingestion.normalizer import ErrorNormalizer
from monitoring import metrics
from storage.postgres import get_postgres
from storage.redis_client import get_redis

logger = logging.getLogger(__name__)
router = APIRouter()

_normalizer = ErrorNormalizer()
_classifier = ErrorClassifier()


@router.post(
    "/errors/ingest",
    response_model=ErrorIngestResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Ingest an error for analysis",
)
async def ingest_error(
    payload: ErrorIngestRequest,
    background_tasks: BackgroundTasks,
) -> ErrorIngestResponse:
    """
    Accept an error payload, deduplicate, persist, and dispatch directly to Celery.
    """
    raw = payload.model_dump()
    raw["source"] = "direct"
    if payload.repro_test_code:
        raw["raw_payload"] = {"repro_test_code": payload.repro_test_code}

    normalized = _normalizer.normalize(raw, source="direct")
    classified = await _classifier.classify(normalized)

    postgres = get_postgres()
    deduper = ErrorDeduplicator()
    sig = deduper.compute_signature(classified)
    classified["signature"] = sig

    dedup = await deduper.check(classified, postgres)
    if dedup.is_duplicate:
        logger.info(
            "Dedup: skipping %s (sig=%s...) — existing %s is %s",
            classified["error_class"],
            sig[:12],
            dedup.existing_error_id,
            dedup.existing_status,
        )
        metrics.duplicates_detected.labels(service=classified.get("service") or "unknown").inc()
        return ErrorIngestResponse(
            id=dedup.existing_error_id,
            deduplicated=True,
            existing_status=dedup.existing_status,
        )

    error_id = await postgres.save_error(classified)
    metrics.errors_ingested.labels(
        service=classified.get("service") or "unknown",
        severity=classified.get("severity") or "medium",
    ).inc()

    await postgres.create_pipeline_run(error_id)

    # Dispatch directly to Celery analysis queue
    try:
        from workers.tasks import analyze_error

        analyze_error.apply_async(
            args=[error_id, classified.get("priority", "P2")],
            task_id=f"analyze:{error_id}",
        )
    except Exception as e:
        logger.warning("Celery dispatch failed — error persisted as pending: %s", e)

    try:
        await get_broadcaster().publish(
            {
                "type": "error.new",
                "error_id": error_id,
                "error_class": classified["error_class"],
                "service": classified.get("service") or "unknown",
                "severity": classified.get("severity") or "medium",
            }
        )
    except Exception:
        pass

    logger.info(
        "Error ingested", extra={"error_id": error_id, "error_class": classified["error_class"]}
    )
    return ErrorIngestResponse(id=error_id, deduplicated=False)


@router.get(
    "/errors/{error_id}",
    response_model=ErrorResponse,
    summary="Get error by ID",
)
async def get_error(error_id: str) -> ErrorResponse:
    postgres = get_postgres()
    try:
        error = await postgres.get_error(error_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=422, detail="Invalid error_id format (must be a UUID)"
        ) from exc
    if not error:
        raise HTTPException(status_code=404, detail="Error not found")
    return ErrorResponse(
        id=error.id,
        error_class=error.error_class,
        message=error.message,
        severity=error.severity,
        status=error.status,
        service=error.service,
        auto_fix_eligible=error.auto_fix_eligible,
        created_at=error.created_at,
        resolved_at=error.resolved_at,
    )


@router.get("/errors/{error_id}/analysis", summary="Get root cause analysis for an error")
async def get_analysis(error_id: str) -> JSONResponse:
    try:
        redis = get_redis()
        cached = await redis.get_json(f"analysis:{error_id}")
        if cached:
            return JSONResponse(cached)
    except Exception:
        pass

    postgres = get_postgres()
    try:
        error = await postgres.get_error(error_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=422, detail="Invalid error_id format (must be a UUID)"
        ) from exc
    if not error:
        raise HTTPException(status_code=404, detail="Error not found")

    if error.status in ("pending", "analyzing", "fixing", "validating"):
        return JSONResponse(
            {"error_id": error_id, "status": error.status, "message": "Analysis in progress"},
            status_code=202,
        )

    latest_run = await postgres.get_latest_pipeline_run(error_id)
    return JSONResponse(
        {
            "error_id": error_id,
            "status": error.status,
            "stage_reached": latest_run.current_stage if latest_run else None,
            "stages_completed": latest_run.stages_completed if latest_run else [],
            "escalation_trigger": latest_run.escalation_trigger if latest_run else None,
            "sandbox_iterations": latest_run.sandbox_iterations if latest_run else 0,
            "security_retries": latest_run.security_retries if latest_run else 0,
        }
    )
