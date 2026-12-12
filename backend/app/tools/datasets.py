"""Dataset handle persistence backed by Parquet files and `app.datasets` metadata."""

from __future__ import annotations

import math
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pyarrow as pa
from pydantic import BaseModel
from sqlalchemy import select

from app.core.config import get_settings
from app.core.database import sync_session_scope
from app.core.errors import AuthorizationError, NotFoundError
from app.models import Dataset

PREVIEW_ROW_LIMIT = 10


class DatasetHandle(BaseModel):
    dataset_id: str
    row_count: int
    columns: list[str]
    dtypes: dict[str, str]
    preview_rows: list[dict[str, Any]]
    truncated: bool
    sql: str


def _to_json_safe(value: Any) -> Any:
    """Convert pandas / numpy / Decimal / temporal values into strict JSON-safe primitives."""
    if value is None:
        return None
    if isinstance(value, (np.ndarray, list, tuple)):
        return [_to_json_safe(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _to_json_safe(v) for k, v in value.items()}
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, (bool, np.bool_)):
        return bool(value)
    if isinstance(value, (int, np.integer)):
        return int(value)
    if isinstance(value, (float, np.floating)):
        fval = float(value)
        if math.isnan(fval) or math.isinf(fval):
            return None
        return fval
    if isinstance(value, Decimal):
        if value.is_nan() or value.is_infinite():
            return None
        return float(value)
    if isinstance(value, pd.Timestamp):
        if pd.isna(value):
            return None
        return value.isoformat()
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    # Catch pd.NA / pd.NaT / numpy NaT safely for scalar values
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    return value


def dataframe_to_json_rows(df: pd.DataFrame) -> list[dict[str, Any]]:
    """Convert a DataFrame slice into a list of strictly JSON-serializable row dicts."""
    if df.empty:
        return []
    columns = [str(c) for c in df.columns]
    rows: list[dict[str, Any]] = []
    for row_tuple in df.itertuples(index=False, name=None):
        rows.append(
            {col: _to_json_safe(val) for col, val in zip(columns, row_tuple, strict=True)}
        )
    return rows


def resolve_dataset_path(rel_path: str) -> Path:
    """Resolve `rel_path` strictly inside `settings.storage_path` to prevent path traversal."""
    settings = get_settings()
    base = settings.storage_path.resolve()
    target = (base / rel_path).resolve()
    try:
        target.relative_to(base)
    except ValueError as exc:
        raise AuthorizationError("Invalid dataset storage path") from exc
    return target


def _write_parquet_safe(df: pd.DataFrame, target_path: Path) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        df.to_parquet(target_path, index=False, engine="pyarrow")
        return
    except (pa.ArrowInvalid, pa.ArrowTypeError, TypeError, ValueError):
        pass

    # Fallback: normalize heterogeneous object columns for Arrow compatibility
    normalized = df.copy()
    for col in normalized.columns:
        if normalized[col].dtype == object:
            normalized[col] = normalized[col].map(
                lambda v: (
                    float(v)
                    if isinstance(v, Decimal) and not v.is_nan() and not v.is_infinite()
                    else (
                        None
                        if v is None
                        else (
                            v
                            if isinstance(v, (str, int, float, bool, list, datetime, date))
                            else str(v)
                        )
                    )
                )
            )
    normalized.to_parquet(target_path, index=False, engine="pyarrow")


def _coerce_uuid(value: uuid.UUID | str | None) -> uuid.UUID | None:
    if value is None:
        return None
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


def _build_handle(df: pd.DataFrame, *, dataset_id: str, sql: str, truncated: bool) -> DatasetHandle:
    columns = [str(c) for c in df.columns]
    dtypes = {str(col): str(dtype) for col, dtype in df.dtypes.items()}
    preview = dataframe_to_json_rows(df.head(PREVIEW_ROW_LIMIT))
    return DatasetHandle(
        dataset_id=dataset_id,
        row_count=int(len(df)),
        columns=columns,
        dtypes=dtypes,
        preview_rows=preview,
        truncated=bool(truncated),
        sql=sql,
    )


def save_dataset_dataframe(
    df: pd.DataFrame,
    *,
    owner_id: int,
    conversation_id: uuid.UUID | str | None = None,
    run_id: str | None = None,
    sql: str,
    truncated: bool = False,
    ttl_hours: int = 24,
) -> DatasetHandle:
    """Persist DataFrame as Parquet under `storage_path/datasets/` and record row in `app.datasets`."""
    dataset_id = f"ds_{uuid.uuid4().hex[:16]}"
    rel_path = f"datasets/{dataset_id}.parquet"
    target_path = resolve_dataset_path(rel_path)

    _write_parquet_safe(df, target_path)

    expires_at = datetime.now(UTC) + timedelta(hours=ttl_hours)
    conv_uuid = _coerce_uuid(conversation_id)

    with sync_session_scope() as session:
        record = Dataset(
            id=dataset_id,
            owner_id=owner_id,
            conversation_id=conv_uuid,
            run_id=run_id,
            sql=sql,
            row_count=int(len(df)),
            truncated=bool(truncated),
            rel_path=rel_path,
            expires_at=expires_at,
        )
        session.add(record)

    return _build_handle(df, dataset_id=dataset_id, sql=sql, truncated=truncated)


def load_dataset_dataframe(
    dataset_id: str,
    *,
    owner_id: int | None = None,
) -> tuple[pd.DataFrame, Dataset]:
    """Load Parquet DataFrame and ORM record from `app.datasets`, enforcing owner check if given."""
    with sync_session_scope() as session:
        ds = session.execute(select(Dataset).where(Dataset.id == dataset_id)).scalar_one_or_none()
        if ds is None:
            raise NotFoundError(f"Dataset '{dataset_id}' not found")
        if owner_id is not None and ds.owner_id != owner_id:
            raise AuthorizationError("You do not have permission to access this dataset")
        session.expunge(ds)

    file_path = resolve_dataset_path(ds.rel_path)
    if not file_path.exists():
        raise NotFoundError(f"Dataset file for '{dataset_id}' is missing or expired")

    df = pd.read_parquet(file_path)
    return df, ds


def load_dataset_handle(
    dataset_id: str,
    *,
    owner_id: int | None = None,
) -> DatasetHandle:
    """Load dataset metadata and JSON-safe preview rows as a `DatasetHandle`."""
    df, ds = load_dataset_dataframe(dataset_id, owner_id=owner_id)
    return _build_handle(df, dataset_id=ds.id, sql=ds.sql, truncated=ds.truncated)
