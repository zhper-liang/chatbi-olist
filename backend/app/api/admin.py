"""Admin endpoints (RBAC: admin only): usage dashboard, audit logs, batch tagging & sim_clock."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Body, Depends, Query
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import require_roles
from app.core.errors import NotFoundError
from app.models import User
from app.repositories.audit import AuditRepository
from app.schemas.admin import (
    AdminUsageOut,
    BatchStatusOut,
    BatchTagRequest,
    BatchTagResponse,
    SimClockOut,
    SimClockUpdate,
    SqlAuditLogOut,
    UsageByDayOut,
    UsageByModelOut,
)
from app.workers.batch_tasks import get_batch_tagging_status, tag_reviews_batch

router = APIRouter(prefix="/api/admin", tags=["admin"])


@router.get("/usage", response_model=AdminUsageOut)
async def get_admin_usage(
    days: int = Query(default=30, ge=1, le=365),
    _admin: User = Depends(require_roles("admin")),
    db: AsyncSession = Depends(get_db),
) -> AdminUsageOut:
    """Aggregate run latency, LLM token/cost usage, and SQL audit statistics."""
    run_row = (
        await db.execute(
            text(
                """
                SELECT
                    COUNT(*) AS total_runs,
                    COUNT(*) FILTER (WHERE status = 'succeeded') AS succeeded_runs,
                    COUNT(*) FILTER (WHERE status = 'failed') AS failed_runs,
                    COALESCE(SUM(tokens_in), 0) AS run_tokens_in,
                    COALESCE(SUM(tokens_out), 0) AS run_tokens_out,
                    COALESCE(SUM(cost), 0) AS run_cost,
                    COALESCE(
                        PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY latency_ms)
                            FILTER (WHERE latency_ms IS NOT NULL),
                        0.0
                    ) AS p50_latency_ms,
                    COALESCE(
                        PERCENTILE_CONT(0.95) WITHIN GROUP (ORDER BY latency_ms)
                            FILTER (WHERE latency_ms IS NOT NULL),
                        0.0
                    ) AS p95_latency_ms,
                    COALESCE(
                        AVG(first_token_ms) FILTER (WHERE first_token_ms IS NOT NULL),
                        0.0
                    ) AS avg_first_token_ms
                FROM app.agent_runs
                """
            )
        )
    ).mappings().one()

    llm_row = (
        await db.execute(
            text(
                """
                SELECT
                    COUNT(*) AS total_calls,
                    COALESCE(SUM(tokens_in), 0) AS llm_tokens_in,
                    COALESCE(SUM(tokens_out), 0) AS llm_tokens_out,
                    COALESCE(SUM(cost), 0) AS llm_cost
                FROM app.llm_calls
                """
            )
        )
    ).mappings().one()

    sql_row = (
        await db.execute(
            text(
                """
                SELECT
                    COUNT(*) AS sql_total,
                    COUNT(*) FILTER (WHERE status IN ('error', 'rejected')) AS sql_failed,
                    COUNT(*) FILTER (WHERE status = 'rejected') AS sql_rejected
                FROM app.sql_audit_logs
                """
            )
        )
    ).mappings().one()

    by_day_rows = (
        await db.execute(
            text(
                """
                WITH run_daily AS (
                    SELECT
                        DATE_TRUNC('day', created_at AT TIME ZONE 'UTC')::date AS day,
                        COUNT(*) AS runs,
                        COALESCE(SUM(tokens_in), 0) AS tokens_in,
                        COALESCE(SUM(tokens_out), 0) AS tokens_out,
                        COALESCE(SUM(cost), 0) AS cost
                    FROM app.agent_runs
                    WHERE created_at >= NOW() - MAKE_INTERVAL(days => :days)
                    GROUP BY 1
                ),
                llm_daily AS (
                    SELECT
                        DATE_TRUNC('day', created_at AT TIME ZONE 'UTC')::date AS day,
                        COALESCE(SUM(tokens_in), 0) AS tokens_in,
                        COALESCE(SUM(tokens_out), 0) AS tokens_out,
                        COALESCE(SUM(cost), 0) AS cost
                    FROM app.llm_calls
                    WHERE created_at >= NOW() - MAKE_INTERVAL(days => :days)
                    GROUP BY 1
                )
                SELECT
                    COALESCE(r.day, l.day) AS day,
                    COALESCE(r.runs, 0) AS runs,
                    GREATEST(COALESCE(l.tokens_in, 0), COALESCE(r.tokens_in, 0)) AS tokens_in,
                    GREATEST(COALESCE(l.tokens_out, 0), COALESCE(r.tokens_out, 0)) AS tokens_out,
                    GREATEST(COALESCE(l.cost, 0), COALESCE(r.cost, 0)) AS cost
                FROM run_daily r
                FULL OUTER JOIN llm_daily l ON r.day = l.day
                ORDER BY day ASC
                """
            ),
            {"days": days},
        )
    ).mappings().all()

    by_model_rows = (
        await db.execute(
            text(
                """
                SELECT
                    model,
                    COUNT(*) AS calls,
                    COALESCE(SUM(tokens_in), 0) AS tokens_in,
                    COALESCE(SUM(tokens_out), 0) AS tokens_out,
                    COALESCE(SUM(cost), 0) AS cost,
                    COALESCE(AVG(latency_ms), 0.0) AS avg_latency_ms
                FROM app.llm_calls
                GROUP BY model
                ORDER BY calls DESC, model ASC
                """
            )
        )
    ).mappings().all()

    sql_total = int(sql_row["sql_total"] or 0)
    sql_failed = int(sql_row["sql_failed"] or 0)
    sql_rejected = int(sql_row["sql_rejected"] or 0)
    sql_fail_rate = round(sql_failed / sql_total, 4) if sql_total > 0 else 0.0

    llm_calls_cnt = int(llm_row["total_calls"] or 0)
    if llm_calls_cnt > 0:
        total_tokens_in = max(int(llm_row["llm_tokens_in"] or 0), int(run_row["run_tokens_in"] or 0))
        total_tokens_out = max(
            int(llm_row["llm_tokens_out"] or 0), int(run_row["run_tokens_out"] or 0)
        )
        total_cost = round(
            max(float(llm_row["llm_cost"] or 0.0), float(run_row["run_cost"] or 0.0)), 6
        )
    else:
        total_tokens_in = int(run_row["run_tokens_in"] or 0)
        total_tokens_out = int(run_row["run_tokens_out"] or 0)
        total_cost = round(float(run_row["run_cost"] or 0.0), 6)

    return AdminUsageOut(
        total_runs=int(run_row["total_runs"] or 0),
        succeeded_runs=int(run_row["succeeded_runs"] or 0),
        failed_runs=int(run_row["failed_runs"] or 0),
        total_tokens_in=total_tokens_in,
        total_tokens_out=total_tokens_out,
        total_cost=total_cost,
        p50_latency_ms=round(float(run_row["p50_latency_ms"] or 0.0), 2),
        p95_latency_ms=round(float(run_row["p95_latency_ms"] or 0.0), 2),
        avg_first_token_ms=round(float(run_row["avg_first_token_ms"] or 0.0), 2),
        sql_total=sql_total,
        sql_failed=sql_failed,
        sql_fail_rate=sql_fail_rate,
        sql_rejected=sql_rejected,
        by_day=[
            UsageByDayOut(
                date=str(row["day"]),
                runs=int(row["runs"] or 0),
                tokens_in=int(row["tokens_in"] or 0),
                tokens_out=int(row["tokens_out"] or 0),
                cost=round(float(row["cost"] or 0.0), 6),
            )
            for row in by_day_rows
        ],
        by_model=[
            UsageByModelOut(
                model=str(row["model"]),
                calls=int(row["calls"] or 0),
                tokens_in=int(row["tokens_in"] or 0),
                tokens_out=int(row["tokens_out"] or 0),
                cost=round(float(row["cost"] or 0.0), 6),
                avg_latency_ms=round(float(row["avg_latency_ms"] or 0.0), 2),
            )
            for row in by_model_rows
        ],
    )


@router.get("/batch-status", response_model=BatchStatusOut)
async def get_batch_status(
    _admin: User = Depends(require_roles("admin")),
) -> BatchStatusOut:
    """Return offline review tagging progress from `olist.review_tags`."""
    summary = await asyncio.to_thread(get_batch_tagging_status)
    return BatchStatusOut(**summary)


@router.post("/batch-tag", response_model=BatchTagResponse)
async def trigger_batch_tag(
    body: BatchTagRequest = Body(default_factory=BatchTagRequest),
    _admin: User = Depends(require_roles("admin")),
) -> BatchTagResponse:
    """Trigger a small batch of review tagging asynchronously via Celery or synchronously."""
    if body.sync:
        result = await asyncio.to_thread(
            tag_reviews_batch,
            offset=body.offset,
            size=body.batch_size,
            max_batches=body.max_batches,
        )
        return BatchTagResponse(
            mode="sync",
            task_id=None,
            processed=int(result.get("processed", 0)),
            batches_run=int(result.get("batches_run", 0)),
            status=BatchStatusOut(**result["status"]),
        )

    async_result = await asyncio.to_thread(
        tag_reviews_batch.delay,
        offset=body.offset,
        size=body.batch_size,
        max_batches=body.max_batches,
    )
    status_summary = await asyncio.to_thread(get_batch_tagging_status)
    return BatchTagResponse(
        mode="async",
        task_id=str(async_result.id),
        processed=None,
        batches_run=None,
        status=BatchStatusOut(**status_summary),
    )


@router.get("/audit-logs", response_model=list[SqlAuditLogOut])
async def list_audit_logs(
    limit: int = Query(default=50, ge=1, le=500),
    status: str | None = Query(default=None, pattern="^(ok|rejected|error)$"),
    _admin: User = Depends(require_roles("admin")),
    db: AsyncSession = Depends(get_db),
) -> list[SqlAuditLogOut]:
    repo = AuditRepository(db)
    logs = await repo.list_sql_audit_logs(limit=limit, status=status)
    return [SqlAuditLogOut.model_validate(row) for row in logs]


@router.get("/sim-clock", response_model=SimClockOut)
async def get_sim_clock(
    _admin: User = Depends(require_roles("admin")),
    db: AsyncSession = Depends(get_db),
) -> SimClockOut:
    repo = AuditRepository(db)
    clock = await repo.get_sim_clock()
    if clock is None:
        raise NotFoundError("Simulation clock is not initialized")
    return SimClockOut.model_validate(clock)


@router.put("/sim-clock", response_model=SimClockOut)
async def update_sim_clock(
    body: SimClockUpdate,
    _admin: User = Depends(require_roles("admin")),
    db: AsyncSession = Depends(get_db),
) -> SimClockOut:
    repo = AuditRepository(db)
    clock = await repo.update_sim_clock(
        sim_now=body.sim_now,
        running=body.running,
        speed_seconds_per_day=body.speed_seconds_per_day,
    )
    await db.commit()
    return SimClockOut.model_validate(clock)
