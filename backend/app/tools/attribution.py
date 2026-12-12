"""Deterministic factor & dimension attribution analysis (SSOT Section 5.2)."""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from sqlalchemy import text

from app.core.database import agent_ro_connection

_YM_PATTERN = re.compile(r"^(\d{4})-(\d{2})$")
_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}:\d{2})?$")


@dataclass(frozen=True)
class _MetricSpec:
    name: str
    label: str
    view: str
    expr: str
    default_filters: tuple[str, ...]
    dimensions: frozenset[str]
    is_rate: bool = False
    weight_expr: str = "COUNT(*)"


_METRIC_SPECS: dict[str, _MetricSpec] = {
    "gmv": _MetricSpec(
        name="gmv",
        label="GMV（商品成交额）",
        view="dw.order_item_detail",
        expr="COALESCE(SUM(price), 0)",
        default_filters=("order_status NOT IN ('canceled', 'unavailable')",),
        dimensions=frozenset(
            {"category_cn", "category_en", "customer_state", "seller_state", "seller_id"}
        ),
    ),
    "freight_total": _MetricSpec(
        name="freight_total",
        label="总运费",
        view="dw.order_item_detail",
        expr="COALESCE(SUM(freight_value), 0)",
        default_filters=("order_status NOT IN ('canceled', 'unavailable')",),
        dimensions=frozenset({"category_cn", "customer_state", "seller_state", "seller_id"}),
    ),
    "item_count": _MetricSpec(
        name="item_count",
        label="商品销量",
        view="dw.order_item_detail",
        expr="COUNT(*)",
        default_filters=("order_status NOT IN ('canceled', 'unavailable')",),
        dimensions=frozenset({"category_cn", "customer_state", "seller_state", "seller_id"}),
    ),
    "item_order_count": _MetricSpec(
        name="item_order_count",
        label="含商品订单数",
        view="dw.order_item_detail",
        expr="COUNT(DISTINCT order_id)",
        default_filters=("order_status NOT IN ('canceled', 'unavailable')",),
        dimensions=frozenset({"category_cn", "customer_state", "seller_state", "seller_id"}),
    ),
    "avg_order_value": _MetricSpec(
        name="avg_order_value",
        label="客单价 (AOV)",
        view="dw.order_item_detail",
        expr="COALESCE(SUM(price) / NULLIF(COUNT(DISTINCT order_id), 0), 0)",
        default_filters=("order_status NOT IN ('canceled', 'unavailable')",),
        dimensions=frozenset({"category_cn", "customer_state", "seller_state", "seller_id"}),
        is_rate=True,
        weight_expr="COUNT(DISTINCT order_id)",
    ),
    "order_count": _MetricSpec(
        name="order_count",
        label="订单数",
        view="dw.order_detail",
        expr="COUNT(DISTINCT order_id)",
        default_filters=("order_status NOT IN ('canceled', 'unavailable')",),
        dimensions=frozenset({"customer_state", "order_status", "primary_payment_type"}),
    ),
    "payment_total": _MetricSpec(
        name="payment_total",
        label="实付总额",
        view="dw.order_detail",
        expr="COALESCE(SUM(payment_total), 0)",
        default_filters=("order_status NOT IN ('canceled', 'unavailable')",),
        dimensions=frozenset({"customer_state", "primary_payment_type"}),
    ),
    "late_delivery_rate": _MetricSpec(
        name="late_delivery_rate",
        label="物流延期率",
        view="dw.order_detail",
        expr="COALESCE(AVG(CASE WHEN is_late THEN 1.0 ELSE 0.0 END), 0)",
        default_filters=("order_status = 'delivered'",),
        dimensions=frozenset({"customer_state", "primary_payment_type"}),
        is_rate=True,
        weight_expr="COUNT(*)",
    ),
    "avg_delivery_days": _MetricSpec(
        name="avg_delivery_days",
        label="平均履约时长（天）",
        view="dw.order_detail",
        expr="COALESCE(AVG(delivery_days), 0)",
        default_filters=("order_status = 'delivered'", "delivery_days IS NOT NULL"),
        dimensions=frozenset({"customer_state"}),
        is_rate=True,
        weight_expr="COUNT(*)",
    ),
    "bad_review_rate": _MetricSpec(
        name="bad_review_rate",
        label="差评率",
        view="dw.review_detail",
        expr="COALESCE(AVG(CASE WHEN score <= 2 THEN 1.0 ELSE 0.0 END), 0)",
        default_filters=(),
        dimensions=frozenset({"category_cn", "customer_state", "seller_state", "seller_id"}),
        is_rate=True,
        weight_expr="COUNT(*)",
    ),
    "avg_review_score": _MetricSpec(
        name="avg_review_score",
        label="平均评分",
        view="dw.review_detail",
        expr="COALESCE(AVG(score::numeric), 0)",
        default_filters=(),
        dimensions=frozenset({"category_cn", "customer_state", "seller_state", "seller_id"}),
        is_rate=True,
        weight_expr="COUNT(*)",
    ),
}

_ALLOWED_FILTER_COLS: frozenset[str] = frozenset(
    {
        "category_cn",
        "category_en",
        "category_pt",
        "customer_state",
        "seller_state",
        "seller_id",
        "order_status",
        "primary_payment_type",
        "product_id",
    }
)


def decompose_gmv_factors(
    base_orders: float,
    base_aov: float,
    curr_orders: float,
    curr_aov: float,
) -> dict[str, Any]:
    """Exact additive Shapley factor decomposition of GMV = Orders * AOV.

    Guarantees `order_effect + aov_effect == delta_gmv` for all finite inputs (including zero
    baselines where logarithmic LMDI is undefined).
    """
    bo = float(base_orders)
    ba = float(base_aov)
    co = float(curr_orders)
    ca = float(curr_aov)

    base_gmv = bo * ba
    curr_gmv = co * ca
    delta_gmv = curr_gmv - base_gmv

    order_effect = (co - bo) * (ba + ca) / 2.0
    aov_effect = (ca - ba) * (bo + co) / 2.0

    delta_pct = (delta_gmv / base_gmv) if base_gmv != 0 else None
    order_share = (order_effect / delta_gmv) if delta_gmv != 0 else 0.0
    aov_share = (aov_effect / delta_gmv) if delta_gmv != 0 else 0.0

    return {
        "method": "shapley",
        "base_orders": bo,
        "base_aov": ba,
        "curr_orders": co,
        "curr_aov": ca,
        "base_gmv": base_gmv,
        "curr_gmv": curr_gmv,
        "delta_gmv": delta_gmv,
        "delta_pct": delta_pct,
        "order_effect": order_effect,
        "aov_effect": aov_effect,
        "order_effect_share": order_share,
        "aov_effect_share": aov_share,
        "residual": delta_gmv - (order_effect + aov_effect),
    }


def rank_dimension_contributions(
    base_by_dim: dict[str, float],
    curr_by_dim: dict[str, float],
    *,
    top_k: int = 10,
) -> dict[str, Any]:
    """Rank dimension values by absolute contribution to total change `curr - base`."""
    all_keys = sorted(set(base_by_dim.keys()) | set(curr_by_dim.keys()))
    total_base = sum(float(base_by_dim.get(k, 0.0)) for k in all_keys)
    total_curr = sum(float(curr_by_dim.get(k, 0.0)) for k in all_keys)
    total_delta = total_curr - total_base
    total_delta_pct = (total_delta / total_base) if total_base != 0 else None

    items: list[dict[str, Any]] = []
    for key in all_keys:
        b = float(base_by_dim.get(key, 0.0))
        c = float(curr_by_dim.get(key, 0.0))
        delta = c - b
        delta_pct = (delta / b) if b != 0 else None
        share = (delta / total_delta) if total_delta != 0 else 0.0
        items.append(
            {
                "value": key,
                "base": b,
                "curr": c,
                "delta": delta,
                "delta_pct": delta_pct,
                "contribution_share": share,
            }
        )

    items.sort(key=lambda r: (-abs(float(r["delta"])), str(r["value"])))
    positive = sorted(
        [r for r in items if float(r["delta"]) > 0],
        key=lambda r: (-float(r["delta"]), str(r["value"])),
    )[:top_k]
    negative = sorted(
        [r for r in items if float(r["delta"]) < 0],
        key=lambda r: (float(r["delta"]), str(r["value"])),
    )[:top_k]

    return {
        "total_base": total_base,
        "total_curr": total_curr,
        "total_delta": total_delta,
        "total_delta_pct": total_delta_pct,
        "top_contributors": items[:top_k],
        "positive_drivers": positive,
        "negative_drivers": negative,
        "items": items,
    }


def _normalize_period(
    period: tuple[str, str] | list[str] | dict[str, str] | str,
) -> tuple[str, str]:
    """Normalize period into half-open `[start, end)` timestamp strings."""
    if isinstance(period, str):
        m = _YM_PATTERN.match(period.strip())
        if m:
            year, month = int(m.group(1)), int(m.group(2))
            next_year = year + (1 if month == 12 else 0)
            next_month = 1 if month == 12 else month + 1
            return (f"{year:04d}-{month:02d}-01", f"{next_year:04d}-{next_month:02d}-01")
        if "," in period:
            parts = [p.strip() for p in period.split(",", 1)]
            return _normalize_period(parts)
        raise ValueError(f"Unrecognized period string '{period}'. Use 'YYYY-MM' or [start, end].")

    if isinstance(period, dict):
        start = str(period.get("start", "")).strip()
        end = str(period.get("end", "")).strip()
    elif isinstance(period, (tuple, list)) and len(period) == 2:
        start = str(period[0]).strip()
        end = str(period[1]).strip()
    else:
        raise ValueError("Period must be (start, end) or {'start': ..., 'end': ...}")

    if not start or not end:
        raise ValueError("Period start and end must be non-empty")

    # Convert YYYY-MM shorthands inside pairs
    if _YM_PATTERN.match(start):
        start = f"{start}-01"
    if _YM_PATTERN.match(end):
        m = _YM_PATTERN.match(end)
        assert m is not None
        year, month = int(m.group(1)), int(m.group(2))
        last_day = calendar.monthrange(year, month)[1]
        end = f"{year:04d}-{month:02d}-{last_day:02d} 23:59:59"

    for bound in (start, end):
        if not _DATE_PATTERN.match(bound):
            try:
                datetime.fromisoformat(bound)
            except ValueError as exc:
                raise ValueError(f"Invalid ISO date/timestamp bound: '{bound}'") from exc
    return (start, end)


def _build_filter_sql(
    spec: _MetricSpec,
    filters: list[dict[str, Any]] | dict[str, Any] | None,
) -> tuple[list[str], dict[str, Any]]:
    clauses: list[str] = list(spec.default_filters)
    params: dict[str, Any] = {}
    if not filters:
        return clauses, params

    normalized: list[dict[str, Any]] = []
    if isinstance(filters, dict):
        for k, v in filters.items():
            if isinstance(v, list):
                normalized.append({"field": k, "op": "in", "value": v})
            else:
                normalized.append({"field": k, "op": "=", "value": v})
    else:
        normalized = list(filters)

    for idx, item in enumerate(normalized):
        col = str(item.get("field", "")).strip()
        op = str(item.get("op", "=")).strip().lower()
        val = item.get("value")
        if col not in _ALLOWED_FILTER_COLS:
            raise ValueError(f"Unsupported filter column '{col}'")
        if col not in spec.dimensions and col not in {"order_status", "category_pt", "product_id"}:
            raise ValueError(
                f"Filter column '{col}' is not valid on {spec.view} for metric '{spec.name}'"
            )
        pname = f"flt_{idx}"
        if op == "=":
            clauses.append(f"{col} = :{pname}")
            params[pname] = val
        elif op == "!=":
            clauses.append(f"{col} != :{pname}")
            params[pname] = val
        elif op == "in" and isinstance(val, (list, tuple)):
            clauses.append(f"{col} = ANY(:{pname})")
            params[pname] = list(val)
        elif op == "not_in" and isinstance(val, (list, tuple)):
            clauses.append(f"NOT ({col} = ANY(:{pname}))")
            params[pname] = list(val)
        else:
            raise ValueError(f"Unsupported filter operator '{op}' for attribution")
    return clauses, params


def _rate_dimension_contributions(
    base_rows: dict[str, tuple[float, float]],
    curr_rows: dict[str, tuple[float, float]],
    *,
    top_k: int = 10,
) -> dict[str, Any]:
    """Exact weighted rate + mix decomposition for ratio/rate metrics across a dimension."""
    all_keys = sorted(set(base_rows.keys()) | set(curr_rows.keys()))
    base_total_w = sum(base_rows.get(k, (0.0, 0.0))[1] for k in all_keys)
    curr_total_w = sum(curr_rows.get(k, (0.0, 0.0))[1] for k in all_keys)

    base_overall = (
        sum(base_rows.get(k, (0.0, 0.0))[0] * base_rows.get(k, (0.0, 0.0))[1] for k in all_keys)
        / base_total_w
        if base_total_w > 0
        else 0.0
    )
    curr_overall = (
        sum(curr_rows.get(k, (0.0, 0.0))[0] * curr_rows.get(k, (0.0, 0.0))[1] for k in all_keys)
        / curr_total_w
        if curr_total_w > 0
        else 0.0
    )
    total_delta = curr_overall - base_overall

    items: list[dict[str, Any]] = []
    for k in all_keys:
        b_rate, b_w = base_rows.get(k, (0.0, 0.0))
        c_rate, c_w = curr_rows.get(k, (0.0, 0.0))
        b_share = b_w / base_total_w if base_total_w > 0 else 0.0
        c_share = c_w / curr_total_w if curr_total_w > 0 else 0.0
        # Exact identity: sum_k [ b_share*(c_rate - b_rate) + (c_share - b_share)*(c_rate - base_overall) ] == curr_overall - base_overall
        rate_effect = b_share * (c_rate - b_rate)
        mix_effect = (c_share - b_share) * (c_rate - base_overall)
        impact = rate_effect + mix_effect
        items.append(
            {
                "value": k,
                "base": b_rate,
                "curr": c_rate,
                "delta": impact,
                "raw_rate_diff": c_rate - b_rate,
                "rate_effect": rate_effect,
                "mix_effect": mix_effect,
                "base_weight": b_w,
                "curr_weight": c_w,
                "contribution_share": (impact / total_delta) if total_delta != 0 else 0.0,
            }
        )

    items.sort(key=lambda r: (-abs(float(r["delta"])), str(r["value"])))
    positive = sorted(
        [r for r in items if float(r["delta"]) > 0],
        key=lambda r: (-float(r["delta"]), str(r["value"])),
    )[:top_k]
    negative = sorted(
        [r for r in items if float(r["delta"]) < 0],
        key=lambda r: (float(r["delta"]), str(r["value"])),
    )[:top_k]

    return {
        "total_base": base_overall,
        "total_curr": curr_overall,
        "total_delta": total_delta,
        "total_delta_pct": (total_delta / base_overall) if base_overall != 0 else None,
        "top_contributors": items[:top_k],
        "positive_drivers": positive,
        "negative_drivers": negative,
        "items": items,
    }


def attribution_analysis(
    metric: str,
    dimensions: list[str],
    base_period: tuple[str, str] | list[str] | dict[str, str] | str,
    compare_period: tuple[str, str] | list[str] | dict[str, str] | str,
    filters: list[dict[str, Any]] | dict[str, Any] | None = None,
    *,
    seller_id: str | None = None,
    top_k: int = 10,
) -> dict[str, Any]:
    """Run deterministic period-over-period attribution against `dw.*` under native RLS."""
    metric_key = metric.strip().lower()
    spec = _METRIC_SPECS.get(metric_key)
    if spec is None:
        raise ValueError(
            f"Unsupported attribution metric '{metric}'. Allowed: {sorted(_METRIC_SPECS)}"
        )

    dims = [d.strip() for d in dimensions if d and d.strip()]
    for dim in dims:
        if dim not in spec.dimensions:
            raise ValueError(
                f"Dimension '{dim}' is not available on {spec.view} for metric '{spec.name}'. "
                f"Allowed: {sorted(spec.dimensions)}"
            )

    base_start, base_end = _normalize_period(base_period)
    curr_start, curr_end = _normalize_period(compare_period)
    where_clauses, filter_params = _build_filter_sql(spec, filters)
    base_where = " AND ".join(
        [*where_clauses, "purchase_ts >= :p_start", "purchase_ts < :p_end"]
    )

    executed_sqls: list[str] = []
    factor_decomp: dict[str, Any] | None = None
    dim_results: dict[str, Any] = {}

    with agent_ro_connection(seller_id) as conn:
        # 1. Overall summary (+ GMV factor decomposition)
        if spec.name == "gmv":
            overall_sql = (
                f"SELECT COALESCE(SUM(price), 0)::float8 AS gmv, "
                f"COUNT(DISTINCT order_id)::float8 AS orders "
                f"FROM {spec.view} WHERE {base_where}"
            )
            executed_sqls.append(overall_sql)
            b_row = conn.execute(
                text(overall_sql), {**filter_params, "p_start": base_start, "p_end": base_end}
            ).mappings().one()
            c_row = conn.execute(
                text(overall_sql), {**filter_params, "p_start": curr_start, "p_end": curr_end}
            ).mappings().one()

            b_gmv, b_orders = float(b_row["gmv"] or 0.0), float(b_row["orders"] or 0.0)
            c_gmv, c_orders = float(c_row["gmv"] or 0.0), float(c_row["orders"] or 0.0)
            b_aov = (b_gmv / b_orders) if b_orders > 0 else 0.0
            c_aov = (c_gmv / c_orders) if c_orders > 0 else 0.0
            factor_decomp = decompose_gmv_factors(b_orders, b_aov, c_orders, c_aov)
            overall_base, overall_curr = b_gmv, c_gmv
        else:
            overall_sql = f"SELECT ({spec.expr})::float8 AS val FROM {spec.view} WHERE {base_where}"
            executed_sqls.append(overall_sql)
            overall_base = float(
                conn.execute(
                    text(overall_sql),
                    {**filter_params, "p_start": base_start, "p_end": base_end},
                ).scalar()
                or 0.0
            )
            overall_curr = float(
                conn.execute(
                    text(overall_sql),
                    {**filter_params, "p_start": curr_start, "p_end": curr_end},
                ).scalar()
                or 0.0
            )

        # 2. Per-dimension contribution breakdown
        for dim in dims:
            if spec.is_rate:
                dim_sql = (
                    f"SELECT COALESCE({dim}::text, '未知') AS dim_val, "
                    f"({spec.expr})::float8 AS val, "
                    f"({spec.weight_expr})::float8 AS weight "
                    f"FROM {spec.view} WHERE {base_where} GROUP BY 1"
                )
                executed_sqls.append(dim_sql)
                b_rows = conn.execute(
                    text(dim_sql), {**filter_params, "p_start": base_start, "p_end": base_end}
                ).mappings().all()
                c_rows = conn.execute(
                    text(dim_sql), {**filter_params, "p_start": curr_start, "p_end": curr_end}
                ).mappings().all()
                base_map = {
                    str(r["dim_val"]): (float(r["val"] or 0.0), float(r["weight"] or 0.0))
                    for r in b_rows
                }
                curr_map = {
                    str(r["dim_val"]): (float(r["val"] or 0.0), float(r["weight"] or 0.0))
                    for r in c_rows
                }
                dim_results[dim] = _rate_dimension_contributions(base_map, curr_map, top_k=top_k)
            else:
                dim_sql = (
                    f"SELECT COALESCE({dim}::text, '未知') AS dim_val, "
                    f"({spec.expr})::float8 AS val "
                    f"FROM {spec.view} WHERE {base_where} GROUP BY 1"
                )
                executed_sqls.append(dim_sql)
                b_rows = conn.execute(
                    text(dim_sql), {**filter_params, "p_start": base_start, "p_end": base_end}
                ).mappings().all()
                c_rows = conn.execute(
                    text(dim_sql), {**filter_params, "p_start": curr_start, "p_end": curr_end}
                ).mappings().all()
                base_val_map = {str(r["dim_val"]): float(r["val"] or 0.0) for r in b_rows}
                curr_val_map = {str(r["dim_val"]): float(r["val"] or 0.0) for r in c_rows}
                dim_results[dim] = rank_dimension_contributions(
                    base_val_map, curr_val_map, top_k=top_k
                )

    overall_delta = overall_curr - overall_base
    return {
        "metric": spec.name,
        "metric_label": spec.label,
        "base_period": {"start": base_start, "end": base_end},
        "compare_period": {"start": curr_start, "end": curr_end},
        "summary": {
            "base": overall_base,
            "curr": overall_curr,
            "delta": overall_delta,
            "delta_pct": (overall_delta / overall_base) if overall_base != 0 else None,
        },
        "factor_decomposition": factor_decomp,
        "dimension_contributions": dim_results,
        "sqls": executed_sqls,
        "as_of_date": date.today().isoformat(),
    }
