import pytest
from src.core.config import get_settings
from src.rag.embeddings import HashingEmbedder
from src.rag.store import (
    delete_document,
    delete_documents_for_user,
    upsert_document,
)

from tests.conftest import make_user


class CountingEmbedder(HashingEmbedder):
    def __init__(self):
        super().__init__()
        self.calls = 0

    async def embed(self, texts):
        self.calls += 1
        return await super().embed(texts)


class FailingEmbedder:
    dim = 768

    async def embed(self, texts):
        raise RuntimeError("provider down")


async def make_app(conn, user_id, company="Acme"):
    return await conn.fetchval(
        "INSERT INTO applications (user_id, company, role) VALUES ($1, $2, 'Eng') "
        "RETURNING id",
        user_id,
        company,
    )


async def counts(conn):
    return (
        await conn.fetchval("SELECT count(*) FROM rag_documents"),
        await conn.fetchval("SELECT count(*) FROM rag_chunks"),
    )


LONG = "\n\n".join(f"Paragraph {i}. " + "filler words here " * 20 for i in range(8))


@pytest.mark.asyncio
async def test_upsert_idempotent(db):
    uid = await make_user(db)
    emb = CountingEmbedder()
    kw = dict(source_type="email", source_id="m1", body=LONG, embedder=emb)
    d1 = await upsert_document(db, uid, **kw)
    rows1 = await db.fetch("SELECT id, chunk_index, text FROM rag_chunks ORDER BY id")
    d2 = await upsert_document(db, uid, **kw)
    rows2 = await db.fetch("SELECT id, chunk_index, text FROM rag_chunks ORDER BY id")
    assert d1 == d2
    assert emb.calls == 1
    assert len(rows1) > 1
    assert [tuple(r) for r in rows1] == [tuple(r) for r in rows2]


@pytest.mark.asyncio
async def test_same_hash_updates_metadata_only(db):
    uid = await make_user(db)
    app_id = await make_app(db, uid)
    emb = CountingEmbedder()
    kw = dict(source_type="note", source_id="n1", body="hello world", embedder=emb)
    await upsert_document(db, uid, title="a", metadata={"k": 1}, **kw)
    await upsert_document(
        db, uid, title="b", application_id=app_id, metadata={"k": 2}, **kw
    )
    row = await db.fetchrow("SELECT * FROM rag_documents")
    assert emb.calls == 1
    assert row["title"] == "b" and row["application_id"] == app_id
    assert row["metadata"] == '{"k": 2}'


@pytest.mark.asyncio
async def test_changed_body_replaces_chunks(db):
    uid = await make_user(db)
    kw = dict(source_type="email", source_id="m1", embedder=HashingEmbedder())
    await upsert_document(db, uid, body=LONG, **kw)
    before = await db.fetchval("SELECT count(*) FROM rag_chunks")
    await upsert_document(db, uid, body="Short new body.", **kw)
    rows = await db.fetch("SELECT text FROM rag_chunks")
    assert before > 1
    assert [r["text"] for r in rows] == ["Short new body."]
    assert await db.fetchval("SELECT body FROM rag_documents") == "Short new body."


@pytest.mark.asyncio
async def test_embedding_stored_with_right_dim(db):
    uid = await make_user(db)
    await upsert_document(
        db, uid, source_type="note", source_id="n", body="abc def",
        embedder=HashingEmbedder(),
    )
    assert await db.fetchval("SELECT vector_dims(embedding) FROM rag_chunks") == 768


@pytest.mark.asyncio
async def test_user_delete_cascades(db):
    uid = await make_user(db)
    await upsert_document(
        db, uid, source_type="email", source_id="m", body=LONG,
        embedder=HashingEmbedder(),
    )
    assert (await counts(db))[1] > 0
    await db.execute("DELETE FROM users WHERE id = $1", uid)
    assert await counts(db) == (0, 0)


@pytest.mark.asyncio
async def test_application_delete_sets_null(db):
    uid = await make_user(db)
    app_id = await make_app(db, uid)
    await upsert_document(
        db, uid, source_type="email", source_id="m", body="x y",
        application_id=app_id, embedder=HashingEmbedder(),
    )
    await db.execute("DELETE FROM applications WHERE id = $1", app_id)
    assert await db.fetchval("SELECT application_id FROM rag_documents") is None
    assert (await counts(db))[0] == 1


@pytest.mark.asyncio
async def test_other_users_application_rejected(db):
    alice = await make_user(db, "alice@example.com")
    bob = await make_user(db, "bob@example.com")
    bob_app = await make_app(db, bob)
    with pytest.raises(ValueError):
        await upsert_document(
            db, alice, source_type="email", source_id="m", body="x",
            application_id=bob_app, embedder=HashingEmbedder(),
        )
    assert await counts(db) == (0, 0)


@pytest.mark.asyncio
async def test_embed_failure_writes_nothing(db):
    uid = await make_user(db)
    with pytest.raises(RuntimeError):
        await upsert_document(
            db, uid, source_type="email", source_id="m", body="x y",
            embedder=FailingEmbedder(),
        )
    assert await counts(db) == (0, 0)


@pytest.mark.asyncio
async def test_embed_failure_on_update_keeps_old_data(db):
    uid = await make_user(db)
    await upsert_document(
        db, uid, source_type="email", source_id="m", body="old text",
        embedder=HashingEmbedder(),
    )
    with pytest.raises(RuntimeError):
        await upsert_document(
            db, uid, source_type="email", source_id="m", body="new",
            embedder=FailingEmbedder(),
        )
    assert await db.fetchval("SELECT body FROM rag_documents") == "old text"
    assert await db.fetchval("SELECT text FROM rag_chunks") == "old text"


@pytest.mark.asyncio
async def test_wrong_dimension_rejected(db):
    uid = await make_user(db)
    with pytest.raises(ValueError):
        await upsert_document(
            db, uid, source_type="email", source_id="m", body="x",
            embedder=HashingEmbedder(dim=8),
        )
    assert await counts(db) == (0, 0)
    assert get_settings().EMBEDDING_DIM == 768


@pytest.mark.asyncio
async def test_invalid_source_type(db):
    uid = await make_user(db)
    with pytest.raises(ValueError):
        await upsert_document(
            db, uid, source_type="bogus", source_id="m", body="x",
            embedder=HashingEmbedder(),
        )


@pytest.mark.asyncio
async def test_two_users_same_source_id(db):
    a = await make_user(db, "a@example.com")
    b = await make_user(db, "b@example.com")
    emb = HashingEmbedder()
    da = await upsert_document(
        db, a, source_type="email", source_id="m", body="alpha", embedder=emb
    )
    dbb = await upsert_document(
        db, b, source_type="email", source_id="m", body="beta", embedder=emb
    )
    assert da != dbb
    rows = await db.fetch("SELECT user_id, text FROM rag_chunks ORDER BY text")
    assert [(r["user_id"], r["text"]) for r in rows] == [(a, "alpha"), (b, "beta")]
    assert await delete_document(db, a, "email", "m") is True
    assert await delete_document(db, a, "email", "m") is False
    assert await counts(db) == (1, 1)


@pytest.mark.asyncio
async def test_delete_documents_for_user_scoped(db):
    a = await make_user(db, "a@example.com")
    b = await make_user(db, "b@example.com")
    emb = HashingEmbedder()
    await upsert_document(db, a, source_type="email", source_id="1", body="x", embedder=emb)
    await upsert_document(db, a, source_type="note", source_id="2", body="y", embedder=emb)
    await upsert_document(db, b, source_type="email", source_id="1", body="z", embedder=emb)
    assert await delete_documents_for_user(db, a, "email") == 1
    assert await delete_documents_for_user(db, a) == 1
    assert await counts(db) == (1, 1)
    assert await db.fetchval("SELECT user_id FROM rag_chunks") == b


@pytest.mark.asyncio
async def test_body_truncated_to_max_chars(db, monkeypatch):
    monkeypatch.setattr(get_settings(), "RAG_MAX_BODY_CHARS", 100)
    u = await make_user(db)
    doc = await upsert_document(
        db, u, source_type="email", source_id="big", body="word " * 200,
        embedder=HashingEmbedder(),
    )
    body = await db.fetchval("SELECT body FROM rag_documents WHERE id=$1", doc)
    assert len(body) == 100
