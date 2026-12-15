"""
Index a user's existing applications for retrieval.

    docker compose exec backend python -m scripts.rag_backfill you@gmail.com

Upserts one document per non-deleted application. Safe to re-run: unchanged
applications are not re-embedded. Emails are not backfilled; their text is not
stored, so they are indexed only as they are processed.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from uuid import UUID

import asyncpg
from src.core.config import get_settings
from src.rag.sync import sync_application_document


async def backfill_user(conn: asyncpg.Connection, user_id: UUID) -> tuple[int, int]:
    """Returns ``(indexed, failed)``."""
    ids = await conn.fetch(
        "SELECT id FROM applications WHERE user_id = $1 AND deleted_at IS NULL "
        "ORDER BY created_at",
        user_id,
    )
    indexed = failed = 0
    for row in ids:
        try:
            await sync_application_document(conn, user_id, row["id"])
            indexed += 1
        except Exception as exc:
            failed += 1
            print(f"Failed {row['id']}: {type(exc).__name__}", file=sys.stderr)
    return indexed, failed


async def run(email: str) -> int:
    conn = await asyncpg.connect(get_settings().DATABASE_URL)
    try:
        user_id = await conn.fetchval(
            "SELECT id FROM users WHERE email = $1", email.lower()
        )
        if user_id is None:
            print(f"No user {email}.", file=sys.stderr)
            return 1
        indexed, failed = await backfill_user(conn, user_id)
        print(f"Indexed {indexed} application(s) for {email}; {failed} failed.")
        return 1 if failed else 0
    finally:
        await conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("email", help="Address of the account to index")
    args = parser.parse_args()
    sys.exit(asyncio.run(run(args.email)))


if __name__ == "__main__":
    main()
