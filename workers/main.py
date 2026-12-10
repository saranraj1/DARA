"""DARA - Celery worker app with Redis broker"""

from __future__ import annotations

import logging

from celery import Celery

from config.settings import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()

celery_app = Celery(
    "dara",
    broker=settings.redis_url,
    backend=settings.redis_url,
    include=["workers.tasks", "workers.beat"],
)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_routes={
        "workers.tasks.analyze_error": {"queue": "dara:analysis"},
        "workers.tasks.index_repository": {"queue": "dara:indexing"},
        "workers.tasks.cleanup_stale_pipelines": {"queue": "dara:maintenance"},
        "workers.tasks.warm_stats_cache": {"queue": "dara:maintenance"},
        "workers.tasks.optimize_pattern_library": {"queue": "dara:maintenance"},
        "workers.tasks.strategy_monitor_scan": {"queue": "dara:maintenance"},
        "workers.tasks.run_strategy_evaluations": {"queue": "dara:maintenance"},
        "workers.tasks.run_anomaly_detection": {"queue": "dara:maintenance"},
        "workers.tasks.export_fine_tuning_data": {"queue": "dara:maintenance"},
    },
    beat_schedule={},
)

# Load periodic schedule onto celery_app
import workers.beat  # noqa: E402, F401

if __name__ == "__main__":
    celery_app.start()
