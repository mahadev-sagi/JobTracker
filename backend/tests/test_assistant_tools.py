"""Tests for the assistant's read-only tools (real Postgres)."""

from __future__ import annotations

import json
from uuid import uuid4

import pytest
from src.assistant import tools
from src.assistant.tools import (
    TOOL_SCHEMAS,
    find_applications,
    get_application_timeline,
    get_stats,
    run_tool,
)

from tests.conftest import make_user

pytestmark = pytest.mark.asyncio


async def add_app(db, user_id, company, role="Engineer", status="APPLIED", deleted=False):
    return await db.fetchval(
        """
        INSERT INTO applications (user_id, company, role, status, deleted_at)
        VALUES ($1, $2, $3, $4, CASE WHEN $5 THEN NOW() END)
        RETURNING id
        """,
        user_id, company, role, status, deleted,
    )


async def add_event(db, user_id, app_id, msg, event_type="interview", subject="Hi"):
    await db.execute(
        """
        INSERT INTO processed_emails
            (user_id, message_id, outcome, application_id, event_type, company, subject)
        VALUES ($1, $2, 'updated', $3, $4, 'Acme', $5)
        """,
        user_id, msg, app_id, event_type, subject,
    )


async def test_find_only_returns_callers_rows(db):
    alice = await make_user(db, "alice@example.com")
    bob = await make_user(db, "bob@example.com")
    a = await add_app(db, alice, "Acme")
    await add_app(db, bob, "Acme")

    result = await find_applications(db, alice, company="acme")
    assert [r["id"] for r in result["applications"]] == [str(a)]
    assert result["count"] == 1
    json.dumps(result)


async def test_find_filters_status_and_orders_by_updated(db):
    u = await make_user(db)
    old = await add_app(db, u, "Acme", "Old", "APPLIED")
    new = await add_app(db, u, "Acme Two", "New", "APPLIED")
    await add_app(db, u, "Acme", "Rej", "REJECTED")
    # A trigger resets updated_at on UPDATE, so touch `new` last to make it newest.
    await db.execute("UPDATE applications SET notes = 'x' WHERE id = $1", new)

    result = await find_applications(db, u, company="acme", status="APPLIED")
    assert [r["id"] for r in result["applications"]] == [str(new), str(old)]
    assert set(result["applications"][0]) == {
        "id", "company", "role", "location", "status", "url", "created_at", "updated_at",
    }
    limited = await find_applications(db, u, limit=1)
    assert limited["count"] == 1


async def test_find_excludes_soft_deleted(db):
    u = await make_user(db)
    await add_app(db, u, "Gone", deleted=True)
    kept = await add_app(db, u, "Gone Too")
    result = await find_applications(db, u, company="gone")
    assert [r["id"] for r in result["applications"]] == [str(kept)]


async def test_find_treats_wildcards_literally(db):
    u = await make_user(db)
    await add_app(db, u, "Acme")
    pct = await add_app(db, u, "100% Co")
    under = await add_app(db, u, "a_b Inc")
    await add_app(db, u, "axb Inc")
    back = await add_app(db, u, "x\\y Ltd")

    assert [r["id"] for r in (await find_applications(db, u, company="%"))["applications"]] == [str(pct)]
    assert [r["id"] for r in (await find_applications(db, u, company="a_b"))["applications"]] == [str(under)]
    assert [r["id"] for r in (await find_applications(db, u, company="\\"))["applications"]] == [str(back)]
    assert (await find_applications(db, u, role="%%"))["count"] == 0


async def test_timeline_returns_events_in_order_scoped_to_user(db):
    alice = await make_user(db, "alice@example.com")
    bob = await make_user(db, "bob@example.com")
    app_id = await add_app(db, alice, "Acme")
    await add_event(db, alice, app_id, "m2", "interview", "Interview")
    await add_event(db, alice, app_id, "m1", "confirmation", "Applied")
    await db.execute("UPDATE processed_emails SET processed_at = NOW() - interval '1 day' WHERE message_id = 'm1'")
    # A stray event for the same application id but another user must not show.
    await add_event(db, bob, app_id, "m3", "rejection", "Leaked")

    result = await get_application_timeline(db, alice, app_id)
    assert result["application"]["id"] == str(app_id)
    assert [e["subject"] for e in result["events"]] == ["Applied", "Interview"]
    assert set(result["events"][0]) == {"event_type", "subject", "company", "outcome", "processed_at"}
    json.dumps(result)


async def test_timeline_not_found_is_indistinguishable(db):
    alice = await make_user(db, "alice@example.com")
    bob = await make_user(db, "bob@example.com")
    bobs = await add_app(db, bob, "Acme")
    deleted = await add_app(db, alice, "Gone", deleted=True)

    foreign = await get_application_timeline(db, alice, bobs)
    missing = await get_application_timeline(db, alice, uuid4())
    assert foreign == missing
    assert foreign["error"] == "not_found"
    assert await get_application_timeline(db, alice, deleted) == missing


async def test_stats_match_endpoint_and_are_scoped(db, api):
    session = await api("alice@example.com")
    bob = await make_user(db, "bob@example.com")
    for status in ("APPLIED", "OA_RECEIVED", "INTERVIEWED", "OFFERED", "REJECTED"):
        await add_app(db, session.user_id, f"Co {status}", status=status)
    await add_app(db, session.user_id, "Deleted", deleted=True)
    await add_app(db, bob, "Bobs")

    response = await session.client.get("/api/applications/stats/summary")
    assert response.status_code == 200
    stats = await get_stats(db, session.user_id)
    assert stats == response.json()
    assert stats["total"] == 5


async def test_schemas_are_valid_and_match_arg_models():
    assert [s["function"]["name"] for s in TOOL_SCHEMAS] == [
        "find_applications", "get_application_timeline", "get_stats",
    ]
    for schema in TOOL_SCHEMAS:
        assert schema["type"] == "function"
        fn = schema["function"]
        assert fn["description"]
        params = json.loads(json.dumps(fn["parameters"]))
        assert params["type"] == "object"
        assert "user_id" not in params.get("properties", {})
        model = tools._ARG_MODELS[fn["name"]]
        model_schema = model.model_json_schema()
        assert set(params.get("properties", {})) == set(model_schema.get("properties", {}))
        assert params.get("required", []) == model_schema.get("required", [])
        assert params["additionalProperties"] is False
    # Every tool in the dispatcher has a schema and vice versa.
    assert set(tools._ARG_MODELS) == {s["function"]["name"] for s in TOOL_SCHEMAS}


async def test_run_tool_dispatch_and_validation(db):
    u = await make_user(db)
    app_id = await add_app(db, u, "Acme")

    ok = await run_tool(db, u, "find_applications", '{"company": "acme"}')
    assert ok["count"] == 1
    assert (await run_tool(db, u, "find_applications", {"company": "acme"}))["count"] == 1
    assert (await run_tool(db, u, "get_stats", ""))["total"] == 1
    tl = await run_tool(db, u, "get_application_timeline", {"application_id": str(app_id)})
    assert tl["application"]["id"] == str(app_id)

    assert "Unknown tool" in (await run_tool(db, u, "drop_tables", "{}"))["error"]
    assert "error" in await run_tool(db, u, "find_applications", "{not json")
    assert "error" in await run_tool(db, u, "find_applications", "[1]")
    assert "error" in await run_tool(db, u, "find_applications", {"status": "BOGUS"})
    assert "error" in await run_tool(db, u, "get_application_timeline", {"application_id": "nope"})
    assert "error" in await run_tool(db, u, "get_application_timeline", {})
    # The model cannot smuggle in a user_id.
    assert "error" in await run_tool(db, u, "get_stats", {"user_id": str(uuid4())})
    assert "error" in await run_tool(db, u, "find_applications", {"limit": 10_000})
