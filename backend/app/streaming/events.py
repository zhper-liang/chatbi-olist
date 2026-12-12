"""Redis Stream event emitter, token-merging persistence, and resumable SSE streaming.

SSOT Sections 4.1, 4.3, 8.1:
- SSE `id:` strictly uses Redis Stream Entry ID (e.g. `1734000000000-0`) so `Last-Event-ID`
  maps 1-to-1 to `XREAD` cursors; `data` JSON carries monotonic `seq` starting from 1.
- Worker persists `app.run_events` atomically on terminal / `waiting_input` state, merging
  consecutive `token` deltas into a single consolidated event while keeping process events
  1-by-1 and preserving `stream_id`.
- When Redis Stream expires (`EXISTS run:{id} == 0`), SSE falls back to `app.run_events`
  ordered by `seq` and filtered strictly after `last_event_id`.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from typing import Any

import redis
import redis.asyncio as aioredis
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import get_async_session_factory
from app.core.logging import get_logger
from app.models import AgentRun, Report, RunEvent

logger = get_logger(__name__)

RUN_TERMINAL_EVENTS: frozenset[str] = frozenset({"run_finished", "clarification_required"})
REPORT_TERMINAL_EVENTS: frozenset[str] = frozenset({"report_finished", "report_failed"})
RUN_TERMINAL_DB_STATUSES: frozenset[str] = frozenset(
    {"succeeded", "failed", "canceled", "waiting_input"}
)
REPORT_TERMINAL_DB_STATUSES: frozenset[str] = frozenset({"done", "failed"})

SSE_HEARTBEAT = ": heartbeat\n\n"
DEFAULT_STREAM_TTL_S = 3600


def _decode_str(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8")
    return str(value)


def _parse_stream_id(stream_id: str) -> tuple[int, int] | None:
    """Parse Redis Stream ID `<ms>-<seq>` into a comparable integer tuple."""
    parts = stream_id.strip().split("-", 1)
    if len(parts) != 2:
        return None
    try:
        return (int(parts[0]), int(parts[1]))
    except ValueError:
        return None


def stream_id_after(candidate: str | None, last_event_id: str | None) -> bool:
    """Return True if `candidate` is strictly newer than `last_event_id`."""
    if not last_event_id or last_event_id in {"0", "0-0"}:
        return True
    if not candidate:
        return False
    cand_parsed = _parse_stream_id(candidate)
    last_parsed = _parse_stream_id(last_event_id)
    if cand_parsed is not None and last_parsed is not None:
        return cand_parsed > last_parsed
    return candidate > last_event_id


def format_sse(stream_id: str, event_type: str, data: dict[str, Any]) -> str:
    """Encode an SSE frame using Redis Stream ID as `id:`."""
    serialized = json.dumps(data, ensure_ascii=False, default=str)
    return f"id: {stream_id}\nevent: {event_type}\ndata: {serialized}\n\n"


def merge_buffered_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge consecutive `token` events into one consolidated event while keeping others 1-by-1.

    Preserves the first `seq` of a token burst (maintaining monotonic ordering) and the last
    `stream_id` so clients resuming after that stream_id do not receive duplicate tokens.
    """
    merged: list[dict[str, Any]] = []
    for raw in events:
        ev = {
            "run_id": raw["run_id"],
            "seq": int(raw["seq"]),
            "stream_id": raw.get("stream_id"),
            "type": str(raw["type"]),
            "node": str(raw.get("node", "")),
            "payload": dict(raw.get("payload") or {}),
            "ts": raw["ts"],
        }
        if (
            merged
            and ev["type"] == "token"
            and merged[-1]["type"] == "token"
            and merged[-1].get("node", "") == ev["node"]
        ):
            prev_delta = str(merged[-1]["payload"].get("delta", ""))
            curr_delta = str(ev["payload"].get("delta", ""))
            merged[-1]["payload"]["delta"] = prev_delta + curr_delta
            if ev["stream_id"] is not None:
                merged[-1]["stream_id"] = ev["stream_id"]
            merged[-1]["ts"] = ev["ts"]
        else:
            merged.append(ev)
    return merged


def _get_sync_redis() -> redis.Redis[Any]:
    settings = get_settings()
    return redis.Redis.from_url(settings.redis_url, decode_responses=True)


class RunEventEmitter:
    """Sync event emitter used by Celery workers to push to Redis Stream & persist to PG."""

    def __init__(
        self,
        run_id: str,
        redis_client: Any | None = None,
        *,
        start_seq: int = 0,
    ) -> None:
        self.run_id = run_id
        self.stream_key = f"run:{run_id}"
        self._owns_redis = redis_client is None
        self._redis: Any = redis_client if redis_client is not None else _get_sync_redis()
        self._seq: int = max(0, int(start_seq))
        self._buffer: list[dict[str, Any]] = []

    @property
    def seq(self) -> int:
        return self._seq

    @property
    def buffered_events(self) -> list[dict[str, Any]]:
        return list(self._buffer)

    def emit(self, event_type: str, payload: dict[str, Any], node: str = "") -> str:
        """Append event to Redis Stream `run:{run_id}` and buffer it for atomic DB persistence."""
        self._seq += 1
        now_dt = datetime.now(UTC)
        envelope = {
            "run_id": self.run_id,
            "seq": self._seq,
            "ts": now_dt.isoformat(),
            "node": node,
            "payload": payload,
        }
        fields = {
            "type": event_type,
            "data": json.dumps(envelope, ensure_ascii=False, default=str),
        }
        raw_stream_id = self._redis.xadd(self.stream_key, fields)
        stream_id = _decode_str(raw_stream_id)
        self._buffer.append(
            {
                "run_id": self.run_id,
                "seq": self._seq,
                "stream_id": stream_id,
                "type": event_type,
                "node": node,
                "payload": dict(payload),
                "ts": now_dt,
            }
        )
        return stream_id

    def persist_events(self, session: Session) -> int:
        """Persist buffered events into `app.run_events`, merging consecutive `token` deltas.

        Safe to call within the worker's terminal/waiting_input transaction; clears the internal
        buffer after staging rows so subsequent calls do not double-write.
        """
        if not self._buffer:
            return 0
        consolidated = merge_buffered_events(self._buffer)
        rows_to_insert: list[dict[str, Any]] = []
        for ev in consolidated:
            payload = dict(ev["payload"])
            if ev.get("node") and "node" not in payload:
                payload["_node"] = ev["node"]
            rows_to_insert.append(
                {
                    "run_id": ev["run_id"],
                    "seq": ev["seq"],
                    "stream_id": ev["stream_id"],
                    "type": ev["type"],
                    "payload": payload,
                    "ts": ev["ts"],
                }
            )

        dialect_name = ""
        bind = session.get_bind()
        if bind is not None:
            dialect_name = getattr(getattr(bind, "dialect", None), "name", "")

        if dialect_name == "postgresql":
            stmt = (
                pg_insert(RunEvent)
                .values(rows_to_insert)
                .on_conflict_do_nothing(index_elements=["run_id", "seq"])
            )
            session.execute(stmt)
        else:
            session.add_all([RunEvent(**row) for row in rows_to_insert])

        self._buffer.clear()
        return len(rows_to_insert)

    def finish(
        self,
        payload: dict[str, Any] | None = None,
        *,
        expire_seconds: int = DEFAULT_STREAM_TTL_S,
    ) -> str:
        """Emit `run_finished` and set TTL on the Redis Stream."""
        stream_id = self.emit("run_finished", payload or {}, node="")
        try:
            self._redis.expire(self.stream_key, expire_seconds)
        except Exception as exc:
            logger.warning("redis_stream_expire_failed", run_id=self.run_id, error=str(exc))
        return stream_id

    def close(self) -> None:
        if self._owns_redis and self._redis is not None:
            with contextlib.suppress(Exception):
                self._redis.close()


def _build_replay_envelope(row: RunEvent) -> dict[str, Any]:
    raw_payload = dict(row.payload) if isinstance(row.payload, dict) else {}
    node = str(raw_payload.pop("_node", raw_payload.get("node", "")))
    ts_str = row.ts.isoformat() if isinstance(row.ts, datetime) else str(row.ts)
    return {
        "run_id": row.run_id,
        "seq": row.seq,
        "ts": ts_str,
        "node": node,
        "payload": raw_payload,
    }


async def _load_run_state_and_events(
    run_id: str,
    db_session_factory: Callable[[], Any],
) -> tuple[str | None, list[RunEvent]]:
    async with db_session_factory() as session:
        run_res = await session.execute(select(AgentRun.status).where(AgentRun.id == run_id))
        run_status = run_res.scalar_one_or_none()
        ev_res = await session.execute(
            select(RunEvent).where(RunEvent.run_id == run_id).order_by(RunEvent.seq.asc())
        )
        events = list(ev_res.scalars().all())
        return (str(run_status) if run_status is not None else None, events)


async def _load_run_status(
    run_id: str,
    db_session_factory: Callable[[], Any],
) -> str | None:
    async with db_session_factory() as session:
        run_res = await session.execute(select(AgentRun.status).where(AgentRun.id == run_id))
        status_val = run_res.scalar_one_or_none()
        return str(status_val) if status_val is not None else None


async def stream_run_events(
    run_id: str,
    *,
    last_event_id: str | None = None,
    heartbeat_s: float = 15.0,
    redis_client: Any | None = None,
    db_session_factory: Callable[[], Any] | None = None,
) -> AsyncIterator[str]:
    """Stream SSE events for a run from Redis Stream, falling back to `app.run_events` if expired."""
    settings = get_settings()
    owns_client = redis_client is None
    client: Any = (
        redis_client
        if redis_client is not None
        else aioredis.from_url(
            settings.redis_url,
            decode_responses=True,
            socket_timeout=None,
            socket_connect_timeout=5.0,
        )
    )
    session_factory = db_session_factory or get_async_session_factory()
    stream_key = f"run:{run_id}"
    block_ms = max(100, int(heartbeat_s * 1000))

    try:
        exists = int(await client.exists(stream_key))
        if exists == 0:
            run_status, persisted = await _load_run_state_and_events(run_id, session_factory)
            # If the run is already finished/paused or has persisted events after expiration,
            # replay directly from `app.run_events` ordered by seq.
            if persisted or run_status in RUN_TERMINAL_DB_STATUSES or run_status is None:
                for row in persisted:
                    sid = row.stream_id or f"0-{row.seq}"
                    if not stream_id_after(sid, last_event_id):
                        continue
                    envelope = _build_replay_envelope(row)
                    yield format_sse(sid, row.type, envelope)
                return

        cursor = last_event_id or "0-0"
        while True:
            try:
                response = await client.xread(
                    streams={stream_key: cursor},
                    block=block_ms,
                    count=100,
                )
            except (redis.exceptions.TimeoutError, TimeoutError):
                response = []
            if not response:
                # Re-check whether the stream expired or the run finished without an event.
                still_exists = int(await client.exists(stream_key))
                run_status = await _load_run_status(run_id, session_factory)
                if still_exists == 0 and run_status in RUN_TERMINAL_DB_STATUSES:
                    _, persisted = await _load_run_state_and_events(run_id, session_factory)
                    for row in persisted:
                        sid = row.stream_id or f"0-{row.seq}"
                        if not stream_id_after(sid, cursor):
                            continue
                        yield format_sse(sid, row.type, _build_replay_envelope(row))
                    return
                if run_status is None:
                    return
                yield SSE_HEARTBEAT
                continue

            for _key, entries in response:
                for raw_id, fields in entries:
                    entry_id = _decode_str(raw_id)
                    cursor = entry_id
                    if isinstance(fields, dict):
                        raw_type = fields.get("type") or fields.get(b"type") or "message"
                        raw_data = fields.get("data") or fields.get(b"data") or "{}"
                    else:
                        raw_type = "message"
                        raw_data = "{}"
                    event_type = _decode_str(raw_type)
                    data_str = _decode_str(raw_data)
                    try:
                        data = json.loads(data_str)
                    except json.JSONDecodeError:
                        data = {
                            "run_id": run_id,
                            "seq": 0,
                            "ts": datetime.now(UTC).isoformat(),
                            "node": "",
                            "payload": {"raw": data_str},
                        }
                    yield format_sse(entry_id, event_type, data)
                    if event_type in RUN_TERMINAL_EVENTS:
                        return
    finally:
        if owns_client:
            await client.aclose()


def emit_report_event(
    report_id: str,
    event_type: str,
    payload: dict[str, Any],
    *,
    redis_client: Any | None = None,
    expire_seconds: int = DEFAULT_STREAM_TTL_S,
) -> str:
    """Push a report progress event to Redis Stream `report:{report_id}`."""
    owns_client = redis_client is None
    client: Any = redis_client if redis_client is not None else _get_sync_redis()
    stream_key = f"report:{report_id}"
    seq_key = f"report:{report_id}:seq"
    try:
        seq = int(client.incr(seq_key))
        client.expire(seq_key, expire_seconds)
        envelope = {
            "report_id": report_id,
            "seq": seq,
            "ts": datetime.now(UTC).isoformat(),
            "payload": payload,
        }
        raw_stream_id = client.xadd(
            stream_key,
            {
                "type": event_type,
                "data": json.dumps(envelope, ensure_ascii=False, default=str),
            },
        )
        client.expire(stream_key, expire_seconds)
        return _decode_str(raw_stream_id)
    finally:
        if owns_client:
            with contextlib.suppress(Exception):
                client.close()


async def _load_report_status(
    report_id: str,
    db_session_factory: Callable[[], Any],
) -> str | None:
    async with db_session_factory() as session:
        res = await session.execute(select(Report.status).where(Report.id == report_id))
        status_val = res.scalar_one_or_none()
        return str(status_val) if status_val is not None else None


async def stream_report_events(
    report_id: str,
    *,
    last_event_id: str | None = None,
    heartbeat_s: float = 15.0,
    redis_client: Any | None = None,
    db_session_factory: Callable[[], Any] | None = None,
) -> AsyncIterator[str]:
    """Stream SSE events for an async report from Redis Stream `report:{report_id}`."""
    settings = get_settings()
    owns_client = redis_client is None
    client: Any = (
        redis_client
        if redis_client is not None
        else aioredis.from_url(
            settings.redis_url,
            decode_responses=True,
            socket_timeout=None,
            socket_connect_timeout=5.0,
        )
    )
    session_factory = db_session_factory or get_async_session_factory()
    stream_key = f"report:{report_id}"
    block_ms = max(100, int(heartbeat_s * 1000))

    try:
        exists = int(await client.exists(stream_key))
        if exists == 0:
            report_status = await _load_report_status(report_id, session_factory)
            if report_status in REPORT_TERMINAL_DB_STATUSES:
                terminal_type = (
                    "report_finished" if report_status == "done" else "report_failed"
                )
                yield format_sse(
                    "0-1",
                    terminal_type,
                    {
                        "report_id": report_id,
                        "seq": 1,
                        "ts": datetime.now(UTC).isoformat(),
                        "payload": {"status": report_status},
                    },
                )
                return
            if report_status is None:
                return

        cursor = last_event_id or "0-0"
        while True:
            try:
                response = await client.xread(
                    streams={stream_key: cursor},
                    block=block_ms,
                    count=100,
                )
            except (redis.exceptions.TimeoutError, TimeoutError):
                response = []
            if not response:
                report_status = await _load_report_status(report_id, session_factory)
                if report_status in REPORT_TERMINAL_DB_STATUSES:
                    still_exists = int(await client.exists(stream_key))
                    if still_exists == 0:
                        terminal_type = (
                            "report_finished" if report_status == "done" else "report_failed"
                        )
                        yield format_sse(
                            "0-1",
                            terminal_type,
                            {
                                "report_id": report_id,
                                "seq": 1,
                                "ts": datetime.now(UTC).isoformat(),
                                "payload": {"status": report_status},
                            },
                        )
                        return
                if report_status is None:
                    return
                yield SSE_HEARTBEAT
                continue

            for _key, entries in response:
                for raw_id, fields in entries:
                    entry_id = _decode_str(raw_id)
                    cursor = entry_id
                    if isinstance(fields, dict):
                        raw_type = fields.get("type") or fields.get(b"type") or "message"
                        raw_data = fields.get("data") or fields.get(b"data") or "{}"
                    else:
                        raw_type = "message"
                        raw_data = "{}"
                    event_type = _decode_str(raw_type)
                    data_str = _decode_str(raw_data)
                    try:
                        data = json.loads(data_str)
                    except json.JSONDecodeError:
                        data = {
                            "report_id": report_id,
                            "seq": 0,
                            "ts": datetime.now(UTC).isoformat(),
                            "payload": {"raw": data_str},
                        }
                    yield format_sse(entry_id, event_type, data)
                    if event_type in REPORT_TERMINAL_EVENTS:
                        return
    finally:
        if owns_client:
            await client.aclose()
