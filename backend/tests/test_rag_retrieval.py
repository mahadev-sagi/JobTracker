import pytest
from src.rag.embeddings import HashingEmbedder
from src.rag.retrieval import retrieve
from src.rag.store import upsert_document, vector_literal

from tests.conftest import make_user

EMB = HashingEmbedder()

CORPUS = [
    ("email", "e1", "Acme interview invite",
     "Acme invites you to a technical interview on Tuesday with the platform team"),
    ("email", "e2", "Globex rejection",
     "Globex regrets to inform you that they will not move forward with your candidacy"),
    ("email", "e3", "Initech offer",
     "Initech is pleased to extend an offer with salary and equity details enclosed"),
    ("note", "n1", "Recruiter call notes",
     "Spoke with the recruiter about visa sponsorship and relocation support"),
    ("note", "n2", "Resume tips",
     "Quantify achievements on the resume and tailor keywords to each posting"),
    ("application", "a1", "Backend engineer posting",
     "Python FastAPI PostgreSQL backend role building data pipelines"),
    ("application", "a2", "Frontend engineer posting",
     "React TypeScript frontend role building dashboards and design systems"),
    ("email", "e4", "Coding assessment",
     "Complete the online coding assessment hackerrank within seven days"),
    ("note", "n3", "Salary negotiation",
     "Negotiate base salary and signing bonus using competing offers"),
    ("email", "e5", "Onsite schedule",
     "Your onsite schedule includes system design and behavioral rounds"),
]


async def make_app(conn, user_id, company, deleted=False):
    return await conn.fetchval(
        "INSERT INTO applications (user_id, company, role, deleted_at) "
        "VALUES ($1, $2, 'Eng', CASE WHEN $3 THEN NOW() END) RETURNING id",
        user_id,
        company,
        deleted,
    )


async def put(conn, user_id, st, sid, title, body, app=None):
    return await upsert_document(
        conn, user_id, source_type=st, source_id=sid, body=body, title=title,
        application_id=app, embedder=EMB,
    )


async def seed(conn, user_id):
    for st, sid, title, body in CORPUS:
        await put(conn, user_id, st, sid, title, body)


@pytest.mark.asyncio
async def test_expected_doc_in_top3(db):
    u = await make_user(db)
    await seed(db, u)
    cases = {
        "technical interview on Tuesday": "e1",
        "visa sponsorship relocation": "n1",
        "hackerrank coding assessment": "e4",
        "signing bonus salary negotiation": "n3",
        "React TypeScript dashboards": "a2",
        "system design behavioral onsite": "e5",
    }
    for q, sid in cases.items():
        res = await retrieve(db, u, q, k=5, embedder=EMB)
        assert sid in [c.source_id for c in res[:3]], q


@pytest.mark.asyncio
async def test_user_isolation(db):
    a = await make_user(db, "a@example.com")
    b = await make_user(db, "b@example.com")
    await make_app(db, a, "Acme")
    await make_app(db, b, "Acme")
    await seed(db, a)
    await seed(db, b)
    b_docs = {r["id"] for r in await db.fetch(
        "SELECT id FROM rag_documents WHERE user_id=$1", b)}
    b_chunks = {r["id"] for r in await db.fetch(
        "SELECT id FROM rag_chunks WHERE user_id=$1", b)}
    queries = [t for _, _, t, _ in CORPUS] + [x for _, _, _, x in CORPUS] + ["Acme", "offer"]
    for q in queries:
        res = await retrieve(db, a, q, k=20, embedder=EMB)
        assert res
        for c in res:
            assert c.document_id not in b_docs
            assert c.chunk_id not in b_chunks


@pytest.mark.asyncio
async def test_application_filter(db):
    a = await make_user(db, "a@example.com")
    b = await make_user(db, "b@example.com")
    app1 = await make_app(db, a, "Acme")
    app2 = await make_app(db, a, "Globex")
    bapp = await make_app(db, b, "Acme")
    await put(db, a, "email", "x1", "t1", "interview schedule", app1)
    await put(db, a, "email", "x2", "t2", "interview schedule", app2)
    res = await retrieve(db, a, "interview", application_id=app1, embedder=EMB)
    assert [c.source_id for c in res] == ["x1"]
    assert await retrieve(db, a, "interview", application_id=bapp, embedder=EMB) == []


@pytest.mark.asyncio
async def test_source_types_filter(db):
    u = await make_user(db)
    await seed(db, u)
    res = await retrieve(db, u, "offer salary", k=20, source_types=["note"], embedder=EMB)
    assert res
    assert {c.source_type for c in res} == {"note"}
    with pytest.raises(ValueError):
        await retrieve(db, u, "offer", source_types=["bogus"], embedder=EMB)


@pytest.mark.asyncio
async def test_company_boost(db):
    u = await make_user(db)
    acme = await make_app(db, u, "Acme")
    glob = await make_app(db, u, "Globex")
    body = "your interview is scheduled for next week"
    await put(db, u, "email", "g", "update", body, glob)
    await put(db, u, "email", "a", "update", body, acme)
    res = await retrieve(db, u, "interview next week at acme", embedder=EMB)
    assert res[0].source_id == "a"
    res = await retrieve(db, u, "interview next week at GLOBEX", embedder=EMB)
    assert res[0].source_id == "g"
    assert res[0].score > res[0].similarity
    # A deleted application's company earns no boost.
    await make_app(db, u, "Next", deleted=True)
    res = await retrieve(db, u, "interview next week", embedder=EMB)
    assert all(c.score == c.similarity for c in res)


@pytest.mark.asyncio
async def test_boost_ignores_other_users_companies(db):
    a = await make_user(db, "a@example.com")
    b = await make_user(db, "b@example.com")
    await make_app(db, b, "Initech")
    await put(db, a, "email", "i", "x", "Initech wrote to you")
    res = await retrieve(db, a, "Initech", embedder=EMB)
    assert res[0].score == res[0].similarity


@pytest.mark.asyncio
async def test_max_three_chunks_per_document_and_k(db):
    u = await make_user(db)
    long = "\n\n".join(
        f"interview paragraph {i}. " + "interview prep words " * 40 for i in range(10)
    )
    await put(db, u, "note", "long", "Long", long)
    await put(db, u, "note", "other", "Other", "interview tips")
    res = await retrieve(db, u, "interview", k=8, embedder=EMB)
    counts: dict = {}
    for c in res:
        counts[c.document_id] = counts.get(c.document_id, 0) + 1
    assert max(counts.values()) <= 3
    assert len(res) <= 8
    assert len(await retrieve(db, u, "interview", k=1, embedder=EMB)) == 1


@pytest.mark.asyncio
async def test_empty_query(db):
    u = await make_user(db)
    await seed(db, u)
    assert await retrieve(db, u, "", embedder=EMB) == []
    assert await retrieve(db, u, "   \n", embedder=EMB) == []


@pytest.mark.asyncio
async def test_bad_embedding_dimension(db):
    u = await make_user(db)

    class Bad:
        dim = 3

        async def embed(self, texts):
            return [[0.1, 0.2, 0.3]]

    with pytest.raises(ValueError):
        await retrieve(db, u, "hello", embedder=Bad())


@pytest.mark.asyncio
async def test_docs_of_soft_deleted_application_excluded(db):
    a = await make_user(db, "a@example.com")
    b = await make_user(db, "b@example.com")
    live = await make_app(db, a, "Acme")
    dead = await make_app(db, a, "Globex", deleted=True)
    await put(db, a, "email", "live", "t", "interview schedule", live)
    await put(db, a, "email", "dead", "t", "interview schedule", dead)
    await put(db, a, "email", "free", "t", "interview schedule")
    await put(db, b, "email", "b1", "t", "interview schedule")
    res = await retrieve(db, a, "interview schedule", k=10, embedder=EMB)
    assert sorted(c.source_id for c in res) == ["free", "live"]
    res_b = await retrieve(db, b, "interview schedule", k=10, embedder=EMB)
    assert [c.source_id for c in res_b] == ["b1"]


@pytest.mark.asyncio
async def test_selective_user_filter_not_starved_by_hnsw(db, monkeypatch):
    """Other tenants' similar chunks must not crowd out user A via the index."""
    # A small ef_search makes starvation certain; iterative scan must cope.
    monkeypatch.setattr("src.rag.retrieval.HNSW_EF_SEARCH", 10)
    a = await make_user(db, "a@example.com")
    app = await make_app(db, a, "Acme")
    for i in range(3):
        o = await make_user(db, f"o{i}@example.com")
        for j in range(150):
            await put(db, o, "email", f"s{j}", "t", f"interview schedule round {j}")
    for j in range(5):
        await put(db, a, "email", f"a{j}", "t", f"interview schedule round {j} onsite panel behavioral design offer team", app)
    await db.execute("ANALYZE rag_chunks")
    await db.execute("SET enable_seqscan = off")
    await db.execute("SET enable_bitmapscan = off")
    # Without the btree on user_id the only usable index is HNSW, which is
    # the worst case for post-filtering. Restored in finally (shared schema).
    await db.execute("DROP INDEX rag_chunks_user")
    try:
        res = await retrieve(db, a, "interview schedule", k=5, embedder=EMB)
        assert len(res) == 5
        res = await retrieve(
            db, a, "interview schedule", k=5, application_id=app, embedder=EMB
        )
        assert len(res) == 5
    finally:
        await db.execute("CREATE INDEX rag_chunks_user ON rag_chunks (user_id)")
        await db.execute("RESET enable_seqscan")
        await db.execute("RESET enable_bitmapscan")


@pytest.mark.asyncio
async def test_iterative_scan_fills_limit_on_bare_hnsw_plan(db):
    """On the bare HNSW plan the setting is accepted and LIMIT is filled."""
    a = await make_user(db, "a@example.com")
    o = await make_user(db, "o@example.com")
    for j in range(450):
        await put(db, o, "email", f"s{j}", "t", f"interview schedule round {j}")
    for j in range(5):
        await put(db, a, "email", f"a{j}", "t", f"interview schedule round {j} onsite panel behavioral design offer team")
    await db.execute("ANALYZE rag_chunks")
    q = vector_literal((await EMB.embed(["interview schedule"]))[0])
    sql = (
        "SELECT id FROM rag_chunks WHERE user_id = $1 "
        "ORDER BY embedding <=> $2::vector LIMIT 5"
    )
    await db.execute("SET enable_seqscan = off")
    await db.execute("SET enable_bitmapscan = off")
    await db.execute("DROP INDEX rag_chunks_user")
    try:
        async with db.transaction():
            await db.execute("SET LOCAL hnsw.ef_search = 5")
            await db.execute("SET LOCAL hnsw.iterative_scan = relaxed_order")
            assert len(await db.fetch(sql, a, q)) == 5
    finally:
        await db.execute("CREATE INDEX rag_chunks_user ON rag_chunks (user_id)")
        await db.execute("RESET enable_seqscan")
        await db.execute("RESET enable_bitmapscan")
