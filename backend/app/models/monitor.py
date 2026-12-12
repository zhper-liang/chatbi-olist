"""Monitoring, alerting, and data replay simulation clock ORM models."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin


class MonitorRule(Base, TimestampMixin):
    __tablename__ = "monitor_rules"
    __table_args__ = (
        CheckConstraint("operator IN ('>', '>=', '<', '<=', '==')", name="valid_operator"),
        CheckConstraint("time_source IN ('sim', 'real')", name="valid_time_source"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("app.users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    nl_text: Mapped[str] = mapped_column(Text, nullable=False)
    dsl_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    sql: Mapped[str] = mapped_column(Text, nullable=False)
    operator: Mapped[str] = mapped_column(String(8), nullable=False)
    threshold: Mapped[float] = mapped_column(Float, nullable=False)
    cron: Mapped[str] = mapped_column(String(64), nullable=False, default="0 0 * * *")
    time_source: Mapped[str] = mapped_column(String(8), nullable=False, default="sim", index=True)
    cooldown_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=1440)
    auto_diagnose: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    webhook_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, index=True)
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True, index=True)
    last_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_alert_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    alerts: Mapped[list[AlertEvent]] = relationship(
        back_populates="rule", cascade="all, delete-orphan"
    )


class AlertEvent(Base, TimestampMixin):
    __tablename__ = "alert_events"
    __table_args__ = (
        UniqueConstraint("rule_id", "window_start", name="uq_alert_rule_window"),
        CheckConstraint(
            "notify_status IN ('pending', 'sent', 'failed', 'skipped')",
            name="valid_notify_status",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    rule_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("app.monitor_rules.id", ondelete="CASCADE"), nullable=False, index=True
    )
    window_start: Mapped[datetime] = mapped_column(DateTime(timezone=False), nullable=False)
    value: Mapped[float] = mapped_column(Float, nullable=False)
    threshold: Mapped[float] = mapped_column(Float, nullable=False)
    diagnosis_run_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    notify_status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")

    rule: Mapped[MonitorRule] = relationship(back_populates="alerts")


class SimClock(Base):
    __tablename__ = "sim_clock"
    __table_args__ = (CheckConstraint("id = 1", name="singleton_sim_clock"),)

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, default=1)
    sim_now: Mapped[datetime] = mapped_column(
        DateTime(timezone=False), nullable=False, default=datetime(2018, 8, 31, 23, 59, 59)
    )
    running: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    speed_seconds_per_day: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )
