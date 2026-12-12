"""Maintenance Celery tasks & Beat schedule definition (SSOT Section 4.4, 9.1).

Exports:
- `cleanup_datasets`: deletes expired `app.datasets` rows and their Parquet files under `STORAGE_DIR`.
- `BEAT_SCHEDULE`: Celery Beat schedule dict exportable by `celery_app.py`.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from app.core.config import get_settings
from app.core.database import sync_session_scope
from app.core.logging import get_logger
from app.models import Dataset

logger = get_logger(__name__)

BEAT_SCHEDULE: dict[str, dict[str, Any]] = {
    "advance-sim-clock": {
        "task": "app.workers.monitor_tasks.advance_sim_clock",
        "schedule": 5.0,
        "options": {"queue": "maintenance"},
    },
    "scan-due-real-rules": {
        "task": "app.workers.monitor_tasks.scan_due_rules",
        "schedule": 60.0,
        "args": ("real",),
        "options": {"queue": "monitor"},
    },
    "cleanup-expired-datasets": {
        "task": "app.workers.maintenance_tasks.cleanup_datasets",
        "schedule": 3600.0,
        "options": {"queue": "maintenance"},
    },
}

from app.workers.celery_app import celery_app  # noqa: E402


@celery_app.task(name="app.workers.maintenance_tasks.cleanup_datasets", queue="maintenance")
def cleanup_datasets() -> dict[str, Any]:
    """Delete expired `app.datasets` records and remove corresponding Parquet files safely."""
    settings = get_settings()
    storage_root = settings.storage_path.resolve()
    now_utc = datetime.now(UTC)

    deleted_rows = 0
    deleted_files = 0
    missing_files = 0

    with sync_session_scope() as session:
        expired = list(
            session.execute(select(Dataset).where(Dataset.expires_at <= now_utc))
            .scalars()
            .all()
        )
        for ds in expired:
            if ds.rel_path:
                try:
                    target = (storage_root / ds.rel_path).resolve()
                    if str(target).startswith(str(storage_root)):
                        if target.exists() and target.is_file():
                            target.unlink(missing_ok=True)
                            deleted_files += 1
                        else:
                            missing_files += 1
                    else:
                        logger.warning(
                            "cleanup_datasets_unsafe_path_skipped",
                            dataset_id=ds.id,
                            rel_path=ds.rel_path,
                        )
                except OSError as exc:
                    logger.warning(
                        "cleanup_datasets_file_delete_error",
                        dataset_id=ds.id,
                        rel_path=ds.rel_path,
                        error=str(exc),
                    )
            session.delete(ds)
            deleted_rows += 1

    logger.info(
        "cleanup_datasets_completed",
        deleted_rows=deleted_rows,
        deleted_files=deleted_files,
        missing_files=missing_files,
    )
    return {
        "deleted_rows": deleted_rows,
        "deleted_files": deleted_files,
        "missing_files": missing_files,
    }
