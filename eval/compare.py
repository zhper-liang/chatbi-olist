"""Compare multiple evaluation report JSON files and generate a Markdown ablation summary table."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REPORTS_DIR = REPO_ROOT / "eval" / "reports"

_VARIANT_ORDER = {"B0": 0, "B1": 1, "B2": 2, "B3": 3, "B4": 4, "B5": 5}


def load_reports(paths: list[Path]) -> list[dict[str, Any]]:
    loaded: list[dict[str, Any]] = []
    for p in paths:
        data = json.loads(p.read_text(encoding="utf-8"))
        if "meta" not in data or "summary" not in data:
            raise ValueError(f"Invalid evaluation report JSON: {p}")
        data["_source_file"] = p.name
        loaded.append(data)

    loaded.sort(
        key=lambda r: (
            _VARIANT_ORDER.get(str(r["meta"].get("variant", "")), 99),
            str(r["meta"].get("model_slot", "")),
            str(r["meta"].get("mode", "")),
        )
    )
    return loaded


def build_ablation_markdown(reports: list[dict[str, Any]]) -> str:
    """Build a crisp Markdown comparison table across B0->B5 variants and models."""
    if not reports:
        return "# Ablation Comparison\n\nNo evaluation reports found.\n"

    all_categories: list[str] = sorted(
        {
            cat
            for r in reports
            for cat in r["summary"].get("per_category_ex", {})
        }
    )

    lines: list[str] = [
        "# ChatBI Olist Ablation & Model Comparison",
        "",
        "## Overall Metrics (B0 -> B5 Ladder)",
        "",
        "| Variant | Model | Mode | Overall EX | First-Pass | Clarify Acc | Avg Latency (ms) | P95 (ms) | Avg Tokens | Avg Calls |",
        "| :-- | :-- | :-- | --: | --: | --: | --: | --: | --: | --: |",
    ]

    for r in reports:
        m = r["meta"]
        s = r["summary"]
        lines.append(
            f"| `{m['variant']}` | `{m['model_slot']}` ({m['model_id']}) | `{m['mode']}` "
            f"| **{s['overall_ex'] * 100:.1f}%** "
            f"| {s['first_pass_rate'] * 100:.1f}% "
            f"| {s['clarification_accuracy'] * 100:.1f}% "
            f"| {s['avg_latency_ms']:.1f} "
            f"| {s['p95_latency_ms']:.1f} "
            f"| {s['avg_tokens_total']:.0f} "
            f"| {s['avg_llm_calls']:.2f} |"
        )

    if all_categories:
        header_cats = " | ".join(f"`{c}`" for c in all_categories)
        sep_cats = " | ".join("--:" for _ in all_categories)
        lines.extend(
            [
                "",
                "## Per-Category Execution Accuracy (EX)",
                "",
                f"| Variant | Model | {header_cats} |",
                f"| :-- | :-- | {sep_cats} |",
            ]
        )
        for r in reports:
            m = r["meta"]
            per_cat = r["summary"].get("per_category_ex", {})
            cells = []
            for cat in all_categories:
                entry = per_cat.get(cat)
                cells.append(f"{entry['ex'] * 100:.1f}%" if entry else "-")
            lines.append(f"| `{m['variant']}` | `{m['model_slot']}` | " + " | ".join(cells) + " |")

    # Highlight B0 -> B5 delta when both exist for same (model_slot, mode)
    grouped: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
    for r in reports:
        key = (str(r["meta"].get("model_slot", "")), str(r["meta"].get("mode", "")))
        grouped.setdefault(key, {})[str(r["meta"].get("variant", ""))] = r

    deltas: list[str] = []
    for (slot, mode), vmap in sorted(grouped.items()):
        if "B0" in vmap and "B5" in vmap:
            ex0 = vmap["B0"]["summary"]["overall_ex"] * 100
            ex5 = vmap["B5"]["summary"]["overall_ex"] * 100
            deltas.append(
                f"- `{slot}` ({mode}): **B0 ({ex0:.1f}%) -> B5 ({ex5:.1f}%)**, gain = **+{ex5 - ex0:.1f} pp**"
            )
    if deltas:
        lines.extend(["", "## Ablation Gain Summary", "", *deltas])

    lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Compare evaluation report JSONs from eval/reports/.")
    parser.add_argument(
        "files",
        nargs="*",
        type=Path,
        help="Report JSON files (defaults to all *.json in eval/reports/)",
    )
    parser.add_argument(
        "--reports-dir",
        type=Path,
        default=DEFAULT_REPORTS_DIR,
        help="Directory to scan when no files are specified",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional output Markdown path (e.g. eval/reports/ablation_summary.md)",
    )
    args = parser.parse_args()

    paths = list(args.files) if args.files else sorted(args.reports_dir.glob("*.json"))
    if not paths:
        print(f"[WARN] No report JSON files found in {args.reports_dir}", file=sys.stderr)
        return 1

    reports = load_reports(paths)
    md = build_ablation_markdown(reports)
    print(md)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(md, encoding="utf-8")
        print(f"[OK] Wrote comparison summary to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
