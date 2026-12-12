"""Pydantic v2 schema for the Metric DSL (SSOT Section 6.2)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

FilterOp = Literal["=", "!=", ">", "<", ">=", "<=", "in", "not_in", "like"]
TimeGrain = Literal["day", "week", "month", "quarter", "year"]
CompareMode = Literal["mom", "yoy"]


def parse_iso_datetime(value: str) -> datetime:
    """Parse an ISO date (`YYYY-MM-DD`) or timestamp (`YYYY-MM-DD[T ]HH:MM:SS`) into naive datetime."""
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1]
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(
            f"无效的时间格式 '{value}'，请使用 ISO 格式 YYYY-MM-DD 或 YYYY-MM-DD HH:MM:SS"
        ) from exc
    if dt.tzinfo is not None:
        dt = dt.replace(tzinfo=None)
    return dt


class FilterClause(BaseModel):
    """Single filter predicate applied to a dimension or allowed view column."""

    field: str = Field(..., min_length=1)
    op: FilterOp
    value: Any

    @field_validator("field")
    @classmethod
    def _strip_field(cls, v: str) -> str:
        val = v.strip()
        if not val:
            raise ValueError("filter.field 不能为空")
        return val

    @model_validator(mode="after")
    def _validate_value_for_op(self) -> FilterClause:
        if self.value is None:
            raise ValueError(f"filter '{self.field}' 的 value 不能为 null")
        if self.op in ("in", "not_in"):
            if not isinstance(self.value, (list, tuple)) or len(self.value) == 0:
                raise ValueError(f"filter '{self.field}' 使用 '{self.op}' 时 value 必须是非空数组")
            if any(v is None for v in self.value):
                raise ValueError(f"filter '{self.field}' 数组元素不能包含 null")
        elif self.op == "like":
            if not isinstance(self.value, str):
                raise ValueError(f"filter '{self.field}' 使用 'like' 时 value 必须是字符串")
        else:
            if isinstance(self.value, (list, dict, tuple, set)):
                raise ValueError(f"filter '{self.field}' 使用 '{self.op}' 时 value 必须是标量")
        return self


class TimeRange(BaseModel):
    """Half-open time window `[start, end)` with optional time grain and period comparison."""

    start: str | None = None
    end: str | None = None
    grain: TimeGrain | None = None
    compare: CompareMode | None = None

    @model_validator(mode="after")
    def _validate_time_range(self) -> TimeRange:
        start_dt = parse_iso_datetime(self.start) if self.start is not None else None
        end_dt = parse_iso_datetime(self.end) if self.end is not None else None

        if start_dt is not None and end_dt is not None and start_dt >= end_dt:
            raise ValueError(f"time.start ({self.start}) 必须早于 time.end ({self.end})")

        if self.compare is not None:
            if self.grain is None:
                if start_dt is None or end_dt is None:
                    raise ValueError(
                        "单区间环比/同比对比（未指定 grain 时）必须同时提供 time.start 和 time.end"
                    )
            else:
                if start_dt is None:
                    raise ValueError("时序环比/同比对比（指定 grain 时）必须提供 time.start")

        return self


class OrderByClause(BaseModel):
    """Sorting clause referencing a selected metric, dimension, or time_bucket."""

    field: str = Field(..., min_length=1)
    desc: bool = True

    @field_validator("field")
    @classmethod
    def _strip_field(cls, v: str) -> str:
        val = v.strip()
        if not val:
            raise ValueError("order_by.field 不能为空")
        return val


class MetricQuery(BaseModel):
    """Declarative Metric DSL query validated before deterministic SQL compilation."""

    metrics: list[str] = Field(..., min_length=1)
    dimensions: list[str] = Field(default_factory=list)
    filters: list[FilterClause] = Field(default_factory=list)
    time: TimeRange | None = None
    order_by: list[OrderByClause] = Field(default_factory=list)
    limit: int = Field(default=1000, ge=1, le=10000)

    @field_validator("metrics")
    @classmethod
    def _validate_metrics(cls, v: list[str]) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for item in v:
            name = item.strip()
            if not name:
                raise ValueError("metrics 列表不能包含空字符串")
            if name not in seen:
                seen.add(name)
                cleaned.append(name)
        if not cleaned:
            raise ValueError("metrics 至少需要指定一个指标")
        return cleaned

    @field_validator("dimensions")
    @classmethod
    def _validate_dimensions(cls, v: list[str]) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for item in v:
            name = item.strip()
            if not name:
                raise ValueError("dimensions 列表不能包含空字符串")
            if name not in seen:
                seen.add(name)
                cleaned.append(name)
        return cleaned
