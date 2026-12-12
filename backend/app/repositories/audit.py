"""SQL audit log and sim_clock repository."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import SimClock, SqlAuditLog


class AuditRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def list_sql_audit_logs(
        self, *, limit: int = 50, status: str | None = None
    ) -> list[SqlAuditLog]:
        stmt = select(SqlAuditLog)
        if status:
            stmt = stmt.where(SqlAuditLog.status == status)
        stmt = stmt.order_by(desc(SqlAuditLog.created_at), desc(SqlAuditLog.id)).limit(limit)
        res = await self.db.execute(stmt)
        return list(res.scalars().all())

    async def get_sim_clock(self) -> SimClock | None:
        res = await self.db.execute(select(SimClock).where(SimClock.id == 1))
        return res.scalar_one_or_none()

    async def update_sim_clock(
        self,
        *,
        sim_now: datetime | None = None,
        running: bool | None = None,
        speed_seconds_per_day: int | None = None,
    ) -> SimClock:
        clock = await self.get_sim_clock()
        if clock is None:
            clock = SimClock(
                id=1,
                sim_now=sim_now or datetime(2018, 8, 31, 23, 59, 59),
                running=bool(running),
                speed_seconds_per_day=speed_seconds_per_day or 5,
            )
            self.db.add(clock)
        else:
            if sim_now is not None:
                clock.sim_now = sim_now
            if running is not None:
                clock.running = running
            if speed_seconds_per_day is not None:
                clock.speed_seconds_per_day = speed_seconds_per_day
        await self.db.flush()
        await self.db.refresh(clock)
        return clock
