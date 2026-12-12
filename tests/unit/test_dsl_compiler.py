"""Comprehensive unit tests for MetricRegistry, MetricQuery DSL, and SQL Compiler."""

from __future__ import annotations

from pathlib import Path

import pytest
import sqlglot
from pydantic import ValidationError
from sqlglot import exp

from app.semantic.compiler import _shift_datetime, compile_metric_query
from app.semantic.dsl import (
    FilterClause,
    MetricQuery,
    OrderByClause,
    TimeRange,
    parse_iso_datetime,
)
from app.semantic.registry import MetricDef, MetricRegistry, get_metric_registry
from app.semantic.value_linker import reciprocal_rank_fusion, vector_to_pg_literal

ALL_13_METRICS = [
    ("gmv", "dw.order_item_detail"),
    ("freight_total", "dw.order_item_detail"),
    ("item_count", "dw.order_item_detail"),
    ("item_order_count", "dw.order_item_detail"),
    ("avg_order_value", "dw.order_item_detail"),
    ("order_count", "dw.order_detail"),
    ("payment_total", "dw.order_detail"),
    ("active_customers", "dw.order_detail"),
    ("late_delivery_rate", "dw.order_detail"),
    ("avg_delivery_days", "dw.order_detail"),
    ("repurchase_rate", "dw.order_detail"),
    ("bad_review_rate", "dw.review_detail"),
    ("avg_review_score", "dw.review_detail"),
]


def _assert_valid_postgres_sql(sql: str) -> exp.Expr:
    parsed = sqlglot.parse_one(sql, read="postgres")
    assert isinstance(parsed, exp.Select)
    return parsed


# ---------------------------------------------------------------------------
# 1. Registry & YAML tests
# ---------------------------------------------------------------------------


def test_registry_loads_all_13_ssot_metrics() -> None:
    reg = get_metric_registry(reload=True)
    names = set(reg.names())
    expected = {name for name, _ in ALL_13_METRICS}
    assert expected.issubset(names)
    assert len(reg.list_metrics()) == 13
    for name, expected_base in ALL_13_METRICS:
        m = reg.require(name)
        assert m.base == expected_base


def test_registry_add_update_and_persist(tmp_path: Path) -> None:
    copy_yaml = tmp_path / "metrics.yaml"
    orig_reg = get_metric_registry()
    orig_reg.save_to_yaml(copy_yaml)

    reg = MetricRegistry(yaml_path=copy_yaml)
    assert len(reg.list_metrics()) == 13

    new_metric = MetricDef(
        name="avg_item_price",
        label="平均商品单价",
        aliases=["单价"],
        base="dw.order_item_detail",
        expr="AVG(price)",
        default_filters=["order_status NOT IN ('canceled','unavailable')"],
        time_field="purchase_ts",
        dimensions=["category_cn", "customer_state"],
    )
    reg.add_metric(new_metric, persist=True)
    assert reg.get("avg_item_price") is not None

    with pytest.raises(ValueError, match="already exists"):
        reg.add_metric(new_metric)

    updated = new_metric.model_copy(update={"label": "平均商品单价（更新）"})
    reg.update_metric("avg_item_price", updated, persist=True)

    reloaded = MetricRegistry(yaml_path=copy_yaml)
    assert reloaded.require("avg_item_price").label == "平均商品单价（更新）"

    with pytest.raises(KeyError):
        reloaded.update_metric("does_not_exist", updated)


def test_registry_rejects_cross_grain_ratio(tmp_path: Path) -> None:
    copy_yaml = tmp_path / "metrics.yaml"
    get_metric_registry().save_to_yaml(copy_yaml)
    reg = MetricRegistry(yaml_path=copy_yaml)

    bad_ratio = MetricDef(
        name="bad_cross_ratio",
        label="非法跨粒度比率",
        type="ratio",
        base="dw.order_item_detail",
        numerator="gmv",
        denominator="order_count",  # dw.order_detail != dw.order_item_detail
        time_field="purchase_ts",
        dimensions=["customer_state"],
    )
    with pytest.raises(ValueError, match="must match numerator"):
        reg.add_metric(bad_ratio)


# ---------------------------------------------------------------------------
# 2. All 13 metrics basic compilation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("metric_name", "expected_base"), ALL_13_METRICS)
def test_compile_each_of_13_metrics(metric_name: str, expected_base: str) -> None:
    q = MetricQuery(
        metrics=[metric_name],
        dimensions=["customer_state"],
        time=TimeRange(start="2018-07-01", end="2018-08-01"),
        order_by=[OrderByClause(field=metric_name, desc=True)],
        limit=20,
    )
    sql = compile_metric_query(q)
    _assert_valid_postgres_sql(sql)
    assert expected_base in sql
    assert f"AS {metric_name}" in sql
    assert "customer_state" in sql
    assert "LIMIT 20" in sql


def test_compile_ratio_metric_avg_order_value() -> None:
    q = MetricQuery(
        metrics=["avg_order_value"],
        dimensions=["category_cn"],
        time=TimeRange(start="2018-07-01", end="2018-08-01"),
        order_by=[OrderByClause(field="avg_order_value", desc=True)],
        limit=10,
    )
    sql = compile_metric_query(q)
    _assert_valid_postgres_sql(sql)
    assert "SUM(price)" in sql
    assert "NULLIF(COUNT(DISTINCT order_id), 0)" in sql
    assert "AS avg_order_value" in sql
    assert "canceled" in sql and "unavailable" in sql


def test_compile_multi_metric_same_grain_mixed_default_filters() -> None:
    q = MetricQuery(
        metrics=["order_count", "late_delivery_rate", "avg_delivery_days"],
        dimensions=["customer_state"],
        time=TimeRange(start="2018-07-01", end="2018-08-01"),
    )
    sql = compile_metric_query(q)
    _assert_valid_postgres_sql(sql)
    assert "dw.order_detail" in sql
    assert "FILTER" in sql
    assert "AS order_count" in sql
    assert "AS late_delivery_rate" in sql
    assert "AS avg_delivery_days" in sql


def test_compile_standard_time_series_default_ordering() -> None:
    q = MetricQuery(
        metrics=["gmv", "item_count"],
        time=TimeRange(start="2018-01-01", end="2018-09-01", grain="month"),
    )
    sql = compile_metric_query(q)
    _assert_valid_postgres_sql(sql)
    assert "DATE_TRUNC('month', purchase_ts) AS time_bucket" in sql
    assert "GROUP BY DATE_TRUNC('month', purchase_ts)" in sql
    assert "ORDER BY time_bucket ASC" in sql
    assert "LIMIT 1000" in sql


# ---------------------------------------------------------------------------
# 3. custom_sql (repurchase_rate.sql.j2) compilation
# ---------------------------------------------------------------------------


def test_compile_repurchase_rate_plain_and_grouped() -> None:
    q_plain = MetricQuery(metrics=["repurchase_rate"])
    sql_plain = compile_metric_query(q_plain)
    _assert_valid_postgres_sql(sql_plain)
    assert "WITH customer_orders AS" in sql_plain
    assert "customer_unique_id" in sql_plain
    assert "NULLIF(COUNT(*), 0) AS repurchase_rate" in sql_plain

    q_state = MetricQuery(
        metrics=["repurchase_rate"],
        dimensions=["customer_state"],
        filters=[FilterClause(field="customer_state", op="in", value=["SP", "RJ"])],
        time=TimeRange(start="2018-01-01", end="2018-09-01", grain="month"),
        order_by=[OrderByClause(field="repurchase_rate", desc=True)],
        limit=15,
    )
    sql_state = compile_metric_query(q_state)
    _assert_valid_postgres_sql(sql_state)
    assert "date_trunc('month', purchase_ts) as time_bucket" in sql_state.lower()
    assert "customer_state IN ('SP', 'RJ')" in sql_state
    assert "GROUP BY time_bucket, customer_state" in sql_state
    assert "ORDER BY repurchase_rate DESC" in sql_state
    assert "LIMIT 15" in sql_state


def test_compile_repurchase_rate_compare_mom_and_yoy_grain() -> None:
    q_mom = MetricQuery(
        metrics=["repurchase_rate"],
        dimensions=["customer_state"],
        time=TimeRange(start="2018-07-01", end="2018-08-01", compare="mom"),
        order_by=[OrderByClause(field="repurchase_rate_curr", desc=True)],
    )
    sql_mom = compile_metric_query(q_mom)
    _assert_valid_postgres_sql(sql_mom)
    assert "FULL OUTER JOIN prev" in sql_mom
    assert "repurchase_rate_curr" in sql_mom
    assert "repurchase_rate_prev" in sql_mom
    assert "repurchase_rate_diff" in sql_mom
    assert "repurchase_rate_pct" in sql_mom
    assert "2018-06-01 00:00:00" in sql_mom

    q_yoy_grain = MetricQuery(
        metrics=["repurchase_rate"],
        time=TimeRange(start="2018-06-01", end="2018-09-01", grain="month", compare="yoy"),
    )
    sql_yoy = compile_metric_query(q_yoy_grain)
    _assert_valid_postgres_sql(sql_yoy)
    assert "LAG(repurchase_rate, 12) OVER (ORDER BY time_bucket ASC)" in sql_yoy
    assert "2017-06-01 00:00:00" in sql_yoy


def test_compile_rejects_mixing_custom_sql_with_other_metrics() -> None:
    q = MetricQuery(metrics=["repurchase_rate", "order_count"])
    with pytest.raises(ValueError, match="自定义模板指标"):
        compile_metric_query(q)


# ---------------------------------------------------------------------------
# 4. Compare WITHOUT grain (single-interval curr/prev CTEs)
# ---------------------------------------------------------------------------


def test_compile_compare_mom_without_grain_no_dimensions_uses_cross_join() -> None:
    q = MetricQuery(
        metrics=["gmv", "item_order_count"],
        time=TimeRange(start="2018-07-01", end="2018-08-01", compare="mom"),
    )
    sql = compile_metric_query(q)
    _assert_valid_postgres_sql(sql)
    assert "WITH curr AS" in sql
    assert ", prev AS" in sql
    assert "CROSS JOIN prev" in sql
    assert "2018-06-01 00:00:00" in sql
    assert "2018-07-01 00:00:00" in sql
    assert "2018-08-01 00:00:00" in sql
    for m in ("gmv", "item_order_count"):
        assert f"AS {m}_curr" in sql
        assert f"AS {m}_prev" in sql
        assert f"AS {m}_diff" in sql
        assert f"AS {m}_pct" in sql
        assert f"NULLIF(prev.{m}, 0)" in sql


def test_compile_compare_yoy_without_grain_with_dimensions_uses_full_outer_join() -> None:
    q = MetricQuery(
        metrics=["gmv"],
        dimensions=["category_cn", "customer_state"],
        time=TimeRange(start="2018-07-01", end="2018-08-01", compare="yoy"),
        order_by=[OrderByClause(field="gmv", desc=True)],  # maps to gmv_curr
        limit=25,
    )
    sql = compile_metric_query(q)
    _assert_valid_postgres_sql(sql)
    assert "FULL OUTER JOIN prev ON curr.category_cn = prev.category_cn AND curr.customer_state = prev.customer_state" in sql
    assert "COALESCE(curr.category_cn, prev.category_cn) AS category_cn" in sql
    assert "COALESCE(curr.customer_state, prev.customer_state) AS customer_state" in sql
    assert "2017-07-01 00:00:00" in sql
    assert "2017-08-01 00:00:00" in sql
    assert "ORDER BY gmv_curr DESC" in sql
    assert "LIMIT 25" in sql


# ---------------------------------------------------------------------------
# 5. Compare WITH grain (time-series LAG window + filter back to [start, end))
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("grain", "expected_shifted_start"),
    [
        ("day", "2018-06-30 00:00:00"),
        ("week", "2018-06-24 00:00:00"),
        ("month", "2018-06-01 00:00:00"),
        ("quarter", "2018-04-01 00:00:00"),
        ("year", "2017-07-01 00:00:00"),
    ],
)
def test_compile_compare_mom_with_all_grains(grain: str, expected_shifted_start: str) -> None:
    q = MetricQuery(
        metrics=["gmv"],
        dimensions=["category_cn"],
        filters=[FilterClause(field="customer_state", op="=", value="SP")],
        time=TimeRange(start="2018-07-01", end="2018-08-01", grain=grain, compare="mom"),  # type: ignore[arg-type]
        order_by=[OrderByClause(field="gmv_curr", desc=True)],
        limit=10,
    )
    sql = compile_metric_query(q)
    _assert_valid_postgres_sql(sql)
    assert f"DATE_TRUNC('{grain}', purchase_ts) AS time_bucket" in sql
    assert expected_shifted_start in sql
    assert "LAG(gmv, 1) OVER (PARTITION BY category_cn ORDER BY time_bucket ASC) AS gmv_prev" in sql
    assert "WHERE time_bucket >= CAST('2018-07-01 00:00:00' AS TIMESTAMP) AND time_bucket < CAST('2018-08-01 00:00:00' AS TIMESTAMP)" in sql
    assert "ORDER BY gmv DESC" in sql
    assert "LIMIT 10" in sql


@pytest.mark.parametrize(
    ("grain", "expected_lag"),
    [
        ("day", 365),
        ("week", 52),
        ("month", 12),
        ("quarter", 4),
        ("year", 1),
    ],
)
def test_compile_compare_yoy_with_all_grains_and_open_end(grain: str, expected_lag: int) -> None:
    q = MetricQuery(
        metrics=["bad_review_rate"],
        time=TimeRange(start="2018-07-01", end=None, grain=grain, compare="yoy"),  # type: ignore[arg-type]
    )
    sql = compile_metric_query(q)
    _assert_valid_postgres_sql(sql)
    assert "2017-07-01 00:00:00" in sql
    assert f"LAG(bad_review_rate, {expected_lag}) OVER (ORDER BY time_bucket ASC) AS bad_review_rate_prev" in sql
    assert "PARTITION BY" not in sql
    assert "WHERE time_bucket >= CAST('2018-07-01 00:00:00' AS TIMESTAMP)" in sql
    assert "ORDER BY time_bucket ASC" in sql


# ---------------------------------------------------------------------------
# 6. Filters (all 9 operators + value types) & Date edge cases
# ---------------------------------------------------------------------------


def test_compile_all_filter_operators_and_types() -> None:
    q = MetricQuery(
        metrics=["gmv"],
        dimensions=["category_cn"],
        filters=[
            FilterClause(field="customer_state", op="=", value="SP"),
            FilterClause(field="seller_state", op="!=", value="RJ"),
            FilterClause(field="price", op=">", value=10),
            FilterClause(field="price", op="<", value=500.5),
            FilterClause(field="freight_value", op=">=", value=0),
            FilterClause(field="freight_value", op="<=", value=100),
            FilterClause(field="category_cn", op="in", value=["电脑配件", "家纺床品"]),
            FilterClause(field="order_status", op="not_in", value=["created"]),
            FilterClause(field="category_pt", op="like", value="%informatica%"),
            FilterClause(field="is_late", op="=", value=False),
        ],
    )
    sql = compile_metric_query(q)
    _assert_valid_postgres_sql(sql)
    assert "customer_state = 'SP'" in sql
    assert "seller_state <> 'RJ'" in sql
    assert "price > 10" in sql
    assert "price < 500.5" in sql
    assert "freight_value >= 0" in sql
    assert "freight_value <= 100" in sql
    assert "category_cn IN ('电脑配件', '家纺床品')" in sql
    assert "NOT order_status IN ('created')" in sql
    assert "category_pt LIKE '%informatica%'" in sql
    assert "is_late = FALSE" in sql


def test_compile_escapes_quotes_in_string_filter() -> None:
    q = MetricQuery(
        metrics=["gmv"],
        filters=[FilterClause(field="category_cn", op="=", value="O'Brien's")],
    )
    sql = compile_metric_query(q)
    _assert_valid_postgres_sql(sql)
    assert "O''Brien''s" in sql


def test_shift_datetime_calendar_clamping() -> None:
    assert _shift_datetime(parse_iso_datetime("2018-03-31"), "month", 1) == parse_iso_datetime(
        "2018-02-28"
    )
    assert _shift_datetime(parse_iso_datetime("2020-02-29"), "year", 1) == parse_iso_datetime(
        "2019-02-28"
    )
    assert _shift_datetime(parse_iso_datetime("2018-07-01T12:30:00Z"), "quarter", 1) == parse_iso_datetime(
        "2018-04-01 12:30:00"
    )


# ---------------------------------------------------------------------------
# 7. Validation & Rejection tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cross_metrics",
    [
        ["gmv", "order_count"],
        ["gmv", "bad_review_rate"],
        ["order_count", "avg_review_score"],
        ["avg_order_value", "late_delivery_rate"],
    ],
)
def test_compile_rejects_cross_grain_queries(cross_metrics: list[str]) -> None:
    q = MetricQuery(metrics=cross_metrics)
    with pytest.raises(ValueError, match="跨粒度视图查询被拒绝"):
        compile_metric_query(q)


def test_compile_rejects_unknown_metric_dimension_filter_orderby() -> None:
    with pytest.raises(ValueError, match="未注册的指标"):
        compile_metric_query(MetricQuery(metrics=["nonexistent_metric"]))

    with pytest.raises(ValueError, match="不支持维度"):
        compile_metric_query(MetricQuery(metrics=["order_count"], dimensions=["category_cn"]))

    with pytest.raises(ValueError, match="不支持维度"):
        # gmv supports seller_id, freight_total does NOT
        compile_metric_query(
            MetricQuery(metrics=["gmv", "freight_total"], dimensions=["seller_id"])
        )

    with pytest.raises(ValueError, match="不支持过滤字段"):
        compile_metric_query(
            MetricQuery(
                metrics=["order_count"],
                filters=[FilterClause(field="category_cn", op="=", value="电脑配件")],
            )
        )

    with pytest.raises(ValueError, match="不支持过滤字段"):
        compile_metric_query(
            MetricQuery(
                metrics=["gmv"],
                filters=[FilterClause(field="password_hash", op="=", value="x")],
            )
        )

    with pytest.raises(ValueError, match="排序字段"):
        compile_metric_query(
            MetricQuery(
                metrics=["gmv"],
                order_by=[OrderByClause(field="unknown_col", desc=True)],
            )
        )


def test_compile_rejects_inconsistent_time_fields(tmp_path: Path) -> None:
    yaml_file = tmp_path / "metrics.yaml"
    yaml_file.write_text(
        """
metrics:
  - name: m_purchase
    label: 按下单时间
    base: dw.review_detail
    expr: COUNT(*)
    time_field: purchase_ts
    dimensions: [customer_state]
  - name: m_created
    label: 按评论时间
    base: dw.review_detail
    expr: AVG(score::numeric)
    time_field: created_ts
    dimensions: [customer_state]
""",
        encoding="utf-8",
    )
    reg = MetricRegistry(yaml_path=yaml_file)
    with pytest.raises(ValueError, match="time_field 不一致"):
        compile_metric_query(MetricQuery(metrics=["m_purchase", "m_created"]), registry=reg)


def test_dsl_pydantic_validation_errors() -> None:
    with pytest.raises(ValidationError):
        TimeRange(start="2018-08-01", end="2018-07-01")
    with pytest.raises(ValidationError):
        TimeRange(start="not-a-date")
    with pytest.raises(ValidationError):
        TimeRange(start="2018-07-01", compare="mom")  # missing end when grain is None
    with pytest.raises(ValidationError):
        TimeRange(grain="month", compare="mom")  # missing start
    with pytest.raises(ValidationError):
        FilterClause(field="customer_state", op="in", value="SP")
    with pytest.raises(ValidationError):
        FilterClause(field="customer_state", op="in", value=[])
    with pytest.raises(ValidationError):
        FilterClause(field="customer_state", op="like", value=123)
    with pytest.raises(ValidationError):
        FilterClause(field="customer_state", op="=", value=["SP"])
    with pytest.raises(ValidationError):
        FilterClause(field="customer_state", op="=", value=None)
    with pytest.raises(ValidationError):
        MetricQuery(metrics=[])


# ---------------------------------------------------------------------------
# 8. Pure Value Linker RRF & vector formatting unit tests
# ---------------------------------------------------------------------------


def test_reciprocal_rank_fusion_and_vector_literal() -> None:
    fused = reciprocal_rank_fusion([[10, 20, 30], [20, 10, 40]], k=60)
    assert fused[10] == pytest.approx(1 / 61 + 1 / 62)
    assert fused[20] == pytest.approx(1 / 62 + 1 / 61)
    assert fused[10] > fused[30]
    assert fused[20] > fused[40]
    assert vector_to_pg_literal([0.5, -0.25]) == "[0.500000,-0.250000]"
