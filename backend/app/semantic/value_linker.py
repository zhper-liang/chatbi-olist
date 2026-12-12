"""Value Linker & Semantic Knowledge Retriever (pg_trgm + pgvector RRF hybrid search)."""

from __future__ import annotations

import re
from typing import Any

import httpx
import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import get_sync_session_factory
from app.semantic.registry import MetricRegistry, get_metric_registry

logger = structlog.get_logger(__name__)

RRF_K = 60
_MAX_EMBED_BATCH = 128
_ASCII_TOKEN_RE = re.compile(r"[a-z0-9_]+")


def _extract_ascii_tokens(query: str) -> list[str]:
    return list(dict.fromkeys(_ASCII_TOKEN_RE.findall(query.lower())))


def vector_to_pg_literal(vec: list[float]) -> str:
    """Serialize float vector into pgvector text literal `[v1,v2,...]`."""
    return "[" + ",".join(f"{x:.6f}" for x in vec) + "]"


def embed_texts(texts: list[str], *, timeout_s: float = 20.0) -> list[list[float]]:
    """Synchronously embed texts via local GPU bge-m3 service; returns [] on failure."""
    if not texts:
        return []
    settings = get_settings()
    url = settings.embedding_url.rstrip("/") + "/embed"
    results: list[list[float]] = []

    try:
        with httpx.Client(timeout=timeout_s) as client:
            for idx in range(0, len(texts), _MAX_EMBED_BATCH):
                batch = texts[idx : idx + _MAX_EMBED_BATCH]
                resp = client.post(url, json={"texts": batch, "normalize": True})
                resp.raise_for_status()
                payload = resp.json()
                embeddings = payload.get("embeddings")
                if not isinstance(embeddings, list) or len(embeddings) != len(batch):
                    logger.warning(
                        "embedding_invalid_response",
                        url=url,
                        expected=len(batch),
                        received=len(embeddings) if isinstance(embeddings, list) else None,
                    )
                    return []
                results.extend(embeddings)
    except Exception as exc:
        logger.warning("embedding_request_failed", url=url, error=str(exc))
        return []

    return results


async def embed_texts_async(texts: list[str], *, timeout_s: float = 20.0) -> list[list[float]]:
    """Asynchronously embed texts via local GPU bge-m3 service; returns [] on failure."""
    if not texts:
        return []
    settings = get_settings()
    url = settings.embedding_url.rstrip("/") + "/embed"
    results: list[list[float]] = []

    try:
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            for idx in range(0, len(texts), _MAX_EMBED_BATCH):
                batch = texts[idx : idx + _MAX_EMBED_BATCH]
                resp = await client.post(url, json={"texts": batch, "normalize": True})
                resp.raise_for_status()
                payload = resp.json()
                embeddings = payload.get("embeddings")
                if not isinstance(embeddings, list) or len(embeddings) != len(batch):
                    logger.warning(
                        "embedding_invalid_response",
                        url=url,
                        expected=len(batch),
                        received=len(embeddings) if isinstance(embeddings, list) else None,
                    )
                    return []
                results.extend(embeddings)
    except Exception as exc:
        logger.warning("embedding_request_failed", url=url, error=str(exc))
        return []

    return results


def reciprocal_rank_fusion(
    ranked_lists: list[list[int]],
    *,
    k: int = RRF_K,
    weights: list[float] | None = None,
) -> dict[int, float]:
    """Combine multiple ranked ID lists into Reciprocal Rank Fusion scores."""
    scores: dict[int, float] = {}
    list_weights = weights if weights is not None else [1.0] * len(ranked_lists)
    for id_list, weight in zip(ranked_lists, list_weights, strict=True):
        for rank, item_id in enumerate(id_list, start=1):
            scores[item_id] = scores.get(item_id, 0.0) + weight / (k + rank)
    return scores


_VALUE_TRGM_SQL = text("""
WITH trgm_scored AS (
    SELECT
        v.id,
        v.table_name,
        v.column_name,
        v.value,
        v.aliases,
        v.lang,
        GREATEST(
            similarity(v.value, :q),
            word_similarity(v.value, :q),
            CASE
                WHEN lower(v.value) = ANY(CAST(:tokens AS TEXT[])) THEN 1.0
                WHEN (length(v.value) >= 3 OR v.value ~ '[^\\x00-\\x7F]')
                     AND length(v.value) >= 2
                     AND position(lower(v.value) IN lower(:q)) > 0
                THEN 0.98
                ELSE 0.0
            END,
            COALESCE((
                SELECT MAX(GREATEST(
                    similarity(a, :q),
                    word_similarity(a, :q),
                    CASE
                        WHEN lower(a) = ANY(CAST(:tokens AS TEXT[])) THEN 0.96
                        WHEN (length(a) >= 3 OR a ~ '[^\\x00-\\x7F]')
                             AND length(a) >= 2
                             AND position(lower(a) IN lower(:q)) > 0
                        THEN 0.94
                        ELSE 0.0
                    END
                ))
                FROM UNNEST(v.aliases) AS a
            ), 0.0)
        ) AS trgm_score
    FROM app.value_index v
    WHERE (CAST(:col_filter AS VARCHAR) IS NULL OR v.column_name = CAST(:col_filter AS VARCHAR))
)
SELECT id, table_name, column_name, value, aliases, lang, trgm_score
FROM trgm_scored
WHERE trgm_score >= :min_trgm
ORDER BY trgm_score DESC, id ASC
LIMIT :cand_limit
""")

_VALUE_VEC_SQL = text("""
SELECT
    v.id,
    v.table_name,
    v.column_name,
    v.value,
    v.aliases,
    v.lang,
    (1.0 - (v.embedding <=> CAST(:vec AS vector))) AS vec_score
FROM app.value_index v
WHERE v.embedding IS NOT NULL
  AND (CAST(:col_filter AS VARCHAR) IS NULL OR v.column_name = CAST(:col_filter AS VARCHAR))
ORDER BY v.embedding <=> CAST(:vec AS vector) ASC, v.id ASC
LIMIT :cand_limit
""")

_SEMANTIC_DOC_TRGM_SQL = text("""
SELECT
    d.id,
    d.kind,
    d.name,
    d.content,
    GREATEST(
        similarity(d.name, :q),
        word_similarity(d.name, :q),
        similarity(d.content, :q),
        word_similarity(d.content, :q)
    ) AS trgm_score
FROM app.semantic_docs d
WHERE d.kind = :kind
ORDER BY trgm_score DESC, d.id ASC
LIMIT :cand_limit
""")

_SEMANTIC_DOC_VEC_SQL = text("""
SELECT
    d.id,
    d.kind,
    d.name,
    d.content,
    (1.0 - (d.embedding <=> CAST(:vec AS vector))) AS vec_score
FROM app.semantic_docs d
WHERE d.kind = :kind
  AND d.embedding IS NOT NULL
ORDER BY d.embedding <=> CAST(:vec AS vector) ASC, d.id ASC
LIMIT :cand_limit
""")

_FEWSHOT_VEC_SQL = text("""
SELECT
    f.id,
    f.question,
    f.dsl_json,
    f.sql,
    (1.0 - (f.embedding <=> CAST(:vec AS vector))) AS score
FROM app.fewshot_examples f
WHERE f.status = 'approved'
  AND f.embedding IS NOT NULL
ORDER BY f.embedding <=> CAST(:vec AS vector) ASC, f.id ASC
LIMIT :top_k
""")

_FEWSHOT_TRGM_SQL = text("""
SELECT
    f.id,
    f.question,
    f.dsl_json,
    f.sql,
    GREATEST(similarity(f.question, :q), word_similarity(f.question, :q)) AS score
FROM app.fewshot_examples f
WHERE f.status = 'approved'
ORDER BY score DESC, f.id ASC
LIMIT :top_k
""")


def _fuse_value_candidates(
    trgm_rows: list[Any],
    vec_rows: list[Any],
    *,
    top_k: int,
) -> list[dict[str, Any]]:
    meta: dict[int, dict[str, Any]] = {}
    trgm_ids: list[int] = []
    vec_ids: list[int] = []

    for row in trgm_rows:
        rid = int(row.id)
        trgm_ids.append(rid)
        meta[rid] = {
            "id": rid,
            "table_name": row.table_name,
            "column_name": row.column_name,
            "value": row.value,
            "aliases": list(row.aliases or []),
            "lang": row.lang,
            "trgm_score": round(float(row.trgm_score), 4),
            "vec_score": None,
        }

    for row in vec_rows:
        rid = int(row.id)
        vec_ids.append(rid)
        if rid not in meta:
            meta[rid] = {
                "id": rid,
                "table_name": row.table_name,
                "column_name": row.column_name,
                "value": row.value,
                "aliases": list(row.aliases or []),
                "lang": row.lang,
                "trgm_score": 0.0,
                "vec_score": round(float(row.vec_score), 4),
            }
        else:
            meta[rid]["vec_score"] = round(float(row.vec_score), 4)

    rrf_scores = reciprocal_rank_fusion([trgm_ids, vec_ids], k=RRF_K)
    results: list[dict[str, Any]] = []
    for rid, rrf in rrf_scores.items():
        item = dict(meta[rid])
        # Give a small deterministic boost when an exact/alias lexical hit occurred
        exact_bonus = 0.015 if item["trgm_score"] >= 0.9 else 0.0
        item["score"] = round(rrf + exact_bonus, 6)
        results.append(item)

    results.sort(
        key=lambda x: (
            -x["score"],
            -(x["trgm_score"] or 0.0),
            -(x["vec_score"] or 0.0),
            x["id"],
        )
    )
    return results[:top_k]


def search_values_sync(
    session: Session,
    query: str,
    *,
    top_k: int = 8,
    column_name: str | None = None,
    query_vec: list[float] | None = None,
) -> list[dict[str, Any]]:
    """Hybrid pg_trgm + pgvector RRF search on app.value_index (sync session)."""
    q = query.strip()
    if not q:
        return []
    cand_limit = max(top_k * 4, 24)
    tokens = _extract_ascii_tokens(q)

    trgm_rows = list(
        session.execute(
            _VALUE_TRGM_SQL,
            {
                "q": q,
                "tokens": tokens,
                "col_filter": column_name,
                "min_trgm": 0.08,
                "cand_limit": cand_limit,
            },
        ).fetchall()
    )

    vec = query_vec
    if vec is None:
        vecs = embed_texts([q])
        vec = vecs[0] if vecs else None

    vec_rows: list[Any] = []
    if vec:
        vec_rows = list(
            session.execute(
                _VALUE_VEC_SQL,
                {
                    "vec": vector_to_pg_literal(vec),
                    "col_filter": column_name,
                    "cand_limit": cand_limit,
                },
            ).fetchall()
        )

    return _fuse_value_candidates(trgm_rows, vec_rows, top_k=top_k)


async def search_values_async(
    session: AsyncSession,
    query: str,
    *,
    top_k: int = 8,
    column_name: str | None = None,
) -> list[dict[str, Any]]:
    """Hybrid pg_trgm + pgvector RRF search on app.value_index (async session)."""
    q = query.strip()
    if not q:
        return []
    cand_limit = max(top_k * 4, 24)
    tokens = _extract_ascii_tokens(q)

    trgm_res = await session.execute(
        _VALUE_TRGM_SQL,
        {
            "q": q,
            "tokens": tokens,
            "col_filter": column_name,
            "min_trgm": 0.08,
            "cand_limit": cand_limit,
        },
    )
    trgm_rows = list(trgm_res.fetchall())

    vecs = await embed_texts_async([q])
    vec_rows: list[Any] = []
    if vecs:
        vec_res = await session.execute(
            _VALUE_VEC_SQL,
            {
                "vec": vector_to_pg_literal(vecs[0]),
                "col_filter": column_name,
                "cand_limit": cand_limit,
            },
        )
        vec_rows = list(vec_res.fetchall())

    return _fuse_value_candidates(trgm_rows, vec_rows, top_k=top_k)


def _search_semantic_docs_sync(
    session: Session,
    query: str,
    *,
    kind: str,
    top_k: int,
    query_vec: list[float] | None,
) -> list[dict[str, Any]]:
    cand_limit = max(top_k * 3, 15)
    trgm_rows = list(
        session.execute(
            _SEMANTIC_DOC_TRGM_SQL,
            {"q": query, "kind": kind, "cand_limit": cand_limit},
        ).fetchall()
    )

    vec_rows: list[Any] = []
    if query_vec:
        vec_rows = list(
            session.execute(
                _SEMANTIC_DOC_VEC_SQL,
                {"vec": vector_to_pg_literal(query_vec), "kind": kind, "cand_limit": cand_limit},
            ).fetchall()
        )

    meta: dict[int, dict[str, Any]] = {}
    trgm_ids: list[int] = []
    vec_ids: list[int] = []

    for row in trgm_rows:
        if float(row.trgm_score) > 0.0:
            rid = int(row.id)
            trgm_ids.append(rid)
            meta[rid] = {
                "id": rid,
                "kind": row.kind,
                "name": row.name,
                "content": row.content,
            }
    for row in vec_rows:
        rid = int(row.id)
        vec_ids.append(rid)
        if rid not in meta:
            meta[rid] = {
                "id": rid,
                "kind": row.kind,
                "name": row.name,
                "content": row.content,
            }

    rrf_scores = reciprocal_rank_fusion([trgm_ids, vec_ids], k=RRF_K)
    ranked = [
        {**meta[rid], "score": round(score, 6)}
        for rid, score in sorted(rrf_scores.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    return ranked[:top_k]


def _retrieve_metrics_sync(
    session: Session,
    query: str,
    *,
    top_k: int,
    query_vec: list[float] | None,
    registry: MetricRegistry,
) -> list[dict[str, Any]]:
    docs = _search_semantic_docs_sync(
        session, query, kind="metric", top_k=top_k, query_vec=query_vec
    )
    results: list[dict[str, Any]] = []
    seen: set[str] = set()

    for doc in docs:
        name = str(doc["name"])
        mdef = registry.get(name)
        if mdef is None:
            continue
        seen.add(name)
        results.append(
            {
                "name": mdef.name,
                "label": mdef.label,
                "aliases": list(mdef.aliases),
                "base": mdef.base,
                "type": mdef.type,
                "dimensions": list(mdef.dimensions),
                "time_field": mdef.time_field,
                "default_filters": list(mdef.default_filters),
                "content": doc["content"],
                "score": doc["score"],
            }
        )

    # Supplement from in-memory MetricRegistry lexical match if semantic_docs returned < top_k
    if len(results) < top_k:
        for mdef, lex_score in registry.find_by_query(query, limit=top_k):
            if mdef.name in seen:
                continue
            seen.add(mdef.name)
            results.append(
                {
                    "name": mdef.name,
                    "label": mdef.label,
                    "aliases": list(mdef.aliases),
                    "base": mdef.base,
                    "type": mdef.type,
                    "dimensions": list(mdef.dimensions),
                    "time_field": mdef.time_field,
                    "default_filters": list(mdef.default_filters),
                    "content": f"{mdef.name} ({mdef.label}): base={mdef.base}, dims={mdef.dimensions}",
                    "score": round(lex_score * 0.01, 6),
                }
            )
            if len(results) >= top_k:
                break

    return results[:top_k]


def _retrieve_fewshots_sync(
    session: Session,
    query: str,
    *,
    top_k: int,
    query_vec: list[float] | None,
) -> list[dict[str, Any]]:
    if query_vec:
        rows = list(
            session.execute(
                _FEWSHOT_VEC_SQL,
                {"vec": vector_to_pg_literal(query_vec), "top_k": top_k},
            ).fetchall()
        )
    else:
        rows = list(
            session.execute(
                _FEWSHOT_TRGM_SQL,
                {"q": query, "top_k": top_k},
            ).fetchall()
        )

    return [
        {
            "id": int(r.id),
            "question": r.question,
            "dsl_json": r.dsl_json,
            "sql": r.sql,
            "score": round(float(r.score), 4),
        }
        for r in rows
    ]


def retrieve_knowledge(
    query: str,
    *,
    top_k_values: int = 8,
    top_k_metrics: int = 5,
    top_k_fewshots: int = 3,
    top_k_terms: int = 3,
    registry: MetricRegistry | None = None,
) -> dict[str, Any]:
    """Retrieve value-linking hits, metric candidates, terms, and approved Few-shots for a query."""
    q = query.strip()
    reg = registry if registry is not None else get_metric_registry()
    if not q:
        return {
            "query": "",
            "values": [],
            "metrics": [],
            "terms": [],
            "fewshots": [],
        }

    vecs = embed_texts([q])
    query_vec = vecs[0] if vecs else None

    factory = get_sync_session_factory()
    session = factory()
    try:
        values = search_values_sync(session, q, top_k=top_k_values, query_vec=query_vec)
        metrics = _retrieve_metrics_sync(
            session, q, top_k=top_k_metrics, query_vec=query_vec, registry=reg
        )
        terms = _search_semantic_docs_sync(
            session, q, kind="term", top_k=top_k_terms, query_vec=query_vec
        )
        fewshots = _retrieve_fewshots_sync(session, q, top_k=top_k_fewshots, query_vec=query_vec)
    finally:
        session.close()

    return {
        "query": q,
        "values": values,
        "metrics": metrics,
        "terms": terms,
        "fewshots": fewshots,
    }
