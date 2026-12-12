"""Runs, SSE event streaming, HITL resume/cancel, and message feedback API endpoints."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, Header, Query, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import get_current_user
from app.models import AgentRun, User
from app.services.run_service import (
    cancel_run,
    create_run,
    get_run_assistant_message_id,
    get_run_for_user,
    resume_run,
    submit_feedback,
)
from app.streaming.events import stream_run_events

router = APIRouter(prefix="/api", tags=["runs"])


class RunCreateRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=4000)


class RunCreateResponse(BaseModel):
    id: str
    run_id: str
    conversation_id: uuid.UUID
    status: str
    query: str
    user_message_id: int
    created_at: datetime


class RunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    run_id: str
    conversation_id: uuid.UUID
    user_id: int
    status: str
    route: str | None = None
    query: str
    tokens_in: int = 0
    tokens_out: int = 0
    cost: float = 0.0
    latency_ms: int | None = None
    first_token_ms: int | None = None
    error: str | None = None
    message_id: int | None = None
    created_at: datetime
    updated_at: datetime


class RunResumeRequest(BaseModel):
    answer: str = Field(..., min_length=1, max_length=2000)


class FeedbackCreateRequest(BaseModel):
    rating: Literal[-1, 1]
    comment: str | None = Field(default=None, max_length=1000)


class FeedbackOut(BaseModel):
    id: int
    message_id: int
    user_id: int
    rating: int
    comment: str | None = None
    fewshot_id: int | None = None
    created_at: datetime


def _to_run_out(run: AgentRun, *, message_id: int | None = None) -> RunOut:
    cost_val = float(run.cost) if isinstance(run.cost, Decimal) else float(run.cost or 0.0)
    return RunOut(
        id=run.id,
        run_id=run.id,
        conversation_id=run.conversation_id,
        user_id=run.user_id,
        status=run.status,
        route=run.route,
        query=run.query,
        tokens_in=run.tokens_in,
        tokens_out=run.tokens_out,
        cost=cost_val,
        latency_ms=run.latency_ms,
        first_token_ms=run.first_token_ms,
        error=run.error,
        message_id=message_id,
        created_at=run.created_at,
        updated_at=run.updated_at,
    )


@router.post(
    "/conversations/{conversation_id}/runs",
    response_model=RunCreateResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def create_conversation_run(
    conversation_id: uuid.UUID,
    body: RunCreateRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> RunCreateResponse:
    run, user_msg = await create_run(
        db,
        user=current_user,
        conversation_id=conversation_id,
        query=body.query,
    )
    return RunCreateResponse(
        id=run.id,
        run_id=run.id,
        conversation_id=run.conversation_id,
        status=run.status,
        query=run.query,
        user_message_id=int(user_msg.id),
        created_at=run.created_at,
    )


@router.get("/runs/{run_id}", response_model=RunOut)
async def get_run(
    run_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> RunOut:
    run = await get_run_for_user(db, user=current_user, run_id=run_id)
    message_id = await get_run_assistant_message_id(db, run_id)
    return _to_run_out(run, message_id=message_id)


@router.get("/runs/{run_id}/events")
async def stream_run_sse(
    run_id: str,
    last_event_id_header: str | None = Header(default=None, alias="Last-Event-ID"),
    last_event_id_query: str | None = Query(default=None, alias="last_event_id"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    await get_run_for_user(db, user=current_user, run_id=run_id)
    effective_last_id = last_event_id_header or last_event_id_query
    return StreamingResponse(
        stream_run_events(run_id, last_event_id=effective_last_id),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/runs/{run_id}/resume", response_model=RunOut)
async def resume_waiting_run(
    run_id: str,
    body: RunResumeRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> RunOut:
    run = await resume_run(db, user=current_user, run_id=run_id, answer=body.answer)
    return _to_run_out(run)


@router.post("/runs/{run_id}/cancel", response_model=RunOut)
async def cancel_active_run(
    run_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> RunOut:
    run = await cancel_run(db, user=current_user, run_id=run_id)
    return _to_run_out(run)


@router.post(
    "/messages/{message_id}/feedback",
    response_model=FeedbackOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_message_feedback(
    message_id: int,
    body: FeedbackCreateRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> FeedbackOut:
    fb, fewshot_id = await submit_feedback(
        db,
        user=current_user,
        message_id=message_id,
        rating=body.rating,
        comment=body.comment,
    )
    return FeedbackOut(
        id=int(fb.id),
        message_id=int(fb.message_id),
        user_id=int(fb.user_id),
        rating=int(fb.rating),
        comment=fb.comment,
        fewshot_id=fewshot_id,
        created_at=fb.created_at,
    )
