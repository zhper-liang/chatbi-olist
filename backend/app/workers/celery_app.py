"""Celery 5 application configuration (SSOT Section 9.1-9.2).

Workers run with `-P threads` and deterministic application-level deadlines rather than
signal-based soft_time_limit. Global task_ignore_result=True; only chord subtasks override it.
"""

from __future__ import annotations

from celery import Celery

from app.core.config import get_settings

settings = get_settings()

WORKER_TASK_MODULES: list[str] = [
    "app.workers.agent_tasks",
    "app.workers.report_tasks",
    "app.workers.monitor_tasks",
    "app.workers.notify_tasks",
    "app.workers.batch_tasks",
    "app.workers.maintenance_tasks",
]

celery_app: Celery = Celery(
    "chatbi_olist",
    broker=settings.redis_url,
    backend=settings.redis_url,
    include=WORKER_TASK_MODULES,
)

celery_app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone="UTC",
    enable_utc=True,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    broker_transport_options={"visibility_timeout": 3600},
    task_ignore_result=True,
    result_expires=3600,
    task_default_queue="agent",
    task_routes={
        "app.workers.agent_tasks.*": {"queue": "agent"},
        "app.workers.report_tasks.*": {"queue": "report"},
        "app.workers.batch_tasks.*": {"queue": "batch"},
        "app.workers.notify_tasks.*": {"queue": "notify"},
        "app.workers.monitor_tasks.*": {"queue": "monitor"},
        "app.workers.maintenance_tasks.*": {"queue": "maintenance"},
    },
)


@celery_app.task(name="app.workers.maintenance_tasks.ping")
def ping() -> str:
    return "pong"


from app.workers.maintenance_tasks import BEAT_SCHEDULE  # noqa: E402

celery_app.conf.beat_schedule = BEAT_SCHEDULE
