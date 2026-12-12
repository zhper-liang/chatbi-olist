"""Admin endpoints (RBAC: admin only): audit logs and sim_clock control."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import require_roles
from app.core.errors import NotFoundError
from app.models import User
from app.repositories.audit import AuditRepository
from app.schemas.admin import SimClockOut, SimClockUpdate, SqlAuditLogOut

router = APIRouter(prefix="/api/admin", tags=["admin"])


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
