"""Retrieval quality eval: hit@5 over a fixed corpus, with the hashing embedder.

The hashing embedder is lexical, so this measures chunking, ranking, the
company boost and user scoping, not semantic understanding. A question counts
as a hit if ANY of its ``expected_doc_ids`` is in the top 5 documents. Any
result from the other user's corpus fails the test whatever the hit rate.

Run with ``pytest tests/rag_eval -q -s`` to see the per-question table.
Set RAG_EVAL_MIN_HIT_RATE to change the threshold (default 0.8).
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from src.rag.chunking import clean_email_body
from src.rag.retrieval import retrieve
from src.rag.store import upsert_document
from src.rag.sync import sync_application_document

from tests.conftest import make_user

HERE = Path(__file__).parent
K = 5

pytestmark = pytest.mark.asyncio


def _load(name):
    return json.loads((HERE / name).read_text(encoding="utf-8"))


async def ingest_corpus(db):
    """Load corpus.json. Returns (user ids by name, {document uuid: (doc_id, user name)})."""
    corpus = _load("corpus.json")
    user_ids = {name: await make_user(db, email) for name, email in corpus["users"].items()}
    app_rows: dict[str, object] = {}
    for a in corpus["applications"]:
        app_rows[a["doc_id"]] = await db.fetchval(
            "INSERT INTO applications (user_id, company, role, status, notes) "
            "VALUES ($1, $2, $3, $4::application_status, $5) RETURNING id",
            user_ids[a["user"]], a["company"], a["role"], a["status"], a["notes"],
        )
    owner: dict[object, tuple[str, str]] = {}
    for a in corpus["applications"]:
        assert await sync_application_document(db, user_ids[a["user"]], app_rows[a["doc_id"]])
        uuid = await db.fetchval(
            "SELECT id FROM rag_documents WHERE user_id = $1 AND source_type = 'application' "
            "AND source_id = $2",
            user_ids[a["user"]], str(app_rows[a["doc_id"]]),
        )
        owner[uuid] = (a["doc_id"], a["user"])
    for e in corpus["emails"]:
        uuid = await upsert_document(
            db, user_ids[e["user"]], source_type="email", source_id=e["doc_id"],
            title=e["subject"], body=clean_email_body(e["body"]) or e["body"],
            application_id=app_rows.get(e.get("app")), metadata={"sender": e["sender"]},
        )
        owner[uuid] = (e["doc_id"], e["user"])
    return user_ids, owner


async def test_retrieval_hit_at_5(db):
    user_ids, owner = await ingest_corpus(db)
    questions = _load("questions.json")
    assert len(questions) >= 18
    known = {d for d, _ in owner.values()}
    rows, hits, leaks = [], 0, []

    for q in questions:
        assert set(q["expected_doc_ids"]) <= known, q
        assert all(owner_user(owner, d) == q["user"] for d in q["expected_doc_ids"])
        chunks = await retrieve(db, user_ids[q["user"]], q["question"], k=K)
        ranked: list[str] = []
        for c in chunks:
            doc_id, doc_user = owner[c.document_id]
            if doc_user != q["user"]:
                leaks.append((q["question"], doc_id))
            if doc_id not in ranked:
                ranked.append(doc_id)
        rank = next((i + 1 for i, d in enumerate(ranked) if d in q["expected_doc_ids"]), None)
        hits += rank is not None
        rows.append((q["user"], q["question"], rank, ranked[0] if ranked else "-"))

    rate = hits / len(questions)
    threshold = float(os.environ.get("RAG_EVAL_MIN_HIT_RATE", "0.8"))
    print(f"\n{'user':6} {'rank':>4}  {'top result':30} question")
    for user, question, rank, top in rows:
        print(f"{user:6} {rank if rank else 'MISS':>4}  {top:30} {question}")
    top1 = sum(1 for r in rows if r[2] == 1)
    print(f"\nTop-1 (stricter, informational): {top1}/{len(questions)} = {top1 / len(questions):.2f}")
    print(f"Retrieval hit@{K}: {hits}/{len(questions)} = {rate:.2f} (threshold {threshold:.2f})")

    assert not leaks, f"cross-user results: {leaks}"
    assert rate >= threshold, f"hit@{K} {rate:.2f} below {threshold:.2f}"


def owner_user(owner, doc_id):
    return next(u for d, u in owner.values() if d == doc_id)


@pytest.mark.skipif(os.environ.get("RAG_EVAL_LIVE") != "1", reason="set RAG_EVAL_LIVE=1 to run live-model evals")
async def test_retrieval_hit_at_5_live_embeddings(db, monkeypatch):
    """Same eval with the configured real embedding provider (opt-in, costs money)."""
    monkeypatch.setenv("EMBEDDING_PROVIDER", os.environ.get("RAG_EVAL_LIVE_PROVIDER", "openai"))
    await test_retrieval_hit_at_5(db)
