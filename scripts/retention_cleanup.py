"""
scripts/retention_cleanup.py
============================
DARA data retention cleanup — purges errors, pipeline runs, and Qdrant
vectors older than DATA_RETENTION_DAYS (default: 90 days).

Run manually or schedule as a daily cron/Celery beat task:

    # Manual:
    poetry run python scripts/retention_cleanup.py

    # Dry-run (shows what WOULD be deleted without deleting):
    poetry run python scripts/retention_cleanup.py --dry-run

    # Custom retention window:
    poetry run python scripts/retention_cleanup.py --days 30

Environment variables:
    DATA_RETENTION_DAYS   Purge errors older than N days (default: 90)
    POSTGRES_URL          PostgreSQL connection string
    QDRANT_URL            Qdrant base URL

The script is idempotent and safe to run repeatedly.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from datetime import UTC, datetime, timedelta

sys.path.insert(0, ".")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
)
logger = logging.getLogger("dara.retention")


async def purge_old_errors(pg, cutoff: datetime, dry_run: bool) -> tuple[int, list[str]]:
    """
    Delete error_events (and cascade to pipeline_runs, fixes) older than cutoff.
    Returns (count_deleted_or_matched, matching_error_ids).
    """
    from sqlalchemy import delete, func, select

    from storage.models import Error, PipelineRun

    async with pg.session() as sess:
        count_result = await sess.execute(select(func.count()).where(Error.created_at < cutoff))
        count = count_result.scalar() or 0

        if count == 0:
            logger.info("Retention: no errors older than %s", cutoff.date())
            return 0, []

        old_ids = (
            (await sess.execute(select(Error.id).where(Error.created_at < cutoff))).scalars().all()
        )
        old_id_strs = [str(eid) for eid in old_ids]

        logger.info(
            "Retention: found %d errors older than %s (%s cutoff)",
            count,
            cutoff.date(),
            "DRY RUN" if dry_run else "WILL DELETE",
        )

        if dry_run:
            return count, old_id_strs

        # Delete pipeline_runs first (foreign key constraint)
        pr_del = await sess.execute(delete(PipelineRun).where(PipelineRun.error_id.in_(old_ids)))
        logger.info("Retention: deleted %d pipeline_runs", pr_del.rowcount)

        # Delete errors (cascades to fixes and related tables)
        err_del = await sess.execute(delete(Error).where(Error.id.in_(old_ids)))
        logger.info("Retention: deleted %d errors", err_del.rowcount)

    return count, old_id_strs


async def purge_qdrant_vectors(
    cutoff: datetime, dry_run: bool, error_ids: list[str] | None = None
) -> int:
    """
    Delete Qdrant vectors for errors older than cutoff from `error_embeddings`.
    Matches both payload `created_at <= cutoff` and explicit Postgres `error_ids`.
    Returns the count of deleted (or dry-run matched) vectors.
    """
    client = None
    try:
        from qdrant_client import AsyncQdrantClient
        from qdrant_client.models import FieldCondition, Filter, PointIdsList, Range

        from config.settings import get_settings
        from storage.qdrant_client import ERROR_COLLECTION

        settings = get_settings()
        client = AsyncQdrantClient(url=settings.qdrant_url)
        collections = {c.name for c in (await client.get_collections()).collections}
        if ERROR_COLLECTION not in collections:
            logger.info(
                "Retention[Qdrant]: collection %s not present — 0 vectors", ERROR_COLLECTION
            )
            return 0

        cutoff_ts = cutoff.timestamp()
        scroll_filter = Filter(
            must=[
                FieldCondition(
                    key="created_at",
                    range=Range(lte=cutoff_ts),
                )
            ]
        )

        results, _ = await client.scroll(
            collection_name=ERROR_COLLECTION,
            scroll_filter=scroll_filter,
            limit=10000,
            with_payload=False,
            with_vectors=False,
        )
        point_ids_set = {str(r.id) for r in results}
        for eid in error_ids or []:
            point_ids_set.add(str(eid))
        point_ids = sorted(point_ids_set)
        count = len(point_ids)

        if count == 0:
            logger.info("Retention[Qdrant]: no vectors older than %s", cutoff.date())
            return 0

        logger.info(
            "Retention[Qdrant]: found %d vectors older than %s (%s)",
            count,
            cutoff.date(),
            "DRY RUN" if dry_run else "WILL DELETE",
        )

        if dry_run:
            return count

        await client.delete(
            collection_name=ERROR_COLLECTION,
            points_selector=PointIdsList(points=point_ids),
        )
        logger.info("Retention[Qdrant]: deleted %d vectors", count)
        return count

    except Exception as e:
        logger.warning("Retention[Qdrant]: skipped — %s", e)
        return 0
    finally:
        if client is not None:
            try:
                await client.close()
            except Exception:
                pass


async def main(days: int, dry_run: bool) -> int:
    cutoff = datetime.now(UTC) - timedelta(days=days)
    mode = "DRY RUN" if dry_run else "LIVE"

    logger.info("=" * 60)
    logger.info("DARA Retention Cleanup  [%s]", mode)
    logger.info("Cutoff: %s  (%d days)", cutoff.isoformat(), days)
    logger.info("=" * 60)

    try:
        from config.settings import get_settings
        from storage.postgres import PostgresClient

        pg = PostgresClient(get_settings().postgres_url)
    except Exception as e:
        logger.error("Cannot connect to Postgres: %s", e)
        return 1

    pg_deleted, old_id_strs = await purge_old_errors(pg, cutoff, dry_run)
    qd_deleted = await purge_qdrant_vectors(cutoff, dry_run, error_ids=old_id_strs)

    await pg.close()

    logger.info("=" * 60)
    logger.info("Retention summary [%s]:", mode)
    logger.info("  Postgres rows deleted : %d", pg_deleted)
    logger.info("  Qdrant vectors deleted: %d", qd_deleted)
    if dry_run:
        logger.info("  (No data was actually deleted — re-run without --dry-run)")
    logger.info("=" * 60)
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="DARA data retention cleanup")
    parser.add_argument(
        "--days",
        type=int,
        default=int(__import__("os").environ.get("DATA_RETENTION_DAYS", "90")),
        help="Purge data older than N days (default: 90 or DATA_RETENTION_DAYS env var)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be deleted without actually deleting",
    )
    args = parser.parse_args()

    if args.days < 7:
        print("ERROR: --days must be >= 7 to prevent accidental data loss")
        sys.exit(1)

    sys.exit(asyncio.run(main(days=args.days, dry_run=args.dry_run)))
