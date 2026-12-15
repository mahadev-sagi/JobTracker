"""
Document store: idempotent upsert, re-embedding only on content change.

Embedding happens before any write transaction opens, so a slow or failing
provider never holds a transaction (or leaves a half-written document). Every
statement is scoped by ``user_id``, and chunks copy the document's user_id so
retrieval can filter them without a join.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any
from uuid import UUID

import asyncpg

from src.core.config import get_settings
from src.rag.chunking import chunk_text
from src.rag.embeddings import Embedder, get_embedder

SOURCE_TYPES = ("email", "application", "note")


def vector_literal(vec: list[float]) -> str:
    """pgvector text form, passed with an explicit ``::vector`` cast."""
    return "[" + ",".join(repr(float(x)) for x in vec) + "]"


def _check_source_type(source_type: str) -> None:
    if source_type not in SOURCE_TYPES:
        raise ValueError(f"Invalid source_type {source_type!r}")


async def upsert_document(
    conn: asyncpg.Connection,
    user_id: UUID,
    *,
    source_type: str,
    source_id: str,
    body: str,
    title: str | None = None,
    application_id: UUID | None = None,
    metadata: dict[str, Any] | None = None,
    embedder: Embedder | None = None,
) -> UUID:
    """Insert or update a document and (re)build its chunks if the body changed."""
    _check_source_type(source_type)
    metadata_json = json.dumps(metadata or {})
    # Cap size before hashing so the stored body, hash and chunks agree.
    body = body[: get_settings().RAG_MAX_BODY_CHARS]
    body_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()

    if application_id is not None:
        owned = await conn.fetchval(
            "SELECT 1 FROM applications WHERE id = $1 AND user_id = $2",
            application_id,
            user_id,
        )
        if not owned:
            raise ValueError("application_id does not belong to this user")

    existing = await conn.fetchrow(
        "SELECT id, body_hash FROM rag_documents "
        "WHERE user_id = $1 AND source_type = $2 AND source_id = $3",
        user_id,
        source_type,
        source_id,
    )
    if existing and existing["body_hash"] == body_hash:
        await conn.execute(
            "UPDATE rag_documents SET title = $1, application_id = $2, "
            "metadata = $3::jsonb WHERE id = $4 AND user_id = $5",
            title,
            application_id,
            metadata_json,
            existing["id"],
            user_id,
        )
        return existing["id"]

    chunks = chunk_text(body)
    embedder = embedder or get_embedder()
    vectors = await embedder.embed(chunks) if chunks else []
    dim = get_settings().EMBEDDING_DIM
    if len(vectors) != len(chunks):
        raise ValueError(f"Expected {len(chunks)} embeddings, got {len(vectors)}")
    for vec in vectors:
        if len(vec) != dim:
            raise ValueError(f"Embedding has {len(vec)} dimensions, expected {dim}")

    async with conn.transaction():
        doc_id = await conn.fetchval(
            """
            INSERT INTO rag_documents
                (user_id, application_id, source_type, source_id, title, body,
                 body_hash, metadata)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb)
            ON CONFLICT (user_id, source_type, source_id) DO UPDATE SET
                application_id = EXCLUDED.application_id,
                title = EXCLUDED.title,
                body = EXCLUDED.body,
                body_hash = EXCLUDED.body_hash,
                metadata = EXCLUDED.metadata
            RETURNING id
            """,
            user_id,
            application_id,
            source_type,
            source_id,
            title,
            body,
            body_hash,
            metadata_json,
        )
        await conn.execute(
            "DELETE FROM rag_chunks WHERE document_id = $1 AND user_id = $2",
            doc_id,
            user_id,
        )
        if chunks:
            await conn.executemany(
                "INSERT INTO rag_chunks (document_id, user_id, chunk_index, text, embedding) "
                "VALUES ($1, $2, $3, $4, $5::vector)",
                [
                    (doc_id, user_id, i, text, vector_literal(vec))
                    for i, (text, vec) in enumerate(zip(chunks, vectors, strict=True))
                ],
            )
    return doc_id


async def delete_document(
    conn: asyncpg.Connection, user_id: UUID, source_type: str, source_id: str
) -> bool:
    """Delete one document (chunks cascade). True if a row was removed."""
    _check_source_type(source_type)
    deleted = await conn.fetchval(
        "DELETE FROM rag_documents "
        "WHERE user_id = $1 AND source_type = $2 AND source_id = $3 RETURNING id",
        user_id,
        source_type,
        source_id,
    )
    return deleted is not None


async def delete_documents_for_user(
    conn: asyncpg.Connection, user_id: UUID, source_type: str | None = None
) -> int:
    """Delete all of a user's documents, optionally of one type. Returns count."""
    if source_type is not None:
        _check_source_type(source_type)
    rows = await conn.fetch(
        "DELETE FROM rag_documents WHERE user_id = $1 "
        "AND ($2::text IS NULL OR source_type = $2) RETURNING id",
        user_id,
        source_type,
    )
    return len(rows)
