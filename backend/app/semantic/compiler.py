"""Deterministic Metric DSL -> PostgreSQL 17 SQL compiler built on sqlglot AST."""

from __future__ import annotations

import calendar
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

import sqlglot
from jinja2 import Environment, FileSystemLoader, StrictUndefined
from sqlglot import exp

from app.semantic.dsl import FilterClause, MetricQuery, OrderByClause, TimeGrain, parse_iso_datetime
from app.semantic.registry import (
    TEMPLATES_DIR,
    VIEW_COLUMNS,
    MetricDef,
    MetricRegistry,
    get_metric_registry,
)

_YOY_LAG_OFFSETS: dict[TimeGrain, int] = {
    "year": 1,
    "quarter": 4,
    "month": 12,
    "week": 52,
    "day": 365,
}

_JINJA_ENV = Environment(
    loader=FileSystemLoader(str(TEMPLATES_DIR)),
    undefined=StrictUndefined,
    autoescape=False,
)


def _format_ts(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _ts_literal(dt: datetime) -> exp.Expr:
    return exp.Cast(
        this=exp.Literal.string(_format_ts(dt)),
        to=exp.DataType.build("TIMESTAMP", dialect="postgres"),
    )


def _shift_datetime(dt: datetime, unit: TimeGrain, steps: int = 1) -> datetime:
    """Shift a datetime backwards by `steps` calendar units."""
    if unit == "day":
        return dt - timedelta(days=steps)
    if unit == "week":
        return dt - timedelta(weeks=steps)
    if unit == "month":
        total_months = dt.year * 12 + (dt.month - 1) - steps
        year, month0 = divmod(total_months, 12)
        month = month0 + 1
        day = min(dt.day, calendar.monthrange(year, month)[1])
        return dt.replace(year=year, month=month, day=day)
    if unit == "quarter":
        return _shift_datetime(dt, "month", steps * 3)
    # year
    target_year = dt.year - steps
    day = min(dt.day, calendar.monthrange(target_year, dt.month)[1])
    return dt.replace(year=target_year, day=day)


def _value_to_literal(value: Any) -> exp.Expr:
    if isinstance(value, bool):
        return exp.Boolean(this=value)
    if isinstance(value, (int, float)):
        return exp.Literal.number(value)
    return exp.Literal.string(str(value))


def _compile_filter_clause(clause: FilterClause) -> exp.Expr:
    col = exp.column(clause.field)
    op = clause.op
    if op == "=":
        return exp.EQ(this=col, expression=_value_to_literal(clause.value))
    if op == "!=":
        return exp.NEQ(this=col, expression=_value_to_literal(clause.value))
    if op == ">":
        return exp.GT(this=col, expression=_value_to_literal(clause.value))
    if op == "<":
        return exp.LT(this=col, expression=_value_to_literal(clause.value))
    if op == ">=":
        return exp.GTE(this=col, expression=_value_to_literal(clause.value))
    if op == "<=":
        return exp.LTE(this=col, expression=_value_to_literal(clause.value))
    if op == "in":
        return exp.In(this=col, expressions=[_value_to_literal(v) for v in clause.value])
    if op == "not_in":
        return exp.Not(
            this=exp.In(this=col, expressions=[_value_to_literal(v) for v in clause.value])
        )
    # like
    return exp.Like(this=col, expression=exp.Literal.string(str(clause.value)))


def _combine_and(conditions: Sequence[exp.Expr]) -> exp.Expr | None:
    if not conditions:
        return None
    combined: exp.Expr = conditions[0]
    for cond in conditions[1:]:
        combined = exp.and_(combined, cond)
    return combined


def _date_trunc_expr(grain: TimeGrain, time_field: str) -> exp.Expr:
    return exp.Anonymous(
        this="DATE_TRUNC",
        expressions=[exp.Literal.string(grain), exp.column(time_field)],
    )


def _parse_table(base: str) -> exp.Table:
    schema, table = base.split(".", 1)
    return exp.Table(this=exp.to_identifier(table), db=exp.to_identifier(schema))


def _collect_effective_default_filters(metric: MetricDef, registry: MetricRegistry) -> list[str]:
    filters: list[str] = []
    seen: set[str] = set()

    def _add_all(items: list[str]) -> None:
        for raw in items:
            cleaned = raw.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                filters.append(cleaned)

    _add_all(metric.default_filters)
    if metric.type == "ratio":
        assert metric.numerator is not None and metric.denominator is not None
        _add_all(registry.require(metric.numerator).default_filters)
        _add_all(registry.require(metric.denominator).default_filters)
    return filters


def _wrap_with_filter(expr_node: exp.Expr, extra_filters: list[str]) -> exp.Expr:
    if not extra_filters:
        return expr_node
    parsed = [sqlglot.parse_one(f, read="postgres") for f in extra_filters]
    cond = _combine_and(parsed)
    assert cond is not None
    return exp.Filter(this=expr_node, expression=exp.Where(this=cond))


def _compile_metric_expr(
    metric: MetricDef,
    registry: MetricRegistry,
    common_default_filters: set[str],
) -> exp.Expr:
    if metric.type == "standard":
        assert metric.expr is not None
        base_ast = sqlglot.parse_one(metric.expr, read="postgres")
        extra = [f.strip() for f in metric.default_filters if f.strip() not in common_default_filters]
        return _wrap_with_filter(base_ast, extra)

    if metric.type == "ratio":
        assert metric.numerator is not None and metric.denominator is not None
        num_def = registry.require(metric.numerator)
        den_def = registry.require(metric.denominator)
        num_expr = _compile_metric_expr(num_def, registry, common_default_filters)
        den_expr = _compile_metric_expr(den_def, registry, common_default_filters)
        return exp.Div(
            this=exp.Cast(
                this=num_expr,
                to=exp.DataType.build("DOUBLE PRECISION", dialect="postgres"),
            ),
            expression=exp.Nullif(this=den_expr, expression=exp.Literal.number(0)),
        )

    raise ValueError(f"Unsupported metric type '{metric.type}' for expression compilation")


def _build_where_expressions(
    *,
    common_default_filters: list[str],
    user_filters: list[FilterClause],
    time_field: str,
    start_dt: datetime | None,
    end_dt: datetime | None,
) -> list[exp.Expr]:
    conditions: list[exp.Expr] = [
        sqlglot.parse_one(raw, read="postgres") for raw in common_default_filters
    ]
    for clause in user_filters:
        conditions.append(_compile_filter_clause(clause))
    if start_dt is not None:
        conditions.append(exp.GTE(this=exp.column(time_field), expression=_ts_literal(start_dt)))
    if end_dt is not None:
        conditions.append(exp.LT(this=exp.column(time_field), expression=_ts_literal(end_dt)))
    return conditions


def _build_standard_select(
    *,
    base: str,
    metric_defs: list[MetricDef],
    registry: MetricRegistry,
    common_default_filters: list[str],
    dimensions: list[str],
    user_filters: list[FilterClause],
    time_field: str,
    start_dt: datetime | None,
    end_dt: datetime | None,
    grain: TimeGrain | None,
) -> exp.Select:
    common_set = set(common_default_filters)
    select_exprs: list[exp.Expr] = []
    group_exprs: list[exp.Expr] = []

    if grain is not None:
        trunc = _date_trunc_expr(grain, time_field)
        select_exprs.append(exp.alias_(trunc, "time_bucket"))
        group_exprs.append(_date_trunc_expr(grain, time_field))

    for dim in dimensions:
        select_exprs.append(exp.column(dim))
        group_exprs.append(exp.column(dim))

    for metric in metric_defs:
        compiled = _compile_metric_expr(metric, registry, common_set)
        select_exprs.append(exp.alias_(compiled, metric.name))

    stmt = exp.select(*select_exprs).from_(_parse_table(base))

    where_conds = _build_where_expressions(
        common_default_filters=common_default_filters,
        user_filters=user_filters,
        time_field=time_field,
        start_dt=start_dt,
        end_dt=end_dt,
    )
    where_expr = _combine_and(where_conds)
    if where_expr is not None:
        stmt = stmt.where(where_expr)

    if group_exprs:
        stmt = stmt.group_by(*group_exprs)

    return stmt


def _render_custom_sql_select(
    *,
    metric: MetricDef,
    dimensions: list[str],
    user_filters: list[FilterClause],
    time_field: str,
    start_dt: datetime | None,
    end_dt: datetime | None,
    grain: TimeGrain | None,
    order_by_clauses: list[str] | None,
    limit: int | None,
    as_subquery: bool,
) -> exp.Select:
    assert metric.template is not None
    template = _JINJA_ENV.get_template(metric.template)
    where_exprs = _build_where_expressions(
        common_default_filters=[f.strip() for f in metric.default_filters if f.strip()],
        user_filters=user_filters,
        time_field=time_field,
        start_dt=start_dt,
        end_dt=end_dt,
    )
    where_sql = [expr.sql(dialect="postgres") for expr in where_exprs]
    time_bucket_sql = (
        _date_trunc_expr(grain, time_field).sql(dialect="postgres") if grain is not None else None
    )
    rendered = template.render(
        metric_name=metric.name,
        dimensions=dimensions,
        where_clauses=where_sql,
        time_bucket_expr=time_bucket_sql,
        order_by_clauses=order_by_clauses or [],
        limit=limit,
        as_subquery=as_subquery,
    )
    parsed = sqlglot.parse_one(rendered, read="postgres")
    if not isinstance(parsed, exp.Select):
        raise ValueError(f"Custom SQL template '{metric.template}' must render a SELECT statement")
    return parsed


def _resolve_order_by(
    order_by: list[OrderByClause],
    allowed_fields: set[str],
    aliases_map: dict[str, str] | None = None,
) -> list[exp.Ordered]:
    ordered: list[exp.Ordered] = []
    remap = aliases_map or {}
    for clause in order_by:
        target = remap.get(clause.field, clause.field)
        if target not in allowed_fields:
            allowed_str = ", ".join(sorted(allowed_fields))
            raise ValueError(
                f"排序字段 '{clause.field}' 不在查询输出列中。可选排序字段：{allowed_str}"
            )
        ordered.append(exp.Ordered(this=exp.column(target), desc=clause.desc))
    return ordered


def _pct_change_expr(curr_expr: exp.Expr, prev_expr: exp.Expr) -> exp.Expr:
    return exp.Div(
        this=exp.Cast(
            this=exp.Sub(this=curr_expr.copy(), expression=prev_expr.copy()),
            to=exp.DataType.build("DOUBLE PRECISION", dialect="postgres"),
        ),
        expression=exp.Nullif(this=prev_expr.copy(), expression=exp.Literal.number(0)),
    )


def _validate_query(
    query: MetricQuery, registry: MetricRegistry
) -> tuple[list[MetricDef], str, str, list[str]]:
    metric_defs = [registry.require(name) for name in query.metrics]

    # 1. Grain / base-view alignment check
    bases = {m.base for m in metric_defs}
    if len(bases) > 1:
        grouping = ", ".join(f"{m.name}({m.base})" for m in metric_defs)
        raise ValueError(
            f"跨粒度视图查询被拒绝：请求的指标来自不同底层视图 [{grouping}]。"
            "请按同一视图粒度拆分为多次独立的 query_metric 调用，避免跨表 fan-out 口径失真。"
        )
    base = metric_defs[0].base

    # 2. custom_sql isolation check
    custom_metrics = [m for m in metric_defs if m.type == "custom_sql"]
    if custom_metrics and len(metric_defs) > 1:
        names = ", ".join(m.name for m in custom_metrics)
        raise ValueError(
            f"自定义模板指标 [{names}] 具有独立计算粒度，不能与其他指标在同一次 query_metric 中混查，请拆分调用。"
        )

    # 3. Consistent time_field
    time_fields = {m.time_field for m in metric_defs}
    if len(time_fields) > 1:
        raise ValueError(f"请求指标的 time_field 不一致：{sorted(time_fields)}，请拆分调用。")
    time_field = metric_defs[0].time_field

    # 4. Dimension validation (intersection of allowed dimensions across all requested metrics)
    allowed_dims = set(metric_defs[0].dimensions)
    for m in metric_defs[1:]:
        allowed_dims &= set(m.dimensions)
    invalid_dims = [d for d in query.dimensions if d not in allowed_dims]
    if invalid_dims:
        raise ValueError(
            f"指标 {query.metrics} 不支持维度 {invalid_dims}。"
            f"共同支持的维度为：{sorted(allowed_dims)}"
        )

    # 5. Filter field validation (must belong to base view's allowed columns)
    allowed_filter_fields = set(VIEW_COLUMNS[base])
    for m in metric_defs:
        allowed_filter_fields |= set(m.dimensions)
    invalid_filters = [f.field for f in query.filters if f.field not in allowed_filter_fields]
    if invalid_filters:
        raise ValueError(
            f"视图 {base} 不支持过滤字段 {invalid_filters}。"
            f"允许的字段为：{sorted(allowed_filter_fields)}"
        )

    # 6. Compute common default_filters shared across all requested metrics
    per_metric_filters = [_collect_effective_default_filters(m, registry) for m in metric_defs]
    common_set = set(per_metric_filters[0])
    for flist in per_metric_filters[1:]:
        common_set &= set(flist)
    common_default_filters = [f for f in per_metric_filters[0] if f in common_set]

    return metric_defs, base, time_field, common_default_filters


def compile_metric_query(
    query: MetricQuery,
    registry: MetricRegistry | None = None,
) -> str:
    """Compile a validated MetricQuery DSL into clean PostgreSQL 17 SQL via sqlglot AST."""
    reg = registry if registry is not None else get_metric_registry()
    metric_defs, base, time_field, common_default_filters = _validate_query(query, reg)

    is_custom = metric_defs[0].type == "custom_sql"
    time_cfg = query.time
    start_dt = parse_iso_datetime(time_cfg.start) if (time_cfg and time_cfg.start) else None
    end_dt = parse_iso_datetime(time_cfg.end) if (time_cfg and time_cfg.end) else None
    grain: TimeGrain | None = time_cfg.grain if time_cfg else None
    compare = time_cfg.compare if time_cfg else None

    def _build_window_select(
        win_start: datetime | None,
        win_end: datetime | None,
        win_grain: TimeGrain | None,
        *,
        as_subquery: bool = False,
        order_clauses_sql: list[str] | None = None,
        limit_val: int | None = None,
    ) -> exp.Select:
        if is_custom:
            return _render_custom_sql_select(
                metric=metric_defs[0],
                dimensions=query.dimensions,
                user_filters=query.filters,
                time_field=time_field,
                start_dt=win_start,
                end_dt=win_end,
                grain=win_grain,
                order_by_clauses=order_clauses_sql,
                limit=limit_val,
                as_subquery=as_subquery,
            )
        return _build_standard_select(
            base=base,
            metric_defs=metric_defs,
            registry=reg,
            common_default_filters=common_default_filters,
            dimensions=query.dimensions,
            user_filters=query.filters,
            time_field=time_field,
            start_dt=win_start,
            end_dt=win_end,
            grain=win_grain,
        )

    # Case A: No compare (plain aggregation or time-series)
    if compare is None:
        allowed_order_fields = set(query.dimensions) | {m.name for m in metric_defs}
        if grain is not None:
            allowed_order_fields.add("time_bucket")
        order_exprs = _resolve_order_by(query.order_by, allowed_order_fields)
        if not order_exprs and grain is not None:
            order_exprs = [exp.Ordered(this=exp.column("time_bucket"), desc=False)]

        if is_custom:
            stmt = _build_window_select(
                start_dt,
                end_dt,
                grain,
                as_subquery=False,
                order_clauses_sql=[o.sql(dialect="postgres") for o in order_exprs],
                limit_val=query.limit,
            )
            return stmt.sql(dialect="postgres")

        stmt = _build_window_select(start_dt, end_dt, grain)
        if order_exprs:
            stmt = stmt.order_by(*order_exprs)
        stmt = stmt.limit(query.limit)
        return stmt.sql(dialect="postgres")

    # Case B: Single-interval compare (without grain) -> curr / prev CTEs + FULL OUTER / CROSS JOIN
    if grain is None:
        assert start_dt is not None and end_dt is not None
        shift_unit: TimeGrain = "month" if compare == "mom" else "year"
        prev_start_dt = _shift_datetime(start_dt, shift_unit, 1)
        prev_end_dt = _shift_datetime(end_dt, shift_unit, 1)

        curr_cte = _build_window_select(start_dt, end_dt, None, as_subquery=True)
        prev_cte = _build_window_select(prev_start_dt, prev_end_dt, None, as_subquery=True)

        outer_exprs: list[exp.Expr] = []
        for dim in query.dimensions:
            outer_exprs.append(
                exp.alias_(
                    exp.Coalesce(
                        this=exp.column(dim, table="curr"),
                        expressions=[exp.column(dim, table="prev")],
                    ),
                    dim,
                )
            )

        allowed_order_fields = set(query.dimensions)
        order_aliases: dict[str, str] = {}
        for m in metric_defs:
            curr_col = exp.column(m.name, table="curr")
            prev_col = exp.column(m.name, table="prev")
            curr_alias = f"{m.name}_curr"
            prev_alias = f"{m.name}_prev"
            diff_alias = f"{m.name}_diff"
            pct_alias = f"{m.name}_pct"

            outer_exprs.append(exp.alias_(curr_col, curr_alias))
            outer_exprs.append(exp.alias_(prev_col, prev_alias))
            outer_exprs.append(
                exp.alias_(exp.Sub(this=curr_col.copy(), expression=prev_col.copy()), diff_alias)
            )
            outer_exprs.append(exp.alias_(_pct_change_expr(curr_col, prev_col), pct_alias))

            allowed_order_fields.update({curr_alias, prev_alias, diff_alias, pct_alias})
            order_aliases[m.name] = curr_alias

        outer = exp.select(*outer_exprs).from_("curr")
        if query.dimensions:
            join_conds = [
                exp.EQ(
                    this=exp.column(dim, table="curr"),
                    expression=exp.column(dim, table="prev"),
                )
                for dim in query.dimensions
            ]
            join_on = _combine_and(join_conds)
            outer = outer.join("prev", on=join_on, join_type="FULL OUTER")
        else:
            outer = outer.join("prev", join_type="CROSS")

        order_exprs = _resolve_order_by(query.order_by, allowed_order_fields, order_aliases)
        if order_exprs:
            outer = outer.order_by(*order_exprs)
        outer = outer.limit(query.limit)
        outer = outer.with_("curr", as_=curr_cte).with_("prev", as_=prev_cte)
        return outer.sql(dialect="postgres")

    # Case C: Time-series compare (with grain) -> shift fetch_start, LAG() window, filter [start, end)
    assert start_dt is not None
    if compare == "mom":
        fetch_start_dt = _shift_datetime(start_dt, grain, 1)
        lag_offset = 1
    else:
        fetch_start_dt = _shift_datetime(start_dt, "year", 1)
        lag_offset = _YOY_LAG_OFFSETS[grain]

    series_cte = _build_window_select(fetch_start_dt, end_dt, grain, as_subquery=True)

    window_select_exprs: list[exp.Expr] = [exp.column("time_bucket")]
    for dim in query.dimensions:
        window_select_exprs.append(exp.column(dim))

    partition_cols = [exp.column(dim) for dim in query.dimensions]
    win_order = exp.Order(expressions=[exp.Ordered(this=exp.column("time_bucket"), desc=False)])
    for m in metric_defs:
        window_select_exprs.append(exp.column(m.name))
        lag_expr = exp.Lag(this=exp.column(m.name), offset=exp.Literal.number(lag_offset))
        win_expr = exp.Window(
            this=lag_expr,
            partition_by=partition_cols if partition_cols else None,
            order=win_order.copy(),
        )
        window_select_exprs.append(exp.alias_(win_expr, f"{m.name}_prev"))

    windowed_cte = exp.select(*window_select_exprs).from_("series")

    final_exprs: list[exp.Expr] = [exp.column("time_bucket")]
    for dim in query.dimensions:
        final_exprs.append(exp.column(dim))

    allowed_order_fields = {"time_bucket"} | set(query.dimensions)
    order_aliases = {}
    for m in metric_defs:
        val_col = exp.column(m.name)
        prev_col = exp.column(f"{m.name}_prev")
        diff_alias = f"{m.name}_diff"
        pct_alias = f"{m.name}_pct"

        final_exprs.append(val_col)
        final_exprs.append(prev_col)
        final_exprs.append(
            exp.alias_(exp.Sub(this=val_col.copy(), expression=prev_col.copy()), diff_alias)
        )
        final_exprs.append(exp.alias_(_pct_change_expr(val_col, prev_col), pct_alias))

        allowed_order_fields.update({m.name, f"{m.name}_prev", diff_alias, pct_alias})
        order_aliases[f"{m.name}_curr"] = m.name

    final_where_conds: list[exp.Expr] = [
        exp.GTE(this=exp.column("time_bucket"), expression=_ts_literal(start_dt))
    ]
    if end_dt is not None:
        final_where_conds.append(
            exp.LT(this=exp.column("time_bucket"), expression=_ts_literal(end_dt))
        )
    final_where = _combine_and(final_where_conds)
    assert final_where is not None

    outer = exp.select(*final_exprs).from_("windowed").where(final_where)
    order_exprs = _resolve_order_by(query.order_by, allowed_order_fields, order_aliases)
    if not order_exprs:
        order_exprs = [exp.Ordered(this=exp.column("time_bucket"), desc=False)]
    outer = outer.order_by(*order_exprs).limit(query.limit)
    outer = outer.with_("series", as_=series_cte).with_("windowed", as_=windowed_cte)
    return outer.sql(dialect="postgres")
