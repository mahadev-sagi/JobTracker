"""Migration checks that need a real database."""

import pytest

pytestmark = pytest.mark.asyncio


async def test_vector_extension_installed(db):
    version = await db.fetchval("SELECT extversion FROM pg_extension WHERE extname = 'vector'")
    assert version


async def test_vector_cast_works(db):
    assert await db.fetchval("SELECT '[1,2,3]'::vector::text") == "[1,2,3]"
    assert await db.fetchval("SELECT '[1,2,3]'::vector <-> '[1,2,3]'::vector") == 0
