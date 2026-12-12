"""Safe analytical SQL execution with AST Guard, Redis caching, RLS, Parquet handle & audit logging."""

from __future__ import annotations

import hashlib
import time
import uuid
from datetime import UTC, datetime
from typing import Literal

import pandas as pd
import redis
from sqlalchemy import select

from app.core.config import get_settings
from app.core.database import agent_ro_connection, sync_session_scope
from app.core.logging import get_logger
from app.models import Dataset, SimClock, SqlAuditLog
from app.tools.datasets import (
    DatasetHandle,
    load_dataset_handle,
    resolve_dataset_path,
    save_dataset_dataframe,
)
from app.tools.sql_guard import SqlGuardError, validate_and_rewrite_sql

logger = get_logger(__name__)

SQL_CACHE_TTL_SECONDS = 3600

_redis_cache_client: redis.Redis | None = None


def _get_cache_redis() -> redis.Redis:
    global _redis_cache_client
    if _redis_cache_client is None:
        settings = get_settings()
        _redis_cache_client = redis.from_url(
            settings.redis_url,
            decode_responses=True,
            socket_connect_timeout=2,
            socket_timeout=2,
        )
    return _redis_cache_client


def build_sql_cache_key(safe_sql: str, sim_now_date: str, seller_id: str | None) -> str:
    """Build deterministic Redis cache key from normalized SQL, sim_now date, and seller scope."""
    raw = f"{safe_sql}|{sim_now_date}|{seller_id or ''}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return f"sql_cache:{digest}"


def _get_sim_now_date() -> str:
    settings = get_settings()
    try:
        with sync_session_scope() as session:
            clock = session.execute(select(SimClock).where(SimClock.id == 1)).scalar_one_or_none()
            if clock is not None and clock.sim_now is not None:
                return clock.sim_now.strftime("%Y-%m-%d")
    except Exception as exc:
        logger.warning("sim_clock_read_failed_using_default", error=str(exc))
    return settings.sim_clock_default[:10]


def _write_sql_audit_log(
    *,
    user_id: int | None,
    run_id: str | None,
    channel: Literal["dsl", "sql"],
    raw_sql: str,
    safe_sql: str | None,
    status: Literal["ok", "rejected", "error"],
    reject_reason: str | None = None,
    rows: int | None = None,
    duration_ms: int | None = None,
) -> None:
    try:
        with sync_session_scope() as session:
            session.add(
                SqlAuditLog(
                    user_id=user_id,
                    run_id=run_id,
                    channel=channel,
                    raw_sql=raw_sql,
                    safe_sql=safe_sql,
                    status=status,
                    reject_reason=reject_reason,
                    rows=rows,
                    duration_ms=duration_ms,
                )
            )
    except Exception as exc:
        logger.error("sql_audit_log_write_failed", status=status, error=str(exc))


def _deduplicate_columns(columns: list[str]) -> list[str]:
    counts: dict[str, int] = {}
    unique: list[str] = []
    for col in columns:
        name = str(col)
        if name not in counts:
            counts[name] = 1
            unique.append(name)
        else:
            counts[name] += 1
            unique.append(f"{name}_{counts[name]}")
    return unique


def _try_load_cached_handle(
    *,
    cache_key: str,
    user_id: int,
    conversation_id: uuid.UUID | str | None,
    run_id: str | None,
    safe_sql: str,
) -> DatasetHandle | None:
    try:
        cached_id = _get_cache_redis().get(cache_key)
    except Exception as exc:
        logger.warning("sql_cache_get_failed", error=str(exc))
        return None

    if not cached_id or not isinstance(cached_id, str):
        return None

    try:
        with sync_session_scope() as session:
            ds = session.execute(select(Dataset).where(Dataset.id == cached_id)).scalar_one_or_none()
            if ds is None:
                return None
            if ds.expires_at <= datetime.now(UTC):
                return None
            rel_path = ds.rel_path
            ds_owner_id = ds.owner_id
            ds_truncated = ds.truncated

        parquet_path = resolve_dataset_path(rel_path)
        if not parquet_path.exists():
            return None

        if ds_owner_id == user_id:
            return load_dataset_handle(cached_id, owner_id=user_id)

        # Cache hit across different users with identical seller_id scope:
        # reuse cached Parquet without re-querying PG, but mint an owned handle for strict ACLs.
        df = pd.read_parquet(parquet_path)
        return save_dataset_dataframe(
            df,
            owner_id=user_id,
            conversation_id=conversation_id,
            run_id=run_id,
            sql=safe_sql,
            truncated=ds_truncated,
        )
    except Exception as exc:
        logger.warning("sql_cache_hydrate_failed", cached_id=cached_id, error=str(exc))
        return None


def execute_safe_sql(
    raw_sql: str,
    *,
    user_id: int,
    seller_id: str | None,
    conversation_id: uuid.UUID | str | None = None,
    run_id: str | None = None,
    channel: Literal["dsl", "sql"] = "sql",
    use_cache: bool = True,
    default_limit: int = 1000,
) -> DatasetHandle:
    """Validate SQL via AST Guard, serve from Redis cache if warm, else execute on `agent_ro`."""
    t0 = time.perf_counter()

    try:
        guard = validate_and_rewrite_sql(raw_sql, default_limit=default_limit)
    except SqlGuardError as exc:
        duration_ms = int((time.perf_counter() - t0) * 1000)
        _write_sql_audit_log(
            user_id=user_id,
            run_id=run_id,
            channel=channel,
            raw_sql=raw_sql,
            safe_sql=None,
            status="rejected",
            reject_reason=str(exc),
            rows=None,
            duration_ms=duration_ms,
        )
        raise

    sim_now_date = _get_sim_now_date()
    cache_key = build_sql_cache_key(guard.safe_sql, sim_now_date, seller_id)

    if use_cache:
        cached_handle = _try_load_cached_handle(
            cache_key=cache_key,
            user_id=user_id,
            conversation_id=conversation_id,
            run_id=run_id,
            safe_sql=guard.safe_sql,
        )
        if cached_handle is not None:
            duration_ms = int((time.perf_counter() - t0) * 1000)
            _write_sql_audit_log(
                user_id=user_id,
                run_id=run_id,
                channel=channel,
                raw_sql=raw_sql,
                safe_sql=guard.safe_sql,
                status="ok",
                rows=cached_handle.row_count,
                duration_ms=duration_ms,
            )
            logger.info(
                "sql_exec_cache_hit",
                run_id=run_id,
                channel=channel,
                dataset_id=cached_handle.dataset_id,
                rows=cached_handle.row_count,
                duration_ms=duration_ms,
            )
            return cached_handle

    try:
        # Escape literal '%' for psycopg3 driver execution when no bind params are passed
        driver_sql = guard.exec_sql.replace("%", "%%")
        with agent_ro_connection(seller_id) as conn:
            result = conn.exec_driver_sql(driver_sql)
            raw_columns = [str(k) for k in list(result.keys())]
            rows = result.fetchall()
    except Exception as exc:
        duration_ms = int((time.perf_counter() - t0) * 1000)
        _write_sql_audit_log(
            user_id=user_id,
            run_id=run_id,
            channel=channel,
            raw_sql=raw_sql,
            safe_sql=guard.safe_sql,
            status="error",
            reject_reason=str(exc),
            rows=None,
            duration_ms=duration_ms,
        )
        raise

    truncated = len(rows) > guard.limit
    sliced_rows = rows[: guard.limit]
    columns = _deduplicate_columns(raw_columns)
    df = pd.DataFrame(sliced_rows, columns=columns)

    handle = save_dataset_dataframe(
        df,
        owner_id=user_id,
        conversation_id=conversation_id,
        run_id=run_id,
        sql=guard.safe_sql,
        truncated=truncated,
    )

    if use_cache:
        try:
            _get_cache_redis().setex(cache_key, SQL_CACHE_TTL_SECONDS, handle.dataset_id)
        except Exception as exc:
            logger.warning("sql_cache_set_failed", error=str(exc))

    duration_ms = int((time.perf_counter() - t0) * 1000)
    _write_sql_audit_log(
        user_id=user_id,
        run_id=run_id,
        channel=channel,
        raw_sql=raw_sql,
        safe_sql=guard.safe_sql,
        status="ok",
        rows=handle.row_count,
        duration_ms=duration_ms,
    )
    logger.info(
        "sql_exec_ok",
        run_id=run_id,
        channel=channel,
        dataset_id=handle.dataset_id,
        rows=handle.row_count,
        truncated=truncated,
        duration_ms=duration_ms,
    )
    return handle
