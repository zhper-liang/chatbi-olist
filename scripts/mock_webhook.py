"""Local Mock Webhook receiver for end-to-end monitoring alert acceptance testing (SSOT Section 10 & 15.1).

Runs on `127.0.0.1:18080` when `WEBHOOK_ALLOW_LOCAL_MOCK=true`.
Endpoints:
- POST /webhook   -> store received JSON event
- GET /events     -> inspect stored events
- DELETE /events  -> clear stored events
- GET /healthz    -> liveness check
"""

from __future__ import annotations

import threading
import uuid
from datetime import UTC, datetime
from typing import Any

import uvicorn
from fastapi import FastAPI, Request

app = FastAPI(title="ChatBI Mock Webhook Receiver", version="0.1.0")

_lock = threading.Lock()
_events: list[dict[str, Any]] = []


@app.post("/webhook")
async def receive_webhook(request: Request) -> dict[str, Any]:
    try:
        payload: Any = await request.json()
    except Exception:
        raw_body = await request.body()
        payload = {"raw": raw_body.decode("utf-8", errors="replace")}

    event_id = f"wh_{uuid.uuid4().hex[:12]}"
    record = {
        "id": event_id,
        "received_at": datetime.now(UTC).isoformat(),
        "headers": {
            k: v
            for k, v in request.headers.items()
            if k.lower() not in {"authorization", "cookie"}
        },
        "payload": payload,
    }
    with _lock:
        _events.append(record)
        count = len(_events)
    return {"ok": True, "id": event_id, "count": count}


@app.get("/events")
async def list_events() -> dict[str, Any]:
    with _lock:
        snapshot = list(_events)
    return {"items": snapshot, "total": len(snapshot)}


@app.delete("/events")
async def clear_events() -> dict[str, Any]:
    with _lock:
        cleared = len(_events)
        _events.clear()
    return {"ok": True, "cleared": cleared}


@app.get("/healthz")
async def healthz() -> dict[str, Any]:
    with _lock:
        count = len(_events)
    return {"status": "ok", "events_count": count}


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=18080)
