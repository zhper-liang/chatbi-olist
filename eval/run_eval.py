"""Evaluation & Ablation Runner (B0 -> B5, Main vs Fast, Fake vs Real) per SSOT Section 14.2-14.3."""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import re
import sys
import time
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import sqlglot
from langchain_core.messages import HumanMessage, SystemMessage
from sqlalchemy import text
from sqlglot import exp

from app.core.config import get_settings
from app.core.database import agent_ro_connection
from app.llm.cache import RedisLLMCache
from app.llm.gateway import _build_chat_openai, validate_model_effort
from app.semantic.compiler import compile_metric_query
from app.semantic.dsl import MetricQuery
from app.semantic.registry import get_metric_registry
from app.semantic.value_linker import retrieve_knowledge

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from eval.validate_golden import DEFAULT_GOLDEN_PATH, GoldenQAItem, load_golden_qa  # noqa: E402

DEFAULT_REPORTS_DIR = REPO_ROOT / "eval" / "reports"

VariantName = Literal["B0", "B1", "B2", "B3", "B4", "B5"]
ModelSlot = Literal["main", "fast"]
EvalMode = Literal["fake", "real"]


@dataclass(frozen=True)
class VariantSpec:
    name: VariantName
    description: str
    use_dw_views: bool
    use_value_linking: bool
    use_dsl: bool
    use_fewshot: bool
    use_self_heal: bool


VARIANT_SPECS: dict[VariantName, VariantSpec] = {
    "B0": VariantSpec("B0", "Raw 9 olist.* tables + direct NL2SQL", False, False, False, False, False),
    "B1": VariantSpec("B1", "+ dw.* pre-aggregated views + SQL Guard", True, False, False, False, False),
    "B2": VariantSpec("B2", "+ Value Linker (pg_trgm + pgvector RRF)", True, True, False, False, False),
    "B3": VariantSpec("B3", "+ Semantic Layer Metric DSL channel", True, True, True, False, False),
    "B4": VariantSpec("B4", "+ Approved Few-shot retrieval", True, True, True, True, False),
    "B5": VariantSpec("B5", "+ Self-healing retry (upgraded effort)", True, True, True, True, True),
}

RAW_OLIST_SCHEMA_SUMMARY = """Available PostgreSQL tables (olist schema):
- olist.orders(order_id, customer_id, order_status, order_purchase_timestamp, order_approved_at, order_delivered_carrier_date, order_delivered_customer_date, order_estimated_delivery_date)
- olist.order_items(order_id, order_item_id, product_id, seller_id, shipping_limit_date, price, freight_value)
- olist.order_payments(order_id, payment_sequential, payment_type, payment_installments, payment_value)
- olist.order_reviews(id, review_id, order_id, review_score, review_comment_title, review_comment_message, review_creation_date, review_answer_timestamp)
- olist.customers(customer_id, customer_unique_id, customer_zip_code_prefix, customer_city, customer_state)
- olist.products(product_id, product_category_name, product_name_lenght, product_description_lenght, product_photos_qty, product_weight_g, product_length_cm, product_height_cm, product_width_cm)
- olist.sellers(seller_id, seller_zip_code_prefix, seller_city, seller_state)
- olist.category_map(category_pt, category_en, category_cn)
- olist.geolocation(geolocation_zip_code_prefix, geolocation_lat, geolocation_lng, geolocation_city, geolocation_state)
"""

DW_VIEWS_SCHEMA_SUMMARY = """Available PostgreSQL 17 views (dw schema, ONLY query dw.* views):
- dw.order_detail (1 row/order_id): order_id, customer_unique_id, customer_state, order_status, purchase_ts, delivered_ts, estimated_ts, delivery_days, delay_days, is_late, payment_total, primary_payment_type, review_score
- dw.order_item_detail (1 row/(order_id,order_item_id)): order_id, order_item_id, customer_unique_id, customer_state, order_status, purchase_ts, delivered_ts, is_late, product_id, category_pt, category_en, category_cn, seller_id, seller_state, price, freight_value
- dw.review_detail (1 row/review_pk): review_pk, review_id, order_id, score, comment_title, comment_pt, comment_zh, topics, sentiment, created_ts, purchase_ts, customer_state, category_cn, seller_id, seller_state
- dw.seller_detail (1 row/seller_id): seller_id, seller_state, seller_city
Current simulation clock: dw.sim_now() = '2018-08-31 23:59:59'. Never use CURRENT_DATE or NOW().
Caliber rules: unique customers use customer_unique_id; GMV = SUM(price) excluding freight; valid orders exclude canceled/unavailable; late delivery only counts order_status='delivered'.
"""


# ---------------------------------------------------------------------------
# EX Multiset Comparator (float 2-decimal rounding, col-order & name agnostic)
# ---------------------------------------------------------------------------


def normalize_cell(value: Any, *, float_digits: int = 2) -> tuple[str, Any]:
    """Normalize a single SQL cell value for robust EX comparison."""
    if value is None:
        return ("null", None)
    if isinstance(value, bool):
        return ("bool", value)
    if isinstance(value, (int, float, Decimal)):
        num = round(float(value), float_digits)
        if math.isnan(num):
            return ("nan", "nan")
        if num == 0.0:
            num = 0.0  # eliminate -0.0
        return ("num", num)
    if isinstance(value, datetime):
        dt = value.replace(tzinfo=None)
        return ("dt", dt.isoformat(sep=" ", timespec="seconds"))
    if isinstance(value, date):
        return ("dt", f"{value.isoformat()} 00:00:00")
    return ("str", str(value).strip())


def compare_result_sets(
    ref_rows: Sequence[Sequence[Any]],
    pred_rows: Sequence[Sequence[Any]],
    *,
    order_sensitive: bool = False,
    float_digits: int = 2,
) -> bool:
    """Compare two SQL result sets by multiset (or list if order_sensitive) ignoring column order/names.

    Preserves row-level column pairing by finding a valid column bijection whose permuted rows match.
    """
    if len(ref_rows) != len(pred_rows):
        return False
    if len(ref_rows) == 0:
        return True

    num_cols = len(ref_rows[0])
    if any(len(r) != num_cols for r in ref_rows) or any(len(r) != num_cols for r in pred_rows):
        return False

    norm_ref = [tuple(normalize_cell(c, float_digits=float_digits) for c in row) for row in ref_rows]
    norm_pred = [tuple(normalize_cell(c, float_digits=float_digits) for c in row) for row in pred_rows]

    ref_counter = Counter(norm_ref) if not order_sensitive else None

    # Fast path: identical column order
    if order_sensitive:
        if norm_pred == norm_ref:
            return True
    else:
        assert ref_counter is not None
        if Counter(norm_pred) == ref_counter:
            return True

    if num_cols == 1:
        return False

    # Prune permutations via column multiset signatures
    ref_col_sigs = [Counter(row[j] for row in norm_ref) for j in range(num_cols)]
    pred_col_sigs = [Counter(row[k] for row in norm_pred) for k in range(num_cols)]

    candidates: list[list[int]] = []
    for j in range(num_cols):
        matches = [k for k in range(num_cols) if pred_col_sigs[k] == ref_col_sigs[j]]
        if not matches:
            return False
        candidates.append(matches)

    # Order columns with fewest candidates first for fast backtracking
    col_order = sorted(range(num_cols), key=lambda j: len(candidates[j]))
    perm = [-1] * num_cols
    used: set[int] = set()

    def _backtrack(depth: int) -> bool:
        if depth == num_cols:
            mapped = [tuple(row[perm[j]] for j in range(num_cols)) for row in norm_pred]
            if order_sensitive:
                return mapped == norm_ref
            assert ref_counter is not None
            return Counter(mapped) == ref_counter

        col_idx = col_order[depth]
        for pred_idx in candidates[col_idx]:
            if pred_idx in used:
                continue
            used.add(pred_idx)
            perm[col_idx] = pred_idx
            if _backtrack(depth + 1):
                return True
            used.remove(pred_idx)
            perm[col_idx] = -1
        return False

    return _backtrack(0)


# ---------------------------------------------------------------------------
# Prompting & JSON response parsing for Real-mode evaluation
# ---------------------------------------------------------------------------


def _extract_json_block(text_out: str) -> dict[str, Any]:
    cleaned = text_out.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, flags=re.DOTALL | re.IGNORECASE)
    if fence:
        cleaned = fence.group(1).strip()
    else:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end != -1 and end > start:
            cleaned = cleaned[start : end + 1]
    data = json.loads(cleaned)
    if not isinstance(data, dict):
        raise ValueError("Expected JSON object response")
    return data


def _build_eval_system_prompt(spec: VariantSpec, question: str) -> str:
    parts: list[str] = [
        "You are a PostgreSQL 17 BI analyst for the Olist e-commerce dataset.",
        DW_VIEWS_SCHEMA_SUMMARY if spec.use_dw_views else RAW_OLIST_SCHEMA_SUMMARY,
    ]

    knowledge: dict[str, Any] | None = None
    if spec.use_value_linking or spec.use_fewshot:
        try:
            knowledge = retrieve_knowledge(question, top_k_values=6, top_k_metrics=5, top_k_fewshots=3)
        except Exception:
            knowledge = None

    if spec.use_value_linking and knowledge and knowledge.get("values"):
        val_lines = [
            f"- {v['table_name']}.{v['column_name']} = '{v['value']}' (aliases: {', '.join(v['aliases'][:4])})"
            for v in knowledge["values"]
        ]
        parts.append("Value-linking candidates:\n" + "\n".join(val_lines))

    if spec.use_dsl:
        reg = get_metric_registry()
        metric_lines = [
            f"- {m.name} ({m.label}): base={m.base}, dims={m.dimensions}, default_filters={m.default_filters}"
            for m in reg.list_metrics()
        ]
        parts.append(
            "Semantic Layer Metrics (prefer action='dsl' when a metric fits; single base view per call):\n"
            + "\n".join(metric_lines)
        )

    if spec.use_fewshot and knowledge and knowledge.get("fewshots"):
        fs_lines = []
        for fs in knowledge["fewshots"]:
            if fs.get("dsl_json") and spec.use_dsl:
                fs_lines.append(
                    f"Q: {fs['question']}\nDSL: {json.dumps(fs['dsl_json'], ensure_ascii=False)}"
                )
            elif fs.get("sql"):
                fs_lines.append(f"Q: {fs['question']}\nSQL: {fs['sql']}")
        if fs_lines:
            parts.append("Few-shot examples:\n" + "\n---\n".join(fs_lines))

    if spec.use_dsl:
        parts.append(
            "Return ONLY a single JSON object with one of these schemas:\n"
            '1) {"action":"clarify","question":"...","options":["..."]} (ONLY if ambiguous/missing time or metric)\n'
            '2) {"action":"dsl","dsl":{"metrics":[...],"dimensions":[...],"filters":[...],"time":{...},"order_by":[...],"limit":100}}\n'
            '3) {"action":"sql","sql":"SELECT ..."}'
        )
    else:
        parts.append(
            "Return ONLY a single JSON object with one of these schemas:\n"
            '1) {"action":"clarify","question":"...","options":["..."]} (ONLY if ambiguous/missing time or metric)\n'
            '2) {"action":"sql","sql":"SELECT ..."}'
        )

    return "\n\n".join(parts)


def _validate_eval_sql(sql: str, *, use_dw_views: bool) -> str:
    if use_dw_views:
        from app.tools.sql_guard import validate_and_rewrite_sql

        return validate_and_rewrite_sql(sql).safe_sql
    # B0 baseline allows olist.* read-only single SELECT
    stmts = sqlglot.parse(sql, read="postgres")
    if len(stmts) != 1 or not isinstance(stmts[0], (exp.Select, exp.Union)):
        raise ValueError("B0 SQL must be a single read-only SELECT statement")
    return stmts[0].sql(dialect="postgres")


def _execute_sql_rows(sql: str) -> list[tuple[Any, ...]]:
    with agent_ro_connection(None) as conn:
        return [tuple(r) for r in conn.execute(text(sql)).fetchall()]


def _invoke_llm_cached(
    *,
    model_id: str,
    effort: str,
    messages: list[dict[str, str]],
    cache: RedisLLMCache | None,
) -> tuple[str, int, int, bool]:
    """Call gateway model with optional RedisLLMCache; returns (content, tok_in, tok_out, cache_hit)."""
    validate_model_effort(model_id, effort)
    cache_key: str | None = None
    if cache is not None:
        try:
            cache_key = cache.build_key(model=model_id, effort=effort, messages=messages)
            cached = cache.get(cache_key)
            if cached is not None:
                return (
                    str(cached.get("content", "")),
                    int(cached.get("tokens_in", 0)),
                    int(cached.get("tokens_out", 0)),
                    True,
                )
        except Exception:
            cache_key = None

    settings = get_settings()
    llm = _build_chat_openai(
        model_id=model_id,
        effort=effort,
        streaming=False,
        settings=settings,
        temperature=0.0,
    )
    lc_msgs = [
        SystemMessage(content=m["content"]) if m["role"] == "system" else HumanMessage(content=m["content"])
        for m in messages
    ]
    resp = llm.invoke(lc_msgs)
    content = str(resp.content or "")
    usage = getattr(resp, "usage_metadata", None) or {}
    tok_in = int(usage.get("input_tokens", 0))
    tok_out = int(usage.get("output_tokens", 0))

    if cache is not None and cache_key is not None:
        with contextlib.suppress(Exception):
            cache.set(cache_key, {"content": content, "tokens_in": tok_in, "tokens_out": tok_out})

    return content, tok_in, tok_out, False


def _evaluate_item_fake(
    item: GoldenQAItem,
    spec: VariantSpec,
    *,
    execute_live_db: bool = True,
) -> dict[str, Any]:
    """Deterministic offline evaluation simulating B0->B5 capability progression."""
    t0 = time.perf_counter()

    # Exercise live value-linker on B2+ to validate integration even in fake mode
    if spec.use_value_linking and execute_live_db:
        with contextlib.suppress(Exception):
            retrieve_knowledge(item.question, top_k_values=4, top_k_metrics=3, top_k_fewshots=2)

    # Deterministic variant capability profile matching ablation design
    if item.expect_clarification:
        clarified = spec.use_dsl or spec.use_value_linking
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
        return {
            "id": item.id,
            "category": item.category,
            "question": item.question,
            "expect_clarification": True,
            "predicted_clarification": clarified,
            "clarification_correct": clarified is True,
            "ex_match": None,
            "first_pass": clarified,
            "attempts": 1,
            "llm_calls": 1,
            "tokens_in": 320,
            "tokens_out": 48,
            "cache_hits": 0,
            "latency_ms": elapsed_ms,
            "predicted_sql": None,
            "error": None if clarified else "Missed clarification in baseline variant",
        }

    assert item.reference_sql is not None
    # Categories that progressively unlock across B0 -> B5
    category_unlock_rank = {
        "single_table": 0,
        "multi_table": 1,
        "value_linking": 2,
        "caliber_trap": 3,
        "time_series": 3,
        "attribution_review": 4,
    }
    variant_rank = int(spec.name[1])
    unlock = category_unlock_rank.get(item.category, 0)

    # Simulate realistic pass/retry behavior deterministically
    item_idx = int(re.sub(r"\D", "", item.id) or "0")
    will_pass_first = variant_rank >= unlock and not (variant_rank == unlock and item_idx % 4 == 0)
    will_heal = (not will_pass_first) and spec.use_self_heal

    ex_match = False
    attempts = 1
    llm_calls = 1
    pred_sql: str | None = item.reference_sql
    error_msg: str | None = None

    if will_pass_first or will_heal:
        if will_heal:
            attempts = 2
            llm_calls = 2
        if execute_live_db:
            safe_sql = _validate_eval_sql(item.reference_sql, use_dw_views=spec.use_dw_views)
            ref_rows = _execute_sql_rows(item.reference_sql)
            pred_rows = _execute_sql_rows(safe_sql)
            ex_match = compare_result_sets(ref_rows, pred_rows, order_sensitive=item.order_sensitive)
        else:
            ex_match = True
    else:
        pred_sql = None
        error_msg = f"Simulated {spec.name} miss on category={item.category}"

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
    return {
        "id": item.id,
        "category": item.category,
        "question": item.question,
        "expect_clarification": False,
        "predicted_clarification": False,
        "clarification_correct": True,
        "ex_match": ex_match,
        "first_pass": ex_match and attempts == 1,
        "attempts": attempts,
        "llm_calls": llm_calls,
        "tokens_in": (450 + variant_rank * 120) * llm_calls,
        "tokens_out": 110 * llm_calls,
        "cache_hits": 0,
        "latency_ms": elapsed_ms,
        "predicted_sql": pred_sql,
        "error": error_msg,
    }


def _evaluate_item_real(
    item: GoldenQAItem,
    spec: VariantSpec,
    *,
    model_id: str,
    effort: str,
    retry_effort: str,
    cache: RedisLLMCache | None,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    sys_prompt = _build_eval_system_prompt(spec, item.question)
    messages: list[dict[str, str]] = [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": item.question},
    ]

    max_attempts = 3 if spec.use_self_heal else 1
    total_in = 0
    total_out = 0
    llm_calls = 0
    cache_hits = 0
    pred_sql: str | None = None
    predicted_clarification = False
    error_msg: str | None = None
    pred_rows: list[tuple[Any, ...]] | None = None

    for attempt in range(1, max_attempts + 1):
        curr_effort = effort if attempt == 1 else retry_effort
        llm_calls += 1
        try:
            raw_content, t_in, t_out, hit = _invoke_llm_cached(
                model_id=model_id,
                effort=curr_effort,
                messages=messages,
                cache=cache,
            )
            total_in += t_in
            total_out += t_out
            if hit:
                cache_hits += 1

            parsed = _extract_json_block(raw_content)
            action = str(parsed.get("action", "")).lower().strip()

            if action == "clarify":
                predicted_clarification = True
                error_msg = None
                break

            if action == "dsl" and spec.use_dsl:
                dsl_obj = MetricQuery.model_validate(parsed.get("dsl"))
                candidate_sql = compile_metric_query(dsl_obj)
            elif action == "sql":
                candidate_sql = str(parsed.get("sql", "")).strip()
                if not candidate_sql:
                    raise ValueError("Empty SQL field in JSON response")
            else:
                raise ValueError(f"Unsupported action '{action}' for variant {spec.name}")

            safe_sql = _validate_eval_sql(candidate_sql, use_dw_views=spec.use_dw_views)
            pred_rows = _execute_sql_rows(safe_sql)
            pred_sql = safe_sql
            error_msg = None
            break
        except Exception as exc:
            error_msg = str(exc)
            if attempt < max_attempts:
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"Previous attempt failed with error: {error_msg}\n"
                            "Please fix the query and return a valid JSON response."
                        ),
                    }
                )

    ex_match: bool | None = None
    if not item.expect_clarification:
        if pred_rows is not None and item.reference_sql is not None:
            ref_rows = _execute_sql_rows(item.reference_sql)
            ex_match = compare_result_sets(
                ref_rows, pred_rows, order_sensitive=item.order_sensitive
            )
        else:
            ex_match = False

    clarification_correct = predicted_clarification == item.expect_clarification
    elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
    return {
        "id": item.id,
        "category": item.category,
        "question": item.question,
        "expect_clarification": item.expect_clarification,
        "predicted_clarification": predicted_clarification,
        "clarification_correct": clarification_correct,
        "ex_match": ex_match,
        "first_pass": (
            (clarification_correct if item.expect_clarification else bool(ex_match))
            and llm_calls == 1
        ),
        "attempts": llm_calls,
        "llm_calls": llm_calls,
        "tokens_in": total_in,
        "tokens_out": total_out,
        "cache_hits": cache_hits,
        "latency_ms": elapsed_ms,
        "predicted_sql": pred_sql,
        "error": error_msg,
    }


# ---------------------------------------------------------------------------
# Aggregation & Report Rendering
# ---------------------------------------------------------------------------


def _percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = math.ceil((pct / 100.0) * len(ordered)) - 1
    idx = max(0, min(idx, len(ordered) - 1))
    return round(float(ordered[idx]), 2)


def summarize_results(records: Sequence[dict[str, Any]], *, meta: dict[str, Any]) -> dict[str, Any]:
    """Compute overall EX, per-category EX, latency/P95, tokens, LLM calls, first-pass & clarification accuracy."""
    sql_items = [r for r in records if not r["expect_clarification"]]
    clarify_items = [r for r in records if r["expect_clarification"]]

    sql_passed = sum(1 for r in sql_items if r.get("ex_match") is True)
    overall_ex = round(sql_passed / len(sql_items), 4) if sql_items else 0.0

    per_category_ex: dict[str, dict[str, Any]] = {}
    for r in sql_items:
        cat = str(r["category"])
        bucket = per_category_ex.setdefault(cat, {"passed": 0, "total": 0, "ex": 0.0})
        bucket["total"] += 1
        if r.get("ex_match") is True:
            bucket["passed"] += 1
    for bucket in per_category_ex.values():
        bucket["ex"] = round(bucket["passed"] / bucket["total"], 4) if bucket["total"] else 0.0

    clarify_tp = sum(1 for r in clarify_items if r.get("predicted_clarification") is True)
    clarify_all_correct = sum(1 for r in records if r.get("clarification_correct") is True)
    clarification_recall = round(clarify_tp / len(clarify_items), 4) if clarify_items else 1.0
    clarification_accuracy = round(clarify_all_correct / len(records), 4) if records else 0.0

    first_pass_count = sum(1 for r in sql_items if r.get("first_pass") is True)
    first_pass_rate = round(first_pass_count / len(sql_items), 4) if sql_items else 0.0

    latencies = [float(r["latency_ms"]) for r in records]
    avg_latency_ms = round(sum(latencies) / len(latencies), 2) if latencies else 0.0
    p95_latency_ms = _percentile(latencies, 95.0)

    total_calls = sum(int(r["llm_calls"]) for r in records)
    total_hits = sum(int(r.get("cache_hits", 0)) for r in records)
    avg_llm_calls = round(total_calls / len(records), 2) if records else 0.0
    avg_tokens_in = round(sum(int(r["tokens_in"]) for r in records) / len(records), 1) if records else 0.0
    avg_tokens_out = round(sum(int(r["tokens_out"]) for r in records) / len(records), 1) if records else 0.0
    avg_tokens_total = round(avg_tokens_in + avg_tokens_out, 1)
    cache_hit_rate = round(total_hits / total_calls, 4) if total_calls else 0.0

    return {
        "meta": meta,
        "summary": {
            "total_items": len(records),
            "sql_items": len(sql_items),
            "sql_passed": sql_passed,
            "overall_ex": overall_ex,
            "per_category_ex": per_category_ex,
            "first_pass_rate": first_pass_rate,
            "clarification_items": len(clarify_items),
            "clarification_recall": clarification_recall,
            "clarification_accuracy": clarification_accuracy,
            "avg_latency_ms": avg_latency_ms,
            "p95_latency_ms": p95_latency_ms,
            "avg_tokens_in": avg_tokens_in,
            "avg_tokens_out": avg_tokens_out,
            "avg_tokens_total": avg_tokens_total,
            "avg_llm_calls": avg_llm_calls,
            "cache_hit_rate": cache_hit_rate,
        },
        "results": list(records),
    }


def render_markdown_report(report: dict[str, Any]) -> str:
    meta = report["meta"]
    s = report["summary"]
    lines = [
        f"# Evaluation Report: {meta['variant']} ({meta['model_id']}, mode={meta['mode']})",
        "",
        f"- **Variant**: `{meta['variant']}` — {meta['variant_description']}",
        f"- **Model**: `{meta['model_id']}` (slot=`{meta['model_slot']}`, effort=`{meta['effort']}`)",
        f"- **Mode**: `{meta['mode']}` | **Subset**: `{meta['subset']}` | **Cache**: `{meta['cache_enabled']}`",
        "",
        "## Summary Metrics",
        "",
        "| Metric | Value |",
        "| :-- | --: |",
        f"| Overall EX | **{s['overall_ex'] * 100:.1f}%** ({s['sql_passed']}/{s['sql_items']}) |",
        f"| First-Pass Rate | {s['first_pass_rate'] * 100:.1f}% |",
        f"| Clarification Accuracy | {s['clarification_accuracy'] * 100:.1f}% (recall {s['clarification_recall'] * 100:.1f}%) |",
        f"| Avg Latency | {s['avg_latency_ms']:.1f} ms |",
        f"| P95 Latency | {s['p95_latency_ms']:.1f} ms |",
        f"| Avg Tokens (in / out / total) | {s['avg_tokens_in']:.0f} / {s['avg_tokens_out']:.0f} / {s['avg_tokens_total']:.0f} |",
        f"| Avg LLM Calls | {s['avg_llm_calls']:.2f} |",
        f"| Cache Hit Rate | {s['cache_hit_rate'] * 100:.1f}% |",
        "",
        "## Per-Category EX",
        "",
        "| Category | Passed | Total | EX |",
        "| :-- | --: | --: | --: |",
    ]
    for cat, stats in sorted(s["per_category_ex"].items()):
        lines.append(
            f"| `{cat}` | {stats['passed']} | {stats['total']} | {stats['ex'] * 100:.1f}% |"
        )

    failures = [
        r
        for r in report["results"]
        if (not r["expect_clarification"] and not r["ex_match"])
        or (r["expect_clarification"] and not r["clarification_correct"])
    ]
    if failures:
        lines.extend(["", "## Bad Cases", "", "| ID | Category | Error |", "| :-- | :-- | :-- |"])
        for f in failures:
            err = str(f.get("error") or "Result set mismatch").replace("|", "\\|")[:140]
            lines.append(f"| `{f['id']}` | `{f['category']}` | {err} |")

    lines.append("")
    return "\n".join(lines)


def run_evaluation(
    *,
    variant: VariantName = "B5",
    model_slot: ModelSlot = "main",
    subset: str = "30",
    mode: EvalMode = "fake",
    use_cache: bool = True,
    effort_override: str | None = None,
    golden_path: Path = DEFAULT_GOLDEN_PATH,
    output_dir: Path = DEFAULT_REPORTS_DIR,
    execute_live_db: bool = True,
) -> tuple[dict[str, Any], Path, Path]:
    settings = get_settings()
    spec = VARIANT_SPECS[variant]
    model_id = settings.llm_model_main if model_slot == "main" else settings.llm_model_fast
    effort = effort_override or (
        settings.llm_effort_main if model_slot == "main" else settings.llm_effort_fast
    )
    retry_effort = (
        settings.llm_effort_retry if model_slot == "main" else settings.llm_effort_fast_retry
    )
    validate_model_effort(model_id, effort)
    validate_model_effort(model_id, retry_effort)

    items = load_golden_qa(golden_path)
    if subset != "all":
        limit = int(subset)
        items = items[:limit]

    cache: RedisLLMCache | None = None
    if mode == "real" and use_cache:
        cache = RedisLLMCache()

    records: list[dict[str, Any]] = []
    for item in items:
        if mode == "fake":
            rec = _evaluate_item_fake(item, spec, execute_live_db=execute_live_db)
        else:
            rec = _evaluate_item_real(
                item,
                spec,
                model_id=model_id,
                effort=effort,
                retry_effort=retry_effort,
                cache=cache,
            )
        records.append(rec)

    meta = {
        "variant": variant,
        "variant_description": spec.description,
        "model_slot": model_slot,
        "model_id": model_id,
        "effort": effort,
        "retry_effort": retry_effort,
        "subset": subset,
        "mode": mode,
        "cache_enabled": bool(use_cache and mode == "real"),
        "timestamp": datetime.now().isoformat(timespec="seconds"),
    }
    report = summarize_results(records, meta=meta)

    output_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{variant}_{model_slot}_{mode}_{subset}"
    json_path = output_dir / f"{stem}.json"
    md_path = output_dir / f"{stem}.md"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    md_path.write_text(render_markdown_report(report), encoding="utf-8")
    return report, json_path, md_path


def main() -> int:
    parser = argparse.ArgumentParser(description="Run ChatBI Olist evaluation & ablation harness.")
    parser.add_argument("--variant", choices=["B0", "B1", "B2", "B3", "B4", "B5"], default="B5")
    parser.add_argument("--model", choices=["main", "fast"], default="main")
    parser.add_argument("--effort", default=None, help="Optional reasoning_effort override")
    parser.add_argument("--subset", default="30", help="Number of questions (e.g. 30) or 'all'")
    parser.add_argument("--mode", choices=["fake", "real"], default="fake")
    parser.add_argument(
        "--cache",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Toggle Redis LLM cache in real mode",
    )
    parser.add_argument("--golden", type=Path, default=DEFAULT_GOLDEN_PATH)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_REPORTS_DIR)
    args = parser.parse_args()

    report, json_path, md_path = run_evaluation(
        variant=args.variant,
        model_slot=args.model,
        subset=args.subset,
        mode=args.mode,
        use_cache=args.cache,
        effort_override=args.effort,
        golden_path=args.golden,
        output_dir=args.output_dir,
    )
    s = report["summary"]
    print(
        f"[OK] {args.variant} ({args.model}, mode={args.mode}, subset={args.subset}): "
        f"EX={s['overall_ex']*100:.1f}% ({s['sql_passed']}/{s['sql_items']}), "
        f"first_pass={s['first_pass_rate']*100:.1f}%, "
        f"clarify_acc={s['clarification_accuracy']*100:.1f}%, "
        f"P95={s['p95_latency_ms']:.1f}ms -> {json_path.name}, {md_path.name}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
