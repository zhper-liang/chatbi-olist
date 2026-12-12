"""Celery tasks for SimClock replay, SKIP LOCKED rule scanning, and pure-SQL alert checking.

Strictly adheres to SSOT Section 4.4 & Section 9.1:
- `advance_sim_clock`: advances `app.sim_clock.sim_now` by 1 day when `running=True` and triggers
  `scan_due_rules.delay("sim")`.
- `scan_due_rules(source)`: resolves `now_ts` strictly from `sim_clock.sim_now` (`sim`) or UTC now (`real`),
  locks due rules with `FOR UPDATE SKIP LOCKED`, advances `next_run_at`, and dispatches `check_rule`.
- `check_rule(rule_id, force_now=...)`: pure SQL execution (0 LLM calls) via `agent_ro_connection(owner.seller_id)`,
  threshold + isolated cooldown check, idempotent `INSERT ... ON CONFLICT (rule_id, window_start) DO NOTHING`,
  optional auto-diagnosis (`kind='alert'` conversation + `run_analysis_noninteractive`), and `send_webhook`.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.core.database import sync_session_scope
from app.core.logging import get_logger
from app.models import AgentRun, AlertEvent, Conversation, Message, MonitorRule, SimClock, User
from app.services.monitor_service import (
    DEFAULT_SIM_NOW,
    compare_metric,
    compute_next_run,
    compute_window_start,
    execute_rule_scalar,
    is_in_cooldown,
    normalize_naive_utc,
)
from app.workers.celery_app import celery_app
from app.workers.notify_tasks import send_webhook

logger = get_logger(__name__)


def _parse_force_now(force_now: datetime | str | None) -> datetime | None:
    if force_now is None:
        return None
    if isinstance(force_now, datetime):
        return normalize_naive_utc(force_now)
    return normalize_naive_utc(datetime.fromisoformat(force_now))


def _resolve_now_ts(session: Any, source: Literal["sim", "real"]) -> datetime:
    if source == "sim":
        clock = session.get(SimClock, 1)
        if clock is None:
            return DEFAULT_SIM_NOW
        return normalize_naive_utc(clock.sim_now)
    if source == "real":
        return datetime.now(UTC).replace(tzinfo=None)
    raise ValueError(f"Unsupported monitor time_source: '{source}'")


def _run_alert_auto_diagnosis(
    *,
    alert_event_id: int,
    rule_id: int,
    rule_name: str,
    nl_text: str,
    metric_value: float,
    operator: str,
    threshold: float,
    now_ts: datetime,
    owner_id: int,
    owner_role: str,
    owner_seller_id: str | None,
) -> tuple[str | None, str]:
    """Create `kind='alert'` conversation + run non-interactive root-cause diagnosis."""
    diag_run_id = f"alert_{alert_event_id}_{uuid.uuid4().hex[:8]}"
    diag_query = (
        f"监控告警「{rule_name}」在 {now_ts.strftime('%Y-%m-%d %H:%M:%S')} 触发："
        f"当前指标值为 {metric_value:.4f}，触发条件为 {operator} {threshold}（原规则：{nl_text}）。"
        "请基于截至 dw.sim_now() 的数据做快速根因拆解（按州/类目/履约或差评维度定位异常来源），"
        "给出简明诊断结论与建议。"
    )

    conv_id: uuid.UUID
    with sync_session_scope() as session:
        conv = Conversation(
            user_id=owner_id,
            title=f"[告警诊断] {rule_name}"[:255],
            kind="alert",
        )
        session.add(conv)
        session.flush()
        conv_id = conv.id

        session.add(
            Message(
                conversation_id=conv_id,
                role="user",
                content=diag_query,
                run_id=diag_run_id,
            )
        )
        session.add(
            AgentRun(
                id=diag_run_id,
                conversation_id=conv_id,
                user_id=owner_id,
                status="running",
                route="analysis",
                query=diag_query,
            )
        )

    summary_text = ""
    payload_json: dict[str, Any] = {}
    run_status = "succeeded"
    error_text: str | None = None

    try:
        from app.agent.chat_graph import run_analysis_noninteractive

        result = run_analysis_noninteractive(
            diag_query,
            user_id=owner_id,
            user_role=owner_role,
            seller_id=owner_seller_id,
            run_id=diag_run_id,
            deadline_seconds=90.0,
        )
        if isinstance(result, dict):
            summary_text = str(
                result.get("answer")
                or result.get("content")
                or result.get("final_answer")
                or result.get("summary")
                or ""
            ).strip()
            payload_json = {
                "datasets": result.get("datasets") or {},
                "charts": result.get("charts") or [],
                "evidence": result.get("evidence") or [],
            }
        else:
            summary_text = str(result or "").strip()

        if not summary_text:
            summary_text = (
                f"已完成告警「{rule_name}」自动排查：指标值 {metric_value:.4f} "
                f"越过阈值 ({operator} {threshold})，建议核查核心区域与品类履约波动。"
            )
    except Exception as exc:
        run_status = "failed"
        error_text = f"{type(exc).__name__}: {exc}"[:1000]
        summary_text = (
            f"告警「{rule_name}」已触发（当前值 {metric_value:.4f} {operator} {threshold}），"
            f"自动诊断暂不可用：{error_text}"
        )
        logger.warning(
            "alert_auto_diagnosis_failed",
            alert_event_id=alert_event_id,
            rule_id=rule_id,
            error=error_text,
        )

    with sync_session_scope() as session:
        run_row = session.get(AgentRun, diag_run_id)
        if run_row is not None:
            run_row.status = run_status
            run_row.error = error_text

        session.add(
            Message(
                conversation_id=conv_id,
                role="assistant",
                content=summary_text,
                run_id=diag_run_id,
                payload_json=payload_json or None,
            )
        )
        alert_row = session.get(AlertEvent, alert_event_id)
        if alert_row is not None:
            alert_row.diagnosis_run_id = diag_run_id

    return diag_run_id, summary_text


@celery_app.task(name="app.workers.monitor_tasks.advance_sim_clock", queue="maintenance")
def advance_sim_clock() -> dict[str, Any]:
    """Advance `app.sim_clock.sim_now` by 1 day if `running=True`, then trigger `scan_due_rules('sim')`."""
    with sync_session_scope() as session:
        clock = session.execute(
            select(SimClock).where(SimClock.id == 1).with_for_update()
        ).scalar_one_or_none()
        if clock is None or not clock.running:
            return {"advanced": False, "reason": "clock_paused_or_missing"}

        clock.sim_now = normalize_naive_utc(clock.sim_now) + timedelta(days=1)
        new_sim_now = clock.sim_now

    try:
        scan_due_rules.delay("sim")
        dispatched = True
    except Exception as exc:
        dispatched = False
        logger.warning("advance_sim_clock_scan_dispatch_failed", error=str(exc))

    logger.info(
        "sim_clock_advanced",
        sim_now=new_sim_now.isoformat(),
        scan_dispatched=dispatched,
    )
    return {
        "advanced": True,
        "sim_now": new_sim_now.isoformat(),
        "scan_dispatched": dispatched,
    }


@celery_app.task(name="app.workers.monitor_tasks.scan_due_rules", queue="monitor")
def scan_due_rules(source: Literal["sim", "real"] = "sim") -> dict[str, Any]:
    """Scan active due monitor rules with `FOR UPDATE SKIP LOCKED` and dispatch `check_rule`."""
    dispatched_ids: list[int] = []
    now_iso = ""

    with sync_session_scope() as session:
        now_ts = _resolve_now_ts(session, source)
        now_iso = now_ts.isoformat()

        stmt = (
            select(MonitorRule)
            .where(
                MonitorRule.time_source == source,
                MonitorRule.is_active.is_(True),
                or_(
                    MonitorRule.next_run_at.is_(None),
                    MonitorRule.next_run_at <= now_ts,
                ),
            )
            .with_for_update(skip_locked=True)
        )
        due_rules = list(session.execute(stmt).scalars().all())
        for rule in due_rules:
            rule.next_run_at = compute_next_run(rule.cron, now_ts)
            dispatched_ids.append(rule.id)

    for rule_id in dispatched_ids:
        try:
            check_rule.delay(rule_id, force_now=now_iso)
        except Exception as exc:
            logger.warning(
                "scan_due_rules_dispatch_failed",
                rule_id=rule_id,
                source=source,
                error=str(exc),
            )

    logger.info(
        "scan_due_rules_completed",
        source=source,
        now_ts=now_iso,
        dispatched_count=len(dispatched_ids),
    )
    return {
        "source": source,
        "now_ts": now_iso,
        "dispatched_rule_ids": dispatched_ids,
    }


@celery_app.task(name="app.workers.monitor_tasks.check_rule", queue="monitor")
def check_rule(
    rule_id: int,
    *,
    force_now: datetime | str | None = None,
) -> dict[str, Any]:
    """Execute one monitor rule purely via SQL (0 LLM calls), evaluate threshold & cooldown, and alert."""
    explicit_now = _parse_force_now(force_now)

    with sync_session_scope() as session:
        rule = session.get(MonitorRule, rule_id)
        if rule is None:
            return {"rule_id": rule_id, "triggered": False, "reason": "not_found"}

        owner = session.get(User, rule.user_id)
        owner_role = owner.role if owner is not None else "analyst"
        owner_seller_id = owner.seller_id if owner is not None else None

        source: Literal["sim", "real"] = "sim" if rule.time_source == "sim" else "real"
        now_ts = explicit_now if explicit_now is not None else _resolve_now_ts(session, source)

        rule_sql = rule.sql
        rule_name = rule.name
        rule_nl_text = rule.nl_text
        rule_operator = rule.operator
        rule_threshold = float(rule.threshold)
        rule_cron = rule.cron
        rule_cooldown = int(rule.cooldown_minutes)
        rule_last_alert_at = rule.last_alert_at
        rule_auto_diagnose = bool(rule.auto_diagnose)
        rule_webhook_url = rule.webhook_url
        owner_id = rule.user_id

    # Pure SQL execution (0 LLM calls) with owner's RLS scope
    metric_value = execute_rule_scalar(rule_sql, seller_id=owner_seller_id)

    if metric_value is None:
        with sync_session_scope() as session:
            rule = session.get(MonitorRule, rule_id)
            if rule is not None:
                rule.last_value = None
        return {
            "rule_id": rule_id,
            "value": None,
            "triggered": False,
            "reason": "no_data",
            "now_ts": now_ts.isoformat(),
        }

    crossed = compare_metric(metric_value, rule_operator, rule_threshold)
    if not crossed:
        with sync_session_scope() as session:
            rule = session.get(MonitorRule, rule_id)
            if rule is not None:
                rule.last_value = metric_value
        return {
            "rule_id": rule_id,
            "value": metric_value,
            "triggered": False,
            "reason": "below_threshold",
            "now_ts": now_ts.isoformat(),
        }

    if is_in_cooldown(rule_last_alert_at, now_ts, rule_cooldown):
        with sync_session_scope() as session:
            rule = session.get(MonitorRule, rule_id)
            if rule is not None:
                rule.last_value = metric_value
        return {
            "rule_id": rule_id,
            "value": metric_value,
            "triggered": False,
            "reason": "in_cooldown",
            "now_ts": now_ts.isoformat(),
        }

    window_start = compute_window_start(rule_cron, now_ts)
    initial_notify_status = "pending" if rule_webhook_url else "skipped"

    alert_event_id: int | None = None
    with sync_session_scope() as session:
        rule = session.get(MonitorRule, rule_id)
        if rule is not None:
            rule.last_value = metric_value

        insert_stmt = (
            pg_insert(AlertEvent)
            .values(
                rule_id=rule_id,
                window_start=window_start,
                value=metric_value,
                threshold=rule_threshold,
                notify_status=initial_notify_status,
            )
            .on_conflict_do_nothing(index_elements=["rule_id", "window_start"])
            .returning(AlertEvent.id)
        )
        inserted_id = session.execute(insert_stmt).scalar_one_or_none()
        if inserted_id is not None:
            alert_event_id = int(inserted_id)
            if rule is not None:
                rule.last_alert_at = now_ts

    if alert_event_id is None:
        return {
            "rule_id": rule_id,
            "value": metric_value,
            "triggered": False,
            "reason": "duplicate_window",
            "window_start": window_start.isoformat(),
            "now_ts": now_ts.isoformat(),
        }

    diagnosis_run_id: str | None = None
    diagnosis_summary = "自动诊断未启用。"
    if rule_auto_diagnose:
        diagnosis_run_id, diagnosis_summary = _run_alert_auto_diagnosis(
            alert_event_id=alert_event_id,
            rule_id=rule_id,
            rule_name=rule_name,
            nl_text=rule_nl_text,
            metric_value=metric_value,
            operator=rule_operator,
            threshold=rule_threshold,
            now_ts=now_ts,
            owner_id=owner_id,
            owner_role=owner_role,
            owner_seller_id=owner_seller_id,
        )

    card_payload: dict[str, Any] = {
        "event": "monitor_alert",
        "alert_event_id": alert_event_id,
        "rule_id": rule_id,
        "rule_name": rule_name,
        "nl_text": rule_nl_text,
        "metric_value": metric_value,
        "operator": rule_operator,
        "threshold": rule_threshold,
        "time_source": source,
        "window_start": window_start.isoformat(),
        "triggered_at": now_ts.isoformat(),
        "diagnosis_run_id": diagnosis_run_id,
        "diagnosis_summary": diagnosis_summary,
    }

    webhook_dispatched = False
    if rule_webhook_url:
        try:
            send_webhook.delay(alert_event_id, rule_webhook_url, card_payload)
            webhook_dispatched = True
        except Exception as exc:
            logger.error(
                "check_rule_webhook_dispatch_failed",
                alert_event_id=alert_event_id,
                error=str(exc),
            )

    logger.info(
        "monitor_alert_triggered",
        rule_id=rule_id,
        alert_event_id=alert_event_id,
        value=metric_value,
        threshold=rule_threshold,
        window_start=window_start.isoformat(),
        diagnosis_run_id=diagnosis_run_id,
        webhook_dispatched=webhook_dispatched,
    )
    return {
        "rule_id": rule_id,
        "alert_event_id": alert_event_id,
        "value": metric_value,
        "threshold": rule_threshold,
        "triggered": True,
        "window_start": window_start.isoformat(),
        "now_ts": now_ts.isoformat(),
        "diagnosis_run_id": diagnosis_run_id,
        "diagnosis_summary": diagnosis_summary,
        "webhook_dispatched": webhook_dispatched,
    }
