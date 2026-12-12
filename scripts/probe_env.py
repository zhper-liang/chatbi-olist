"""Phase 0 automated environment, database, Redis, CUDA bge-m3, and LLM Gateway probe."""

from __future__ import annotations

import json
import math
import os
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import psycopg
import redis
from dotenv import load_dotenv
from openai import OpenAI

ROOT_DIR = Path(__file__).resolve().parent.parent
load_dotenv(ROOT_DIR / ".env")


def _print_result(name: str, ok: bool, detail: str) -> bool:
    status = "PASS" if ok else "FAIL"
    print(f"[{status}] {name}: {detail}")
    return ok


def probe_postgres() -> bool:
    dsn = os.getenv("DATABASE_URL_SYNC", "postgresql+psycopg://app:app@127.0.0.1:5433/chatbi")
    psycopg_dsn = dsn.replace("postgresql+psycopg://", "postgresql://")
    try:
        t0 = time.perf_counter()
        with psycopg.connect(psycopg_dsn, connect_timeout=5) as conn:
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute("SELECT version()")
                version = cur.fetchone()[0]
                cur.execute("CREATE EXTENSION IF NOT EXISTS vector")
                cur.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
                cur.execute("SELECT extname, extversion FROM pg_extension WHERE extname IN ('vector', 'pg_trgm') ORDER BY extname")
                exts = dict(cur.fetchall())
                cur.execute("SELECT '[1,0,0]'::vector <=> '[0,1,0]'::vector")
                dist = cur.fetchone()[0]
        ms = round((time.perf_counter() - t0) * 1000, 1)
        ok = "vector" in exts and "pg_trgm" in exts and abs(float(dist) - 1.0) < 1e-6
        return _print_result(
            "PostgreSQL (:5433) + pgvector + pg_trgm",
            ok,
            f"{version.split(',')[0]}, exts={exts}, cosine_dist={dist}, {ms}ms",
        )
    except Exception as exc:
        return _print_result("PostgreSQL (:5433) + pgvector + pg_trgm", False, repr(exc))


def probe_redis() -> bool:
    redis_url = os.getenv("REDIS_URL", "redis://127.0.0.1:6380/0")
    try:
        t0 = time.perf_counter()
        client = redis.from_url(redis_url, socket_connect_timeout=5, decode_responses=True)
        pong = client.ping()
        stream_key = "probe:env:stream"
        client.delete(stream_key)
        entry_id = client.xadd(stream_key, {"seq": "1", "type": "probe"})
        entries = client.xread({stream_key: "0-0"}, count=1)
        client.delete(stream_key)
        ms = round((time.perf_counter() - t0) * 1000, 1)
        ok = bool(pong and entry_id and entries)
        return _print_result(
            "Redis (:6380) + Streams",
            ok,
            f"ping={pong}, stream_id={entry_id}, {ms}ms",
        )
    except Exception as exc:
        return _print_result("Redis (:6380) + Streams", False, repr(exc))


def probe_embedding() -> bool:
    base_url = os.getenv("EMBEDDING_URL", "http://127.0.0.1:8090").rstrip("/")
    try:
        t0 = time.perf_counter()
        with httpx.Client(timeout=30.0) as client:
            health = client.get(f"{base_url}/healthz")
            health.raise_for_status()
            hdata = health.json()
            resp = client.post(
                f"{base_url}/embed",
                json={
                    "texts": [
                        "电脑配件",
                        "computers_accessories informatica_acessorios",
                        "健康美容 health_beauty",
                    ]
                },
            )
            resp.raise_for_status()
            edata = resp.json()
        vecs = edata["embeddings"]
        dim = edata["dim"]
        norm0 = math.sqrt(sum(v * v for v in vecs[0]))
        sim_match = sum(a * b for a, b in zip(vecs[0], vecs[1], strict=True))
        sim_other = sum(a * b for a, b in zip(vecs[0], vecs[2], strict=True))
        ms = round((time.perf_counter() - t0) * 1000, 1)
        ok = (
            hdata.get("status") == "ok"
            and hdata.get("cuda_available") is True
            and str(hdata.get("device", "")).startswith("cuda")
            and dim == 1024
            and abs(norm0 - 1.0) < 1e-3
            and sim_match > sim_other
        )
        return _print_result(
            "Embedding bge-m3 (:8090 CUDA fp16)",
            ok,
            f"device={hdata.get('device')}, gpu={hdata.get('gpu_name')}, "
            f"vram_mb={hdata.get('cuda_mem_allocated_mb')}, dim={dim}, "
            f"sim_match={sim_match:.3f} > sim_other={sim_other:.3f}, {ms}ms",
        )
    except Exception as exc:
        return _print_result("Embedding bge-m3 (:8090 CUDA fp16)", False, repr(exc))


def _sample_tool_schema() -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": "query_metric",
                "description": "Query a registered Olist business metric such as gmv or order_count.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "metric": {"type": "string"},
                        "state": {"type": "string"},
                    },
                    "required": ["metric"],
                },
            },
        }
    ]


def probe_llm_gateway() -> bool:
    base_url = os.getenv("LLM_BASE_URL", "http://127.0.0.1:3425/v1")
    api_key = os.getenv("LLM_API_KEY", "")
    model_main = os.getenv("LLM_MODEL_MAIN", "amd/Qwen4-35B-A3B")
    model_fast = os.getenv("LLM_MODEL_FAST", "amd/Qwen3.8-Flash-Next")

    if not api_key:
        return _print_result("LLM Gateway (:3425)", False, "LLM_API_KEY is empty in .env")

    client = OpenAI(base_url=base_url, api_key=api_key, timeout=60.0)
    all_ok = True

    # 1. Main model reasoning_effort="low" & "high" (no small max_tokens!)
    for effort in ("low", "high"):
        try:
            t0 = time.perf_counter()
            resp = client.chat.completions.create(
                model=model_main,
                messages=[{"role": "user", "content": "用一句话回答：PostgreSQL 中用于排除空值除零的函数是什么？"}],
                extra_body={"reasoning_effort": effort},
            )
            msg = resp.choices[0].message
            content = (msg.content or "").strip()
            raw = resp.model_dump(warnings=False)
            reasoning = raw["choices"][0]["message"].get("reasoning")
            cost = raw.get("usage", {}).get("cost")
            ms = round((time.perf_counter() - t0) * 1000, 1)
            ok = bool(content and "NULLIF" in content.upper())
            all_ok &= _print_result(
                f"LLM Main ({model_main}, effort={effort})",
                ok,
                f"len={len(content)}, has_reasoning={bool(reasoning)}, cost={cost}, {ms}ms",
            )
        except Exception as exc:
            all_ok &= _print_result(f"LLM Main ({model_main}, effort={effort})", False, repr(exc))

    # 2. Main model streaming + tool_calls
    try:
        t0 = time.perf_counter()
        stream = client.chat.completions.create(
            model=model_main,
            messages=[{"role": "user", "content": "请调用 query_metric 查询 SP 州的 gmv。"}],
            tools=_sample_tool_schema(),
            tool_choice="auto",
            stream=True,
            extra_body={"reasoning_effort": "low"},
        )
        tool_calls_acc: dict[int, dict[str, str]] = {}
        chunk_count = 0
        for chunk in stream:
            chunk_count += 1
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta
            if delta.tool_calls:
                for tc in delta.tool_calls:
                    slot = tool_calls_acc.setdefault(tc.index, {"name": "", "arguments": ""})
                    if tc.function and tc.function.name:
                        slot["name"] += tc.function.name
                    if tc.function and tc.function.arguments:
                        slot["arguments"] += tc.function.arguments
        ms = round((time.perf_counter() - t0) * 1000, 1)
        parsed_ok = False
        if 0 in tool_calls_acc and tool_calls_acc[0]["name"] == "query_metric":
            args = json.loads(tool_calls_acc[0]["arguments"])
            parsed_ok = "metric" in args
        all_ok &= _print_result(
            f"LLM Main streaming tool_calls ({model_main})",
            parsed_ok,
            f"chunks={chunk_count}, tool_calls={tool_calls_acc}, {ms}ms",
        )
    except Exception as exc:
        all_ok &= _print_result(f"LLM Main streaming tool_calls ({model_main})", False, repr(exc))

    # 3. Fast model reasoning_effort="low" & "medium" + tool_calls
    for effort in ("low", "medium"):
        try:
            t0 = time.perf_counter()
            resp = client.chat.completions.create(
                model=model_fast,
                messages=[{"role": "user", "content": "请调用 query_metric 查询 SP 州的 order_count。"}],
                tools=_sample_tool_schema(),
                tool_choice="auto",
                extra_body={"reasoning_effort": effort},
            )
            msg = resp.choices[0].message
            tcs = msg.tool_calls or []
            ms = round((time.perf_counter() - t0) * 1000, 1)
            ok = len(tcs) >= 1 and tcs[0].function.name == "query_metric"
            all_ok &= _print_result(
                f"LLM Fast ({model_fast}, effort={effort}) tool_calls",
                ok,
                f"tool_calls={[tc.function.name for tc in tcs]}, {ms}ms",
            )
        except Exception as exc:
            all_ok &= _print_result(f"LLM Fast ({model_fast}, effort={effort}) tool_calls", False, repr(exc))

    return bool(all_ok)


def main() -> int:
    print("=== ChatBI Olist Phase 0 Environment Probe ===")
    results = [
        probe_postgres(),
        probe_redis(),
        probe_embedding(),
        probe_llm_gateway(),
    ]
    print("==============================================")
    if all(results):
        print("ALL PHASE 0 PROBES PASSED!")
        return 0
    print("ONE OR MORE PHASE 0 PROBES FAILED.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
