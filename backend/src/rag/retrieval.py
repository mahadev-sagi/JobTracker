"""
Retrieval: user-scoped vector search with a light hybrid boost and diversity.

Every query carries ``user_id = $1`` in its own WHERE clause (on
``rag_chunks`` and again on the joined ``rag_documents``), so tenant isolation
never depends on post-filtering in Python.

Documents linked to a soft-deleted application are excluded in SQL (before
LIMIT, so the pool still fills). Email documents are kept, not deleted, so a
future restore of the application makes them retrievable again. A document
whose application is not owned by the user (a.id NULL, application_id set)
is excluded too, which keeps this fail-closed.

HNSW trade-off: the index is global, and Postgres applies WHERE filters after
the index scan, so a selective ``user_id`` filter can starve the result set
(only ``hnsw.ef_search`` candidates are visited), and asyncpg prepared
statements may settle on a generic plan that always uses HNSW. The installed
pgvector is >= 0.8, so inside the transaction we ``SET LOCAL`` both a larger
``hnsw.ef_search`` and ``hnsw.iterative_scan = relaxed_order``: the scan keeps
visiting the index until LIMIT matching rows are found (bounded by
``hnsw.max_scan_tuples``). Relaxed order may return rows slightly out of
order, which is fine: the pool is 4x k and results are re-sorted in Python.
Correctness therefore does not depend on the planner's choice.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

import asyncpg

from src.core.config import get_settings
from src.rag.embeddings import Embedder, get_embedder
from src.rag.store import SOURCE_TYPES, vector_literal

POOL_MULTIPLIER = 4
MAX_CHUNKS_PER_DOCUMENT = 3
HNSW_EF_SEARCH = 200
# Additive boosts on cosine similarity (range -1..1, typically 0.1..0.6 for
# real text). Modest on purpose: the company name should break near-ties and
# lift an on-topic document, not rescue an irrelevant one.
BOOST_LINKED_APPLICATION = 0.15  # document is linked to an app at that company
BOOST_TEXT_MENTION = 0.08  # title or chunk text names the company


@dataclass
class RetrievedChunk:
    chunk_id: int
    document_id: UUID
    source_type: str
    source_id: str
    title: str | None
    application_id: UUID | None
    score: float  # final ranking score: similarity + boost
    similarity: float  # raw cosine similarity, 1 - distance
    text: str
    created_at: datetime | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


def _company_pattern(company: str) -> re.Pattern[str]:
    return re.compile(r"(?<!\w)" + re.escape(company.strip()) + r"(?!\w)", re.IGNORECASE)


async def _mentioned_companies(
    conn: asyncpg.Connection, user_id: UUID, query: str
) -> list[str]:
    """Companies of this user's live applications that the query names."""
    rows = await conn.fetch(
        "SELECT DISTINCT company FROM applications "
        "WHERE user_id = $1 AND deleted_at IS NULL",
        user_id,
    )
    return [
        r["company"]
        for r in rows
        if r["company"].strip() and _company_pattern(r["company"]).search(query)
    ]


async def retrieve(
    conn: asyncpg.Connection,
    user_id: UUID,
    query: str,
    k: int = 8,
    application_id: UUID | None = None,
    source_types: list[str] | None = None,
    embedder: Embedder | None = None,
) -> list[RetrievedChunk]:
    """Return up to ``k`` ranked chunks for ``query``, scoped to ``user_id``."""
    if source_types is not None:
        invalid = [s for s in source_types if s not in SOURCE_TYPES]
        if invalid:
            raise ValueError(f"Invalid source_types {invalid!r}")
    if k <= 0 or not query or not query.strip():
        return []

    if application_id is not None:
        owned = await conn.fetchval(
            "SELECT 1 FROM applications "
            "WHERE id = $1 AND user_id = $2 AND deleted_at IS NULL",
            application_id,
            user_id,
        )
        if not owned:
            return []

    embedder = embedder or get_embedder()
    vectors = await embedder.embed([query])
    dim = get_settings().EMBEDDING_DIM
    if len(vectors) != 1 or len(vectors[0]) != dim:
        raise ValueError(f"Query embedding must have {dim} dimensions")
    qvec = vector_literal(vectors[0])

    pool = k * POOL_MULTIPLIER
    async with conn.transaction():
        await conn.execute(f"SET LOCAL hnsw.ef_search = {HNSW_EF_SEARCH}")
        await conn.execute("SET LOCAL hnsw.iterative_scan = relaxed_order")
        rows = await conn.fetch(
            """
            SELECT c.id AS chunk_id, c.document_id, c.text,
                   1 - (c.embedding <=> $2::vector) AS similarity,
                   d.source_type, d.source_id, d.title, d.application_id,
                   d.created_at, d.metadata::text AS metadata,
                   a.company AS app_company
            FROM rag_chunks c
            JOIN rag_documents d ON d.id = c.document_id AND d.user_id = $1
            LEFT JOIN applications a
                   ON a.id = d.application_id AND a.user_id = $1
            WHERE c.user_id = $1
              AND (d.application_id IS NULL
                   OR (a.id IS NOT NULL AND a.deleted_at IS NULL))
              AND ($3::uuid IS NULL OR d.application_id = $3)
              AND ($4::text[] IS NULL OR d.source_type = ANY($4))
            ORDER BY c.embedding <=> $2::vector
            LIMIT $5
            """,
            user_id,
            qvec,
            application_id,
            source_types,
            pool,
        )
        companies = await _mentioned_companies(conn, user_id, query)

    patterns = [_company_pattern(c) for c in companies]
    lowered = {c.lower() for c in companies}

    ranked: list[RetrievedChunk] = []
    for r in rows:
        boost = 0.0
        if patterns:
            if r["app_company"] and r["app_company"].lower() in lowered:
                boost = BOOST_LINKED_APPLICATION
            elif any(p.search(r["title"] or "") or p.search(r["text"]) for p in patterns):
                boost = BOOST_TEXT_MENTION
        sim = float(r["similarity"])
        ranked.append(
            RetrievedChunk(
                chunk_id=r["chunk_id"],
                document_id=r["document_id"],
                source_type=r["source_type"],
                source_id=r["source_id"],
                title=r["title"],
                application_id=r["application_id"],
                score=sim + boost,
                similarity=sim,
                text=r["text"],
                created_at=r["created_at"],
                metadata=json.loads(r["metadata"] or "{}"),
            )
        )
    ranked.sort(key=lambda c: c.score, reverse=True)

    out: list[RetrievedChunk] = []
    per_doc: dict[UUID, int] = {}
    for chunk in ranked:
        if per_doc.get(chunk.document_id, 0) >= MAX_CHUNKS_PER_DOCUMENT:
            continue
        per_doc[chunk.document_id] = per_doc.get(chunk.document_id, 0) + 1
        out.append(chunk)
        if len(out) >= k:
            break
    return out
