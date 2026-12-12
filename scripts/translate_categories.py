"""Validate (and optionally regenerate) backend/app/semantic/category_map.json.

Ensures all 73 Olist product categories (71 official + pc_gamer +
portateis_cozinha_e_preparadores_de_alimentos) plus `unknown` (74 total) have:
  - non-empty category_pt, category_en, category_cn
  - Chinese characters present in category_cn
  - zero duplicate category_pt or category_cn
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
CATEGORY_MAP_PATH = REPO_ROOT / "backend" / "app" / "semantic" / "category_map.json"
RAW_PRODUCTS_CSV = REPO_ROOT / "data" / "raw" / "olist_products_dataset.csv"
REQUIRED_SPECIAL_CATEGORIES = {
    "pc_gamer",
    "portateis_cozinha_e_preparadores_de_alimentos",
    "unknown",
}
_ZH_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")


def load_raw_olist_categories(csv_path: Path = RAW_PRODUCTS_CSV) -> set[str]:
    if not csv_path.exists():
        return set()
    categories: set[str] = set()
    with csv_path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            cat = (row.get("product_category_name") or "").strip()
            if cat:
                categories.add(cat)
    return categories


def validate_category_entries(
    entries: list[dict[str, Any]],
    *,
    raw_categories: set[str] | None = None,
) -> list[str]:
    """Return list of validation error messages (empty list means valid)."""
    errors: list[str] = []
    if not isinstance(entries, list) or not entries:
        return ["category_map.json must be a non-empty JSON list"]

    seen_pt: dict[str, int] = {}
    seen_cn: dict[str, int] = {}

    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            errors.append(f"Row {idx}: expected object, got {type(entry).__name__}")
            continue

        pt = str(entry.get("category_pt", "")).strip()
        en = str(entry.get("category_en", "")).strip()
        cn = str(entry.get("category_cn", "")).strip()

        if not pt:
            errors.append(f"Row {idx}: empty category_pt")
        if not en:
            errors.append(f"Row {idx} ({pt}): empty category_en")
        if not cn:
            errors.append(f"Row {idx} ({pt}): empty category_cn")
        elif not _ZH_CHAR_RE.search(cn):
            errors.append(f"Row {idx} ({pt}): category_cn '{cn}' contains no Chinese characters")

        if pt:
            if pt in seen_pt:
                errors.append(f"Duplicate category_pt '{pt}' at rows {seen_pt[pt]} and {idx}")
            else:
                seen_pt[pt] = idx

        if cn:
            if cn in seen_cn:
                errors.append(f"Duplicate category_cn '{cn}' at rows {seen_cn[cn]} and {idx}")
            else:
                seen_cn[cn] = idx

    missing_special = sorted(REQUIRED_SPECIAL_CATEGORIES - set(seen_pt.keys()))
    if missing_special:
        errors.append(f"Missing required categories: {missing_special}")

    if raw_categories:
        expected_all = raw_categories | {"unknown"}
        missing_raw = sorted(expected_all - set(seen_pt.keys()))
        if missing_raw:
            errors.append(f"Missing {len(missing_raw)} Olist dataset categories: {missing_raw}")
        extra = sorted(set(seen_pt.keys()) - expected_all)
        if extra:
            errors.append(f"Unexpected extra categories not in Olist dataset: {extra}")
    elif len(entries) != 74:
        errors.append(f"Expected 74 category entries (73 Olist + unknown), found {len(entries)}")

    return errors


def validate_category_map_file(
    map_path: Path = CATEGORY_MAP_PATH,
    raw_csv_path: Path = RAW_PRODUCTS_CSV,
) -> tuple[int, int]:
    if not map_path.exists():
        raise FileNotFoundError(f"Category map file not found: {map_path}")

    entries = json.loads(map_path.read_text(encoding="utf-8"))
    raw_categories = load_raw_olist_categories(raw_csv_path)
    errors = validate_category_entries(entries, raw_categories=raw_categories or None)
    if errors:
        joined = "\n  - ".join(errors)
        raise ValueError(f"category_map.json validation failed ({len(errors)} errors):\n  - {joined}")
    return len(entries), len(raw_categories)


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate Olist category_map.json translations.")
    parser.add_argument(
        "--path",
        type=Path,
        default=CATEGORY_MAP_PATH,
        help="Path to category_map.json",
    )
    args = parser.parse_args()

    try:
        total, raw_count = validate_category_map_file(args.path)
    except Exception as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        return 1

    print(
        f"[OK] {args.path.relative_to(REPO_ROOT) if args.path.is_relative_to(REPO_ROOT) else args.path}: "
        f"{total} categories validated (raw Olist CSV categories={raw_count}, +1 unknown, "
        "0 empty, 100% Chinese, 0 duplicates)."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
