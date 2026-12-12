"""Validated ECharts option generation from stored dataset handles (SSOT Section 5.2)."""

from __future__ import annotations

import math
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import numpy as np
import pandas as pd

SUPPORTED_CHART_TYPES: frozenset[str] = frozenset(
    {"bar", "line", "pie", "waterfall", "scatter"}
)

DEFAULT_PALETTE: list[str] = [
    "#1677ff",
    "#13c2c2",
    "#52c41a",
    "#faad14",
    "#722ed1",
    "#eb2f96",
    "#fa541c",
]


def _to_json_scalar(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (float, np.floating)):
        fval = float(value)
        return None if (math.isnan(fval) or math.isinf(fval)) else round(fval, 6)
    if isinstance(value, (int, np.integer)):
        return int(value)
    if isinstance(value, Decimal):
        fval = float(value)
        return None if (math.isnan(fval) or math.isinf(fval)) else round(fval, 6)
    if isinstance(value, (pd.Timestamp, datetime)):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    return str(value)


def _to_float(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return float(int(value))
    if isinstance(value, (int, float, np.integer, np.floating, Decimal)):
        fval = float(value)
        return None if (math.isnan(fval) or math.isinf(fval)) else round(fval, 6)
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    try:
        fval = float(str(value).replace(",", "").strip())
        return None if (math.isnan(fval) or math.isinf(fval)) else round(fval, 6)
    except (TypeError, ValueError):
        return None


def _load_dataset_df(dataset_id: str, *, owner_id: int | None = None) -> pd.DataFrame:
    from app.tools.datasets import load_dataset_dataframe

    df, _meta = load_dataset_dataframe(dataset_id, owner_id=owner_id)
    return df


def build_echarts_option(
    df: pd.DataFrame,
    chart_type: str,
    x: str,
    y: list[str] | str,
    title: str,
    *,
    max_points: int = 200,
) -> dict[str, Any]:
    """Build and validate a complete ECharts option dictionary from a DataFrame."""
    ctype = chart_type.strip().lower()
    if ctype not in SUPPORTED_CHART_TYPES:
        raise ValueError(
            f"Unsupported chart_type='{chart_type}'. Allowed: {sorted(SUPPORTED_CHART_TYPES)}"
        )

    y_cols = [y] if isinstance(y, str) else [str(col) for col in y if str(col).strip()]
    if not y_cols:
        raise ValueError("At least one y column must be specified")

    if df.empty:
        raise ValueError("Cannot build chart from an empty dataset")

    available = list(df.columns)
    missing = [col for col in [x, *y_cols] if col not in df.columns]
    if missing:
        raise ValueError(
            f"Missing chart column(s) {missing}. Available columns: {available}"
        )

    view_df = df.head(max_points)
    x_labels = [
        "" if (v := _to_json_scalar(val)) is None else str(v)
        for val in view_df[x].tolist()
    ]

    if ctype == "pie":
        y_col = y_cols[0]
        pie_data: list[dict[str, Any]] = []
        for label, raw_v in zip(x_labels, view_df[y_col].tolist(), strict=False):
            num = _to_float(raw_v)
            if num is not None:
                pie_data.append({"name": label, "value": num})
        return {
            "color": DEFAULT_PALETTE,
            "title": {"text": title, "left": "center"},
            "tooltip": {"trigger": "item", "formatter": "{b}: {c} ({d}%)"},
            "legend": {"bottom": 0, "type": "scroll"},
            "series": [
                {
                    "name": y_col,
                    "type": "pie",
                    "radius": ["40%", "68%"],
                    "avoidLabelOverlap": True,
                    "itemStyle": {"borderRadius": 6, "borderColor": "#fff", "borderWidth": 2},
                    "data": pie_data,
                }
            ],
        }

    if ctype == "waterfall":
        y_col = y_cols[0]
        deltas = [_to_float(v) or 0.0 for v in view_df[y_col].tolist()]
        assist_data: list[float] = []
        pos_data: list[float | str] = []
        neg_data: list[float | str] = []
        running = 0.0
        for delta in deltas:
            if delta >= 0:
                assist_data.append(round(running, 6))
                pos_data.append(round(delta, 6))
                neg_data.append("-")
                running += delta
            else:
                running += delta
                assist_data.append(round(running, 6))
                pos_data.append("-")
                neg_data.append(round(abs(delta), 6))
        return {
            "title": {"text": title, "left": "left"},
            "tooltip": {"trigger": "axis", "axisPointer": {"type": "shadow"}},
            "legend": {"data": ["正向贡献", "负向贡献"], "bottom": 0},
            "grid": {"left": "4%", "right": "4%", "top": 56, "bottom": 48, "containLabel": True},
            "xAxis": {
                "type": "category",
                "data": x_labels,
                "axisLabel": {"rotate": 25 if len(x_labels) > 6 else 0},
            },
            "yAxis": {"type": "value"},
            "series": [
                {
                    "name": "辅助基线",
                    "type": "bar",
                    "stack": "total",
                    "silent": True,
                    "itemStyle": {"borderColor": "transparent", "color": "transparent"},
                    "emphasis": {
                        "itemStyle": {"borderColor": "transparent", "color": "transparent"}
                    },
                    "data": assist_data,
                },
                {
                    "name": "正向贡献",
                    "type": "bar",
                    "stack": "total",
                    "itemStyle": {"color": "#1677ff"},
                    "label": {"show": True, "position": "top"},
                    "data": pos_data,
                },
                {
                    "name": "负向贡献",
                    "type": "bar",
                    "stack": "total",
                    "itemStyle": {"color": "#ff4d4f"},
                    "label": {"show": True, "position": "bottom"},
                    "data": neg_data,
                },
            ],
        }

    if ctype == "scatter":
        x_nums = [_to_float(v) for v in view_df[x].tolist()]
        numeric_x = all(v is not None for v in x_nums)
        scatter_series: list[dict[str, Any]] = []
        for col in y_cols:
            pts: list[list[Any]] = []
            for idx, raw_y in enumerate(view_df[col].tolist()):
                yv = _to_float(raw_y)
                if yv is None:
                    continue
                xv: Any = x_nums[idx] if numeric_x else x_labels[idx]
                pts.append([xv, yv])
            scatter_series.append({"name": col, "type": "scatter", "symbolSize": 10, "data": pts})
        x_axis: dict[str, Any] = (
            {"type": "value", "name": x}
            if numeric_x
            else {"type": "category", "name": x, "data": x_labels}
        )
        return {
            "color": DEFAULT_PALETTE,
            "title": {"text": title, "left": "left"},
            "tooltip": {"trigger": "item"},
            "legend": {"data": y_cols, "bottom": 0},
            "grid": {"left": "5%", "right": "5%", "top": 56, "bottom": 48, "containLabel": True},
            "xAxis": x_axis,
            "yAxis": {"type": "value"},
            "series": scatter_series,
        }

    # bar or line
    series_list: list[dict[str, Any]] = []
    for col in y_cols:
        values = [_to_float(v) for v in view_df[col].tolist()]
        item: dict[str, Any] = {
            "name": col,
            "type": ctype,
            "data": values,
        }
        if ctype == "line":
            item["smooth"] = True
        else:
            item["barMaxWidth"] = 48
        series_list.append(item)

    return {
        "color": DEFAULT_PALETTE,
        "title": {"text": title, "left": "left"},
        "tooltip": {
            "trigger": "axis",
            "axisPointer": {"type": "shadow" if ctype == "bar" else "line"},
        },
        "legend": {"data": y_cols, "bottom": 0, "type": "scroll"},
        "grid": {"left": "4%", "right": "4%", "top": 56, "bottom": 48, "containLabel": True},
        "xAxis": {
            "type": "category",
            "data": x_labels,
            "axisLabel": {"rotate": 25 if len(x_labels) > 8 else 0},
        },
        "yAxis": {"type": "value"},
        "series": series_list,
    }


def make_chart(
    dataset_id: str,
    chart_type: str,
    x: str,
    y: list[str] | str,
    title: str,
    *,
    owner_id: int | None = None,
) -> dict[str, Any]:
    """Load dataset Parquet by ID and produce a validated ECharts chart specification."""
    df = _load_dataset_df(dataset_id, owner_id=owner_id)
    option = build_echarts_option(df, chart_type=chart_type, x=x, y=y, title=title)
    return {
        "chart_id": f"cht_{uuid.uuid4().hex[:12]}",
        "title": title,
        "chart_type": chart_type.strip().lower(),
        "dataset_id": dataset_id,
        "option": option,
    }
