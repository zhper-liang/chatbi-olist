"""Dataset pagination and streaming CSV export endpoints with strict owner/admin ACLs."""

from __future__ import annotations

import asyncio
import csv
import io
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pandas as pd
import pyarrow.parquet as pq
from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import get_current_user
from app.core.errors import AuthorizationError, NotFoundError
from app.models import Dataset, User
from app.tools.datasets import dataframe_to_json_rows, resolve_dataset_path

router = APIRouter(prefix="/api/datasets", tags=["datasets"])

_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9_.-]+")


class DatasetPageOut(BaseModel):
    dataset_id: str
    columns: list[str]
    dtypes: dict[str, str]
    rows: list[dict[str, Any]]
    total: int
    page: int
    page_size: int
    truncated: bool
    sql: str


async def _get_authorized_dataset(
    dataset_id: str,
    current_user: User,
    db: AsyncSession,
) -> tuple[Dataset, Path]:
    result = await db.execute(select(Dataset).where(Dataset.id == dataset_id))
    ds = result.scalar_one_or_none()
    if ds is None:
        raise NotFoundError("Dataset not found")
    if ds.owner_id != current_user.id and current_user.role != "admin":
        raise AuthorizationError("You do not have permission to access this dataset")

    file_path = resolve_dataset_path(ds.rel_path)
    if not file_path.exists():
        raise NotFoundError("Dataset file not found or expired")
    return ds, file_path


def _read_page_sync(
    file_path: Path, page: int, page_size: int
) -> tuple[list[str], dict[str, str], list[dict[str, Any]], int]:
    df = pd.read_parquet(file_path)
    total = int(len(df))
    columns = [str(c) for c in df.columns]
    dtypes = {str(col): str(dtype) for col, dtype in df.dtypes.items()}
    start = (page - 1) * page_size
    end = start + page_size
    page_df = df.iloc[start:end]
    rows = dataframe_to_json_rows(page_df)
    return columns, dtypes, rows, total


def _iter_parquet_as_csv(file_path: Path, *, batch_size: int = 1000) -> Iterator[bytes]:
    parquet_file = pq.ParquetFile(file_path)
    columns = list(parquet_file.schema_arrow.names)

    header_buf = io.StringIO()
    csv.writer(header_buf).writerow(columns)
    yield header_buf.getvalue().encode("utf-8")

    for batch in parquet_file.iter_batches(batch_size=batch_size):
        batch_df = batch.to_pandas()
        if batch_df.empty:
            continue
        buf = io.StringIO()
        writer = csv.writer(buf)
        for row_dict in dataframe_to_json_rows(batch_df):
            writer.writerow(
                ["" if row_dict.get(col) is None else row_dict.get(col) for col in columns]
            )
        yield buf.getvalue().encode("utf-8")


@router.get("/{dataset_id}", response_model=DatasetPageOut)
async def get_dataset_page(
    dataset_id: str,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> DatasetPageOut:
    ds, file_path = await _get_authorized_dataset(dataset_id, current_user, db)
    columns, dtypes, rows, total = await asyncio.to_thread(
        _read_page_sync, file_path, page, page_size
    )
    return DatasetPageOut(
        dataset_id=ds.id,
        columns=columns,
        dtypes=dtypes,
        rows=rows,
        total=total,
        page=page,
        page_size=page_size,
        truncated=ds.truncated,
        sql=ds.sql,
    )


@router.get("/{dataset_id}/export.csv")
async def export_dataset_csv(
    dataset_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    ds, file_path = await _get_authorized_dataset(dataset_id, current_user, db)
    safe_id = _SAFE_FILENAME_RE.sub("_", ds.id)
    headers = {
        "Content-Disposition": f'attachment; filename="dataset_{safe_id}.csv"',
    }
    return StreamingResponse(
        _iter_parquet_as_csv(file_path),
        media_type="text/csv; charset=utf-8",
        headers=headers,
    )
