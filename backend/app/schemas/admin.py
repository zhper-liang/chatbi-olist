"""Admin & observability schemas (Phase 1 baseline)."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict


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
