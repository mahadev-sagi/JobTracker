"""Assistant endpoint: natural-language questions over the user's job search."""

from __future__ import annotations

import time
from collections import defaultdict, deque
from typing import Annotated, Any
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, StringConstraints

from src.api.dependencies import CurrentUser, get_current_user, get_db
from src.assistant.agent import UNAVAILABLE_MESSAGE, AssistantUnavailable, ask, get_llm_client
from src.core.config import get_settings

router = APIRouter(prefix="/api/assistant", tags=["assistant"])


class AskRequest(BaseModel):
    question: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)
    ]


class Citation(BaseModel):
    type: str
    id: str
    title: str


class AskResponse(BaseModel):
    answer: str
    citations: list[Citation]
    tool_calls: int


class SlidingWindowLimiter:
    """Per-user request counter over the last minute, in process memory.

    Good enough for a single-process deployment; it resets on restart and is
    not shared between workers.
    """

    def __init__(self) -> None:
        self._hits: dict[UUID, deque[float]] = defaultdict(deque)

    def allow(self, user_id: UUID, limit: int, window: float = 60.0) -> bool:
        now = time.monotonic()
        hits = self._hits[user_id]
        while hits and now - hits[0] >= window:
            hits.popleft()
        if len(hits) >= limit:
            return False
        hits.append(now)
        return True

    def reset(self) -> None:
        self._hits.clear()


limiter = SlidingWindowLimiter()


@router.post("/ask", response_model=AskResponse)
async def ask_question(
    body: AskRequest,
    user: CurrentUser = Depends(get_current_user),
    conn: asyncpg.Connection = Depends(get_db),
    client: Any = Depends(get_llm_client),
) -> AskResponse:
    if not limiter.allow(user.id, get_settings().ASSISTANT_RATE_LIMIT_PER_MINUTE):
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS, "Too many questions. Please wait a minute."
        )
    try:
        result = await ask(conn, user.id, body.question, client)
    except AssistantUnavailable:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, UNAVAILABLE_MESSAGE) from None
    return AskResponse(
        answer=result.answer, citations=result.citations, tool_calls=result.tool_calls
    )
