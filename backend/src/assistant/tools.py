"""Read-only structured tools the assistant may call.

Security model: ``user_id`` comes from the authenticated session and is passed
by the caller of ``run_tool``. It is never part of a tool's JSON schema or
argument model, so the model cannot ask for another user's data. Every query
filters on ``user_id`` in SQL, and an application the user does not own is
reported as "not found", exactly like a random id, so existence is not leaked.
"""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID

from asyncpg import Connection
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from src.api.routes.applications import compute_stats
from src.core.state_machine import ApplicationStatus

MAX_LIMIT = 50


# ---------------------------------------------------------------------------
# Argument models (validate model-supplied arguments)
# ---------------------------------------------------------------------------

class FindApplicationsArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    company: str | None = Field(
        default=None, max_length=255,
        description="Case-insensitive substring of the company name.",
    )
    role: str | None = Field(
        default=None, max_length=255,
        description="Case-insensitive substring of the job title.",
    )
    status: ApplicationStatus | None = Field(
        default=None, description="Only applications currently in this status."
    )
    limit: int = Field(default=20, ge=1, le=MAX_LIMIT, description="Maximum rows to return.")


class GetApplicationTimelineArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    application_id: UUID = Field(description="The application's id, from find_applications.")


class GetStatsArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _escape_like(value: str) -> str:
    """Escape LIKE metacharacters so user text is matched literally."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


def _summary(row: Any) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "company": row["company"],
        "role": row["role"],
        "location": row["location"],
        "status": row["status"],
        "url": row["url"],
        "created_at": _iso(row["created_at"]),
        "updated_at": _iso(row["updated_at"]),
    }


def _not_found() -> dict[str, Any]:
    return {"error": "not_found", "message": "Application not found."}


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

async def find_applications(
    conn: Connection,
    user_id: UUID,
    company: str | None = None,
    role: str | None = None,
    status: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """List the user's applications matching company/role/status.

    Returns every match up to ``limit`` (newest first) rather than guessing,
    so the model can ask the user which of several similar rows they meant.
    """
    status_value = ApplicationStatus(status).value if status is not None else None
    limit = max(1, min(int(limit), MAX_LIMIT))
    rows = await conn.fetch(
        r"""
        SELECT id, company, role, location, status, url, created_at, updated_at
        FROM applications
        WHERE user_id = $1
          AND deleted_at IS NULL
          AND ($2::text IS NULL OR company ILIKE '%' || $2 || '%' ESCAPE '\')
          AND ($3::text IS NULL OR role ILIKE '%' || $3 || '%' ESCAPE '\')
          AND ($4::text IS NULL OR status::text = $4)
        ORDER BY updated_at DESC, id
        LIMIT $5
        """,
        user_id,
        _escape_like(company) if company else None,
        _escape_like(role) if role else None,
        status_value,
        limit,
    )
    applications = [_summary(r) for r in rows]
    return {"count": len(applications), "applications": applications}


async def get_application_timeline(
    conn: Connection, user_id: UUID, application_id: UUID
) -> dict[str, Any]:
    """Return one application plus the email events recorded against it."""
    app = await conn.fetchrow(
        """
        SELECT id, company, role, location, status, url, created_at, updated_at
        FROM applications
        WHERE id = $1 AND user_id = $2 AND deleted_at IS NULL
        """,
        application_id,
        user_id,
    )
    if app is None:
        return _not_found()
    events = await conn.fetch(
        """
        SELECT event_type, subject, company, outcome, processed_at
        FROM processed_emails
        WHERE application_id = $1 AND user_id = $2
        ORDER BY processed_at ASC
        """,
        application_id,
        user_id,
    )
    return {
        "application": _summary(app),
        "events": [
            {
                "event_type": e["event_type"],
                "subject": e["subject"],
                "company": e["company"],
                "outcome": e["outcome"],
                "processed_at": _iso(e["processed_at"]),
            }
            for e in events
        ],
    }


async def get_stats(conn: Connection, user_id: UUID) -> dict[str, Any]:
    """Totals identical to /api/applications/stats/summary."""
    return await compute_stats(conn, user_id)


# ---------------------------------------------------------------------------
# Function-calling schemas and dispatcher
# ---------------------------------------------------------------------------

def _schema(name: str, description: str, model: type[BaseModel]) -> dict[str, Any]:
    params = model.model_json_schema()
    params.pop("title", None)
    for prop in params.get("properties", {}).values():
        prop.pop("title", None)
    params["additionalProperties"] = False
    return {
        "type": "function",
        "function": {"name": name, "description": description, "parameters": params},
    }


TOOL_SCHEMAS: list[dict[str, Any]] = [
    _schema(
        "find_applications",
        "Search the user's job applications by company, role and/or status. "
        "Returns all matches (newest first) so you can disambiguate.",
        FindApplicationsArgs,
    ),
    _schema(
        "get_application_timeline",
        "Get one application and the chronological list of email events "
        "(confirmations, interviews, rejections) recorded for it.",
        GetApplicationTimelineArgs,
    ),
    _schema(
        "get_stats",
        "Get the user's application totals: overall, per status, interviews, offers, rejections.",
        GetStatsArgs,
    ),
]

_ARG_MODELS: dict[str, type[BaseModel]] = {
    "find_applications": FindApplicationsArgs,
    "get_application_timeline": GetApplicationTimelineArgs,
    "get_stats": GetStatsArgs,
}


async def run_tool(
    conn: Connection, user_id: UUID, name: str, raw_args: str | dict | None
) -> dict[str, Any]:
    """Validate model-supplied arguments and run the named tool.

    Never raises for bad model output: unknown tools and invalid arguments
    come back as ``{"error": ...}`` so the loop can feed that to the model.
    """
    model = _ARG_MODELS.get(name)
    if model is None:
        return {"error": f"Unknown tool: {name!r}"}
    try:
        if raw_args is None or (isinstance(raw_args, str) and not raw_args.strip()):
            data: Any = {}
        elif isinstance(raw_args, str):
            data = json.loads(raw_args)
        else:
            data = raw_args
        if not isinstance(data, dict):
            return {"error": "Invalid arguments: expected a JSON object."}
        args = model.model_validate(data)
    except json.JSONDecodeError:
        return {"error": "Invalid arguments: not valid JSON."}
    except ValidationError as exc:
        details = "; ".join(
            f"{'.'.join(str(p) for p in e['loc']) or 'arguments'}: {e['msg']}"
            for e in exc.errors()
        )
        return {"error": f"Invalid arguments: {details}"}

    if name == "find_applications":
        return await find_applications(
            conn, user_id, args.company, args.role,
            args.status.value if args.status else None, args.limit,
        )
    if name == "get_application_timeline":
        return await get_application_timeline(conn, user_id, args.application_id)
    return await get_stats(conn, user_id)
