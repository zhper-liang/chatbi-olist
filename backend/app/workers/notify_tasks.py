"""Celery notification tasks with SSRF-protected webhook delivery & exponential backoff retries.

Strictly adheres to SSOT Section 4.4, Section 9.1, and Section 10.
"""

from __future__ import annotations

from typing import Any

from app.core.database import sync_session_scope
from app.core.logging import get_logger
from app.models import AlertEvent
from app.workers.celery_app import celery_app

logger = get_logger(__name__)


def _update_notify_status(alert_event_id: int, status: str) -> None:
    try:
        with sync_session_scope() as session:
            event = session.get(AlertEvent, alert_event_id)
            if event is not None:
                event.notify_status = status
    except Exception as exc:
        logger.warning(
            "alert_notify_status_update_failed",
            alert_event_id=alert_event_id,
            status=status,
            error=str(exc),
        )


@celery_app.task(
    bind=True,
    name="app.workers.notify_tasks.send_webhook",
    queue="notify",
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=5,
)
def send_webhook(
    self: Any,
    alert_event_id: int,
    webhook_url: str,
    card_payload: dict[str, Any],
) -> dict[str, Any]:
    """Deliver alert card payload via `post_webhook_safe` with backoff retries & status persistence."""
    from app.security.ssrf import SSRFError, post_webhook_safe

    try:
        status_code, response_body = post_webhook_safe(
            webhook_url,
            card_payload,
            timeout_s=5.0,
        )
    except SSRFError as exc:
        # Never retry blocked SSRF targets — mark failed permanently
        logger.warning(
            "send_webhook_ssrf_blocked",
            alert_event_id=alert_event_id,
            error=str(exc),
        )
        _update_notify_status(alert_event_id, "failed")
        return {
            "alert_event_id": alert_event_id,
            "notify_status": "failed",
            "reason": str(exc),
        }
    except Exception as exc:
        retries = int(getattr(self.request, "retries", 0) or 0)
        max_retries = int(getattr(self, "max_retries", 5) or 5)
        if retries >= max_retries:
            _update_notify_status(alert_event_id, "failed")
        logger.warning(
            "send_webhook_delivery_error",
            alert_event_id=alert_event_id,
            retries=retries,
            max_retries=max_retries,
            error=str(exc),
        )
        raise

    if 200 <= status_code < 300:
        _update_notify_status(alert_event_id, "sent")
        logger.info(
            "send_webhook_succeeded",
            alert_event_id=alert_event_id,
            http_status=status_code,
        )
        return {
            "alert_event_id": alert_event_id,
            "notify_status": "sent",
            "http_status": status_code,
        }

    retries = int(getattr(self.request, "retries", 0) or 0)
    max_retries = int(getattr(self, "max_retries", 5) or 5)
    if retries >= max_retries:
        _update_notify_status(alert_event_id, "failed")
    raise RuntimeError(
        f"Webhook returned non-2xx HTTP {status_code}: {response_body[:200]}"
    )
