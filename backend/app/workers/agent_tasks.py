"""Celery tasks for running and resuming LangGraph chat agents (SSOT Sections 4.1-4.2, 9.1-9.2).

Runs synchronously inside `-P threads` Celery workers using sync SQLAlchemy sessions,
`PostgresSaver` (`thread_id = run_id`), and `graph.stream(..., stream_mode=["updates", "messages"])`.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import structlog
from langchain_core.messages import AIMessageChunk
from langgraph.types import Command
from sqlalchemy import func, select

from app.agent.chat_graph import (
    DEFAULT_DEADLINE_SECONDS,
    get_compiled_chat_graph,
    get_current_sim_now,
    is_run_canceled,
    make_initial_state,
)
from app.core.database import sync_session_scope
from app.core.logging import get_logger
from app.core.ratelimit import get_rate_limiter
from app.models import AgentRun, Conversation, LLMCall, Message, RunEvent, User
from app.streaming.events import RunEventEmitter
from app.workers.celery_app import celery_app

logger = get_logger(__name__)

STREAMING_TOKEN_NODES: frozenset[str] = frozenset({"synthesize", "force_answer", "direct_reply"})
HISTORY_MESSAGE_LIMIT = 10


def _aggregate_run_llm_usage(session: Any, run_id: str) -> tuple[int, int, Decimal]:
    row = session.execute(
        select(
            func.coalesce(func.sum(LLMCall.tokens_in), 0),
            func.coalesce(func.sum(LLMCall.tokens_out), 0),
            func.coalesce(func.sum(LLMCall.cost), Decimal("0")),
        ).where(LLMCall.run_id == run_id)
    ).one()
    return int(row[0] or 0), int(row[1] or 0), Decimal(str(row[2] or 0))


def _load_history_messages(session: Any, conversation_id: Any, exclude_run_id: str) -> list[dict[str, Any]]:
    rows = (
        session.execute(
            select(Message)
            .where(
                Message.conversation_id == conversation_id,
                (Message.run_id.is_(None)) | (Message.run_id != exclude_run_id),
            )
            .order_by(Message.id.desc())
            .limit(HISTORY_MESSAGE_LIMIT)
        )
        .scalars()
        .all()
    )
    rows_chrono = list(reversed(rows))
    return [{"role": m.role, "content": m.content} for m in rows_chrono]


def _extract_interrupt_payload(raw_interrupt: Any) -> dict[str, Any]:
    item = raw_interrupt[0] if isinstance(raw_interrupt, (tuple, list)) and raw_interrupt else raw_interrupt
    value = getattr(item, "value", item)
    if isinstance(value, dict):
        return {
            "question": str(value.get("question") or "请补充您的分析需求"),
            "options": [str(o) for o in (value.get("options") or [])],
        }
    return {"question": str(value or "请补充您的分析需求"), "options": []}


def _persist_run_finished_event(emitter: RunEventEmitter) -> None:
    try:
        with sync_session_scope() as session:
            emitter.persist_events(session)
    except Exception as exc:
        logger.warning("persist_run_finished_event_failed", run_id=emitter.run_id, error=str(exc))


def _execute_graph_stream(
    *,
    run_id: str,
    graph_input: Any,
    emitter: RunEventEmitter,
    initial_accum: dict[str, Any] | None = None,
) -> None:
    """Stream graph updates + synthesis tokens, then commit state atomically."""
    t_start = time.perf_counter()
    first_token_ms: int | None = None

    accum: dict[str, Any] = {
        "route": None,
        "datasets": {},
        "charts": [],
        "evidence": [],
        "final_answer": "",
        "cancel_reason": None,
        "card_payload": None,
    }
    if initial_accum:
        accum.update(initial_accum)

    seen_chart_ids: set[str] = {
        str(c.get("chart_id")) for c in accum["charts"] if isinstance(c, dict) and c.get("chart_id")
    }
    seen_evidence_count: int = len(accum["evidence"])
    token_chunks: list[str] = []
    interrupted_payload: dict[str, Any] | None = None

    graph = get_compiled_chat_graph(use_checkpointer=True)
    config: dict[str, Any] = {
        "configurable": {"thread_id": run_id},
        "recursion_limit": 25,
    }

    try:
        node_start_ts = time.perf_counter()
        for mode, chunk in graph.stream(
            graph_input,
            config=config,
            stream_mode=["updates", "messages"],
        ):
            if mode == "messages":
                if not isinstance(chunk, tuple) or len(chunk) != 2:
                    continue
                msg_chunk, metadata = chunk
                node_name = str((metadata or {}).get("langgraph_node") or "")
                if node_name not in STREAMING_TOKEN_NODES:
                    continue
                if isinstance(msg_chunk, AIMessageChunk):
                    content = msg_chunk.content
                    delta = content if isinstance(content, str) else ""
                    if delta:
                        if first_token_ms is None:
                            first_token_ms = max(0, int((time.perf_counter() - t_start) * 1000))
                        token_chunks.append(delta)
                        emitter.emit("token", {"delta": delta}, node=node_name)
                continue

            if mode == "updates" and isinstance(chunk, dict):
                if "__interrupt__" in chunk:
                    interrupted_payload = _extract_interrupt_payload(chunk["__interrupt__"])
                    break

                now_ts = time.perf_counter()
                duration_ms = max(0, int((now_ts - node_start_ts) * 1000))
                node_start_ts = now_ts

                for node_name, update in chunk.items():
                    if not isinstance(update, dict):
                        continue

                    emitter.emit("node_started", {"node": node_name}, node=node_name)

                    if "route" in update and update["route"]:
                        accum["route"] = str(update["route"])
                        emitter.emit("run_started", {"route": accum["route"]}, node=node_name)

                    if "datasets" in update and isinstance(update["datasets"], dict):
                        accum["datasets"].update(update["datasets"])

                    if "charts" in update and isinstance(update["charts"], list):
                        accum["charts"] = list(update["charts"])
                        for ch in accum["charts"]:
                            cid = str(ch.get("chart_id") or "")
                            if cid and cid not in seen_chart_ids:
                                seen_chart_ids.add(cid)
                                emitter.emit(
                                    "chart",
                                    {
                                        "chart_id": cid,
                                        "title": ch.get("title", ""),
                                        "chart_type": ch.get("chart_type", ""),
                                        "dataset_id": ch.get("dataset_id", ""),
                                        "option": ch.get("option", {}),
                                    },
                                    node=node_name,
                                )

                    if "evidence" in update and isinstance(update["evidence"], list):
                        accum["evidence"] = list(update["evidence"])
                        new_evidences = accum["evidence"][seen_evidence_count:]
                        seen_evidence_count = len(accum["evidence"])
                        for ev in new_evidences:
                            emitter.emit("evidence", dict(ev), node=node_name)

                    if "cancel_reason" in update and update["cancel_reason"]:
                        accum["cancel_reason"] = str(update["cancel_reason"])

                    if "card_payload" in update and update["card_payload"] is not None:
                        accum["card_payload"] = update["card_payload"]

                    if "final_answer" in update and update["final_answer"]:
                        accum["final_answer"] = str(update["final_answer"])

                    # Emit tool_call events from analyst AIMessage
                    if node_name == "analyst":
                        for m in update.get("messages") or []:
                            for tc in getattr(m, "tool_calls", None) or []:
                                emitter.emit(
                                    "tool_call",
                                    {
                                        "tool": tc.get("name", ""),
                                        "tool_call_id": tc.get("id", ""),
                                        "args": tc.get("args", {}),
                                    },
                                    node="analyst",
                                )

                    # Emit tool_result & sql_retry events from tools node
                    if node_name == "tools":
                        for rec in update.get("last_tool_events") or []:
                            if rec.get("ok"):
                                emitter.emit(
                                    "tool_result",
                                    {
                                        "tool": rec.get("tool", ""),
                                        "tool_call_id": rec.get("tool_call_id", ""),
                                        "result": rec.get("result_summary", {}),
                                    },
                                    node="tools",
                                )
                            else:
                                if rec.get("is_sql_retry"):
                                    emitter.emit(
                                        "sql_retry",
                                        {
                                            "tool": rec.get("tool", ""),
                                            "error": rec.get("error", ""),
                                            "attempt": rec.get("attempt", 1),
                                        },
                                        node="tools",
                                    )
                                emitter.emit(
                                    "tool_result",
                                    {
                                        "tool": rec.get("tool", ""),
                                        "tool_call_id": rec.get("tool_call_id", ""),
                                        "ok": False,
                                        "error": rec.get("error", ""),
                                    },
                                    node="tools",
                                )

                    emitter.emit(
                        "node_finished",
                        {"node": node_name, "duration_ms": duration_ms},
                        node=node_name,
                    )

        latency_ms = max(0, int((time.perf_counter() - t_start) * 1000))

        # Case A: Human-in-the-loop clarification interrupt
        if interrupted_payload is not None:
            emitter.emit("clarification_required", interrupted_payload, node="tools")
            with sync_session_scope() as session:
                run = session.get(AgentRun, run_id)
                if run is not None:
                    tokens_in, tokens_out, cost = _aggregate_run_llm_usage(session, run_id)
                    run.status = "waiting_input"
                    run.route = accum["route"] or run.route
                    run.tokens_in = tokens_in
                    run.tokens_out = tokens_out
                    run.cost = cost
                    run.latency_ms = latency_ms
                    run.updated_at = datetime.now(UTC)
                emitter.persist_events(session)
            return

        # Case B: Canceled by user
        if accum["cancel_reason"] == "canceled" or is_run_canceled(run_id):
            with sync_session_scope() as session:
                run = session.get(AgentRun, run_id)
                tokens_in, tokens_out, cost = _aggregate_run_llm_usage(session, run_id)
                if run is not None:
                    run.status = "canceled"
                    run.route = accum["route"] or run.route
                    run.tokens_in = tokens_in
                    run.tokens_out = tokens_out
                    run.cost = cost
                    run.latency_ms = latency_ms
                    run.first_token_ms = first_token_ms
                    run.error = "Canceled by user"
                    run.updated_at = datetime.now(UTC)
                emitter.persist_events(session)
            emitter.finish(
                {
                    "status": "canceled",
                    "tokens_in": tokens_in,
                    "tokens_out": tokens_out,
                    "cost": float(cost),
                    "latency_ms": latency_ms,
                }
            )
            _persist_run_finished_event(emitter)
            return

        # Case C: Completed normally (succeeded)
        final_text = accum["final_answer"] or "".join(token_chunks) or "已完成分析。"
        # If non-streaming node (e.g. report/monitor card) produced final_text with no tokens streamed,
        # emit a single token event so SSE consumers render it uniformly.
        if not token_chunks and final_text:
            if first_token_ms is None:
                first_token_ms = latency_ms
            emitter.emit("token", {"delta": final_text}, node=accum["route"] or "synthesize")

        user_id_for_quota: int | None = None
        assistant_msg_id: int | None = None
        tokens_in = 0
        tokens_out = 0
        cost = Decimal("0")

        with sync_session_scope() as session:
            run = session.get(AgentRun, run_id)
            if run is not None:
                user_id_for_quota = int(run.user_id)
                tokens_in, tokens_out, cost = _aggregate_run_llm_usage(session, run_id)
                payload_json: dict[str, Any] = {
                    "route": accum["route"] or "analysis",
                    "datasets": accum["datasets"],
                    "charts": accum["charts"],
                    "evidence": accum["evidence"],
                }
                if accum["card_payload"] is not None:
                    payload_json["card"] = accum["card_payload"]

                assistant_msg = Message(
                    conversation_id=run.conversation_id,
                    role="assistant",
                    content=final_text,
                    run_id=run_id,
                    payload_json=payload_json,
                )
                session.add(assistant_msg)
                session.flush()
                assistant_msg_id = int(assistant_msg.id)

                emitter.emit(
                    "final",
                    {"message_id": assistant_msg_id, "run_id": run_id},
                    node="finalize",
                )
                emitter.persist_events(session)

                run.status = "succeeded"
                run.route = accum["route"] or run.route or "analysis"
                run.tokens_in = tokens_in
                run.tokens_out = tokens_out
                run.cost = cost
                run.latency_ms = latency_ms
                run.first_token_ms = first_token_ms
                run.error = None
                run.updated_at = datetime.now(UTC)

                conv = session.get(Conversation, run.conversation_id)
                if conv is not None:
                    conv.updated_at = datetime.now(UTC)

        # Record user daily token usage in Redis
        if user_id_for_quota is not None and (tokens_in + tokens_out) > 0:
            try:
                get_rate_limiter().record_token_usage(user_id_for_quota, tokens_in + tokens_out)
            except Exception as exc:
                logger.warning("record_token_usage_failed", run_id=run_id, error=str(exc))

        emitter.finish(
            {
                "status": "succeeded",
                "message_id": assistant_msg_id,
                "tokens_in": tokens_in,
                "tokens_out": tokens_out,
                "cost": float(cost),
                "latency_ms": latency_ms,
                "first_token_ms": first_token_ms,
            }
        )
        _persist_run_finished_event(emitter)

    except Exception as exc:
        latency_ms = max(0, int((time.perf_counter() - t_start) * 1000))
        err_text = f"{type(exc).__name__}: {exc}"[:1000]
        logger.exception("agent_run_failed", run_id=run_id, error=err_text)
        emitter.emit("error", {"message": err_text[:500]}, node="")
        with sync_session_scope() as session:
            run = session.get(AgentRun, run_id)
            tokens_in, tokens_out, cost = _aggregate_run_llm_usage(session, run_id)
            if run is not None:
                run.status = "failed"
                run.route = accum["route"] or run.route
                run.tokens_in = tokens_in
                run.tokens_out = tokens_out
                run.cost = cost
                run.latency_ms = latency_ms
                run.first_token_ms = first_token_ms
                run.error = err_text
                run.updated_at = datetime.now(UTC)
            emitter.persist_events(session)
        emitter.finish({"status": "failed", "error": err_text[:500], "latency_ms": latency_ms})
        _persist_run_finished_event(emitter)


@celery_app.task(name="app.workers.agent_tasks.run_agent")
def run_agent(run_id: str) -> None:
    """Execute a queued AgentRun synchronously in the `agent` Celery worker."""
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(trace_id=run_id, task="run_agent")

    with sync_session_scope() as session:
        run = session.get(AgentRun, run_id)
        if run is None:
            logger.warning("run_agent_missing_run", run_id=run_id)
            return
        # Idempotent guard: skip if already terminal or paused
        if run.status in {"succeeded", "failed", "canceled", "waiting_input"}:
            logger.info("run_agent_idempotent_skip", run_id=run_id, status=run.status)
            return

        if is_run_canceled(run_id):
            run.status = "canceled"
            run.error = "Canceled before start"
            run.updated_at = datetime.now(UTC)
            return

        user = session.get(User, run.user_id)
        if user is None:
            run.status = "failed"
            run.error = "Run owner no longer exists"
            return

        user_id = int(user.id)
        user_role = str(user.role)
        seller_id = user.seller_id if user.role == "seller" else None
        conversation_id = str(run.conversation_id)
        query = str(run.query)
        history_messages = _load_history_messages(session, run.conversation_id, exclude_run_id=run_id)

        run.status = "running"
        run.updated_at = datetime.now(UTC)

    initial_state = make_initial_state(
        run_id=run_id,
        user_id=user_id,
        user_role=user_role,
        seller_id=seller_id,
        conversation_id=conversation_id,
        query=query,
        history_messages=history_messages,
        interactive=True,
        deadline_seconds=DEFAULT_DEADLINE_SECONDS,
        sim_now=get_current_sim_now(),
    )

    emitter = RunEventEmitter(run_id=run_id)
    try:
        _execute_graph_stream(run_id=run_id, graph_input=initial_state, emitter=emitter)
    finally:
        emitter.close()


@celery_app.task(name="app.workers.agent_tasks.resume_agent")
def resume_agent(run_id: str, answer: str) -> None:
    """Resume an interrupted `waiting_input` AgentRun via `Command(resume=answer)`."""
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(trace_id=run_id, task="resume_agent")

    with sync_session_scope() as session:
        run = session.get(AgentRun, run_id)
        if run is None:
            logger.warning("resume_agent_missing_run", run_id=run_id)
            return
        if run.status in {"succeeded", "failed", "canceled"}:
            logger.info("resume_agent_idempotent_skip", run_id=run_id, status=run.status)
            return
        max_seq = int(
            session.execute(
                select(func.coalesce(func.max(RunEvent.seq), 0)).where(RunEvent.run_id == run_id)
            ).scalar_one()
        )
        run.status = "running"
        run.updated_at = datetime.now(UTC)

    # Seed accumulator from checkpointed state so pre-interrupt datasets/charts/evidence remain intact
    initial_accum: dict[str, Any] = {}
    try:
        graph = get_compiled_chat_graph(use_checkpointer=True)
        snap = graph.get_state({"configurable": {"thread_id": run_id}})
        vals = getattr(snap, "values", None) or {}
        if isinstance(vals, dict):
            initial_accum = {
                "route": vals.get("route"),
                "datasets": dict(vals.get("datasets") or {}),
                "charts": list(vals.get("charts") or []),
                "evidence": list(vals.get("evidence") or []),
            }
    except Exception as exc:
        logger.warning("resume_agent_state_seed_failed", run_id=run_id, error=str(exc))

    emitter = RunEventEmitter(run_id=run_id, start_seq=max_seq)
    try:
        _execute_graph_stream(
            run_id=run_id,
            graph_input=Command(resume=answer),
            emitter=emitter,
            initial_accum=initial_accum,
        )
    finally:
        emitter.close()
