"""Admin & observability schemas: usage analytics, audit logs, batch tagging & sim_clock."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class SqlAuditLogOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    user_id: int | None = None
    run_id: str | None = None
    channel: str
    raw_sql: str
    safe_sql: str | None = None
    status: str
    reject_reason: str | None = None
    rows: int | None = None
    duration_ms: int | None = None
    created_at: datetime


class SimClockOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    sim_now: datetime
    running: bool
    speed_seconds_per_day: int
    updated_at: datetime


class SimClockUpdate(BaseModel):
    sim_now: datetime | None = None
    running: bool | None = None
    speed_seconds_per_day: int | None = None


class UsageByDayOut(BaseModel):
    date: str
    runs: int
    tokens_in: int
    tokens_out: int
    cost: float


class UsageByModelOut(BaseModel):
    model: str
    calls: int
    tokens_in: int
    tokens_out: int
    cost: float
    avg_latency_ms: float


class AdminUsageOut(BaseModel):
    total_runs: int
    succeeded_runs: int
    failed_runs: int
    total_tokens_in: int
    total_tokens_out: int
    total_cost: float
    p50_latency_ms: float
    p95_latency_ms: float
    avg_first_token_ms: float
    sql_total: int
    sql_failed: int
    sql_fail_rate: float
    sql_rejected: int
    by_day: list[UsageByDayOut]
    by_model: list[UsageByModelOut]


class BatchStatusOut(BaseModel):
    total_nonempty_reviews: int
    tagged_reviews: int
    untagged_reviews: int
    progress_pct: float


class BatchTagRequest(BaseModel):
    offset: int = Field(default=0, ge=0)
    batch_size: int = Field(default=20, ge=1, le=100)
    max_batches: int = Field(default=2, ge=1, le=20)
    sync: bool = False


class BatchTagResponse(BaseModel):
    mode: Literal["async", "sync"]
    task_id: str | None = None
    processed: int | None = None
    batches_run: int | None = None
    status: BatchStatusOut
