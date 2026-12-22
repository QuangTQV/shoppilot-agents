"""Celery app + beat schedule."""

from __future__ import annotations

import os

from celery import Celery
from celery.schedules import crontab
from celery.signals import worker_ready

from app.core.config import get_settings

settings = get_settings()

celery_app = Celery("shoppilot", broker=settings.redis_url, backend=None, include=["app.workers.tasks"])
celery_app.conf.update(
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=4,
    task_default_queue="default",
    task_routes={"shoppilot.cs_reply": {"queue": "agents"}, "shoppilot.daily_reports": {"queue": "agents"}},
    broker_connection_retry_on_startup=True,
    timezone="Asia/Ho_Chi_Minh",
    beat_schedule={
        "reconcile": {"task": "shoppilot.reconcile_all", "schedule": float(settings.reconcile_interval_seconds)},
        "sweep-events": {"task": "shoppilot.sweep_events", "schedule": 60.0},
        "expire-drafts": {"task": "shoppilot.expire_drafts", "schedule": 60.0},
        "detect-alerts": {"task": "shoppilot.detect_alerts", "schedule": crontab(minute=5)},
        "daily-reports": {"task": "shoppilot.daily_reports", "schedule": crontab(hour=23, minute=55)},
        "verify-ledger": {"task": "shoppilot.verify_ledger", "schedule": crontab(hour=3, minute=0)},
    },
)


@worker_ready.connect
def _start_metrics_server(**_: object) -> None:
    """Expose worker metrics (prefork children share PROMETHEUS_MULTIPROC_DIR) for Prometheus."""
    port = int(os.environ.get("SHOPPILOT_WORKER_METRICS_PORT", "0"))
    if not port or not os.environ.get("PROMETHEUS_MULTIPROC_DIR"):
        return
    from prometheus_client import CollectorRegistry, multiprocess, start_http_server

    registry = CollectorRegistry()
    multiprocess.MultiProcessCollector(registry)  # type: ignore[no-untyped-call]
    start_http_server(port, registry=registry)
