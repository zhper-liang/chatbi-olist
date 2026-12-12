"""Seed core review tags (`olist.review_tags`) using real Flash-Next + live GPU bge-m3.

Resumable and idempotent:
- Prioritizes 2018 Q1-Q2 non-empty 1-2 star reviews balanced across top core categories
  (`家纺床品`, `电脑配件`, `健康美容`, `手表礼品`, `手机通讯`).
- Exercises `app.workers.batch_tasks` (`_tag_batch_with_llm`, `_safe_embed_texts`,
  `tag_reviews_batch`, `get_batch_tagging_status`) to guarantee identical schema, prompts,
  and 1024-dim pgvector embeddings, using bounded thread concurrency across batches.
- Verifies >= target rows in `olist.review_tags` with non-null `topics`, `sentiment`,
  `comment_zh`, and `comment_embedding`.
"""

from __future__ import annotations

import argparse
import math
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import text  # noqa: E402

from app.core.config import get_settings  # noqa: E402
from app.core.database import sync_session_scope  # noqa: E402
from app.core.logging import configure_logging, get_logger  # noqa: E402
from app.workers.batch_tasks import (  # noqa: E402
    _format_pgvector_literal,
    _safe_embed_texts,
    _tag_batch_with_llm,
    get_batch_tagging_status,
    tag_reviews_batch,
)

logger = get_logger(__name__)

PRIORITY_CATEGORIES: tuple[str, ...] = (
    "家纺床品",
    "电脑配件",
    "健康美容",
    "手表礼品",
    "手机通讯",
)

_FETCH_PRIORITY_SQL = text(
    """
    WITH primary_cat AS (
        SELECT DISTINCT ON (oi.order_id)
            oi.order_id,
            COALESCE(cm.category_cn, '未知类目') AS category_cn
        FROM olist.order_items oi
        LEFT JOIN olist.products p ON p.product_id = oi.product_id
        LEFT JOIN olist.category_map cm ON cm.category_pt = p.product_category_name
        ORDER BY oi.order_id, oi.price DESC NULLS LAST, oi.order_item_id ASC
    )
    SELECT
        r.id AS review_pk,
        r.order_id,
        r.review_score AS score,
        r.review_comment_title AS comment_title,
        r.review_comment_message AS comment_message,
        pc.category_cn
    FROM olist.order_reviews r
    JOIN olist.orders o ON o.order_id = r.order_id
    JOIN primary_cat pc ON pc.order_id = r.order_id
    LEFT JOIN olist.review_tags rt ON rt.review_pk = r.id
    WHERE rt.review_pk IS NULL
      AND pc.category_cn = :category_cn
      AND o.order_purchase_timestamp >= TIMESTAMP '2018-01-01'
      AND o.order_purchase_timestamp < TIMESTAMP '2018-07-01'
      AND r.review_score <= 2
      AND NULLIF(
          BTRIM(COALESCE(r.review_comment_title, '') || ' ' || COALESCE(r.review_comment_message, '')),
          ''
      ) IS NOT NULL
    ORDER BY
        LENGTH(COALESCE(r.review_comment_message, '')) DESC,
        r.id ASC
    LIMIT :limit
    """
)

_COUNT_TAGGED_BY_CATEGORY_SQL = text(
    """
    WITH primary_cat AS (
        SELECT DISTINCT ON (oi.order_id)
            oi.order_id,
            COALESCE(cm.category_cn, '未知类目') AS category_cn
        FROM olist.order_items oi
        LEFT JOIN olist.products p ON p.product_id = oi.product_id
        LEFT JOIN olist.category_map cm ON cm.category_pt = p.product_category_name
        ORDER BY oi.order_id, oi.price DESC NULLS LAST, oi.order_item_id ASC
    )
    SELECT
        pc.category_cn,
        COUNT(*) AS tagged_cnt
    FROM olist.review_tags rt
    JOIN olist.orders o ON o.order_id = rt.order_id
    JOIN olist.order_reviews r ON r.id = rt.review_pk
    JOIN primary_cat pc ON pc.order_id = rt.order_id
    WHERE o.order_purchase_timestamp >= TIMESTAMP '2018-01-01'
      AND o.order_purchase_timestamp < TIMESTAMP '2018-07-01'
      AND r.review_score <= 2
      AND pc.category_cn = ANY(:categories)
    GROUP BY pc.category_cn
    """
)

_UPSERT_TAG_SQL = text(
    """
    INSERT INTO olist.review_tags (
        review_pk, order_id, topics, sentiment, comment_zh, comment_embedding, tagged_at
    )
    VALUES (
        :review_pk, :order_id, :topics, :sentiment, :comment_zh,
        CAST(:comment_embedding AS vector), :tagged_at
    )
    ON CONFLICT (review_pk) DO UPDATE SET
        order_id = EXCLUDED.order_id,
        topics = EXCLUDED.topics,
        sentiment = EXCLUDED.sentiment,
        comment_zh = EXCLUDED.comment_zh,
        comment_embedding = COALESCE(EXCLUDED.comment_embedding, olist.review_tags.comment_embedding),
        tagged_at = EXCLUDED.tagged_at
    """
)

_VERIFY_SQL = text(
    """
    SELECT
        COUNT(*) AS total_rows,
        COUNT(*) FILTER (
            WHERE topics IS NOT NULL AND CARDINALITY(topics) > 0
              AND sentiment IS NOT NULL AND sentiment <> ''
              AND comment_zh IS NOT NULL AND comment_zh <> ''
              AND comment_embedding IS NOT NULL
        ) AS complete_rows
    FROM olist.review_tags
    """
)


def _process_single_chunk(chunk: list[dict[str, Any]]) -> tuple[int, int]:
    tags_by_pk, used_fallback = _tag_batch_with_llm(chunk)

    embed_inputs: list[str] = []
    for r in chunk:
        tag_info = tags_by_pk[int(r["review_pk"])]
        pt_text = " ".join(
            p.strip()
            for p in (r["comment_title"] or "", r["comment_message"] or "")
            if p and p.strip()
        )
        embed_inputs.append(f"{tag_info['comment_zh']} | {pt_text}"[:512])

    vectors = _safe_embed_texts(embed_inputs)
    now_utc = datetime.now(UTC)

    with sync_session_scope() as session:
        for r, vec in zip(chunk, vectors, strict=True):
            pk = int(r["review_pk"])
            tag_info = tags_by_pk[pk]
            session.execute(
                _UPSERT_TAG_SQL,
                {
                    "review_pk": pk,
                    "order_id": str(r["order_id"]),
                    "topics": list(tag_info["topics"]),
                    "sentiment": str(tag_info["sentiment"]),
                    "comment_zh": str(tag_info["comment_zh"]),
                    "comment_embedding": _format_pgvector_literal(vec),
                    "tagged_at": now_utc,
                },
            )
    return len(chunk), (1 if used_fallback else 0)


def _tag_and_upsert_rows(
    rows: list[dict[str, Any]],
    *,
    batch_size: int,
    concurrency: int = 4,
) -> tuple[int, int]:
    """Tag `rows` in parallel chunks of `batch_size`, embed via bge-m3, and upsert into DB."""
    chunks = [rows[start : start + batch_size] for start in range(0, len(rows), batch_size)]
    if not chunks:
        return 0, 0

    processed = 0
    fallback_batches = 0
    workers = max(1, min(concurrency, len(chunks)))

    if workers == 1:
        for chunk in chunks:
            done, fb = _process_single_chunk(chunk)
            processed += done
            fallback_batches += fb
        return processed, fallback_batches

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_process_single_chunk, chunk) for chunk in chunks]
        for fut in as_completed(futures):
            done, fb = fut.result()
            processed += done
            fallback_batches += fb
    return processed, fallback_batches


def _get_verification_counts() -> tuple[int, int]:
    with sync_session_scope() as session:
        row = session.execute(_VERIFY_SQL).mappings().one()
        return int(row["total_rows"] or 0), int(row["complete_rows"] or 0)


def seed_review_tags(
    *,
    target: int = 200,
    batch_size: int = 20,
    concurrency: int = 4,
) -> dict[str, Any]:
    """Idempotently tag `target` core reviews into `olist.review_tags`."""
    t0 = time.perf_counter()
    settings = get_settings()
    logger.info(
        "seed_review_tags_start",
        target=target,
        batch_size=batch_size,
        concurrency=concurrency,
        llm_mode=settings.llm_mode,
        llm_model_fast=settings.llm_model_fast,
        embedding_url=settings.embedding_url,
    )

    total_before, complete_before = _get_verification_counts()
    if complete_before >= target:
        status = get_batch_tagging_status()
        logger.info(
            "seed_review_tags_already_satisfied",
            total_rows=total_before,
            complete_rows=complete_before,
            target=target,
        )
        return {
            "newly_tagged": 0,
            "fallback_batches": 0,
            "total_rows": total_before,
            "complete_rows": complete_before,
            "duration_s": round(time.perf_counter() - t0, 2),
            "status": status,
        }

    # Reserve 1 batch (up to batch_size) to also exercise `tag_reviews_batch` directly,
    # and distribute the rest evenly across the 5 priority categories (2018 Q1-Q2 1-2 star).
    direct_batch_reserve = min(batch_size, max(0, target - complete_before))
    priority_budget = max(0, target - direct_batch_reserve)
    per_category_quota = math.ceil(priority_budget / len(PRIORITY_CATEGORIES))

    with sync_session_scope() as session:
        existing_rows = session.execute(
            _COUNT_TAGGED_BY_CATEGORY_SQL,
            {"categories": list(PRIORITY_CATEGORIES)},
        ).mappings().all()
    existing_by_cat = {str(r["category_cn"]): int(r["tagged_cnt"] or 0) for r in existing_rows}

    candidate_rows: list[dict[str, Any]] = []
    for cat in PRIORITY_CATEGORIES:
        have = existing_by_cat.get(cat, 0)
        need = max(0, per_category_quota - have)
        if need == 0:
            continue
        with sync_session_scope() as session:
            fetched = session.execute(
                _FETCH_PRIORITY_SQL,
                {"category_cn": cat, "limit": need},
            ).mappings().all()
            candidate_rows.extend(dict(r) for r in fetched)

    newly_tagged = 0
    fallback_batches = 0
    if candidate_rows:
        cap = max(0, target - complete_before - direct_batch_reserve)
        to_tag = candidate_rows[:cap] if cap > 0 else []
        if to_tag:
            logger.info(
                "seed_review_tags_priority_batch",
                count=len(to_tag),
                concurrency=concurrency,
            )
            done, fb = _tag_and_upsert_rows(
                to_tag,
                batch_size=batch_size,
                concurrency=concurrency,
            )
            newly_tagged += done
            fallback_batches += fb

    # Top up to target using `tag_reviews_batch` directly (verifies Celery task function end-to-end)
    _, complete_mid = _get_verification_counts()
    remaining = max(0, target - complete_mid)
    if remaining > 0:
        batches_needed = math.ceil(remaining / batch_size)
        logger.info(
            "seed_review_tags_topup_via_task",
            remaining=remaining,
            batches_needed=batches_needed,
            batch_size=batch_size,
        )
        res = tag_reviews_batch(offset=0, size=batch_size, max_batches=batches_needed)
        newly_tagged += int(res.get("processed", 0))
        fallback_batches += int(res.get("fallback_batches", 0))

    total_after, complete_after = _get_verification_counts()
    status = get_batch_tagging_status()
    duration_s = round(time.perf_counter() - t0, 2)

    if complete_after < target:
        raise RuntimeError(
            f"Verification failed: expected >= {target} complete review_tags rows, "
            f"got complete={complete_after} (total={total_after})"
        )

    logger.info(
        "seed_review_tags_done",
        newly_tagged=newly_tagged,
        fallback_batches=fallback_batches,
        total_rows=total_after,
        complete_rows=complete_after,
        duration_s=duration_s,
        progress_pct=status["progress_pct"],
    )
    return {
        "newly_tagged": newly_tagged,
        "fallback_batches": fallback_batches,
        "total_rows": total_after,
        "complete_rows": complete_after,
        "duration_s": duration_s,
        "status": status,
    }


def main() -> int:
    configure_logging()
    parser = argparse.ArgumentParser(
        description="Seed core Olist reviews into olist.review_tags via Flash-Next + bge-m3."
    )
    parser.add_argument("--target", type=int, default=200, help="Minimum total tagged reviews.")
    parser.add_argument("--batch-size", type=int, default=20, help="Reviews per LLM/embed batch.")
    parser.add_argument(
        "--concurrency", type=int, default=4, help="Concurrent LLM/embed batch workers."
    )
    args = parser.parse_args()

    summary = seed_review_tags(
        target=args.target,
        batch_size=args.batch_size,
        concurrency=args.concurrency,
    )
    print(
        f"Seeded review_tags OK: total={summary['total_rows']}, "
        f"complete={summary['complete_rows']}, newly_tagged={summary['newly_tagged']}, "
        f"fallback_batches={summary['fallback_batches']}, duration={summary['duration_s']}s, "
        f"progress={summary['status']['progress_pct']}%"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
