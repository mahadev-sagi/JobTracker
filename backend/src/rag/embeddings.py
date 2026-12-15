"""
Embedding providers for retrieval.

Two implementations sit behind one small ``Embedder`` protocol so callers
never care which is active. The OpenAI-compatible one talks to the same
endpoint as the LLM; the hashing one is offline and deterministic, which keeps
tests and evals free of network calls and of flaky similarity scores.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import re
from collections.abc import Awaitable, Callable
from typing import Protocol

import openai
from openai import AsyncOpenAI

from src.core.config import get_settings

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 4
BASE_BACKOFF_SECONDS = 1.0

_WORD_RE = re.compile(r"[a-z0-9]+")


class EmbeddingError(RuntimeError):
    """Raised when the provider returns something unusable."""


class Embedder(Protocol):
    """Turns texts into fixed-width vectors, one per input, in input order."""

    @property
    def dim(self) -> int: ...

    async def embed(self, texts: list[str]) -> list[list[float]]: ...


def _is_retryable(exc: Exception) -> bool:
    """429, 5xx and transport failures are transient; other 4xx are our bug."""
    if isinstance(exc, (openai.RateLimitError, openai.APIConnectionError)):
        return True
    return isinstance(exc, openai.APIStatusError) and exc.status_code >= 500


class OpenAICompatibleEmbedder:
    """Embeds via an OpenAI-compatible ``/embeddings`` endpoint."""

    def __init__(
        self,
        *,
        client: AsyncOpenAI | None = None,
        model: str | None = None,
        dim: int | None = None,
        batch_size: int | None = None,
        send_dimensions: bool | None = None,
        max_attempts: int = MAX_ATTEMPTS,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        settings = get_settings()
        self._client = client
        self._model = model or settings.EMBEDDING_MODEL
        self._dim = dim or settings.EMBEDDING_DIM
        self._batch_size = max(1, batch_size or settings.EMBEDDING_BATCH_SIZE)
        self._send_dimensions = (
            settings.EMBEDDING_SEND_DIMENSIONS
            if send_dimensions is None
            else send_dimensions
        )
        self._max_attempts = max_attempts
        self._sleep = sleep

    @property
    def dim(self) -> int:
        return self._dim

    def _get_client(self) -> AsyncOpenAI:
        # Built lazily so constructing the embedder never needs credentials.
        if self._client is None:
            settings = get_settings()
            self._client = AsyncOpenAI(
                api_key=settings.llm_api_key,
                base_url=settings.llm_base_url,
                timeout=settings.EMBEDDING_TIMEOUT_SECONDS,
                max_retries=0,  # our loop in _embed_batch is the only retry layer
            )
        return self._client

    async def embed(self, texts: list[str]) -> list[list[float]]:
        try:
            return await asyncio.wait_for(
                self._embed_all(texts),
                timeout=get_settings().EMBEDDING_TOTAL_TIMEOUT_SECONDS,
            )
        except TimeoutError as exc:
            raise EmbeddingError("Embedding call exceeded its total deadline") from exc

    async def _embed_all(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for start in range(0, len(texts), self._batch_size):
            batch = texts[start : start + self._batch_size]
            vectors.extend(await self._embed_batch(batch))
        return vectors

    async def _embed_batch(self, batch: list[str]) -> list[list[float]]:
        kwargs: dict = {"model": self._model, "input": batch}
        if self._send_dimensions:
            kwargs["dimensions"] = self._dim

        for attempt in range(1, self._max_attempts + 1):
            try:
                response = await self._get_client().embeddings.create(**kwargs)
                break
            except Exception as exc:
                if not _is_retryable(exc) or attempt == self._max_attempts:
                    raise
                delay = BASE_BACKOFF_SECONDS * 2 ** (attempt - 1)
                logger.warning(
                    "Embedding request failed (%s); retry %d/%d in %.1fs",
                    type(exc).__name__,
                    attempt,
                    self._max_attempts - 1,
                    delay,
                )
                await self._sleep(delay)

        # Order by index in case the provider returns items shuffled.
        items = sorted(response.data, key=lambda d: d.index)
        vectors = [list(item.embedding) for item in items]
        if len(vectors) != len(batch):
            raise EmbeddingError(
                f"Expected {len(batch)} embeddings, got {len(vectors)}"
            )
        for vec in vectors:
            if len(vec) != self._dim:
                raise EmbeddingError(
                    f"Embedding has {len(vec)} dimensions, expected {self._dim}"
                )
        return vectors


class HashingEmbedder:
    """Deterministic hashed bag-of-words embedder with no network access.

    Uses blake2b rather than ``hash()``, which is salted per process and would
    make vectors differ between runs. A second hash bit gives each token a
    sign, so unrelated collisions tend to cancel instead of adding up.
    """

    def __init__(self, dim: int | None = None, *, signed: bool = True) -> None:
        self._dim = dim or get_settings().EMBEDDING_DIM
        self._signed = signed

    @property
    def dim(self) -> int:
        return self._dim

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._embed_one(t) for t in texts]

    def _embed_one(self, text: str) -> list[float]:
        vec = [0.0] * self._dim
        for token in _WORD_RE.findall(text.lower()):
            digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
            value = int.from_bytes(digest, "big")
            sign = -1.0 if self._signed and (value & 1) else 1.0
            vec[(value >> 1) % self._dim] += sign
        norm = math.sqrt(sum(x * x for x in vec))
        if norm == 0.0:
            return vec  # empty or token-less text: zero vector, no divide
        return [x / norm for x in vec]


def get_embedder() -> Embedder:
    """Return the embedder selected by ``EMBEDDING_PROVIDER``."""
    if get_settings().EMBEDDING_PROVIDER.lower() == "hashing":
        return HashingEmbedder()
    return OpenAICompatibleEmbedder()
