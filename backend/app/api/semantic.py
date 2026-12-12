"""Admin-protected Semantic Layer & Few-shot management endpoints (SSOT Section 6 & 8)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Query, status
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import require_roles
from app.core.errors import ConflictError, NotFoundError, ValidationAppError
from app.models import FewshotExample, SemanticDoc, User, ValueIndex
from app.semantic.registry import MetricDef, get_metric_registry
from app.semantic.value_linker import embed_texts_async, search_values_async

router = APIRouter(prefix="/api", tags=["semantic"])


class ValueIndexOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    table_name: str
    column_name: str
    value: str
    aliases: list[str]
    lang: str
    score: float | None = None
    trgm_score: float | None = None
    vec_score: float | None = None


class FewshotExampleOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    question: str
    dsl_json: dict[str, Any] | None = None
    sql: str | None = None
    status: str
    has_embedding: bool = False
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_orm_row(cls, row: FewshotExample) -> FewshotExampleOut:
        return cls(
            id=row.id,
            question=row.question,
            dsl_json=row.dsl_json,
            sql=row.sql,
            status=row.status,
            has_embedding=row.embedding is not None,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )


def _format_metric_doc_content(metric: MetricDef) -> str:
    alias_str = "、".join(metric.aliases) if metric.aliases else "无"
    dims_str = ", ".join(metric.dimensions) if metric.dimensions else "无"
    filters_str = " AND ".join(metric.default_filters) if metric.default_filters else "无"
    formula = (
        metric.expr
        if metric.type == "standard"
        else (
            f"{metric.numerator} / NULLIF({metric.denominator}, 0)"
            if metric.type == "ratio"
            else f"template:{metric.template}"
        )
    )
    return (
        f"指标名称: {metric.name} | 中文标签: {metric.label} | 别名: {alias_str} | "
        f"类型: {metric.type} | 底层视图: {metric.base} | 表达式: {formula} | "
        f"默认过滤: {filters_str} | 时间字段: {metric.time_field} | 支持维度: {dims_str}"
    )


async def _upsert_metric_doc(db: AsyncSession, metric: MetricDef) -> None:
    content = _format_metric_doc_content(metric)
    vecs = await embed_texts_async([content])
    embedding = vecs[0] if vecs else None

    stmt = (
        pg_insert(SemanticDoc)
        .values(kind="metric", name=metric.name, content=content, embedding=embedding)
        .on_conflict_do_update(
            constraint="uq_semantic_docs_kind_name",
            set_={"content": content, "embedding": embedding},
        )
    )
    await db.execute(stmt)


@router.get("/semantic/metrics", response_model=list[MetricDef])
async def list_metrics(
    _admin: User = Depends(require_roles("admin")),
) -> list[MetricDef]:
    registry = get_metric_registry()
    return registry.list_metrics()


@router.post(
    "/semantic/metrics",
    response_model=MetricDef,
    status_code=status.HTTP_201_CREATED,
)
async def create_metric(
    body: MetricDef,
    _admin: User = Depends(require_roles("admin")),
    db: AsyncSession = Depends(get_db),
) -> MetricDef:
    registry = get_metric_registry()
    if registry.get(body.name) is not None:
        raise ConflictError(f"Metric '{body.name}' already exists")
    try:
        created = registry.add_metric(body, persist=True)
    except ValueError as exc:
        raise ValidationAppError(str(exc)) from exc

    await _upsert_metric_doc(db, created)
    await db.commit()
    return created


@router.put("/semantic/metrics", response_model=MetricDef)
async def update_metric_by_body(
    body: MetricDef,
    _admin: User = Depends(require_roles("admin")),
    db: AsyncSession = Depends(get_db),
) -> MetricDef:
    registry = get_metric_registry()
    try:
        updated = registry.update_metric(body.name, body, persist=True)
    except KeyError as exc:
        raise NotFoundError(f"Metric '{body.name}' not found") from exc
    except ValueError as exc:
        raise ValidationAppError(str(exc)) from exc

    await _upsert_metric_doc(db, updated)
    await db.commit()
    return updated


@router.put("/semantic/metrics/{metric_name}", response_model=MetricDef)
async def update_metric_by_path(
    metric_name: str,
    body: MetricDef,
    _admin: User = Depends(require_roles("admin")),
    db: AsyncSession = Depends(get_db),
) -> MetricDef:
    registry = get_metric_registry()
    try:
        updated = registry.update_metric(metric_name, body, persist=True)
    except KeyError as exc:
        raise NotFoundError(f"Metric '{metric_name}' not found") from exc
    except ValueError as exc:
        raise ValidationAppError(str(exc)) from exc

    await _upsert_metric_doc(db, updated)
    await db.commit()
    return updated


@router.get("/semantic/values", response_model=list[ValueIndexOut])
async def search_semantic_values(
    q: str = Query(default="", description="Search term for hybrid pg_trgm + pgvector lookup"),
    column_name: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=200),
    _admin: User = Depends(require_roles("admin")),
    db: AsyncSession = Depends(get_db),
) -> list[ValueIndexOut]:
    cleaned_q = q.strip()
    if cleaned_q:
        hits = await search_values_async(db, cleaned_q, top_k=limit, column_name=column_name)
        return [ValueIndexOut(**hit) for hit in hits]

    stmt = select(ValueIndex)
    if column_name:
        stmt = stmt.where(ValueIndex.column_name == column_name)
    stmt = stmt.order_by(ValueIndex.column_name.asc(), ValueIndex.value.asc()).limit(limit)
    rows = (await db.execute(stmt)).scalars().all()
    return [ValueIndexOut.model_validate(row) for row in rows]


@router.get("/fewshots", response_model=list[FewshotExampleOut])
async def list_fewshots(
    fewshot_status: str | None = Query(
        default=None,
        alias="status",
        pattern="^(pending|approved|rejected)$",
    ),
    limit: int = Query(default=50, ge=1, le=200),
    _admin: User = Depends(require_roles("admin")),
    db: AsyncSession = Depends(get_db),
) -> list[FewshotExampleOut]:
    stmt = select(FewshotExample)
    if fewshot_status is not None:
        stmt = stmt.where(FewshotExample.status == fewshot_status)
    stmt = stmt.order_by(FewshotExample.created_at.desc(), FewshotExample.id.desc()).limit(limit)
    rows = (await db.execute(stmt)).scalars().all()
    return [FewshotExampleOut.from_orm_row(row) for row in rows]


@router.post("/fewshots/{fewshot_id}/approve", response_model=FewshotExampleOut)
async def approve_fewshot(
    fewshot_id: int,
    _admin: User = Depends(require_roles("admin")),
    db: AsyncSession = Depends(get_db),
) -> FewshotExampleOut:
    row = (
        await db.execute(select(FewshotExample).where(FewshotExample.id == fewshot_id))
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError(f"Few-shot example {fewshot_id} not found")

    vecs = await embed_texts_async([row.question])
    if vecs:
        row.embedding = vecs[0]
    row.status = "approved"
    await db.commit()
    await db.refresh(row)
    return FewshotExampleOut.from_orm_row(row)


@router.post("/fewshots/{fewshot_id}/reject", response_model=FewshotExampleOut)
async def reject_fewshot(
    fewshot_id: int,
    _admin: User = Depends(require_roles("admin")),
    db: AsyncSession = Depends(get_db),
) -> FewshotExampleOut:
    row = (
        await db.execute(select(FewshotExample).where(FewshotExample.id == fewshot_id))
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError(f"Few-shot example {fewshot_id} not found")

    row.status = "rejected"
    await db.commit()
    await db.refresh(row)
    return FewshotExampleOut.from_orm_row(row)
