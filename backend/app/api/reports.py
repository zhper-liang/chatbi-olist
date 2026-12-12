"""Async Reports API endpoints (SSOT Section 4.3 & Section 8).

Routes:
- POST /api/reports
- GET /api/reports
- GET /api/reports/{report_id}
- GET /api/reports/{report_id}/events  (SSE)
- GET /api/reports/{report_id}/export?format=md
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request, status
from fastapi.responses import Response, StreamingResponse
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.database import get_db
from app.core.deps import get_current_user
from app.core.errors import AuthorizationError, ConflictError, NotFoundError
from app.core.logging import get_logger
from app.models import Report, User
from app.services.report_service import (
    ReportCreate,
    ReportListOut,
    ReportOut,
    generate_report_id,
    resolve_report_markdown_path,
)
from app.workers.report_tasks import plan_report

logger = get_logger(__name__)

router = APIRouter(prefix="/api/reports", tags=["reports"])


async def _get_authorized_report(
    db: AsyncSession,
    report_id: str,
    current_user: User,
) -> Report:
    stmt = (
        select(Report)
        .options(selectinload(Report.sections))
        .where(Report.id == report_id)
    )
    res = await db.execute(stmt)
    report = res.scalar_one_or_none()
    if report is None:
        raise NotFoundError("Report not found")
    if report.user_id != current_user.id and current_user.role != "admin":
        raise AuthorizationError("You do not have permission to access this report")
    return report


def _format_sse_chunk(stream_id: str, event_type: str, data: dict[str, object]) -> str:
    payload_str = json.dumps(data, ensure_ascii=False, default=str)
    return f"id: {stream_id}\nevent: {event_type}\ndata: {payload_str}\n\n"


@router.post("", response_model=ReportOut, status_code=status.HTTP_202_ACCEPTED)
async def create_report(
    body: ReportCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ReportOut:
    report = Report(
        id=generate_report_id(),
        user_id=current_user.id,
        topic=body.topic.strip(),
        period=body.period.strip(),
        status="queued",
    )
    db.add(report)
    await db.commit()

    # Reload with sections relationship initialized
    report = await _get_authorized_report(db, report.id, current_user)

    try:
        plan_report.delay(report.id)
    except Exception as exc:
        logger.error("report_dispatch_failed", report_id=report.id, error=str(exc))
        report.status = "failed"
        await db.commit()
        await db.refresh(report)

    return ReportOut.model_validate(report)


@router.get("", response_model=ReportListOut)
async def list_reports(
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ReportListOut:
    base_stmt = select(Report).options(selectinload(Report.sections))
    count_stmt = select(func.count(Report.id))

    if current_user.role != "admin":
        base_stmt = base_stmt.where(Report.user_id == current_user.id)
        count_stmt = count_stmt.where(Report.user_id == current_user.id)

    total = int((await db.execute(count_stmt)).scalar_one() or 0)
    res = await db.execute(
        base_stmt.order_by(desc(Report.created_at)).offset(offset).limit(limit)
    )
    items = list(res.scalars().all())
    return ReportListOut(
        items=[ReportOut.model_validate(item) for item in items],
        total=total,
    )


@router.get("/{report_id}", response_model=ReportOut)
async def get_report(
    report_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ReportOut:
    report = await _get_authorized_report(db, report_id, current_user)
    return ReportOut.model_validate(report)


@router.get("/{report_id}/events")
async def stream_report(
    report_id: str,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    report = await _get_authorized_report(db, report_id, current_user)
    last_event_id = request.headers.get("last-event-id") or request.query_params.get(
        "last_event_id"
    )
    terminal_snapshot = (
        {
            "report_id": report.id,
            "seq": 1,
            "ts": datetime.now(UTC).isoformat(),
            "type": "report_finished",
            "payload": {
                "report_id": report.id,
                "status": report.status,
                "markdown_rel_path": report.markdown_rel_path,
                "sections": [
                    {
                        "id": s.id,
                        "idx": s.idx,
                        "title": s.title,
                        "status": s.status,
                        "error": s.error,
                    }
                    for s in report.sections
                ],
            },
        }
        if report.status in {"done", "failed"}
        else None
    )

    async def _event_generator() -> AsyncIterator[str]:
        if terminal_snapshot is not None:
            # If the report already finished, emit final snapshot immediately without hanging
            yield _format_sse_chunk("terminal-0", "report_finished", terminal_snapshot)
            return

        from app.streaming.events import stream_report_events

        async for chunk in stream_report_events(report_id, last_event_id=last_event_id):
            if await request.is_disconnected():
                break
            yield chunk

    return StreamingResponse(
        _event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/{report_id}/export")
async def export_report(
    report_id: str,
    format: Literal["md", "markdown"] = Query(default="md"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    _ = format  # Currently supports Markdown export per SSOT Section 8
    report = await _get_authorized_report(db, report_id, current_user)
    if report.status != "done":
        raise ConflictError(f"Report is not ready for export (status='{report.status}')")

    markdown_bytes: bytes | None = None
    if report.markdown_rel_path:
        try:
            md_path = resolve_report_markdown_path(report.markdown_rel_path)
            if md_path.exists() and md_path.is_file():
                markdown_bytes = md_path.read_bytes()
        except ValueError as exc:
            raise NotFoundError(str(exc)) from exc

    if markdown_bytes is None and isinstance(report.content_json, dict):
        md_text = report.content_json.get("markdown")
        if isinstance(md_text, str) and md_text.strip():
            markdown_bytes = md_text.encode("utf-8")

    if markdown_bytes is None:
        raise NotFoundError("Report Markdown artifact not found on storage")

    return Response(
        content=markdown_bytes,
        media_type="text/markdown; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="report_{report.id}.md"',
        },
    )
