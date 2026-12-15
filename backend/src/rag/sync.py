"""
Keeping the RAG index in step with applications and processed emails.

Indexing is a side effect, never the point of a request: ``safe_*`` helpers
swallow and log failures so a down embedding provider cannot fail an API call
or a Gmail webhook. Logs carry ids and exception types only, never email text
or notes, which are the user's private data.
"""

from __future__ import annotations

import logging
from typing import Any
from uuid import UUID

from asyncpg import Connection

from src.rag.chunking import clean_email_body
from src.rag.embeddings import Embedder
from src.rag.store import delete_document, upsert_document

logger = logging.getLogger(__name__)


def application_summary(row: Any) -> str:
    """Short readable text for an application row, for embedding."""
    lines = [f"Application to {row['company']} for {row['role']}."]
    for label, key in (
        ("Location", "location"),
        ("Status", "status"),
        ("URL", "url"),
        ("Date posted", "date_posted"),
        ("Source", "source"),
    ):
        if row[key]:
            lines.append(f"{label}: {row[key]}")
    if row["notes"]:
        lines.append(f"Notes: {row['notes']}")
    return "\n".join(lines)


async def sync_application_document(
    conn: Connection,
    user_id: UUID,
    application_id: UUID,
    embedder: Embedder | None = None,
) -> bool:
    """Upsert the application's document, or delete it if the row is gone.

    Returns True if a document exists afterwards. Raises on embedding errors.
    """
    row = await conn.fetchrow(
        "SELECT * FROM applications "
        "WHERE id = $1 AND user_id = $2 AND deleted_at IS NULL",
        application_id,
        user_id,
    )
    if row is None:
        await delete_document(conn, user_id, "application", str(application_id))
        return False
    await upsert_document(
        conn,
        user_id,
        source_type="application",
        source_id=str(application_id),
        title=f"{row['company']} - {row['role']}",
        body=application_summary(row),
        application_id=application_id,
        metadata={"company": row["company"], "status": row["status"]},
        embedder=embedder,
    )
    return True


async def safe_sync_application(
    conn: Connection, user_id: UUID, application_id: UUID
) -> None:
    try:
        await sync_application_document(conn, user_id, application_id)
    except Exception as exc:
        logger.warning(
            "RAG sync failed for application %s: %s", application_id, type(exc).__name__
        )


_ACTIVE_ACCOUNT_SQL = (
    "SELECT 1 FROM gmail_accounts WHERE user_id = $1 AND status = 'active'"
)


async def _account_active(conn: Connection, user_id: UUID, *, lock: bool) -> bool:
    sql = _ACTIVE_ACCOUNT_SQL + (" FOR SHARE" if lock else "")
    return bool(await conn.fetchval(sql, user_id))


async def index_email(
    conn: Connection,
    user_id: UUID,
    *,
    message_id: str,
    thread_id: str | None,
    subject: str,
    body: str,
    sender: str,
    event: Any,
    application_id: UUID | None,
    embedder: Embedder | None = None,
) -> bool:
    """Index one processed email and record the result in ``rag_status``.

    Skips (and clears ``rag_status``) if the Gmail account is no longer
    active, so a disconnect cannot be undone by an in-flight sync or scan.

    Never raises. The body is not stored anywhere else, so on failure the
    email is only marked 'failed'. ``processed_emails`` dedupes later scans, so
    a rescan does not re-index it; that needs a future re-embed pass.
    """
    status: str | None = "failed"
    try:
        if not await _account_active(conn, user_id, lock=False):
            # Disconnected while this email was in flight: index nothing.
            status = None
            raise _AccountGone
        await upsert_document(
            conn,
            user_id,
            source_type="email",
            source_id=message_id,
            title=subject,
            body=clean_email_body(body) or body,
            application_id=application_id,
            metadata={
                "sender": sender,
                "thread_id": thread_id,
                "event_type": event.event_type.value,
                "company": event.company,
            },
            embedder=embedder,
        )
        status = "indexed"
        # Disconnect removes the account row first and then the email
        # documents. Re-checking after the write, under FOR SHARE (which
        # blocks the account DELETE until we commit), means either we see the
        # account gone and remove our own write, or the DELETE comes after us
        # and the disconnect's document cleanup sweeps this document.
        async with conn.transaction():
            if not await _account_active(conn, user_id, lock=True):
                await delete_document(conn, user_id, "email", message_id)
                status = None
    except _AccountGone:
        pass
    except Exception as exc:
        logger.warning(
            "RAG indexing failed for email %s: %s", message_id, type(exc).__name__
        )
    try:
        await conn.execute(
            "UPDATE processed_emails SET rag_status = $3 "
            "WHERE user_id = $1 AND message_id = $2",
            user_id,
            message_id,
            status,
        )
    except Exception as exc:
        logger.warning(
            "Could not record rag_status for %s: %s", message_id, type(exc).__name__
        )
    return status == "indexed"


class _AccountGone(Exception):
    """Internal control flow: the Gmail account was disconnected."""
