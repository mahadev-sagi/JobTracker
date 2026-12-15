"""RAG ingestion hooks: email processing, application CRUD, Gmail disconnect, backfill."""

from __future__ import annotations

import pytest
from scripts.rag_backfill import backfill_user
from src.core.security import encrypt_secret
from src.email_pipeline import processing
from src.email_pipeline.processing import sync_mailbox
from src.email_pipeline.schemas import EmailEventType
from src.rag import store

from tests.conftest import make_user
from tests.test_processing import REJECTION, FakeGmail, add_app, event

pytestmark = pytest.mark.asyncio


class FailingEmbedder:
    dim = 768

    async def embed(self, texts):
        raise RuntimeError("provider down")


async def docs(db, user, source_type=None):
    return await db.fetch(
        "SELECT * FROM rag_documents WHERE user_id = $1 "
        "AND ($2::text IS NULL OR source_type = $2) ORDER BY source_id",
        user,
        source_type,
    )


async def connect(db, user, email="a@gmail.com"):
    await db.execute(
        "INSERT INTO gmail_accounts (user_id, email_address, refresh_token_encrypted, "
        "last_history_id) VALUES ($1, $2, $3, '100')",
        user,
        email,
        encrypt_secret("t"),
    )


@pytest.fixture
def mail(monkeypatch):
    def install(gmail, classify=None):
        monkeypatch.setattr(processing, "gmail_for_account", lambda account: gmail)

        async def default(subject, body, sender):
            return event(REJECTION, company="Stripe", role="Backend Engineer")

        monkeypatch.setattr(processing, "extract_application_event", classify or default)

    return install


# --- emails -----------------------------------------------------------------

async def test_processed_email_creates_linked_document(db, mail):
    user = await make_user(db)
    other = await make_user(db, "bob@example.com")
    await connect(db, user)
    app = await add_app(db, user)
    mail(FakeGmail(stubs=[{"id": "m1", "threadId": "t1"}]))

    await sync_mailbox(db, user)

    [doc] = await docs(db, user, "email")
    assert doc["source_id"] == "m1"
    assert doc["application_id"] == app["id"]
    assert doc["title"] == "subject m1"
    assert await docs(db, other) == []
    assert await db.fetchval("SELECT rag_status FROM processed_emails") == "indexed"
    # The application changed status, so its own document exists too.
    assert len(await docs(db, user, "application")) == 1


async def test_ignored_email_creates_no_document(db, mail):
    user = await make_user(db)
    await connect(db, user)

    async def ignore(subject, body, sender):
        return None

    mail(FakeGmail(stubs=[{"id": "m1"}]), ignore)
    await sync_mailbox(db, user)

    assert await docs(db, user) == []
    assert await db.fetchval("SELECT rag_status FROM processed_emails") is None


async def test_embed_failure_keeps_outcome_and_marks_failed(db, mail, monkeypatch):
    user = await make_user(db)
    await connect(db, user)
    app = await add_app(db, user)
    mail(FakeGmail(stubs=[{"id": "m1", "threadId": "t1"}]))
    monkeypatch.setattr(store, "get_embedder", lambda: FailingEmbedder())

    result = await sync_mailbox(db, user)

    assert result.outcomes == {"updated": 1}
    row = await db.fetchrow("SELECT outcome, rag_status FROM processed_emails")
    assert tuple(row) == ("updated", "failed")
    assert await db.fetchval("SELECT status FROM applications WHERE id = $1", app["id"]) == "REJECTED"
    assert await docs(db, user) == []


async def test_ambiguous_email_indexed_without_application(db, mail):
    user = await make_user(db)
    await connect(db, user)
    await add_app(db, user, role="A")
    await add_app(db, user, role="B")

    async def vague(subject, body, sender):
        return event(EmailEventType.REJECTION, company="Stripe", role=None)

    mail(FakeGmail(stubs=[{"id": "m1"}]), vague)
    await sync_mailbox(db, user)

    [doc] = await docs(db, user, "email")
    assert doc["application_id"] is None


# --- applications -----------------------------------------------------------

async def test_application_crud_keeps_document_in_sync(api, db):
    alice = await api("alice@example.com")
    bob = await api("bob@example.com")
    bob_created = await bob.client.post(
        "/api/applications/", json={"company": "Bobco", "role": "Dev"}
    )
    assert bob_created.status_code == 201

    created = await alice.client.post(
        "/api/applications/", json={"company": "Acme", "role": "Eng", "notes": "first"}
    )
    app_id = created.json()["id"]
    [doc] = await docs(db, alice.user_id, "application")
    assert doc["source_id"] == app_id and "first" in doc["body"]

    patched = await alice.client.patch(
        f"/api/applications/{app_id}", json={"notes": "recruiter said Tuesday"}
    )
    assert patched.status_code == 200
    [doc] = await docs(db, alice.user_id, "application")
    assert "recruiter said Tuesday" in doc["body"]
    assert "first" not in doc["body"]

    assert (await alice.client.delete(f"/api/applications/{app_id}")).status_code == 204
    assert await docs(db, alice.user_id) == []
    assert len(await docs(db, bob.user_id, "application")) == 1


async def test_hard_delete_removes_document(api, db):
    alice = await api()
    app_id = (
        await alice.client.post("/api/applications/", json={"company": "Acme", "role": "Eng"})
    ).json()["id"]
    await alice.client.delete(f"/api/applications/{app_id}?hard=true")
    assert await docs(db, alice.user_id) == []


async def test_embed_failure_does_not_fail_api_request(api, db, monkeypatch):
    alice = await api()
    monkeypatch.setattr(store, "get_embedder", lambda: FailingEmbedder())
    resp = await alice.client.post("/api/applications/", json={"company": "Acme", "role": "Eng"})
    assert resp.status_code == 201
    assert await docs(db, alice.user_id) == []


async def test_apply_to_listing_creates_document(api, db):
    alice = await api()
    listing = await db.fetchval(
        "INSERT INTO listings (company, role, url) VALUES ('Lco', 'Intern', 'https://x/1') "
        "RETURNING id"
    )
    resp = await alice.client.post(f"/api/listings/{listing}/apply")
    assert resp.status_code == 201
    [doc] = await docs(db, alice.user_id, "application")
    assert "Lco" in doc["body"]


# --- Gmail disconnect -------------------------------------------------------

async def test_disconnect_removes_email_docs_only_for_that_user(api, db, mail, monkeypatch):
    alice = await api("alice@example.com")
    bob = await api("bob@example.com")
    for u in (alice.user_id, bob.user_id):
        await connect(db, u, f"{u}@gmail.com")
        await add_app(db, u)
    mail(FakeGmail(stubs=[{"id": "m1", "threadId": "t1"}]))
    await sync_mailbox(db, alice.user_id)
    await sync_mailbox(db, bob.user_id)
    assert len(await docs(db, alice.user_id, "email")) == 1

    async def no_google(*a, **k):
        return None

    monkeypatch.setattr("src.email_pipeline.accounts.google_oauth.revoke_token", no_google)
    monkeypatch.setattr(
        "src.email_pipeline.accounts.GmailService.stop_watch", no_google, raising=False
    )
    assert (await alice.client.delete("/api/gmail")).status_code == 204

    assert await docs(db, alice.user_id, "email") == []
    assert len(await docs(db, alice.user_id, "application")) == 1
    assert len(await docs(db, bob.user_id, "email")) == 1


# --- backfill ---------------------------------------------------------------

async def test_backfill_is_idempotent_and_user_scoped(db):
    alice = await make_user(db)
    bob = await make_user(db, "bob@example.com")
    await add_app(db, alice, company="One")
    await add_app(db, alice, company="Two")
    gone = await add_app(db, alice, company="Gone")
    await db.execute("UPDATE applications SET deleted_at = NOW() WHERE id = $1", gone["id"])
    await add_app(db, bob, company="Bobco")

    assert await backfill_user(db, alice) == (2, 0)
    first = {r["source_id"]: r["id"] for r in await docs(db, alice)}
    chunk_ids = {r["id"] for r in await db.fetch("SELECT id FROM rag_chunks")}
    assert await backfill_user(db, alice) == (2, 0)
    assert {r["source_id"]: r["id"] for r in await docs(db, alice)} == first
    # Same chunk rows: nothing was deleted and re-embedded.
    assert {r["id"] for r in await db.fetch("SELECT id FROM rag_chunks")} == chunk_ids
    assert len(first) == 2
    assert await docs(db, bob) == []
    total = await db.fetchval("SELECT count(*) FROM rag_chunks WHERE user_id = $1", alice)
    assert total == 2
