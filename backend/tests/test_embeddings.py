"""Tests for the embedding providers. No network: the OpenAI client is mocked."""

from __future__ import annotations

import math
from unittest.mock import AsyncMock, MagicMock

import httpx
import openai
import pytest
from src.core.config import get_settings
from src.rag.embeddings import (
    EmbeddingError,
    HashingEmbedder,
    OpenAICompatibleEmbedder,
    get_embedder,
)

DIM = 8


def _cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


def _response(n: int, dim: int = DIM) -> MagicMock:
    resp = MagicMock()
    resp.data = []
    for i in range(n):
        item = MagicMock()
        item.index = i
        item.embedding = [0.1] * dim
        resp.data.append(item)
    return resp


def _create_from_input(dim: int = DIM):
    async def create(*, model, input, **kwargs):
        return _response(len(input), dim)

    return create


def _client(create) -> MagicMock:
    client = MagicMock()
    client.embeddings.create = create
    return client


def _status_error(cls, code: int):
    req = httpx.Request("POST", "http://x/embeddings")
    return cls("boom", response=httpx.Response(code, request=req), body=None)


async def _no_sleep(_: float) -> None:
    return None


def _openai_embedder(client, **kw) -> OpenAICompatibleEmbedder:
    kw.setdefault("sleep", _no_sleep)
    return OpenAICompatibleEmbedder(
        client=client, model="m", dim=DIM, batch_size=64, **kw
    )


# ── OpenAI-compatible ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_openai_dimension_and_count():
    emb = _openai_embedder(_client(_create_from_input()))
    out = await emb.embed(["a", "b", "c"])
    assert emb.dim == DIM
    assert len(out) == 3 and all(len(v) == DIM for v in out)


@pytest.mark.asyncio
async def test_batching_130_texts_makes_3_calls():
    create = AsyncMock(side_effect=_create_from_input())
    emb = _openai_embedder(_client(create))
    out = await emb.embed([f"t{i}" for i in range(130)])
    assert len(out) == 130
    assert create.await_count == 3
    sizes = [len(c.kwargs["input"]) for c in create.await_args_list]
    assert sizes == [64, 64, 2]


@pytest.mark.asyncio
async def test_empty_input_makes_no_calls():
    create = AsyncMock()
    assert await _openai_embedder(_client(create)).embed([]) == []
    create.assert_not_awaited()


@pytest.mark.asyncio
async def test_retry_on_429_then_success():
    create = AsyncMock(
        side_effect=[_status_error(openai.RateLimitError, 429), _response(1)]
    )
    sleeps: list[float] = []

    async def sleep(d: float) -> None:
        sleeps.append(d)

    out = await _openai_embedder(_client(create), sleep=sleep).embed(["x"])
    assert len(out) == 1
    assert create.await_count == 2
    assert len(sleeps) == 1


@pytest.mark.asyncio
async def test_retry_on_5xx_and_connection_error():
    create = AsyncMock(
        side_effect=[
            _status_error(openai.InternalServerError, 503),
            openai.APIConnectionError(request=httpx.Request("POST", "http://x")),
            _response(1),
        ]
    )
    out = await _openai_embedder(_client(create)).embed(["x"])
    assert len(out) == 1
    assert create.await_count == 3


@pytest.mark.asyncio
async def test_gives_up_after_max_attempts():
    create = AsyncMock(side_effect=_status_error(openai.RateLimitError, 429))
    emb = _openai_embedder(_client(create), max_attempts=4)
    with pytest.raises(openai.RateLimitError):
        await emb.embed(["x"])
    assert create.await_count == 4


@pytest.mark.asyncio
async def test_no_retry_on_client_error():
    create = AsyncMock(side_effect=_status_error(openai.BadRequestError, 400))
    with pytest.raises(openai.BadRequestError):
        await _openai_embedder(_client(create)).embed(["x"])
    assert create.await_count == 1


@pytest.mark.asyncio
async def test_wrong_length_vector_raises():
    emb = _openai_embedder(_client(_create_from_input(dim=DIM + 1)))
    with pytest.raises(EmbeddingError):
        await emb.embed(["x"])


@pytest.mark.asyncio
async def test_dimensions_param_only_when_enabled():
    create = AsyncMock(side_effect=_create_from_input())
    await _openai_embedder(_client(create), send_dimensions=False).embed(["x"])
    assert "dimensions" not in create.await_args.kwargs
    create2 = AsyncMock(side_effect=_create_from_input())
    await _openai_embedder(_client(create2), send_dimensions=True).embed(["x"])
    assert create2.await_args.kwargs["dimensions"] == DIM


# ── Hashing ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_hashing_dimension_and_normalised():
    out = await HashingEmbedder(dim=128).embed(["Interview with Stripe", "x y z"])
    for v in out:
        assert len(v) == 128
        assert math.isclose(math.sqrt(sum(x * x for x in v)), 1.0, rel_tol=1e-9)


def test_hashing_default_dim_matches_settings():
    assert HashingEmbedder().dim == get_settings().EMBEDDING_DIM


@pytest.mark.asyncio
async def test_hashing_deterministic_across_calls_and_instances():
    text = "Your onsite interview is scheduled for Tuesday"
    a = await HashingEmbedder(dim=64).embed([text])
    b = await HashingEmbedder(dim=64).embed([text])
    c = await HashingEmbedder(dim=64).embed([text])
    assert a == b == c


@pytest.mark.asyncio
async def test_hashing_case_and_punctuation_insensitive():
    a, b = await HashingEmbedder(dim=64).embed(["Hello, World!", "hello world"])
    assert a == b


@pytest.mark.asyncio
async def test_hashing_empty_text_is_zero_vector():
    out = await HashingEmbedder(dim=16).embed(["", "   ", "!!!"])
    assert all(v == [0.0] * 16 for v in out)


@pytest.mark.asyncio
async def test_hashing_shared_words_more_similar_than_unrelated():
    q, related, unrelated = await HashingEmbedder(dim=768).embed(
        [
            "stripe backend engineer interview schedule",
            "your stripe interview schedule for the backend role",
            "quarterly newsletter about gardening tomatoes",
        ]
    )
    assert _cosine(q, related) > _cosine(q, unrelated)


# ── Factory ──────────────────────────────────────────────────────────


def test_get_embedder_selects_provider(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "hashing")
    assert isinstance(get_embedder(), HashingEmbedder)
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "openai")
    assert isinstance(get_embedder(), OpenAICompatibleEmbedder)


def test_client_built_with_timeout_and_no_sdk_retries(monkeypatch):
    captured = {}

    class FakeOpenAI:
        def __init__(self, **kw):
            captured.update(kw)

    monkeypatch.setattr("src.rag.embeddings.AsyncOpenAI", FakeOpenAI)
    OpenAICompatibleEmbedder(model="m", dim=DIM)._get_client()
    assert captured["max_retries"] == 0
    assert captured["timeout"] == get_settings().EMBEDDING_TIMEOUT_SECONDS


@pytest.mark.asyncio
async def test_total_deadline_on_hanging_provider(monkeypatch):
    import asyncio

    from src.rag.embeddings import EmbeddingError

    monkeypatch.setattr(get_settings(), "EMBEDDING_TOTAL_TIMEOUT_SECONDS", 0.05)

    async def hang(**kw):
        await asyncio.sleep(10)

    with pytest.raises(EmbeddingError, match="deadline"):
        await _openai_embedder(_client(hang)).embed(["x"])
