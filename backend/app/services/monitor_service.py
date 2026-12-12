"""Monitoring rule extraction, SQL sim_now enforcement, pure threshold/cooldown/cron logic, and dry-run previews.

Strictly adheres to SSOT Section 4.4, Section 8, and Section 10.
"""

from __future__ import annotations

import json
import math
import re
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import sqlglot
from croniter import croniter
from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlglot import exp

from app.core.config import get_settings
from app.core.database import agent_ro_connection
from app.core.logging import get_logger
from app.llm.gateway import get_chat_model

logger = get_logger(__name__)

VALID_OPERATORS: frozenset[str] = frozenset({">", ">=", "<", "<=", "=="})
DEFAULT_SIM_NOW = datetime(2018, 8, 31, 23, 59, 59)

_FORBIDDEN_FUNC_NAMES: frozenset[str] = frozenset(
    {
        "now",
        "current_date",
        "current_timestamp",
        "current_time",
        "localtimestamp",
        "localtime",
        "clock_timestamp",
        "statement_timestamp",
        "transaction_timestamp",
        "timeofday",
    }
)

_FORBIDDEN_TIME_RE = re.compile(
    r"\b(?:CURRENT_DATE|CURRENT_TIMESTAMP|CURRENT_TIME|LOCALTIMESTAMP|LOCALTIME|"
    r"CLOCK_TIMESTAMP|STATEMENT_TIMESTAMP|TRANSACTION_TIMESTAMP|TIMEOFDAY|NOW)\s*(?:\(\s*\))?",
    re.IGNORECASE,
)

_SIM_NOW_RE = re.compile(r"\bdw\s*\.\s*sim_now\s*\(\s*\)", re.IGNORECASE)
_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)

# Brazilian states mapping for NL filter extraction
_STATE_PATTERNS: list[tuple[str, str]] = [
    ("圣保罗", "SP"),
    ("里约热内卢", "RJ"),
    ("里约", "RJ"),
    ("米纳斯", "MG"),
    ("巴伊亚", "BA"),
    ("南里奥格兰德", "RS"),
    ("巴拉那", "PR"),
    ("圣卡塔琳娜", "SC"),
    ("伯南布哥", "PE"),
    ("塞阿拉", "CE"),
    ("戈亚斯", "GO"),
    ("联邦区", "DF"),
    ("巴西利亚", "DF"),
]

_VALID_BR_STATES: frozenset[str] = frozenset(
    {
        "AC", "AL", "AM", "AP", "BA", "CE", "DF", "ES", "GO", "MA", "MG", "MS", "MT",
        "PA", "PB", "PE", "PI", "PR", "RJ", "RN", "RO", "RR", "RS", "SC", "SE", "SP", "TO",
    }
)


# ---------------------------------------------------------------------------
# Pydantic Schemas
# ---------------------------------------------------------------------------


class MonitorDraftRequest(BaseModel):
    nl_text: str = Field(..., min_length=2, max_length=1000)


class TrendPoint(BaseModel):
    date: str
    value: float


class MonitorDraftOut(BaseModel):
    name: str
    nl_text: str
    metric: str
    operator: Literal[">", ">=", "<", "<=", "=="]
    threshold: float
    cron: str
    sql: str
    dsl_json: dict[str, Any] | None = None
    window_days: int = 7
    baseline_value: float | None = None
    trend_14d: list[TrendPoint] = Field(default_factory=list)
    would_trigger_now: bool = False


class MonitorCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=256)
    nl_text: str = Field(..., min_length=1, max_length=2000)
    sql: str = Field(..., min_length=10, max_length=8000)
    operator: Literal[">", ">=", "<", "<=", "=="]
    threshold: float
    cron: str = Field(default="0 0 * * *", min_length=5, max_length=64)
    dsl_json: dict[str, Any] | None = None
    time_source: Literal["sim", "real"] = "sim"
    cooldown_minutes: int = Field(default=1440, ge=0, le=525_600)
    auto_diagnose: bool = True
    webhook_url: str | None = Field(default=None, max_length=1024)
    is_active: bool = True


class MonitorUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=256)
    sql: str | None = Field(default=None, min_length=10, max_length=8000)
    operator: Literal[">", ">=", "<", "<=", "=="] | None = None
    threshold: float | None = None
    cron: str | None = Field(default=None, min_length=5, max_length=64)
    dsl_json: dict[str, Any] | None = None
    time_source: Literal["sim", "real"] | None = None
    cooldown_minutes: int | None = Field(default=None, ge=0, le=525_600)
    auto_diagnose: bool | None = None
    webhook_url: str | None = Field(default=None, max_length=1024)
    is_active: bool | None = None


class MonitorOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    user_id: int
    name: str
    nl_text: str
    dsl_json: dict[str, Any] | None = None
    sql: str
    operator: str
    threshold: float
    cron: str
    time_source: str
    cooldown_minutes: int
    auto_diagnose: bool
    webhook_url: str | None = None
    is_active: bool
    next_run_at: datetime | None = None
    last_value: float | None = None
    last_alert_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class MonitorListOut(BaseModel):
    items: list[MonitorOut]
    total: int


class AlertEventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    rule_id: int
    window_start: datetime
    value: float
    threshold: float
    diagnosis_run_id: str | None = None
    notify_status: str
    created_at: datetime
    diagnosis_summary: str | None = None


class AlertEventListOut(BaseModel):
    items: list[AlertEventOut]
    total: int


# ---------------------------------------------------------------------------
# Pure Helpers (Threshold, Cooldown, Cron)
# ---------------------------------------------------------------------------


def normalize_naive_utc(ts: datetime) -> datetime:
    """Normalize a datetime to naive UTC for consistent DB & sim/real comparisons."""
    if ts.tzinfo is not None:
        return ts.astimezone(UTC).replace(tzinfo=None)
    return ts


def compare_metric(value: float, operator: str, threshold: float) -> bool:
    """Pure comparison helper supporting >, >=, <, <=, ==."""
    if operator not in VALID_OPERATORS:
        raise ValueError(f"Unsupported operator '{operator}'; allowed: {sorted(VALID_OPERATORS)}")
    if math.isnan(value) or math.isnan(threshold):
        raise ValueError("Cannot compare NaN metric value or threshold")

    if operator == ">":
        return value > threshold
    if operator == ">=":
        return value >= threshold
    if operator == "<":
        return value < threshold
    if operator == "<=":
        return value <= threshold
    return math.isclose(value, threshold, rel_tol=1e-9, abs_tol=1e-9)


def is_in_cooldown(
    last_alert_at: datetime | None,
    now_ts: datetime,
    cooldown_minutes: int,
) -> bool:
    """Evaluate cooldown strictly against `now_ts` (isolated per rule's `sim` or `real` clock).

    Returns True iff `0 <= (now_ts - last_alert_at) < cooldown_minutes`.
    If the clock was rewound (`now_ts < last_alert_at`), cooldown does NOT suppress the new replay.
    """
    if last_alert_at is None or cooldown_minutes <= 0:
        return False

    now_naive = normalize_naive_utc(now_ts)
    last_naive = normalize_naive_utc(last_alert_at)
    elapsed = now_naive - last_naive
    if elapsed < timedelta(0):
        return False
    return elapsed < timedelta(minutes=cooldown_minutes)


def compute_next_run(cron: str, base_ts: datetime) -> datetime:
    """Compute next scheduled run timestamp after `base_ts` using `croniter`."""
    expr = cron.strip()
    if not croniter.is_valid(expr):
        raise ValueError(f"Invalid cron expression: '{cron}'")
    base_naive = normalize_naive_utc(base_ts)
    nxt = croniter(expr, base_naive).get_next(datetime)
    return normalize_naive_utc(nxt)


def compute_window_start(cron: str, now_ts: datetime) -> datetime:
    """Derive deterministic schedule window start for idempotent UNIQUE(rule_id, window_start)."""
    expr = cron.strip()
    if not croniter.is_valid(expr):
        raise ValueError(f"Invalid cron expression: '{cron}'")
    now_naive = normalize_naive_utc(now_ts)
    prev_tick = croniter(expr, now_naive + timedelta(seconds=1)).get_prev(datetime)
    return normalize_naive_utc(prev_tick)


# ---------------------------------------------------------------------------
# SQL Time-Reference Enforcement (`dw.sim_now()` ONLY)
# ---------------------------------------------------------------------------


def _find_forbidden_time_funcs(sql: str) -> list[str]:
    """Detect forbidden real-clock SQL functions via both sqlglot AST and regex."""
    found: set[str] = set()

    try:
        parsed = sqlglot.parse_one(sql, dialect="postgres")
        for node in parsed.walk():
            if isinstance(node, (exp.CurrentDate, exp.CurrentTimestamp, exp.CurrentTime)):
                found.add(node.sql(dialect="postgres"))
            elif isinstance(node, (exp.Anonymous, exp.Func)):
                name = (node.name or "").lower()
                if name in _FORBIDDEN_FUNC_NAMES:
                    found.add(name)
            elif (
                isinstance(node, exp.Column)
                and not node.table
                and node.name.lower()
                in {
                    "current_date",
                    "current_timestamp",
                    "current_time",
                    "localtimestamp",
                    "localtime",
                }
            ):
                found.add(node.name.lower())
    except Exception:
        # Regex scan still catches invalid/unparsed forms
        pass

    # Strip single-quoted string literals before regex scan to avoid false positives in text filters
    without_literals = re.sub(r"'(?:''|[^'])*'", "''", sql)
    for m in _FORBIDDEN_TIME_RE.finditer(without_literals):
        found.add(m.group(0).strip())

    return sorted(found)


def assert_uses_sim_now(sql: str) -> None:
    """Strictly reject CURRENT_DATE/NOW() and enforce `dw.sim_now()` in monitoring SQL."""
    cleaned = (sql or "").strip()
    if not cleaned:
        raise ValueError("Monitoring SQL cannot be empty")

    forbidden = _find_forbidden_time_funcs(cleaned)
    if forbidden:
        raise ValueError(
            f"Monitoring SQL must NOT use wall-clock functions {forbidden}; "
            "use dw.sim_now() for deterministic simulation replay compatibility."
        )

    if not _SIM_NOW_RE.search(cleaned):
        raise ValueError(
            "Monitoring SQL MUST anchor time windows to dw.sim_now() "
            "(e.g. purchase_ts > dw.sim_now() - INTERVAL '7 days')."
        )


def rewrite_sql_to_sim_now(sql: str) -> str:
    """Rewrite CURRENT_DATE / NOW() / CURRENT_TIMESTAMP to `dw.sim_now()` and verify enforcement."""
    cleaned = (sql or "").strip().rstrip(";")
    if not cleaned:
        raise ValueError("Monitoring SQL cannot be empty")

    # Replace forbidden wall-clock functions outside single-quoted string literals
    parts = re.split(r"('(?:''|[^'])*')", cleaned)
    for idx in range(0, len(parts), 2):
        parts[idx] = _FORBIDDEN_TIME_RE.sub("dw.sim_now()", parts[idx])
    rewritten = "".join(parts)

    assert_uses_sim_now(rewritten)
    return rewritten


def _validate_with_sql_guard(sql: str) -> str:
    """Run SQL Guard when available to guarantee `dw.*` allowlist & read-only AST."""
    try:
        from app.tools.sql_guard import validate_and_rewrite_sql

        guard_res = validate_and_rewrite_sql(sql, default_limit=100, max_limit=1000)
        return guard_res.safe_sql
    except ImportError:
        return sql


# ---------------------------------------------------------------------------
# Metric Templates & RuleExtractor
# ---------------------------------------------------------------------------


_METRIC_SPECS: dict[str, dict[str, Any]] = {
    "late_delivery_rate": {
        "label": "物流延期率",
        "base": "dw.order_detail",
        "expr": "COALESCE(AVG(CASE WHEN is_late THEN 1.0 ELSE 0.0 END), 0.0)",
        "default_where": ["order_status = 'delivered'"],
        "is_rate": True,
        "default_threshold": 0.12,
        "default_operator": ">",
        "keywords": ["延期率", "延迟送达", "物流延期", "履约延期", "迟到率", "late_delivery", "late"],
        "supports_state": True,
    },
    "bad_review_rate": {
        "label": "差评率",
        "base": "dw.review_detail",
        "expr": "COALESCE(AVG(CASE WHEN score <= 2 THEN 1.0 ELSE 0.0 END), 0.0)",
        "default_where": [],
        "is_rate": True,
        "default_threshold": 0.15,
        "default_operator": ">",
        "keywords": ["差评率", "低分率", "差评占比", "bad_review"],
        "supports_state": True,
    },
    "avg_review_score": {
        "label": "平均评分",
        "base": "dw.review_detail",
        "expr": "COALESCE(AVG(CAST(score AS DOUBLE PRECISION)), 0.0)",
        "default_where": [],
        "is_rate": False,
        "default_threshold": 3.8,
        "default_operator": "<",
        "keywords": ["平均评分", "平均星级", "满意度评分", "评分", "review_score"],
        "supports_state": True,
    },
    "avg_delivery_days": {
        "label": "平均履约时长",
        "base": "dw.order_detail",
        "expr": "COALESCE(AVG(delivery_days), 0.0)",
        "default_where": ["order_status = 'delivered'", "delivery_days IS NOT NULL"],
        "is_rate": False,
        "default_threshold": 15.0,
        "default_operator": ">",
        "keywords": ["履约时长", "平均送达天数", "送达天数", "物流时长", "delivery_days"],
        "supports_state": True,
    },
    "gmv": {
        "label": "GMV",
        "base": "dw.order_item_detail",
        "expr": "COALESCE(SUM(price), 0.0)",
        "default_where": ["order_status NOT IN ('canceled', 'unavailable')"],
        "is_rate": False,
        "default_threshold": 50000.0,
        "default_operator": "<",
        "keywords": ["gmv", "成交额", "销售额", "营业额"],
        "supports_state": True,
    },
    "order_count": {
        "label": "订单数",
        "base": "dw.order_detail",
        "expr": "CAST(COUNT(DISTINCT order_id) AS DOUBLE PRECISION)",
        "default_where": ["order_status NOT IN ('canceled', 'unavailable')"],
        "is_rate": False,
        "default_threshold": 100.0,
        "default_operator": "<",
        "keywords": ["订单数", "订单量", "单量", "下单数", "order_count"],
        "supports_state": True,
    },
    "avg_order_value": {
        "label": "客单价",
        "base": "dw.order_item_detail",
        "expr": "COALESCE(SUM(price) / NULLIF(COUNT(DISTINCT order_id), 0), 0.0)",
        "default_where": ["order_status NOT IN ('canceled', 'unavailable')"],
        "is_rate": False,
        "default_threshold": 100.0,
        "default_operator": "<",
        "keywords": ["客单价", "aov", "笔单价", "avg_order_value"],
        "supports_state": True,
    },
    "active_customers": {
        "label": "独立活跃用户数",
        "base": "dw.order_detail",
        "expr": "CAST(COUNT(DISTINCT customer_unique_id) AS DOUBLE PRECISION)",
        "default_where": ["order_status NOT IN ('canceled', 'unavailable')"],
        "is_rate": False,
        "default_threshold": 100.0,
        "default_operator": "<",
        "keywords": ["独立用户", "活跃用户", "买家数", "uv", "active_customers"],
        "supports_state": True,
    },
    "payment_total": {
        "label": "实付总额",
        "base": "dw.order_detail",
        "expr": "COALESCE(SUM(payment_total), 0.0)",
        "default_where": ["order_status NOT IN ('canceled', 'unavailable')"],
        "is_rate": False,
        "default_threshold": 50000.0,
        "default_operator": "<",
        "keywords": ["实付总额", "支付金额", "实付金额", "流水", "payment_total"],
        "supports_state": True,
    },
}


def _build_metric_sql(
    metric: str,
    window_days: int,
    *,
    customer_state: str | None = None,
) -> str:
    spec = _METRIC_SPECS.get(metric, _METRIC_SPECS["late_delivery_rate"])
    clauses = list(spec["default_where"])
    clauses.append(f"purchase_ts > dw.sim_now() - INTERVAL '{int(window_days)} days'")
    clauses.append("purchase_ts <= dw.sim_now()")
    if customer_state and spec.get("supports_state"):
        safe_state = customer_state.upper()
        if safe_state in _VALID_BR_STATES:
            clauses.append(f"customer_state = '{safe_state}'")

    where_sql = " AND ".join(clauses)
    return f"SELECT {spec['expr']} AS metric_value FROM {spec['base']} WHERE {where_sql}"


def _build_trend_sql(
    metric: str,
    days: int = 14,
    *,
    customer_state: str | None = None,
) -> str:
    spec = _METRIC_SPECS.get(metric, _METRIC_SPECS["late_delivery_rate"])
    clauses = list(spec["default_where"])
    clauses.append(f"purchase_ts > dw.sim_now() - INTERVAL '{int(days)} days'")
    clauses.append("purchase_ts <= dw.sim_now()")
    if customer_state and spec.get("supports_state"):
        safe_state = customer_state.upper()
        if safe_state in _VALID_BR_STATES:
            clauses.append(f"customer_state = '{safe_state}'")

    where_sql = " AND ".join(clauses)
    return (
        f"SELECT CAST(DATE_TRUNC('day', purchase_ts) AS DATE) AS day, "
        f"{spec['expr']} AS metric_value "
        f"FROM {spec['base']} WHERE {where_sql} "
        f"GROUP BY 1 ORDER BY 1 ASC"
    )


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    cleaned = raw_text.strip()
    match = _JSON_BLOCK_RE.search(cleaned)
    if match:
        cleaned = match.group(1).strip()
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start == -1 or end <= start:
            raise
        parsed = json.loads(cleaned[start : end + 1])
    if not isinstance(parsed, dict):
        raise ValueError("Expected JSON object from rule extractor")
    return parsed


class RuleExtractor:
    """Convert natural language monitoring intent into structured rule + `dw.sim_now()` SQL."""

    @staticmethod
    def validate_rule_sql(sql: str) -> str:
        """Strictly reject CURRENT_DATE/NOW() and verify `dw.sim_now()` + SQL Guard."""
        assert_uses_sim_now(sql)
        return _validate_with_sql_guard(sql)

    @staticmethod
    def sanitize_rule_sql(sql: str) -> str:
        """Rewrite CURRENT_DATE/NOW() -> `dw.sim_now()` and validate with SQL Guard."""
        rewritten = rewrite_sql_to_sim_now(sql)
        return _validate_with_sql_guard(rewritten)

    def extract_deterministic(self, nl_text: str) -> dict[str, Any]:
        """Deterministic Chinese/English NL rule parser for Fake mode & fallback."""
        raw = nl_text.strip()
        low = raw.lower()

        # 1. Detect metric
        metric = "late_delivery_rate"
        for m_name, spec in _METRIC_SPECS.items():
            if any(kw in low for kw in spec["keywords"]):
                metric = m_name
                break
        spec = _METRIC_SPECS[metric]

        # 2. Detect rolling window days
        window_days = 7
        win_match = re.search(r"(?:近|最近|过去)?\s*(\d{1,3})\s*(?:日|天|days?|d\b)", low)
        if win_match:
            parsed_days = int(win_match.group(1))
            if 1 <= parsed_days <= 365:
                window_days = parsed_days
        elif "当日" in raw or "单日" in raw or "每天" in raw and "7" not in raw:
            window_days = 1

        # 3. Detect operator (order matters: >= / <= before > / <)
        operator: str = str(spec["default_operator"])
        if any(tok in raw for tok in (">=", "不低于", "大于等于", "达到或超过", "达到")):
            operator = ">="
        elif any(tok in raw for tok in ("<=", "不超过", "小于等于")):
            operator = "<="
        elif any(tok in raw for tok in (">", "超过", "大于", "高于", "突破", "飙升")):
            operator = ">"
        elif any(tok in raw for tok in ("<", "低于", "小于", "跌破", "不足")):
            operator = "<"
        elif any(tok in raw for tok in ("==", "等于")):
            operator = "=="

        # 4. Detect threshold (strip window expression first to avoid grabbing "7" from "7日")
        threshold_text = re.sub(r"(?:近|最近|过去)?\s*\d{1,3}\s*(?:日|天|days?|d\b)", " ", low)
        threshold: float = float(spec["default_threshold"])
        pct_match = re.search(r"(\d+(?:\.\d+)?)\s*%", threshold_text)
        cn_pct_match = re.search(r"百分之\s*(\d+(?:\.\d+)?)", threshold_text)
        wan_match = re.search(r"(\d+(?:\.\d+)?)\s*万", threshold_text)
        num_match = re.search(r"(\d+(?:\.\d+)?)", threshold_text)

        if pct_match:
            val = float(pct_match.group(1))
            threshold = round(val / 100.0, 6) if spec["is_rate"] else val
        elif cn_pct_match:
            val = float(cn_pct_match.group(1))
            threshold = round(val / 100.0, 6) if spec["is_rate"] else val
        elif wan_match:
            threshold = float(wan_match.group(1)) * 10_000.0
        elif num_match:
            val = float(num_match.group(1))
            threshold = round(val / 100.0, 6) if spec["is_rate"] and val > 1.0 else val

        # 5. Detect cron frequency
        cron = "0 0 * * *"
        if any(tok in low for tok in ("每小时", "hourly", "每1小时")):
            cron = "0 * * * *"
        elif any(tok in low for tok in ("每周", "weekly")):
            cron = "0 0 * * 1"

        # 6. Detect optional Brazilian state filter
        customer_state: str | None = None
        for cn_name, abbr in _STATE_PATTERNS:
            if cn_name in raw:
                customer_state = abbr
                break
        if customer_state is None:
            state_code_match = re.search(
                r"(?:州|state\s*=\s*['\"]?)\s*([A-Z]{2})\b|\b([A-Z]{2})州", raw
            )
            if state_code_match:
                cand = (state_code_match.group(1) or state_code_match.group(2) or "").upper()
                if cand in _VALID_BR_STATES:
                    customer_state = cand

        sql = _build_metric_sql(metric, window_days, customer_state=customer_state)
        sql = self.validate_rule_sql(sql)

        filters: list[dict[str, Any]] = []
        if customer_state:
            filters.append({"field": "customer_state", "op": "=", "value": customer_state})

        dsl_json: dict[str, Any] = {
            "metrics": [metric],
            "dimensions": [],
            "filters": filters,
            "window_days": window_days,
            "time_anchor": "dw.sim_now()",
        }

        state_prefix = f"{customer_state}州" if customer_state else ""
        threshold_display = f"{threshold * 100:.1f}%" if spec["is_rate"] else f"{threshold:g}"
        name = f"{state_prefix}{window_days}日{spec['label']}{operator}{threshold_display}告警"

        return {
            "name": name[:256],
            "nl_text": raw,
            "metric": metric,
            "operator": operator,
            "threshold": threshold,
            "cron": cron,
            "sql": sql,
            "dsl_json": dsl_json,
            "window_days": window_days,
        }

    def extract(self, nl_text: str, *, use_llm: bool | None = None) -> dict[str, Any]:
        """Extract monitoring rule from NL via LLM (when real) with strict `dw.sim_now()` enforcement."""
        settings = get_settings()
        fallback = self.extract_deterministic(nl_text)
        should_use_llm = (settings.llm_mode != "fake") if use_llm is None else use_llm
        if not should_use_llm:
            return fallback

        system_prompt = (
            "你是 Olist 电商监控规则抽取器。请将用户的中文/英文告警需求转为严格 JSON。\n"
            "可用 PostgreSQL 视图（只允许查 dw.*）：\n"
            "- dw.order_detail(order_id, customer_unique_id, customer_state, order_status, purchase_ts, delivery_days, delay_days, is_late, payment_total, primary_payment_type, review_score)\n"
            "- dw.order_item_detail(order_id, order_item_id, customer_state, order_status, purchase_ts, is_late, category_cn, seller_id, seller_state, price, freight_value)\n"
            "- dw.review_detail(review_pk, order_id, score, purchase_ts, customer_state, category_cn, seller_id, sentiment, topics)\n"
            "硬性规则：\n"
            "1. 所有时间窗口必须基于 `dw.sim_now()`（例如 `purchase_ts > dw.sim_now() - INTERVAL '7 days' AND purchase_ts <= dw.sim_now()`）。\n"
            "2. **严禁使用** `CURRENT_DATE`、`CURRENT_TIMESTAMP`、`NOW()`！\n"
            "3. SQL 必须返回单行单列数值 `AS metric_value`，比例型指标（如延期率、差评率）按 0~1 小数计算（如 12% -> threshold=0.12）。\n"
            "4. `operator` 只能是 `>`, `>=`, `<`, `<=`, `==` 之一；`cron` 为标准 5 段 Cron（默认 `0 0 * * *`）。\n"
            "仅输出 JSON 对象：{name, metric, operator, threshold, cron, window_days, sql, dsl_json}。"
        )
        try:
            model = get_chat_model("rule_extract", streaming=False)
            resp = model.invoke(
                [
                    SystemMessage(content=system_prompt),
                    HumanMessage(content=f"请抽取监控规则：{nl_text}"),
                ]
            )
            parsed = _extract_json_object(str(resp.content))

            operator = str(parsed.get("operator") or fallback["operator"]).strip()
            if operator not in VALID_OPERATORS:
                raise ValueError(f"Invalid operator: {operator}")

            cron = str(parsed.get("cron") or fallback["cron"]).strip()
            if not croniter.is_valid(cron):
                cron = fallback["cron"]

            threshold = float(parsed["threshold"])
            if math.isnan(threshold) or math.isinf(threshold):
                raise ValueError("Threshold must be finite")

            raw_sql = str(parsed.get("sql") or "").strip()
            safe_sql = self.sanitize_rule_sql(raw_sql)

            metric = str(parsed.get("metric") or fallback["metric"]).strip()
            window_days = int(parsed.get("window_days") or fallback["window_days"])
            dsl_json = parsed.get("dsl_json") if isinstance(parsed.get("dsl_json"), dict) else fallback["dsl_json"]
            name = str(parsed.get("name") or fallback["name"]).strip()[:256]

            return {
                "name": name,
                "nl_text": nl_text.strip(),
                "metric": metric,
                "operator": operator,
                "threshold": threshold,
                "cron": cron,
                "sql": safe_sql,
                "dsl_json": dsl_json,
                "window_days": max(1, min(window_days, 365)),
            }
        except Exception as exc:
            logger.warning("rule_extractor_llm_fallback", error=str(exc), nl_text=nl_text[:120])
            return fallback


# ---------------------------------------------------------------------------
# Dry-run Execution on `agent_ro_connection(seller_id)`
# ---------------------------------------------------------------------------


def execute_rule_scalar(sql: str, *, seller_id: str | None = None) -> float | None:
    """Execute monitoring SQL (0 LLM calls) via read-only RLS `agent_ro_connection`."""
    safe_sql = RuleExtractor.validate_rule_sql(sql)
    with agent_ro_connection(seller_id) as conn:
        row = conn.execute(text(safe_sql)).first()
        if row is None or len(row) == 0 or row[0] is None:
            return None
        return float(row[0])


def compute_14d_trend(
    metric: str,
    *,
    dsl_json: dict[str, Any] | None = None,
    seller_id: str | None = None,
    days: int = 14,
) -> list[dict[str, Any]]:
    """Compute last 14 days daily trend series `[{"date": ..., "value": ...}]` on `agent_ro`."""
    customer_state: str | None = None
    if isinstance(dsl_json, dict):
        for flt in dsl_json.get("filters") or []:
            if isinstance(flt, dict) and flt.get("field") == "customer_state":
                customer_state = str(flt.get("value") or "").upper() or None

    trend_sql = _build_trend_sql(metric, days=days, customer_state=customer_state)
    safe_sql = RuleExtractor.validate_rule_sql(trend_sql)

    series: list[dict[str, Any]] = []
    with agent_ro_connection(seller_id) as conn:
        rows = conn.execute(text(safe_sql)).fetchall()
        for r in rows:
            if r[0] is None:
                continue
            day_str = r[0].isoformat() if hasattr(r[0], "isoformat") else str(r[0])
            val = float(r[1]) if r[1] is not None else 0.0
            series.append({"date": day_str, "value": round(val, 6)})
    return series


def dry_run_rule(
    draft: dict[str, Any],
    *,
    seller_id: str | None = None,
) -> dict[str, Any]:
    """Execute dry-run baseline value + 14-day daily trend preview on `agent_ro`."""
    baseline_value: float | None = None
    trend_14d: list[dict[str, Any]] = []

    try:
        baseline_value = execute_rule_scalar(draft["sql"], seller_id=seller_id)
    except Exception as exc:
        logger.warning("monitor_dry_run_baseline_failed", error=str(exc))

    try:
        trend_14d = compute_14d_trend(
            draft.get("metric", "late_delivery_rate"),
            dsl_json=draft.get("dsl_json"),
            seller_id=seller_id,
            days=14,
        )
    except Exception as exc:
        logger.warning("monitor_dry_run_trend_failed", error=str(exc))

    would_trigger = False
    if baseline_value is not None:
        would_trigger = compare_metric(
            baseline_value,
            str(draft["operator"]),
            float(draft["threshold"]),
        )

    return {
        **draft,
        "baseline_value": round(baseline_value, 6) if baseline_value is not None else None,
        "trend_14d": trend_14d,
        "would_trigger_now": would_trigger,
    }
