"""Monitoring Rules & Alert History API endpoints (SSOT Section 4.4 & Section 8).

Routes:
- POST /api/monitors/draft
- POST /api/monitors
- GET /api/monitors
- GET /api/monitors/{rule_id}
- PATCH /api/monitors/{rule_id}
- DELETE /api/monitors/{rule_id}
- POST /api/monitors/{rule_id}/trigger
- GET /api/monitors/{rule_id}/alerts
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import get_current_user
from app.core.errors import AuthorizationError, NotFoundError, ValidationAppError
from app.models import AlertEvent, Message, MonitorRule, SimClock, User
from app.services.monitor_service import (
    DEFAULT_SIM_NOW,
    AlertEventListOut,
    AlertEventOut,
    MonitorCreate,
    MonitorDraftOut,
    MonitorDraftRequest,
    MonitorListOut,
    MonitorOut,
    MonitorUpdate,
    RuleExtractor,
    compute_next_run,
    dry_run_rule,
    normalize_naive_utc,
)
from app.workers.monitor_tasks import check_rule

router = APIRouter(prefix="/api/monitors", tags=["monitors"])


def _validate_webhook_if_present(webhook_url: str | None) -> str | None:
    if webhook_url is None:
        return None
    cleaned = webhook_url.strip()
    if not cleaned:
        return None
    from app.security.ssrf import SSRFError, validate_webhook_url

    try:
        return validate_webhook_url(cleaned)
    except SSRFError as exc:
        raise ValidationAppError(f"Invalid webhook_url: {exc}") from exc


async def _resolve_base_ts(db: AsyncSession, time_source: str) -> datetime:
    if time_source == "sim":
        res = await db.execute(select(SimClock).where(SimClock.id == 1))
        clock = res.scalar_one_or_none()
        return normalize_naive_utc(clock.sim_now) if clock is not None else DEFAULT_SIM_NOW
    return datetime.now(UTC).replace(tzinfo=None)


async def _get_authorized_rule(
    db: AsyncSession,
    rule_id: int,
    current_user: User,
) -> MonitorRule:
    res = await db.execute(select(MonitorRule).where(MonitorRule.id == rule_id))
    rule = res.scalar_one_or_none()
    if rule is None:
        raise NotFoundError("Monitor rule not found")
    if rule.user_id != current_user.id and current_user.role != "admin":
        raise AuthorizationError("You do not have permission to access this monitor rule")
    return rule


@router.post("/draft", response_model=MonitorDraftOut)
async def draft_monitor_rule(
    body: MonitorDraftRequest,
    current_user: User = Depends(get_current_user),
) -> MonitorDraftOut:
    def _extract_and_dry_run() -> dict[str, Any]:
        extractor = RuleExtractor()
        extracted = extractor.extract(body.nl_text)
        return dry_run_rule(extracted, seller_id=current_user.seller_id)

    draft = await asyncio.to_thread(_extract_and_dry_run)
    return MonitorDraftOut.model_validate(draft)


@router.post("", response_model=MonitorOut, status_code=status.HTTP_201_CREATED)
async def create_monitor_rule(
    body: MonitorCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> MonitorOut:
    try:
        safe_sql = RuleExtractor.validate_rule_sql(body.sql)
    except ValueError as exc:
        raise ValidationAppError(str(exc)) from exc

    validated_webhook = _validate_webhook_if_present(body.webhook_url)
    base_ts = await _resolve_base_ts(db, body.time_source)
    try:
        next_run_at = compute_next_run(body.cron, base_ts)
    except ValueError as exc:
        raise ValidationAppError(str(exc)) from exc

    rule = MonitorRule(
        user_id=current_user.id,
        name=body.name.strip(),
        nl_text=body.nl_text.strip(),
        dsl_json=body.dsl_json,
        sql=safe_sql,
        operator=body.operator,
        threshold=body.threshold,
        cron=body.cron.strip(),
        time_source=body.time_source,
        cooldown_minutes=body.cooldown_minutes,
        auto_diagnose=body.auto_diagnose,
        webhook_url=validated_webhook,
        is_active=body.is_active,
        next_run_at=next_run_at,
    )
    db.add(rule)
    await db.commit()
    await db.refresh(rule)
    return MonitorOut.model_validate(rule)


@router.get("", response_model=MonitorListOut)
async def list_monitor_rules(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> MonitorListOut:
    stmt = select(MonitorRule)
    count_stmt = select(func.count(MonitorRule.id))

    if current_user.role != "admin":
        stmt = stmt.where(MonitorRule.user_id == current_user.id)
        count_stmt = count_stmt.where(MonitorRule.user_id == current_user.id)

    total = int((await db.execute(count_stmt)).scalar_one() or 0)
    res = await db.execute(
        stmt.order_by(desc(MonitorRule.created_at), desc(MonitorRule.id))
        .offset(offset)
        .limit(limit)
    )
    items = list(res.scalars().all())
    return MonitorListOut(
        items=[MonitorOut.model_validate(item) for item in items],
        total=total,
    )


@router.get("/{rule_id}", response_model=MonitorOut)
async def get_monitor_rule(
    rule_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> MonitorOut:
    rule = await _get_authorized_rule(db, rule_id, current_user)
    return MonitorOut.model_validate(rule)


@router.patch("/{rule_id}", response_model=MonitorOut)
async def update_monitor_rule(
    rule_id: int,
    body: MonitorUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> MonitorOut:
    rule = await _get_authorized_rule(db, rule_id, current_user)
    updates = body.model_dump(exclude_unset=True)

    if "sql" in updates and updates["sql"] is not None:
        try:
            rule.sql = RuleExtractor.validate_rule_sql(updates["sql"])
        except ValueError as exc:
            raise ValidationAppError(str(exc)) from exc

    if "webhook_url" in updates:
        rule.webhook_url = _validate_webhook_if_present(updates["webhook_url"])

    schedule_changed = False
    if "cron" in updates and updates["cron"] is not None:
        rule.cron = str(updates["cron"]).strip()
        schedule_changed = True
    if "time_source" in updates and updates["time_source"] is not None:
        rule.time_source = updates["time_source"]
        schedule_changed = True

    for field in (
        "name",
        "operator",
        "threshold",
        "dsl_json",
        "cooldown_minutes",
        "auto_diagnose",
        "is_active",
    ):
        if field in updates and updates[field] is not None:
            setattr(rule, field, updates[field])

    if schedule_changed:
        base_ts = await _resolve_base_ts(db, rule.time_source)
        try:
            rule.next_run_at = compute_next_run(rule.cron, base_ts)
        except ValueError as exc:
            raise ValidationAppError(str(exc)) from exc

    await db.commit()
    await db.refresh(rule)
    return MonitorOut.model_validate(rule)


@router.delete("/{rule_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_monitor_rule(
    rule_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    rule = await _get_authorized_rule(db, rule_id, current_user)
    await db.delete(rule)
    await db.commit()


@router.post("/{rule_id}/trigger")
async def trigger_monitor_rule(
    rule_id: int,
    async_mode: bool = Query(default=False),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    await _get_authorized_rule(db, rule_id, current_user)
    if async_mode:
        task = check_rule.delay(rule_id)
        return {"rule_id": rule_id, "dispatched": True, "task_id": str(task.id)}

    result = await asyncio.to_thread(check_rule, rule_id)
    return result


@router.get("/{rule_id}/alerts", response_model=AlertEventListOut)
async def list_rule_alerts(
    rule_id: int,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> AlertEventListOut:
    await _get_authorized_rule(db, rule_id, current_user)

    count_stmt = select(func.count(AlertEvent.id)).where(AlertEvent.rule_id == rule_id)
    total = int((await db.execute(count_stmt)).scalar_one() or 0)

    res = await db.execute(
        select(AlertEvent)
        .where(AlertEvent.rule_id == rule_id)
        .order_by(desc(AlertEvent.window_start), desc(AlertEvent.id))
        .offset(offset)
        .limit(limit)
    )
    events = list(res.scalars().all())

    # Batch-fetch assistant diagnosis summaries for alerts with diagnosis_run_id
    run_ids = [ev.diagnosis_run_id for ev in events if ev.diagnosis_run_id]
    summaries_by_run: dict[str, str] = {}
    if run_ids:
        msg_res = await db.execute(
            select(Message.run_id, Message.content)
            .where(Message.run_id.in_(run_ids), Message.role == "assistant")
            .order_by(Message.id.desc())
        )
        for run_id_val, content_val in msg_res.all():
            if run_id_val and run_id_val not in summaries_by_run:
                summaries_by_run[run_id_val] = content_val

    out_items: list[AlertEventOut] = []
    for ev in events:
        item = AlertEventOut.model_validate(ev)
        if ev.diagnosis_run_id and ev.diagnosis_run_id in summaries_by_run:
            item.diagnosis_summary = summaries_by_run[ev.diagnosis_run_id]
        out_items.append(item)

    return AlertEventListOut(items=out_items, total=total)
