"""Validate eval/golden_qa.jsonl schema and execute every reference_sql on live dw.* views."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import text

from app.core.database import agent_ro_connection

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_GOLDEN_PATH = REPO_ROOT / "eval" / "golden_qa.jsonl"

VALID_CATEGORIES: frozenset[str] = frozenset(
    {
        "single_table",
        "multi_table",
        "time_series",
        "caliber_trap",
        "value_linking",
        "ambiguous",
        "attribution_review",
    }
)


class GoldenQAItem(BaseModel):
    """Single golden evaluation item from eval/golden_qa.jsonl."""

    id: str = Field(..., min_length=1)
    category: str
    question: str = Field(..., min_length=2)
    reference_sql: str | None = None
    order_sensitive: bool = False
    expect_clarification: bool = False
    rubric: str = Field(..., min_length=1)


def load_golden_qa(path: Path = DEFAULT_GOLDEN_PATH) -> list[GoldenQAItem]:
    if not path.exists():
        raise FileNotFoundError(f"Golden QA file not found: {path}")
    items: list[GoldenQAItem] = []
    for line_no, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            data = json.loads(stripped)
            item = GoldenQAItem.model_validate(data)
        except (json.JSONDecodeError, ValidationError) as exc:
            raise ValueError(f"Line {line_no} invalid GoldenQAItem: {exc}") from exc
        items.append(item)
    return items


def validate_golden_schema(items: list[GoldenQAItem]) -> list[str]:
    """Validate structural invariants across a loaded list of GoldenQAItem objects."""
    errors: list[str] = []
    if not items:
        return ["Golden QA dataset is empty"]

    seen_ids: set[str] = set()
    for item in items:
        if item.id in seen_ids:
            errors.append(f"Duplicate item id '{item.id}'")
        seen_ids.add(item.id)

        if item.category not in VALID_CATEGORIES:
            errors.append(
                f"{item.id}: invalid category '{item.category}' (expected one of {sorted(VALID_CATEGORIES)})"
            )

        if item.expect_clarification:
            if item.reference_sql is not None and item.reference_sql.strip():
                errors.append(f"{item.id}: clarification item should have reference_sql=null")
        else:
            if not item.reference_sql or not item.reference_sql.strip():
                errors.append(f"{item.id}: non-clarification item requires non-empty reference_sql")

    return errors


def _try_sql_guard(sql: str) -> str:
    try:
        from app.tools.sql_guard import validate_and_rewrite_sql
    except ImportError:
        return sql
    result = validate_and_rewrite_sql(sql)
    return result.safe_sql


def validate_golden_file(
    path: Path = DEFAULT_GOLDEN_PATH,
    *,
    execute_sql: bool = True,
    max_plausible_rows: int = 5000,
) -> dict[str, Any]:
    """Validate JSONL schema and optionally execute every reference_sql on live PG."""
    items = load_golden_qa(path)
    schema_errors = validate_golden_schema(items)
    if schema_errors:
        raise ValueError("Schema validation failed:\n  - " + "\n  - ".join(schema_errors))

    category_counts: dict[str, int] = {}
    for item in items:
        category_counts[item.category] = category_counts.get(item.category, 0) + 1

    executed = 0
    clarifications = 0
    exec_errors: list[str] = []
    row_counts: dict[str, int] = {}

    if execute_sql:
        with agent_ro_connection(None) as conn:
            for item in items:
                if item.expect_clarification:
                    clarifications += 1
                    continue
                assert item.reference_sql is not None
                try:
                    safe_sql = _try_sql_guard(item.reference_sql)
                    rows = conn.execute(text(safe_sql)).fetchall()
                except Exception as exc:
                    exec_errors.append(f"{item.id} ({item.category}): SQL error: {exc}")
                    continue

                if len(rows) == 0:
                    exec_errors.append(f"{item.id} ({item.category}): returned 0 rows")
                elif len(rows) > max_plausible_rows:
                    exec_errors.append(
                        f"{item.id} ({item.category}): returned {len(rows)} rows (> {max_plausible_rows})"
                    )
                elif len(rows) == 1 and all(v is None for v in rows[0]):
                    exec_errors.append(f"{item.id} ({item.category}): returned single all-NULL row")
                else:
                    executed += 1
                    row_counts[item.id] = len(rows)
    else:
        clarifications = sum(1 for item in items if item.expect_clarification)

    if exec_errors:
        raise RuntimeError(
            f"Golden SQL execution failed ({len(exec_errors)} errors):\n  - "
            + "\n  - ".join(exec_errors)
        )

    return {
        "total": len(items),
        "executed_sql": executed,
        "clarifications": clarifications,
        "categories": category_counts,
        "row_counts": row_counts,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate Golden QA dataset against live PG dw.* views.")
    parser.add_argument("--path", type=Path, default=DEFAULT_GOLDEN_PATH)
    parser.add_argument("--schema-only", action="store_true", help="Skip live DB execution")
    args = parser.parse_args()

    try:
        summary = validate_golden_file(args.path, execute_sql=not args.schema_only)
    except Exception as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        return 1

    cats = ", ".join(f"{k}={v}" for k, v in sorted(summary["categories"].items()))
    print(
        f"[OK] Validated {summary['total']} Golden QA items "
        f"(sql_executed={summary['executed_sql']}, clarifications={summary['clarifications']}; {cats})."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
