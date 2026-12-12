"""Semantic metric definitions and YAML-backed registry."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Literal

import sqlglot
import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

SEMANTIC_DIR = Path(__file__).resolve().parent
DEFAULT_METRICS_PATH = SEMANTIC_DIR / "metrics.yaml"
TEMPLATES_DIR = SEMANTIC_DIR / "templates"

ALLOWED_BASES: frozenset[str] = frozenset(
    {
        "dw.order_detail",
        "dw.order_item_detail",
        "dw.review_detail",
        "dw.seller_detail",
    }
)

VIEW_COLUMNS: dict[str, frozenset[str]] = {
    "dw.order_detail": frozenset(
        {
            "order_id",
            "customer_unique_id",
            "customer_state",
            "order_status",
            "purchase_ts",
            "delivered_ts",
            "estimated_ts",
            "delivery_days",
            "delay_days",
            "is_late",
            "payment_total",
            "primary_payment_type",
            "review_score",
        }
    ),
    "dw.order_item_detail": frozenset(
        {
            "order_id",
            "order_item_id",
            "customer_unique_id",
            "customer_state",
            "order_status",
            "purchase_ts",
            "delivered_ts",
            "is_late",
            "product_id",
            "category_pt",
            "category_en",
            "category_cn",
            "seller_id",
            "seller_state",
            "price",
            "freight_value",
        }
    ),
    "dw.review_detail": frozenset(
        {
            "review_pk",
            "review_id",
            "order_id",
            "score",
            "comment_title",
            "comment_pt",
            "comment_zh",
            "topics",
            "sentiment",
            "created_ts",
            "purchase_ts",
            "customer_state",
            "category_cn",
            "seller_id",
            "seller_state",
        }
    ),
    "dw.seller_detail": frozenset(
        {
            "seller_id",
            "seller_state",
            "seller_city",
        }
    ),
}

_IDENT_RE = re.compile(r"^[a-z][a-z0-9_]*$")


class MetricDef(BaseModel):
    """Single semantic metric definition aligned to a single dw.* view grain."""

    name: str
    label: str
    aliases: list[str] = Field(default_factory=list)
    type: Literal["standard", "ratio", "custom_sql"] = "standard"
    base: str
    expr: str | None = None
    numerator: str | None = None
    denominator: str | None = None
    template: str | None = None
    default_filters: list[str] = Field(default_factory=list)
    time_field: str = "purchase_ts"
    dimensions: list[str] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: str) -> str:
        val = v.strip()
        if not _IDENT_RE.match(val):
            raise ValueError(f"Metric name '{v}' must match ^[a-z][a-z0-9_]*$")
        return val

    @field_validator("base")
    @classmethod
    def _validate_base(cls, v: str) -> str:
        val = v.strip()
        if val not in ALLOWED_BASES:
            allowed = ", ".join(sorted(ALLOWED_BASES))
            raise ValueError(f"Unsupported metric base '{v}'. Allowed bases: {allowed}")
        return val

    @model_validator(mode="after")
    def _validate_definition(self) -> MetricDef:
        allowed_cols = VIEW_COLUMNS[self.base]

        if self.time_field not in allowed_cols:
            raise ValueError(
                f"Metric '{self.name}' time_field '{self.time_field}' does not exist in {self.base}"
            )

        bad_dims = [d for d in self.dimensions if d not in allowed_cols]
        if bad_dims:
            raise ValueError(
                f"Metric '{self.name}' declares dimensions {bad_dims} not present in {self.base}"
            )

        if self.type == "standard":
            if not self.expr or not self.expr.strip():
                raise ValueError(f"Standard metric '{self.name}' requires a non-empty 'expr'")
            try:
                sqlglot.parse_one(self.expr, read="postgres")
            except Exception as exc:
                raise ValueError(
                    f"Standard metric '{self.name}' has invalid PostgreSQL expr '{self.expr}': {exc}"
                ) from exc
        elif self.type == "ratio":
            if not self.numerator or not self.denominator:
                raise ValueError(
                    f"Ratio metric '{self.name}' requires both 'numerator' and 'denominator'"
                )
        elif self.type == "custom_sql" and (not self.template or not self.template.strip()):
            raise ValueError(f"Custom SQL metric '{self.name}' requires 'template'")

        for filt in self.default_filters:
            try:
                sqlglot.parse_one(filt, read="postgres")
            except Exception as exc:
                raise ValueError(
                    f"Metric '{self.name}' has invalid default_filter '{filt}': {exc}"
                ) from exc

        return self

    def to_yaml_dict(self) -> dict[str, Any]:
        """Serialize compactly for YAML persistence."""
        data: dict[str, Any] = {
            "name": self.name,
            "label": self.label,
            "aliases": list(self.aliases),
        }
        if self.type != "standard":
            data["type"] = self.type
        data["base"] = self.base
        if self.expr is not None:
            data["expr"] = self.expr
        if self.numerator is not None:
            data["numerator"] = self.numerator
        if self.denominator is not None:
            data["denominator"] = self.denominator
        if self.template is not None:
            data["template"] = self.template
        if self.default_filters:
            data["default_filters"] = list(self.default_filters)
        data["time_field"] = self.time_field
        data["dimensions"] = list(self.dimensions)
        return data


class MetricRegistry:
    """In-memory metric registry loaded from metrics.yaml with grain validation."""

    def __init__(self, yaml_path: Path | str | None = None) -> None:
        self.yaml_path = Path(yaml_path) if yaml_path is not None else DEFAULT_METRICS_PATH
        self._metrics: dict[str, MetricDef] = {}
        self.reload()

    def reload(self) -> None:
        raw_text = self.yaml_path.read_text(encoding="utf-8")
        payload = yaml.safe_load(raw_text) or {}
        raw_metrics = payload.get("metrics", [])
        if not isinstance(raw_metrics, list):
            raise ValueError(f"Invalid metrics.yaml format at {self.yaml_path}: 'metrics' must be a list")

        loaded: dict[str, MetricDef] = {}
        for item in raw_metrics:
            metric = MetricDef.model_validate(item)
            if metric.name in loaded:
                raise ValueError(f"Duplicate metric name '{metric.name}' in {self.yaml_path}")
            loaded[metric.name] = metric

        self._validate_ratio_references(loaded)
        self._metrics = loaded

    @staticmethod
    def _validate_ratio_references(metrics_map: dict[str, MetricDef]) -> None:
        for metric in metrics_map.values():
            if metric.type != "ratio":
                continue
            assert metric.numerator is not None and metric.denominator is not None
            num = metrics_map.get(metric.numerator)
            den = metrics_map.get(metric.denominator)
            if num is None:
                raise ValueError(
                    f"Ratio metric '{metric.name}' references unknown numerator '{metric.numerator}'"
                )
            if den is None:
                raise ValueError(
                    f"Ratio metric '{metric.name}' references unknown denominator '{metric.denominator}'"
                )
            if num.base != metric.base or den.base != metric.base:
                raise ValueError(
                    f"Ratio metric '{metric.name}' (base={metric.base}) must match numerator "
                    f"'{num.name}' (base={num.base}) and denominator '{den.name}' (base={den.base})"
                )
            if num.type != "standard" or den.type != "standard":
                raise ValueError(
                    f"Ratio metric '{metric.name}' numerator/denominator must be standard metrics"
                )

    def list_metrics(self) -> list[MetricDef]:
        return list(self._metrics.values())

    def names(self) -> list[str]:
        return list(self._metrics.keys())

    def get(self, name: str) -> MetricDef | None:
        return self._metrics.get(name)

    def require(self, name: str) -> MetricDef:
        metric = self._metrics.get(name)
        if metric is None:
            available = ", ".join(sorted(self._metrics.keys()))
            raise ValueError(f"未注册的指标 '{name}'。当前可用指标：{available}")
        return metric

    def add_metric(self, metric: MetricDef, *, persist: bool = False) -> MetricDef:
        if metric.name in self._metrics:
            raise ValueError(f"Metric '{metric.name}' already exists")
        candidate = dict(self._metrics)
        candidate[metric.name] = metric
        self._validate_ratio_references(candidate)
        self._metrics = candidate
        if persist:
            self.save_to_yaml()
        return metric

    def update_metric(self, name: str, metric: MetricDef, *, persist: bool = False) -> MetricDef:
        if name not in self._metrics:
            raise KeyError(f"Metric '{name}' not found")
        if metric.name != name:
            raise ValueError(f"Path metric name '{name}' does not match payload name '{metric.name}'")
        candidate = dict(self._metrics)
        candidate[name] = metric
        self._validate_ratio_references(candidate)
        self._metrics = candidate
        if persist:
            self.save_to_yaml()
        return metric

    def upsert_metric(self, metric: MetricDef, *, persist: bool = False) -> MetricDef:
        candidate = dict(self._metrics)
        candidate[metric.name] = metric
        self._validate_ratio_references(candidate)
        self._metrics = candidate
        if persist:
            self.save_to_yaml()
        return metric

    def save_to_yaml(self, path: Path | None = None) -> None:
        target = path or self.yaml_path
        payload = {"metrics": [m.to_yaml_dict() for m in self._metrics.values()]}
        text = yaml.safe_dump(payload, allow_unicode=True, sort_keys=False, width=120)
        target.write_text(text, encoding="utf-8")

    def find_by_query(self, query: str, *, limit: int = 5) -> list[tuple[MetricDef, float]]:
        """Lexical fallback matching query text against metric name, label, and aliases."""
        q_lower = query.strip().lower()
        if not q_lower:
            return [(m, 0.0) for m in self.list_metrics()[:limit]]

        scored: list[tuple[MetricDef, float]] = []
        for metric in self._metrics.values():
            score = 0.0
            if metric.name.lower() in q_lower:
                score = max(score, 1.0)
            if metric.label.lower() in q_lower or q_lower in metric.label.lower():
                score = max(score, 0.9)
            for alias in metric.aliases:
                al = alias.lower()
                if al and al in q_lower:
                    score = max(score, 0.95)
                elif q_lower in al:
                    score = max(score, 0.8)
            if score > 0:
                scored.append((metric, score))

        scored.sort(key=lambda item: (-item[1], item[0].name))
        return scored[:limit]


_registry_singleton: MetricRegistry | None = None


def get_metric_registry(*, reload: bool = False) -> MetricRegistry:
    """Return process-wide MetricRegistry singleton."""
    global _registry_singleton
    if _registry_singleton is None:
        _registry_singleton = MetricRegistry()
    elif reload:
        _registry_singleton.reload()
    return _registry_singleton
