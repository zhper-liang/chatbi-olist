"""Phase 2-5 Exit Gate integration tests against live PostgreSQL (:5433) and Redis (:6380).

Covers:
- P2: Run lifecycle (POST 202 -> run_agent -> Redis Stream -> SSE Last-Event-ID resume ->
      Redis expiry DB replay -> cancel -> Lua rate limit)
- P3: HITL ask_clarification interrupt -> atomic CAS /resume (200 vs 409) -> completion;
      abandoning waiting_input via new run auto-cancels prior run;
      thumbs-up feedback -> fewshot_examples(pending) -> admin approval
- P4: attribution_analysis, forecast_series, review_insights on live dw.* with seller RLS isolation
- P5: Report chord partial-failure isolation (__INJECT_FAILURE__ -> "该维度暂无足够数据" + MD export);
      Monitor draft (dw.sim_now() + 14d trend) + SimClock 2018-03-20 replay + auto-diagnosis +
      Mock Webhook (:18080) delivery + UNIQUE(rule_id, window_start) idempotency
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import math
import re
import socket
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
import redis
import uvicorn
from sqlalchemy import delete, select, text

from app.core.config import get_settings
from app.core.database import dispose_async_engine, sync_session_scope
from app.core.ratelimit import RateLimiter
from app.llm.fake_llm import FakeChatModel, ScriptedResponse
from app.main import app
from app.models import (
    AgentRun,
    AlertEvent,
    Conversation,
    FewshotExample,
    MonitorRule,
    Report,
    ReportSection,
    SimClock,
    User,
)
from app.services.report_service import FAILED_SECTION_PLACEHOLDER, INJECT_FAILURE_MARKER
from app.tools.attribution import attribution_analysis
from app.tools.forecast import forecast_series
from app.tools.reviews import review_insights
from app.tools.sql_exec import execute_safe_sql
from app.workers.agent_tasks import resume_agent, run_agent
from app.workers.monitor_tasks import check_rule, scan_due_rules
from app.workers.notify_tasks import send_webhook
from app.workers.report_tasks import finalize_report, plan_report, run_section

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SIM_NOW_DT = datetime(2018, 8, 31, 23, 59, 59)


@pytest.fixture(autouse=True)
def _fake_llm_env(monkeypatch: pytest.MonkeyPatch):
    """Ensure all integration tests run in deterministic fake LLM mode and restore settings."""
    monkeypatch.setenv("LLM_MODE", "fake")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest_asyncio.fixture
async def client():
    await dispose_async_engine()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac
    await dispose_async_engine()


def _parse_sse_frames(raw_text: str) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    for block in raw_text.strip().split("\n\n"):
        if not block.strip() or block.strip().startswith(":"):
            continue
        frame: dict[str, Any] = {}
        for line in block.splitlines():
            if line.startswith("id:"):
                frame["id"] = line[3:].strip()
            elif line.startswith("event:"):
                frame["event"] = line[6:].strip()
            elif line.startswith("data:"):
                frame["data"] = json.loads(line[5:].strip())
        if frame:
            frames.append(frame)
    return frames


async def _register_and_auth(client: httpx.AsyncClient, prefix: str) -> tuple[dict[str, Any], dict[str, str]]:
    username = f"{prefix}_{uuid.uuid4().hex[:10]}"
    resp = await client.post(
        "/api/auth/register",
        json={"username": username, "password": "Password123!"},
    )
    assert resp.status_code == 201, resp.text
    payload = resp.json()
    return payload, {"Authorization": f"Bearer {payload['access_token']}"}


async def _login(client: httpx.AsyncClient, username: str, password: str) -> tuple[dict[str, Any], dict[str, str]]:
    resp = await client.post(
        "/api/auth/login",
        json={"username": username, "password": password},
    )
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    return payload, {"Authorization": f"Bearer {payload['access_token']}"}


class _DummyTaskResult:
    def __init__(self, task_id: str) -> None:
        self.id = task_id


def _load_mock_webhook_app() -> Any:
    script_path = REPO_ROOT / "scripts" / "mock_webhook.py"
    spec = importlib.util.spec_from_file_location("mock_webhook_mod", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.app


class _LiveMockWebhookServer:
    """Runs `scripts/mock_webhook.py` on 127.0.0.1:18080 inside a background thread."""

    def __init__(self, host: str = "127.0.0.1", port: int = 18080) -> None:
        self.host = host
        self.port = port
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None

    def __enter__(self) -> _LiveMockWebhookServer:
        webhook_app = _load_mock_webhook_app()
        config = uvicorn.Config(
            webhook_app,
            host=self.host,
            port=self.port,
            log_level="error",
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                with socket.create_connection((self.host, self.port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.05)
        else:
            raise RuntimeError(f"Mock webhook server failed to bind on {self.host}:{self.port}")
        return self

    def __exit__(self, *_exc: Any) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=5.0)


# ---------------------------------------------------------------------------
# Phase 2: Run Lifecycle, SSE Last-Event-ID Resume, DB Replay, Cancel & Rate Limit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_run_lifecycle_sse_resume_db_replay_cancel_and_ratelimit(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dispatched: list[str] = []
    monkeypatch.setattr(
        "app.workers.agent_tasks.run_agent.delay",
        lambda rid: (dispatched.append(rid), _DummyTaskResult(f"celery_{rid}"))[1],
    )

    user_data, headers = await _register_and_auth(client, "p2_user")
    user_id = int(user_data["user"]["id"])

    # Create conversation
    r_conv = await client.post("/api/conversations", json={"title": "P2 查数测试"}, headers=headers)
    assert r_conv.status_code == 201
    conv_id = r_conv.json()["id"]

    # 1. POST run -> 202 queued
    r_run = await client.post(
        f"/api/conversations/{conv_id}/runs",
        json={"query": "2018年7月圣保罗州的GMV是多少"},
        headers=headers,
    )
    assert r_run.status_code == 202, r_run.text
    run_id = r_run.json()["run_id"]
    assert r_run.json()["status"] == "queued"
    assert dispatched == [run_id]

    # 2. Execute run_agent synchronously (writes Redis Stream + persists run_events/message/run)
    run_agent(run_id)

    r_status = await client.get(f"/api/runs/{run_id}", headers=headers)
    assert r_status.status_code == 200
    status_body = r_status.json()
    assert status_body["status"] == "succeeded"
    assert status_body["message_id"] is not None

    # 3. Full SSE read from Redis Stream
    r_sse_full = await client.get(f"/api/runs/{run_id}/events", headers=headers)
    assert r_sse_full.status_code == 200
    full_frames = _parse_sse_frames(r_sse_full.text)
    assert len(full_frames) >= 4
    assert full_frames[-1]["event"] == "run_finished"
    assert any(f["event"] == "token" for f in full_frames)
    assert any(f["event"] == "final" for f in full_frames)

    # 4. Partial SSE resume via Last-Event-ID (Redis Stream cursor)
    resume_from_id = full_frames[1]["id"]
    r_sse_resume = await client.get(
        f"/api/runs/{run_id}/events",
        headers={**headers, "Last-Event-ID": resume_from_id},
    )
    assert r_sse_resume.status_code == 200
    resumed_frames = _parse_sse_frames(r_sse_resume.text)
    assert len(resumed_frames) == len(full_frames) - 2
    assert resumed_frames[0]["id"] == full_frames[2]["id"]
    assert resumed_frames[-1]["event"] == "run_finished"

    # 5. Simulate Redis Stream expiry (`DEL run:{run_id}`) -> fallback DB `app.run_events` replay
    r_client = redis.Redis.from_url(get_settings().redis_url, decode_responses=True)
    try:
        r_client.delete(f"run:{run_id}")
        assert r_client.exists(f"run:{run_id}") == 0
    finally:
        r_client.close()

    r_sse_db = await client.get(f"/api/runs/{run_id}/events", headers=headers)
    assert r_sse_db.status_code == 200
    db_frames = _parse_sse_db = _parse_sse_frames(r_sse_db.text)
    assert len(db_frames) >= 3
    # Consecutive tokens were merged into a single consolidated token event in app.run_events
    db_token_frames = [f for f in db_frames if f["event"] == "token"]
    assert len(db_token_frames) == 1
    live_text = "".join(f["data"]["payload"]["delta"] for f in full_frames if f["event"] == "token")
    assert db_token_frames[0]["data"]["payload"]["delta"] == live_text
    assert _parse_sse_db[-1]["event"] == "run_finished"

    # Also verify Last-Event-ID filtering works on DB replay
    first_db_sid = db_frames[0]["id"]
    r_sse_db_partial = await client.get(
        f"/api/runs/{run_id}/events",
        headers={**headers, "Last-Event-ID": first_db_sid},
    )
    db_partial_frames = _parse_sse_frames(r_sse_db_partial.text)
    assert len(db_partial_frames) == len(db_frames) - 1

    # 6. Cancel a queued run & verify run_agent skips idempotently
    r_cancel_create = await client.post(
        f"/api/conversations/{conv_id}/runs",
        json={"query": "取消我"},
        headers=headers,
    )
    assert r_cancel_create.status_code == 202
    cancel_run_id = r_cancel_create.json()["run_id"]

    r_cancel = await client.post(f"/api/runs/{cancel_run_id}/cancel", headers=headers)
    assert r_cancel.status_code == 200
    assert r_cancel.json()["status"] == "canceled"

    # Invoking worker on already-canceled run must be a no-op
    run_agent(cancel_run_id)
    r_after = await client.get(f"/api/runs/{cancel_run_id}", headers=headers)
    assert r_after.json()["status"] == "canceled"

    # 7. Lua token bucket rate limit enforcement (default 10/min -> exhaust triggers 429)
    limiter = RateLimiter(runs_per_minute=2, key_prefix=f"test_p2_{uuid.uuid4().hex[:8]}")
    assert limiter.check_run_rate_limit(user_id, raise_on_limit=False).allowed is True
    assert limiter.check_run_rate_limit(user_id, raise_on_limit=False).allowed is True
    assert limiter.check_run_rate_limit(user_id, raise_on_limit=False).allowed is False


# ---------------------------------------------------------------------------
# Phase 3: HITL Interrupt, Atomic CAS Resume (200 vs 409), Abandon & Feedback->Fewshot
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p3_hitl_cas_resume_abandon_and_feedback_fewshot_approval(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "app.workers.agent_tasks.run_agent.delay",
        lambda rid: _DummyTaskResult(f"celery_{rid}"),
    )
    monkeypatch.setattr(
        "app.workers.agent_tasks.resume_agent.delay",
        lambda rid, _ans: _DummyTaskResult(f"celery_resume_{rid}"),
    )

    _, headers = await _register_and_auth(client, "p3_user")
    _, admin_headers = await _login(client, "admin", "admin123456")

    r_conv = await client.post("/api/conversations", json={"title": "P3 反问测试"}, headers=headers)
    assert r_conv.status_code == 201
    conv_id = r_conv.json()["id"]

    # Scripted FakeChatModel:
    # Call 1 -> ask_clarification (triggers LangGraph interrupt)
    # Call 2 (after resume) -> execute_sql against live dw.order_item_detail
    # Call 3 -> final analyst handoff -> synthesize
    analyst_step = {"n": 0}

    def scripted_hitl_model(task: str, *, streaming: bool = False, **_kwargs: Any) -> Any:
        if task == "route":
            return FakeChatModel(
                task="route", script=[ScriptedResponse(content='{"route": "analysis"}')]
            )
        if task == "analyst":
            analyst_step["n"] += 1
            if analyst_step["n"] == 1:
                return FakeChatModel(
                    task="analyst",
                    script=[
                        ScriptedResponse(
                            content="",
                            tool_calls=[
                                {
                                    "id": "call_clarify_p3",
                                    "name": "ask_clarification",
                                    "args": {
                                        "question": "请问您想看哪个月份的 GMV？",
                                        "options": ["2018-07", "2018-08"],
                                    },
                                }
                            ],
                        )
                    ],
                )
            if analyst_step["n"] == 2:
                return FakeChatModel(
                    task="analyst",
                    script=[
                        ScriptedResponse(
                            content="",
                            tool_calls=[
                                {
                                    "id": "call_sql_p3",
                                    "name": "execute_sql",
                                    "args": {
                                        "sql": (
                                            "SELECT COUNT(DISTINCT order_id) AS orders, "
                                            "ROUND(SUM(price)::numeric, 2) AS gmv "
                                            "FROM dw.order_item_detail "
                                            "WHERE order_status NOT IN ('canceled', 'unavailable') "
                                            "AND purchase_ts >= '2018-07-01' AND purchase_ts < '2018-08-01'"
                                        ),
                                        "purpose": "2018年7月订单与GMV",
                                    },
                                }
                            ],
                        )
                    ],
                )
            return FakeChatModel(
                task="analyst",
                script=[ScriptedResponse(content="数据已查询完毕，请生成最终结论。")],
            )
        return FakeChatModel(
            task=task,
            streaming_enabled=streaming,
            script=[ScriptedResponse(content="2018年7月 GMV 与订单数统计已完成。")],
        )

    monkeypatch.setattr("app.agent.chat_graph.get_chat_model", scripted_hitl_model)

    # 1. Start run -> interrupts at ask_clarification -> waiting_input
    r1 = await client.post(
        f"/api/conversations/{conv_id}/runs",
        json={"query": "最近卖得怎么样"},
        headers=headers,
    )
    assert r1.status_code == 202
    hitl_run_id = r1.json()["run_id"]
    run_agent(hitl_run_id)

    r1_state = await client.get(f"/api/runs/{hitl_run_id}", headers=headers)
    assert r1_state.status_code == 200
    assert r1_state.json()["status"] == "waiting_input"

    # 2. Atomic CAS /resume: fire 2 concurrent requests -> strictly ONE 200 and ONE 409!
    res_a, res_b = await asyncio.gather(
        client.post(f"/api/runs/{hitl_run_id}/resume", json={"answer": "2018-07"}, headers=headers),
        client.post(f"/api/runs/{hitl_run_id}/resume", json={"answer": "2018-07"}, headers=headers),
    )
    codes = sorted([res_a.status_code, res_b.status_code])
    assert codes == [200, 409], f"Expected atomic CAS [200, 409], got {codes}"

    # 3. Complete resumed run via resume_agent -> executes real SQL & persists assistant message
    resume_agent(hitl_run_id, "2018-07")
    r1_done = await client.get(f"/api/runs/{hitl_run_id}", headers=headers)
    assert r1_done.status_code == 200
    assert r1_done.json()["status"] == "succeeded"
    assistant_msg_id = r1_done.json()["message_id"]
    assert assistant_msg_id is not None

    # 4. Thumbs-up feedback -> creates fewshot_examples(pending) -> admin approves!
    created_fewshot_id: int | None = None
    try:
        r_fb = await client.post(
            f"/api/messages/{assistant_msg_id}/feedback",
            json={"rating": 1, "comment": "非常准确"},
            headers=headers,
        )
        assert r_fb.status_code == 201, r_fb.text
        created_fewshot_id = r_fb.json()["fewshot_id"]
        assert created_fewshot_id is not None

        r_approve = await client.post(
            f"/api/fewshots/{created_fewshot_id}/approve",
            headers=admin_headers,
        )
        assert r_approve.status_code == 200, r_approve.text
        assert r_approve.json()["status"] == "approved"
    finally:
        if created_fewshot_id is not None:
            with sync_session_scope() as session:
                session.execute(
                    delete(FewshotExample).where(FewshotExample.id == created_fewshot_id)
                )

    # 5. Abandon waiting_input run by sending a NEW run in the same conversation -> auto-cancel!
    analyst_step["n"] = 0  # Reset so next run interrupts at step 1 again
    r_wait = await client.post(
        f"/api/conversations/{conv_id}/runs",
        json={"query": "再看看最近表现"},
        headers=headers,
    )
    assert r_wait.status_code == 202
    abandoned_run_id = r_wait.json()["run_id"]
    run_agent(abandoned_run_id)
    assert (await client.get(f"/api/runs/{abandoned_run_id}", headers=headers)).json()["status"] == "waiting_input"

    # Switch model to normal completion for the superseding new query
    monkeypatch.setattr(
        "app.agent.chat_graph.get_chat_model",
        lambda task, *, streaming=False, **_kw: FakeChatModel(
            task=task, streaming_enabled=streaming
        ),
    )

    r_new = await client.post(
        f"/api/conversations/{conv_id}/runs",
        json={"query": "你好，不用查刚才那个了"},
        headers=headers,
    )
    assert r_new.status_code == 202, r_new.text
    new_run_id = r_new.json()["run_id"]

    # Prior waiting_input run was auto-canceled cleanly
    r_abandoned_check = await client.get(f"/api/runs/{abandoned_run_id}", headers=headers)
    assert r_abandoned_check.json()["status"] == "canceled"

    # New run executes cleanly with zero 400 errors (thread_id=run_id isolation!)
    run_agent(new_run_id)
    r_new_done = await client.get(f"/api/runs/{new_run_id}", headers=headers)
    assert r_new_done.json()["status"] == "succeeded"


# ---------------------------------------------------------------------------
# Phase 4: Attribution, Forecast & Review Insights + Seller RLS Isolation
# ---------------------------------------------------------------------------


def test_p4_analytics_and_seller_rls_isolation() -> None:
    with sync_session_scope() as session:
        seller_user = session.execute(
            select(User).where(User.username == "seller_demo")
        ).scalar_one()
        admin_user = session.execute(select(User).where(User.username == "admin")).scalar_one()
        seller_id = seller_user.seller_id
        admin_id = int(admin_user.id)
    assert seller_id is not None

    # 1. Attribution analysis: platform vs seller RLS
    platform_attr = attribution_analysis(
        metric="gmv",
        dimensions=["category_cn", "customer_state"],
        base_period=("2018-06-01", "2018-07-01"),
        compare_period=("2018-07-01", "2018-08-01"),
        seller_id=None,
    )
    seller_attr = attribution_analysis(
        metric="gmv",
        dimensions=["category_cn", "customer_state"],
        base_period=("2018-06-01", "2018-07-01"),
        compare_period=("2018-07-01", "2018-08-01"),
        seller_id=seller_id,
    )
    p_fd = platform_attr["factor_decomposition"]
    s_fd = seller_attr["factor_decomposition"]
    assert math.isclose(p_fd["order_effect"] + p_fd["aov_effect"], p_fd["delta_gmv"], abs_tol=1e-6)
    assert math.isclose(s_fd["order_effect"] + s_fd["aov_effect"], s_fd["delta_gmv"], abs_tol=1e-6)
    assert p_fd["curr_gmv"] > s_fd["curr_gmv"] >= 0.0

    # 2. Forecast series on real monthly GMV dataset from dw.order_item_detail
    handle = execute_safe_sql(
        """
        SELECT DATE_TRUNC('month', purchase_ts)::date AS month,
               SUM(price)::float8 AS gmv
        FROM dw.order_item_detail
        WHERE order_status NOT IN ('canceled', 'unavailable')
          AND purchase_ts >= '2017-09-01'
          AND purchase_ts < '2018-08-01'
        GROUP BY 1
        ORDER BY 1
        """,
        user_id=admin_id,
        seller_id=None,
        use_cache=False,
    )
    assert handle.row_count >= 10
    fc = forecast_series(handle.dataset_id, time_col="month", value_col="gmv", horizon=3, owner_id=admin_id)
    assert len(fc["forecast"]) == 3
    for step in fc["forecast"]:
        assert step["lower_95"] <= step["predicted"] <= step["upper_95"]

    # 3. Review insights: platform vs seller RLS + <review_data> delimiters
    platform_rev = review_insights(
        filters={"customer_state": "RJ"},
        period=("2018-01-01", "2018-05-01"),
        score_range=(1, 2),
        seller_id=None,
        limit_quotes=5,
    )
    seller_rev = review_insights(
        filters={"customer_state": "RJ"},
        period=("2018-01-01", "2018-05-01"),
        score_range=(1, 2),
        seller_id=seller_id,
        limit_quotes=5,
    )
    assert platform_rev["total_reviews"] > seller_rev["total_reviews"] >= 0
    assert platform_rev["safe_quotes_block"].startswith("<review_data>")
    assert platform_rev["safe_quotes_block"].endswith("</review_data>")


# ---------------------------------------------------------------------------
# Phase 5A: Report Chord Partial Failure Isolation & Markdown Export
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p5_report_chord_partial_failure_isolation_and_export(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Stub plan_report.delay so POST /api/reports returns queued and we drive chord deterministically
    monkeypatch.setattr(
        "app.workers.report_tasks.plan_report.delay",
        lambda rid: _DummyTaskResult(f"plan_{rid}"),
    )

    _, headers = await _register_and_auth(client, "p5_report")

    r_create = await client.post(
        "/api/reports",
        json={"topic": "2018 Q2 经营与履约质量复盘", "period": "2018-Q2"},
        headers=headers,
    )
    assert r_create.status_code == 202, r_create.text
    report_id = r_create.json()["id"]

    # Intercept chord dispatch in plan_report so we can inject __INJECT_FAILURE__ on section 3
    # and run the exact chord tasks (`run_section` x N -> `finalize_report`) cleanly.
    captured_section_ids: list[int] = []

    class _MockChord:
        def __init__(self, header: Any, _callback: Any) -> None:
            for sig in header:
                captured_section_ids.append(int(sig.args[1]))

        def apply_async(self) -> _DummyTaskResult:
            return _DummyTaskResult("mock_chord")

    monkeypatch.setattr("app.workers.report_tasks.chord", _MockChord)

    plan_res = plan_report(report_id)
    assert plan_res["status"] == "running"
    assert len(captured_section_ids) == 4

    # Inject failure marker into the 3rd section
    failing_sec_id = captured_section_ids[2]
    with sync_session_scope() as session:
        sec = session.get(ReportSection, failing_sec_id)
        assert sec is not None
        sec.sub_query = f"{INJECT_FAILURE_MARKER} 模拟第三章故障"

    # Execute all 4 sections (run_section MUST NEVER raise even on injected failure!)
    section_results = [run_section(report_id, sid) for sid in captured_section_ids]
    done_results = [r for r in section_results if r["status"] == "done"]
    failed_results = [r for r in section_results if r["status"] == "failed"]
    assert len(done_results) == 3
    assert len(failed_results) == 1
    assert failed_results[0]["section_id"] == failing_sec_id

    # Finalize report chord callback
    final_res = finalize_report(section_results, report_id)
    assert final_res["status"] == "done"

    # Verify DB state and storage file
    r_detail = await client.get(f"/api/reports/{report_id}", headers=headers)
    assert r_detail.status_code == 200
    detail = r_detail.json()
    assert detail["status"] == "done"
    assert detail["markdown_rel_path"] == f"reports/{report_id}.md"
    sec_statuses = {s["id"]: s["status"] for s in detail["sections"]}
    assert sec_statuses[failing_sec_id] == "failed"
    assert sum(1 for st in sec_statuses.values() if st == "done") == 3

    md_file = get_settings().storage_path / "reports" / f"{report_id}.md"
    assert md_file.exists()
    assert FAILED_SECTION_PLACEHOLDER in md_file.read_text(encoding="utf-8")

    # Verify export endpoint returns 200 with graceful degraded section placeholder
    r_export = await client.get(f"/api/reports/{report_id}/export?format=md", headers=headers)
    assert r_export.status_code == 200
    assert FAILED_SECTION_PLACEHOLDER in r_export.text

    # Clean up test report artifact
    md_file.unlink(missing_ok=True)
    with sync_session_scope() as session:
        session.execute(delete(Report).where(Report.id == report_id))


# ---------------------------------------------------------------------------
# Phase 5B: Monitor Draft + SimClock Replay (2018-03-20) + Mock Webhook + Idempotency
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p5_monitor_simclock_replay_mock_webhook_and_idempotency(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WEBHOOK_ALLOW_LOCAL_MOCK", "true")
    monkeypatch.setenv("WEBHOOK_LOCAL_MOCK_ALLOWLIST", "127.0.0.1:18080")
    get_settings.cache_clear()

    # Capture async task dispatches so we can execute them synchronously & deterministically
    queued_checks: list[tuple[int, str | None]] = []
    queued_webhooks: list[tuple[int, str, dict[str, Any]]] = []

    monkeypatch.setattr(
        "app.workers.monitor_tasks.check_rule.delay",
        lambda rid, force_now=None: (
            queued_checks.append((int(rid), force_now)),
            _DummyTaskResult(f"chk_{rid}"),
        )[1],
    )
    monkeypatch.setattr(
        "app.workers.monitor_tasks.send_webhook.delay",
        lambda aid, url, payload: (
            queued_webhooks.append((int(aid), str(url), dict(payload))),
            _DummyTaskResult(f"wh_{aid}"),
        )[1],
    )

    _, headers = await _register_and_auth(client, "p5_monitor")
    rule_id: int | None = None
    diag_conv_ids: list[Any] = []

    try:
        with _LiveMockWebhookServer("127.0.0.1", 18080):
            # Clear mock webhook receiver
            async with httpx.AsyncClient(base_url="http://127.0.0.1:18080") as wh_client:
                await wh_client.delete("/events")

            # 1. Draft rule from natural language -> dw.sim_now() enforced + 14d trend preview
            r_draft = await client.post(
                "/api/monitors/draft",
                json={"nl_text": "7日物流延期率超过12%时告警"},
                headers=headers,
            )
            assert r_draft.status_code == 200, r_draft.text
            draft = r_draft.json()
            assert "dw.sim_now()" in draft["sql"].lower()
            assert "current_date" not in draft["sql"].lower()
            assert re.search(r"(?<!sim_)\bnow\s*\(\s*\)", draft["sql"], re.IGNORECASE) is None
            assert draft["operator"] == ">"
            assert math.isclose(draft["threshold"], 0.12, abs_tol=1e-6)
            assert len(draft["trend_14d"]) >= 1

            # 2. Save rule pointing to local Mock Webhook
            r_create = await client.post(
                "/api/monitors",
                json={
                    "name": draft["name"],
                    "nl_text": draft["nl_text"],
                    "sql": draft["sql"],
                    "operator": draft["operator"],
                    "threshold": draft["threshold"],
                    "cron": "0 0 * * *",
                    "dsl_json": draft["dsl_json"],
                    "time_source": "sim",
                    "cooldown_minutes": 1440,
                    "auto_diagnose": True,
                    "webhook_url": "http://127.0.0.1:18080/webhook",
                },
                headers=headers,
            )
            assert r_create.status_code == 201, r_create.text
            rule_id = int(r_create.json()["id"])

            # 3. Rewind SimClock to 2018-03-20 23:59:59 (real Olist late-delivery spike ~20.4%!)
            spike_ts = datetime(2018, 3, 20, 23, 59, 59)
            with sync_session_scope() as session:
                clock = session.get(SimClock, 1)
                assert clock is not None
                clock.sim_now = spike_ts
                clock.running = False
                rule_row = session.get(MonitorRule, rule_id)
                assert rule_row is not None
                rule_row.next_run_at = datetime(2018, 3, 20, 0, 0, 0)

            # 4. Run scan_due_rules("sim") -> dispatches our rule -> run check_rule -> send_webhook
            scan_res = scan_due_rules("sim")
            assert rule_id in scan_res["dispatched_rule_ids"]
            matching_dispatches = [(rid, fn) for rid, fn in queued_checks if rid == rule_id]
            assert len(matching_dispatches) == 1

            chk_res = check_rule(rule_id, force_now=matching_dispatches[0][1])
            assert chk_res["triggered"] is True, chk_res
            assert chk_res["value"] > 0.12
            assert chk_res["diagnosis_run_id"] is not None
            assert chk_res["webhook_dispatched"] is True
            assert len(queued_webhooks) == 1

            # Deliver webhook synchronously via send_webhook task
            aid, wh_url, card_payload = queued_webhooks[0]
            wh_res = send_webhook(aid, wh_url, card_payload)
            assert wh_res["notify_status"] == "sent"
            assert wh_res["http_status"] == 200

            # 5. Verify Mock Webhook received alert + diagnosis card
            async with httpx.AsyncClient(base_url="http://127.0.0.1:18080") as wh_client:
                ev_resp = await wh_client.get("/events")
                assert ev_resp.status_code == 200
                ev_data = ev_resp.json()
                assert ev_data["total"] == 1
                received_payload = ev_data["items"][0]["payload"]
                assert received_payload["rule_id"] == rule_id
                assert received_payload["diagnosis_run_id"] == chk_res["diagnosis_run_id"]
                assert received_payload["diagnosis_summary"]

            # 6. Verify AlertEvent persisted and accessible via API
            r_alerts = await client.get(f"/api/monitors/{rule_id}/alerts", headers=headers)
            assert r_alerts.status_code == 200
            assert r_alerts.json()["total"] == 1
            assert r_alerts.json()["items"][0]["notify_status"] == "sent"

            # 7. Idempotency check: clear cooldown and re-run SAME window -> UNIQUE(rule_id, window_start) prevents duplicate!
            with sync_session_scope() as session:
                rule_row = session.get(MonitorRule, rule_id)
                assert rule_row is not None
                rule_row.last_alert_at = None

            dup_res = check_rule(rule_id, force_now=spike_ts.isoformat())
            assert dup_res["triggered"] is False
            assert dup_res["reason"] == "duplicate_window"
            assert len(queued_webhooks) == 1  # No duplicate webhook dispatched

            with sync_session_scope() as session:
                alerts = list(
                    session.execute(
                        select(AlertEvent).where(AlertEvent.rule_id == rule_id)
                    ).scalars().all()
                )
                assert len(alerts) == 1
                if alerts[0].diagnosis_run_id:
                    diag_run = session.get(AgentRun, alerts[0].diagnosis_run_id)
                    if diag_run is not None:
                        diag_conv_ids.append(diag_run.conversation_id)
    finally:
        # ALWAYS restore SimClock to 2018-08-31 23:59:59 and clean up test monitor rows
        with sync_session_scope() as session:
            session.execute(
                text(
                    "UPDATE app.sim_clock SET sim_now = :ts, running = FALSE WHERE id = 1"
                ),
                {"ts": DEFAULT_SIM_NOW_DT},
            )
            if rule_id is not None:
                session.execute(delete(MonitorRule).where(MonitorRule.id == rule_id))
            for cid in diag_conv_ids:
                session.execute(delete(Conversation).where(Conversation.id == cid))
        get_settings.cache_clear()
