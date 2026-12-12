"""Locust load testing suite for ChatBI Olist concurrent SSE runs & latency sampling.

Supports two operating modes (SSOT Section 14.1):
- Fake mode (`LOADTEST_MODE=fake`, default): stress-tests 50-200 concurrent SSE users
  (register/login -> create conversation -> POST run -> stream SSE until `run_finished`).
- Real mode (`LOADTEST_MODE=real`): low-concurrency end-to-end P50/P95 & TTFT sampling
  against real Qwen LLM + PostgreSQL `dw.*` views.

Environment variables:
- `LOADTEST_BASE_URL`: Target API base URL (default `http://127.0.0.1:8001`).
- `LOADTEST_USER`: Existing username when sharing one account (default `analyst_demo`).
- `LOADTEST_PASS`: Password for `LOADTEST_USER` (default `analyst123456`).
- `LOADTEST_MODE`: `fake` | `real` (default `fake`).
- `LOADTEST_UNIQUE_USERS`: `1`/`true` registers a unique analyst per VU to avoid tripping
  the per-user 10 req/min rate limit & 2-concurrent-runs guard during 50-200 VU concurrency
  tests (defaults to `1` in fake mode, `0` in real mode).
- `LOADTEST_SSE_TIMEOUT_S`: Per-stream read timeout in seconds (default `180`).
"""

from __future__ import annotations

import json
import os
import random
import time
import uuid
from typing import Any

from locust import HttpUser, between, task

DEFAULT_BASE_URL = os.getenv("LOADTEST_BASE_URL", "http://127.0.0.1:8001").rstrip("/")
DEFAULT_USER = os.getenv("LOADTEST_USER", "analyst_demo")
DEFAULT_PASS = os.getenv("LOADTEST_PASS", "analyst123456")
LOADTEST_MODE = os.getenv("LOADTEST_MODE", "fake").strip().lower()
SSE_TIMEOUT_S = float(os.getenv("LOADTEST_SSE_TIMEOUT_S", "180"))

_unique_default = "1" if LOADTEST_MODE == "fake" else "0"
USE_UNIQUE_USERS = os.getenv("LOADTEST_UNIQUE_USERS", _unique_default).strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}

FAKE_MODE_QUERIES: tuple[str, ...] = (
    "2018年7月圣保罗州GMV和订单数是多少？",
    "近30天各品类GMV排名前10有哪些？",
    "2018年Q2物流延期率按月趋势如何？",
    "对比圣保罗州与里约州的客单价和差评率",
    "最近电脑配件类目的平均评分是多少？",
)

REAL_MODE_QUERIES: tuple[str, ...] = (
    "2018年7月已送达订单数和GMV（不含运费）是多少？",
    "2018年Q2各月GMV环比变化趋势如何？",
    "圣保罗州电脑配件类目的销量和平均评分是多少？",
    "2018年Q1差评率最高的3个品类及其主要差评原因是什么？",
)


class ChatBISSEUser(HttpUser):
    """Virtual user exercising full ChatBI async run + SSE streaming lifecycle."""

    host = DEFAULT_BASE_URL
    wait_time = between(0.5, 2.0) if LOADTEST_MODE == "fake" else between(2.0, 5.0)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.access_token: str = ""
        self.conversation_id: str = ""
        self.username: str = DEFAULT_USER

    @property
    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.access_token}"}

    def on_start(self) -> None:
        self._authenticate()
        self._create_conversation()

    def _authenticate(self) -> None:
        if USE_UNIQUE_USERS:
            candidate = f"lt_{uuid.uuid4().hex[:12]}"
            password = f"LtPass_{uuid.uuid4().hex[:10]}"
            with self.client.post(
                "/api/auth/register",
                json={"username": candidate, "password": password},
                name="/api/auth/register",
                catch_response=True,
            ) as resp:
                if resp.status_code in {200, 201}:
                    data = resp.json()
                    self.access_token = str(data["access_token"])
                    self.username = candidate
                    resp.success()
                    return
                resp.failure(f"Register failed ({resp.status_code}): {resp.text[:200]}")

        with self.client.post(
            "/api/auth/login",
            json={"username": DEFAULT_USER, "password": DEFAULT_PASS},
            name="/api/auth/login",
            catch_response=True,
        ) as resp:
            if resp.status_code == 200:
                data = resp.json()
                self.access_token = str(data["access_token"])
                self.username = DEFAULT_USER
                resp.success()
            else:
                resp.failure(f"Login failed ({resp.status_code}): {resp.text[:200]}")

    def _create_conversation(self) -> None:
        if not self.access_token:
            return
        with self.client.post(
            "/api/conversations",
            json={"title": f"loadtest-{LOADTEST_MODE}-{self.username}"},
            headers=self._auth_headers,
            name="/api/conversations [create]",
            catch_response=True,
        ) as resp:
            if resp.status_code in {200, 201}:
                data = resp.json()
                self.conversation_id = str(data["id"])
                resp.success()
            else:
                resp.failure(f"Create conversation failed ({resp.status_code}): {resp.text[:200]}")

    def _fire_custom_metric(
        self,
        *,
        name: str,
        elapsed_ms: float,
        response_length: int = 0,
        exception: BaseException | None = None,
    ) -> None:
        self.environment.events.request.fire(
            request_type="SSE",
            name=name,
            response_time=elapsed_ms,
            response_length=response_length,
            exception=exception,
        )

    @task(10)
    def run_and_stream_sse(self) -> None:
        """POST a new run, consume SSE stream until `run_finished`, and record TTFT."""
        if not self.access_token:
            self._authenticate()
        if not self.conversation_id:
            self._create_conversation()
        if not self.access_token or not self.conversation_id:
            return

        queries = REAL_MODE_QUERIES if LOADTEST_MODE == "real" else FAKE_MODE_QUERIES
        query_text = random.choice(queries)

        run_id: str | None = None
        t_submit = time.perf_counter()

        with self.client.post(
            f"/api/conversations/{self.conversation_id}/runs",
            json={"query": query_text},
            headers=self._auth_headers,
            name="/api/conversations/[id]/runs",
            catch_response=True,
        ) as resp:
            if resp.status_code == 202:
                payload = resp.json()
                run_id = str(payload.get("run_id") or payload.get("id") or "")
                if run_id:
                    resp.success()
                else:
                    resp.failure("202 response missing run_id")
            elif resp.status_code == 401:
                resp.failure("Access token expired (401)")
                self._authenticate()
                return
            else:
                resp.failure(f"Create run failed ({resp.status_code}): {resp.text[:200]}")
                return

        if not run_id:
            return

        first_token_recorded = False
        terminal_event: str | None = None
        event_count = 0
        bytes_received = 0
        current_event = "message"
        last_stream_id: str | None = None

        with self.client.get(
            f"/api/runs/{run_id}/events",
            headers={
                **self._auth_headers,
                "Accept": "text/event-stream",
            },
            stream=True,
            timeout=SSE_TIMEOUT_S,
            name="/api/runs/[id]/events [SSE]",
            catch_response=True,
        ) as sse_resp:
            if sse_resp.status_code != 200:
                sse_resp.failure(f"SSE open failed ({sse_resp.status_code})")
                return

            try:
                for raw_line in sse_resp.iter_lines(decode_unicode=True):
                    if raw_line is None:
                        continue
                    line = str(raw_line)
                    bytes_received += len(line) + 1

                    if not line:
                        continue
                    if line.startswith(":"):
                        # SSE heartbeat comment
                        continue
                    if line.startswith("id:"):
                        last_stream_id = line[3:].strip()
                        continue
                    if line.startswith("event:"):
                        current_event = line[6:].strip()
                        continue
                    if line.startswith("data:"):
                        event_count += 1
                        raw_data = line[5:].strip()
                        if current_event == "token" and not first_token_recorded:
                            first_token_recorded = True
                            ttft_ms = (time.perf_counter() - t_submit) * 1000.0
                            self._fire_custom_metric(
                                name="sse_first_token",
                                elapsed_ms=ttft_ms,
                                response_length=len(raw_data),
                            )

                        if current_event in {"run_finished", "clarification_required"}:
                            terminal_event = current_event
                            try:
                                parsed = json.loads(raw_data)
                                if (
                                    isinstance(parsed, dict)
                                    and isinstance(parsed.get("payload"), dict)
                                    and parsed["payload"].get("status") == "failed"
                                ):
                                    err_msg = parsed["payload"].get("error", "run failed")
                                    sse_resp.failure(f"Run ended with status=failed: {err_msg}")
                                    return
                            except json.JSONDecodeError:
                                pass
                            break

                if terminal_event == "run_finished":
                    sse_resp.success()
                elif terminal_event == "clarification_required":
                    # Auto-resume clarification if encountered in Real mode
                    sse_resp.success()
                    self.client.post(
                        f"/api/runs/{run_id}/cancel",
                        headers=self._auth_headers,
                        name="/api/runs/[id]/cancel",
                    )
                else:
                    sse_resp.failure(
                        f"SSE stream closed before run_finished "
                        f"(events={event_count}, last_id={last_stream_id})"
                    )
            except Exception as exc:
                sse_resp.failure(f"SSE stream exception: {exc}")

    @task(1)
    def check_health(self) -> None:
        self.client.get("/healthz", name="/healthz")
