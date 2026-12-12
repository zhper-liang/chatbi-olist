"""Run lifecycle service: creation, auto-cancel, atomic CAS resume, cancellation, and feedback."""

from __future__ import annotations

import contextlib
import uuid
from datetime import UTC, datetime
from typing import Any

import redis
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import (
    AuthorizationError,
    ConflictError,
    NotFoundError,
    ValidationAppError,
)
from app.core.logging import get_logger
from app.core.ratelimit import RateLimiter, get_rate_limiter
from app.models import AgentRun, Conversation, Feedback, FewshotExample, Message, User
from app.streaming.events import RunEventEmitter

logger = get_logger(__name__)

MAX_USER_CONCURRENT_RUNS = 2
CANCEL_FLAG_TTL_SECONDS = 3600


def _get_sync_redis() -> redis.Redis[Any]:
    return redis.Redis.from_url(get_settings().redis_url, decode_responses=True)


def set_run_cancel_flag(
    run_id: str,
    *,
    ttl_seconds: int = CANCEL_FLAG_TTL_SECONDS,
    redis_client: Any | None = None,
) -> None:
    """Set Redis cancellation sentinel `run:{run_id}:cancel` read by the worker graph."""
    owns = redis_client is None
    client: Any = redis_client if redis_client is not None else _get_sync_redis()
    try:
        client.set(f"run:{run_id}:cancel", "1", ex=ttl_seconds)
    except Exception as exc:
        logger.warning("set_run_cancel_flag_failed", run_id=run_id, error=str(exc))
    finally:
        if owns:
            with contextlib.suppress(Exception):
                client.close()


def clear_run_cancel_flag(run_id: str, *, redis_client: Any | None = None) -> None:
    owns = redis_client is None
    client: Any = redis_client if redis_client is not None else _get_sync_redis()
    try:
        client.delete(f"run:{run_id}:cancel")
    except Exception:
        pass
    finally:
        if owns:
            with contextlib.suppress(Exception):
                client.close()


async def create_run(
    db: AsyncSession,
    *,
    user: User,
    conversation_id: uuid.UUID,
    query: str,
    rate_limiter: RateLimiter | None = None,
    dispatch: bool = True,
) -> tuple[AgentRun, Message]:
    """Create a queued AgentRun after rate-limit, quota, concurrency, and auto-cancel checks."""
    cleaned_query = query.strip()
    if not cleaned_query:
        raise ValidationAppError("Query cannot be empty")
    if len(cleaned_query) > 4000:
        raise ValidationAppError("Query exceeds maximum length of 4000 characters")

    conv_res = await db.execute(select(Conversation).where(Conversation.id == conversation_id))
    conv = conv_res.scalar_one_or_none()
    if conv is None:
        raise NotFoundError("Conversation not found")
    if conv.user_id != user.id:
        raise AuthorizationError("You do not have permission to access this conversation")

    # Rate limit, daily token quota, and concurrent run limit (<= 2)
    limiter = rate_limiter or get_rate_limiter()
    limiter.check_run_rate_limit(user.id)
    limiter.check_daily_token_quota(user.id, user.daily_token_quota)

    active_res = await db.execute(
        select(func.count())
        .select_from(AgentRun)
        .where(
            AgentRun.user_id == user.id,
            AgentRun.status.in_(("queued", "running")),
        )
    )
    active_count = int(active_res.scalar_one())
    limiter.check_user_concurrency(
        user.id,
        active_count=active_count,
        max_concurrent=MAX_USER_CONCURRENT_RUNS,
    )

    # Auto-cancel any prior waiting_input runs in the same conversation (SSOT 4.2)
    waiting_res = await db.execute(
        select(AgentRun.id).where(
            AgentRun.conversation_id == conversation_id,
            AgentRun.status == "waiting_input",
        )
    )
    prior_waiting_ids = [str(r) for r in waiting_res.scalars().all()]
    if prior_waiting_ids:
        await db.execute(
            update(AgentRun)
            .where(
                AgentRun.id.in_(prior_waiting_ids),
                AgentRun.status == "waiting_input",
            )
            .values(status="canceled", error="Superseded by new user message")
        )
        for old_id in prior_waiting_ids:
            set_run_cancel_flag(old_id)
            logger.info("auto_canceled_waiting_run", old_run_id=old_id, conversation_id=str(conversation_id))

    run_id = f"run_{uuid.uuid4().hex[:16]}"
    user_msg = Message(
        conversation_id=conversation_id,
        role="user",
        content=cleaned_query,
        run_id=run_id,
    )
    run = AgentRun(
        id=run_id,
        conversation_id=conversation_id,
        user_id=user.id,
        status="queued",
        query=cleaned_query,
    )
    db.add(user_msg)
    db.add(run)

    if conv.title == "新对话":
        conv.title = cleaned_query[:40]
    conv.updated_at = datetime.now(UTC)

    await db.commit()
    await db.refresh(run)
    await db.refresh(user_msg)

    if dispatch:
        from app.workers.agent_tasks import run_agent

        async_result = run_agent.delay(run_id)
        if async_result is not None and getattr(async_result, "id", None):
            run.celery_task_id = str(async_result.id)
            await db.commit()
            await db.refresh(run)

    return run, user_msg


async def get_run_for_user(
    db: AsyncSession,
    *,
    user: User,
    run_id: str,
) -> AgentRun:
    """Fetch an AgentRun with strict owner or admin authorization."""
    res = await db.execute(select(AgentRun).where(AgentRun.id == run_id))
    run = res.scalar_one_or_none()
    if run is None:
        raise NotFoundError("Run not found")
    if run.user_id != user.id and user.role != "admin":
        raise AuthorizationError("You do not have permission to access this run")
    return run


async def get_run_assistant_message_id(db: AsyncSession, run_id: str) -> int | None:
    res = await db.execute(
        select(Message.id)
        .where(Message.run_id == run_id, Message.role == "assistant")
        .order_by(Message.id.desc())
        .limit(1)
    )
    val = res.scalar_one_or_none()
    return int(val) if val is not None else None


async def resume_run(
    db: AsyncSession,
    *,
    user: User,
    run_id: str,
    answer: str,
    dispatch: bool = True,
) -> AgentRun:
    """Atomically transition `waiting_input -> running` via CAS and dispatch `resume_agent`."""
    cleaned_answer = answer.strip()
    if not cleaned_answer:
        raise ValidationAppError("Clarification answer cannot be empty")

    # Verify existence & ownership first
    await get_run_for_user(db, user=user, run_id=run_id)

    # Atomic CAS update prevents double-click duplicate resumes (SSOT Section 4.2)
    stmt = (
        update(AgentRun)
        .where(AgentRun.id == run_id, AgentRun.status == "waiting_input")
        .values(status="running", error=None, updated_at=datetime.now(UTC))
        .returning(AgentRun.id)
    )
    cas_res = await db.execute(stmt)
    if cas_res.scalar_one_or_none() is None:
        raise ConflictError("Run is not waiting for input or has already been resumed")

    clear_run_cancel_flag(run_id)
    await db.commit()

    run = await get_run_for_user(db, user=user, run_id=run_id)
    if dispatch:
        from app.workers.agent_tasks import resume_agent

        async_result = resume_agent.delay(run_id, cleaned_answer)
        if async_result is not None and getattr(async_result, "id", None):
            run.celery_task_id = str(async_result.id)
            await db.commit()
            await db.refresh(run)

    return run


async def cancel_run(
    db: AsyncSession,
    *,
    user: User,
    run_id: str,
    redis_client: Any | None = None,
) -> AgentRun:
    """Cancel an active or waiting run: set Redis flag and directly cancel if waiting/queued."""
    run = await get_run_for_user(db, user=user, run_id=run_id)
    if run.status in {"succeeded", "failed", "canceled"}:
        return run

    set_run_cancel_flag(run_id, redis_client=redis_client)

    if run.status in {"waiting_input", "queued"}:
        run.status = "canceled"
        run.error = "Canceled by user"
        run.updated_at = datetime.now(UTC)
        await db.commit()
        await db.refresh(run)

        # Notify any active SSE subscriber cleanly
        try:
            emitter = RunEventEmitter(run_id, redis_client=redis_client)
            try:
                emitter.finish({"status": "canceled", "reason": "Canceled by user"})
            finally:
                emitter.close()
        except Exception as exc:
            logger.debug("cancel_emit_finish_skipped", run_id=run_id, error=str(exc))

    return run


def _extract_dsl_and_sql(payload: dict[str, Any] | None) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(payload, dict):
        return None, None

    dsl_json: dict[str, Any] | None = None
    sql_text: str | None = None

    for ev in payload.get("evidence") or []:
        if not isinstance(ev, dict):
            continue
        if ev.get("dsl") and dsl_json is None and isinstance(ev["dsl"], dict):
            dsl_json = ev["dsl"]
        if ev.get("sql") and sql_text is None and isinstance(ev["sql"], str):
            sql_text = ev["sql"].strip() or None

    if sql_text is None:
        datasets = payload.get("datasets") or {}
        if isinstance(datasets, dict):
            for meta in datasets.values():
                if isinstance(meta, dict) and meta.get("sql"):
                    sql_text = str(meta["sql"]).strip() or None
                    break

    return dsl_json, sql_text


async def submit_feedback(
    db: AsyncSession,
    *,
    user: User,
    message_id: int,
    rating: int,
    comment: str | None = None,
) -> tuple[Feedback, int | None]:
    """Record thumbs-up/down feedback; thumbs-up auto-queues a pending FewshotExample."""
    if rating not in (-1, 1):
        raise ValidationAppError("Rating must be 1 (thumbs up) or -1 (thumbs down)")

    msg_res = await db.execute(select(Message).where(Message.id == message_id))
    msg = msg_res.scalar_one_or_none()
    if msg is None:
        raise NotFoundError("Message not found")

    conv_res = await db.execute(select(Conversation).where(Conversation.id == msg.conversation_id))
    conv = conv_res.scalar_one_or_none()
    if conv is None or (conv.user_id != user.id and user.role != "admin"):
        raise AuthorizationError("You do not have permission to rate this message")

    feedback = Feedback(
        message_id=message_id,
        user_id=user.id,
        rating=rating,
        comment=comment.strip() if comment else None,
    )
    db.add(feedback)
    await db.flush()

    fewshot_id: int | None = None
    if rating == 1:
        question: str | None = None
        if msg.run_id:
            run_q = await db.execute(select(AgentRun.query).where(AgentRun.id == msg.run_id))
            q_val = run_q.scalar_one_or_none()
            if q_val:
                question = str(q_val)
        if not question:
            prev_q = await db.execute(
                select(Message.content)
                .where(
                    Message.conversation_id == msg.conversation_id,
                    Message.role == "user",
                    Message.id < msg.id,
                )
                .order_by(Message.id.desc())
                .limit(1)
            )
            pq_val = prev_q.scalar_one_or_none()
            if pq_val:
                question = str(pq_val)

        dsl_json, sql_text = _extract_dsl_and_sql(msg.payload_json)
        if question and (dsl_json is not None or sql_text is not None):
            fewshot = FewshotExample(
                question=question,
                dsl_json=dsl_json,
                sql=sql_text,
                status="pending",
            )
            db.add(fewshot)
            await db.flush()
            fewshot_id = int(fewshot.id)

    await db.commit()
    await db.refresh(feedback)
    return feedback, fewshot_id
