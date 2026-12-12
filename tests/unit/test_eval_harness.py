"""Unit tests for eval/ EX multiset comparator, Golden QA validator, runner, and comparator."""

from __future__ import annotations

import json
import sys
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from eval.compare import build_ablation_markdown, load_reports  # noqa: E402
from eval.run_eval import (  # noqa: E402
    compare_result_sets,
    normalize_cell,
    render_markdown_report,
    run_evaluation,
    summarize_results,
)
from eval.validate_golden import (  # noqa: E402
    DEFAULT_GOLDEN_PATH,
    GoldenQAItem,
    load_golden_qa,
    validate_golden_file,
    validate_golden_schema,
)

# ---------------------------------------------------------------------------
# 1. EX Multiset Comparator tests
# ---------------------------------------------------------------------------


def test_ex_comparator_exact_and_float_tolerance() -> None:
    ref = [("SP", Decimal("1234.567"), 10), ("RJ", Decimal("99.994"), 5)]
    pred = [("SP", 1234.571, 10.0), ("RJ", 99.991, Decimal("5.00"))]
    assert compare_result_sets(ref, pred, order_sensitive=False) is True
    assert compare_result_sets(ref, pred, order_sensitive=True) is True

    # Difference beyond 2 decimal places must fail
    pred_off = [("SP", 1234.59, 10), ("RJ", 99.99, 5)]
    assert compare_result_sets(ref, pred_off, order_sensitive=False) is False


def test_ex_comparator_negative_zero_dates_bool_and_null() -> None:
    assert normalize_cell(-0.001) == normalize_cell(0.0)
    assert normalize_cell(True) != normalize_cell(1)
    assert normalize_cell(date(2018, 7, 1)) == normalize_cell(datetime(2018, 7, 1, 0, 0, 0))
    assert normalize_cell(None) == ("null", None)

    ref = [(True, None, Decimal("-0.001"), datetime(2018, 7, 1, 0, 0, 0))]
    pred = [(True, None, 0.0, date(2018, 7, 1))]
    assert compare_result_sets(ref, pred, order_sensitive=True) is True

    # bool True must NOT match numeric 1
    assert compare_result_sets([(True,)], [(1,)], order_sensitive=True) is False


def test_ex_comparator_column_permutation_agnostic() -> None:
    ref = [("SP", 100, 12.34), ("RJ", 50, 56.78)]
    # Columns permuted: (float, str, int) AND rows shuffled
    pred = [(56.784, "RJ", 50.0), (12.341, "SP", 100)]
    assert compare_result_sets(ref, pred, order_sensitive=False) is True
    # Row order differs -> order_sensitive=True must reject
    assert compare_result_sets(ref, pred, order_sensitive=True) is False

    # Same row order with permuted columns -> order_sensitive=True must accept
    pred_ordered = [(12.341, "SP", 100), (56.784, "RJ", 50.0)]
    assert compare_result_sets(ref, pred_ordered, order_sensitive=True) is True


def test_ex_comparator_preserves_row_pairing_integrity() -> None:
    # Column multisets match ({1, 3} and {2, 4}), but row pairings are broken!
    ref = [(1, 2), (3, 4)]
    pred_broken_pairs = [(1, 4), (3, 2)]
    assert compare_result_sets(ref, pred_broken_pairs, order_sensitive=False) is False
    assert compare_result_sets(ref, pred_broken_pairs, order_sensitive=True) is False


def test_ex_comparator_handles_duplicates_empty_and_shape_mismatch() -> None:
    assert compare_result_sets([], [], order_sensitive=False) is True
    assert compare_result_sets([], [], order_sensitive=True) is True
    assert compare_result_sets([(1,)], [], order_sensitive=False) is False
    assert compare_result_sets([(1, 2)], [(1, 2, 3)], order_sensitive=False) is False

    # Multiset multiplicity matters
    assert compare_result_sets([("SP", 1), ("SP", 1)], [("SP", 1), ("RJ", 1)]) is False
    assert compare_result_sets([("SP", 1), ("SP", 1)], [(1, "SP"), (1, "SP")]) is True


# ---------------------------------------------------------------------------
# 2. Golden QA Validator tests
# ---------------------------------------------------------------------------


def test_golden_qa_file_schema_and_category_distribution() -> None:
    summary = validate_golden_file(DEFAULT_GOLDEN_PATH, execute_sql=False)
    assert summary["total"] == 30
    assert summary["clarifications"] == 3
    assert summary["categories"] == {
        "single_table": 5,
        "multi_table": 5,
        "time_series": 5,
        "caliber_trap": 5,
        "value_linking": 4,
        "ambiguous": 3,
        "attribution_review": 3,
    }


def test_validate_golden_schema_catches_defects() -> None:
    bad_items = [
        GoldenQAItem(
            id="Q1",
            category="single_table",
            question="valid question?",
            reference_sql=None,  # missing SQL for non-clarification
            order_sensitive=False,
            expect_clarification=False,
            rubric="rubric",
        ),
        GoldenQAItem(
            id="Q1",  # duplicate id
            category="invalid_cat",  # unknown category
            question="ambiguous?",
            reference_sql="SELECT 1",  # unexpected SQL on clarification
            order_sensitive=False,
            expect_clarification=True,
            rubric="rubric",
        ),
    ]
    errors = validate_golden_schema(bad_items)
    assert any("non-empty reference_sql" in e for e in errors)
    assert any("Duplicate item id" in e for e in errors)
    assert any("invalid category" in e for e in errors)
    assert any("reference_sql=null" in e for e in errors)


def test_load_golden_qa_rejects_corrupt_jsonl(tmp_path: Path) -> None:
    bad_file = tmp_path / "broken.jsonl"
    bad_file.write_text('{"id": "Q1"}\n', encoding="utf-8")
    with pytest.raises(ValueError, match="Line 1 invalid GoldenQAItem"):
        load_golden_qa(bad_file)


# ---------------------------------------------------------------------------
# 3. Eval Runner Aggregation & Ablation Comparator tests
# ---------------------------------------------------------------------------


def test_run_eval_fake_offline_and_compare_markdown(tmp_path: Path) -> None:
    report_paths: list[Path] = []
    for variant in ("B0", "B3", "B5"):
        report, json_path, md_path = run_evaluation(
            variant=variant,
            model_slot="main",
            subset="30",
            mode="fake",
            use_cache=False,
            golden_path=DEFAULT_GOLDEN_PATH,
            output_dir=tmp_path,
            execute_live_db=False,
        )
        assert json_path.exists()
        assert md_path.exists()
        assert report["summary"]["total_items"] == 30
        assert report["summary"]["sql_items"] == 27
        assert report["summary"]["clarification_items"] == 3
        report_paths.append(json_path)

    loaded = load_reports(report_paths)
    assert [r["meta"]["variant"] for r in loaded] == ["B0", "B3", "B5"]
    # EX strictly improves along the ablation ladder
    assert loaded[0]["summary"]["overall_ex"] < loaded[1]["summary"]["overall_ex"]
    assert loaded[1]["summary"]["overall_ex"] <= loaded[2]["summary"]["overall_ex"]
    assert loaded[2]["summary"]["overall_ex"] == 1.0

    md = build_ablation_markdown(loaded)
    assert "Overall Metrics (B0 -> B5 Ladder)" in md
    assert "Per-Category Execution Accuracy (EX)" in md
    assert "Ablation Gain Summary" in md
    assert "`B0`" in md and "`B5`" in md


def test_summarize_results_and_markdown_rendering() -> None:
    records = [
        {
            "id": "Q01",
            "category": "single_table",
            "question": "q1",
            "expect_clarification": False,
            "predicted_clarification": False,
            "clarification_correct": True,
            "ex_match": True,
            "first_pass": True,
            "attempts": 1,
            "llm_calls": 1,
            "tokens_in": 400,
            "tokens_out": 100,
            "cache_hits": 1,
            "latency_ms": 100.0,
            "predicted_sql": "SELECT 1",
            "error": None,
        },
        {
            "id": "Q02",
            "category": "caliber_trap",
            "question": "q2",
            "expect_clarification": False,
            "predicted_clarification": False,
            "clarification_correct": True,
            "ex_match": False,
            "first_pass": False,
            "attempts": 2,
            "llm_calls": 2,
            "tokens_in": 800,
            "tokens_out": 200,
            "cache_hits": 0,
            "latency_ms": 500.0,
            "predicted_sql": None,
            "error": "wrong grain",
        },
        {
            "id": "Q25",
            "category": "ambiguous",
            "question": "q3",
            "expect_clarification": True,
            "predicted_clarification": True,
            "clarification_correct": True,
            "ex_match": None,
            "first_pass": True,
            "attempts": 1,
            "llm_calls": 1,
            "tokens_in": 300,
            "tokens_out": 50,
            "cache_hits": 0,
            "latency_ms": 200.0,
            "predicted_sql": None,
            "error": None,
        },
    ]
    meta = {
        "variant": "B5",
        "variant_description": "full",
        "model_slot": "main",
        "model_id": "amd/Qwen4-35B-A3B",
        "effort": "low",
        "subset": "3",
        "mode": "real",
        "cache_enabled": True,
    }
    report = summarize_results(records, meta=meta)
    s = report["summary"]
    assert s["overall_ex"] == 0.5
    assert s["first_pass_rate"] == 0.5
    assert s["clarification_accuracy"] == 1.0
    assert s["clarification_recall"] == 1.0
    assert s["p95_latency_ms"] == 500.0
    assert s["cache_hit_rate"] == 0.25

    md = render_markdown_report(report)
    assert "Overall EX" in md
    assert "Bad Cases" in md
    assert "wrong grain" in md
    # Ensure report is JSON-serializable
    json.dumps(report, ensure_ascii=False)
