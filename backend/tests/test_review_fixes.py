"""Review fixes for ingestion hooks and the ask endpoint (phases 3 and 6)."""

from __future__ import annotations

import json

import pytest
from src.assistant import agent
from src.main import app
from src.rag import sync
from src.rag.sync import index_email

from tests.conftest import make_user
from tests.test_assistant_api import (
    FakeLLM,
    _env,  # noqa: F401  (autouse fixture)
    add_app,
    ask,
    call,
    reply,
    use,
)
from tests.test_processing import REJECTION, event
from tests.test_rag_hooks import connect, docs

pytestmark = pytest.mark.asyncio


# --- Gmail disconnect vs in-flight indexing ---------------------------------

async def _index(db, user, message_id="m1"):
    await db.execute(
        "INSERT INTO processed_emails (user_id, message_id, outcome) "
        "VALUES ($1, $2, 'updated')",
        user, message_id,
    )
    return await index_email(
        db, user, message_id=message_id, thread_id="t", subject="Re: offer",
        body="We are pleased to offer you the role.", sender="hr@x.com",
        event=event(REJECTION), application_id=None,
    )


async def test_index_email_indexes_while_account_active(db):
    user = await make_user(db)
    await connect(db, user)
    assert await _index(db, user) is True
    assert len(await docs(db, user, "email")) == 1
    assert await db.fetchval("SELECT rag_status FROM processed_emails") == "indexed"


async def test_index_email_skips_after_disconnect(db):
    user = await make_user(db)
    other = await make_user(db, "bob@example.com")
    await connect(db, user)
    await connect(db, other, "b@gmail.com")
    await db.execute("DELETE FROM gmail_accounts WHERE user_id = $1", user)

    assert await _index(db, user) is False

    assert await docs(db, user, "email") == []
    assert await db.fetchval(
        "SELECT rag_status FROM processed_emails WHERE user_id = $1", user
    ) is None
    # Another user's active account is not affected.
    assert await _index(db, other, "m2") is True
    assert len(await docs(db, other, "email")) == 1


async def test_index_email_removes_write_if_disconnected_mid_flight(db, monkeypatch):
    user = await make_user(db)
    await connect(db, user)
    real = sync.upsert_document

    async def upsert_then_disconnect(*a, **k):
        result = await real(*a, **k)
        await db.execute("DELETE FROM gmail_accounts WHERE user_id = $1", user)
        return result

    monkeypatch.setattr(sync, "upsert_document", upsert_then_disconnect)
    assert await _index(db, user) is False
    assert await docs(db, user, "email") == []


# --- agent loop --------------------------------------------------------------

async def test_budget_exhaustion_forces_final_answer(api, db, monkeypatch):
    monkeypatch.setattr(agent, "MAX_TOTAL_TOOL_CHARS", 10)
    s = await api()
    llm = use(FakeLLM([
        reply(calls=[call("get_stats", {}, "a")]),
        reply("Answer from what I have."),
    ]))
    r = await ask(s)
    assert r.status_code == 200
    assert r.json()["answer"] == "Answer from what I have."
    assert [q["tool_choice"] for q in llm.requests] == ["auto", "none"]


async def test_extra_tool_calls_per_step_get_error_messages(api, db):
    s = await api()
    n = agent.MAX_TOOL_CALLS_PER_STEP
    calls = [call("get_stats", {}, f"c{i}") for i in range(n + 2)]
    llm = use(FakeLLM([reply(calls=calls), reply("ok")]))
    r = await ask(s)
    assert r.status_code == 200
    assert r.json()["tool_calls"] == n
    msgs = [m for m in llm.requests[1]["messages"] if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in msgs] == [c.id for c in calls]
    skipped = [json.loads(m["content"]) for m in msgs[n:]]
    assert len(skipped) == 2 and all("error" in x for x in skipped)
    assert "error" not in json.loads(msgs[0]["content"])


async def test_large_find_applications_result_is_not_cited(api, db):
    s = await api()
    for i in range(agent.MAX_CITED_APPLICATIONS + 1):
        await add_app(db, s.user_id, f"Co{i}")
    use(FakeLLM([reply(calls=[call("find_applications", {})]), reply("Many.")]))
    r = await ask(s)
    assert r.status_code == 200
    assert r.json()["citations"] == []


async def test_small_find_applications_result_is_cited(api, db):
    s = await api()
    other = await api("bob@example.com")
    await add_app(db, other.user_id, "BobCo")
    for i in range(agent.MAX_CITED_APPLICATIONS):
        await add_app(db, s.user_id, f"Co{i}")
    use(FakeLLM([reply(calls=[call("find_applications", {})]), reply("Few.")]))
    r = await ask(s)
    assert len(r.json()["citations"]) == agent.MAX_CITED_APPLICATIONS
    assert "BobCo" not in r.text


async def test_structured_tool_db_error_becomes_tool_error(api, db, monkeypatch):
    async def boom(*a, **k):
        raise RuntimeError("secret db detail")

    monkeypatch.setattr(agent, "run_tool", boom)
    s = await api()
    llm = use(FakeLLM([reply(calls=[call("get_stats", {})]), reply("Sorry.")]))
    r = await ask(s)
    assert r.status_code == 200
    assert r.json()["answer"] == "Sorry."
    [msg] = llm.tool_messages()
    assert json.loads(msg) == {"error": "tool_failed"}
    assert "secret" not in msg


async def test_llm_client_is_cached(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "k")
    agent._build_client.cache_clear()
    app.dependency_overrides.pop(agent.get_llm_client, None)
    try:
        assert agent.get_llm_client() is agent.get_llm_client()
    finally:
        agent._build_client.cache_clear()


# --- /api/gmail/test --------------------------------------------------------

async def test_gmail_test_apply_syncs_application_document(api, db, monkeypatch):
    s = await api()
    other = await api("bob@example.com")
    app_id = await add_app(db, s.user_id, "Stripe", "Backend Engineer", "APPLIED")

    async def classify(subject, body, sender):
        return event(REJECTION, company="Stripe", role="Backend Engineer")

    monkeypatch.setattr("src.api.routes.gmail.extract_application_event", classify)
    r = await s.client.post(
        "/api/gmail/test",
        json={"raw_text": "We regret", "subject": "Update", "dry_run": False},
    )
    assert r.status_code == 200, r.text
    assert r.json()["outcome"] == "updated"
    [doc] = await docs(db, s.user_id, "application")
    assert doc["source_id"] == str(app_id)
    assert "REJECTED" in doc["body"]
    assert await docs(db, other.user_id) == []
