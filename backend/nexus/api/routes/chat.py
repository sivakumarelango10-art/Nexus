"""Agent chat endpoints. Reading needs the token too: conversations are the owner's own words,
unlike the dashboard's other reads. No endpoint here starts work (see nexus.chat)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from nexus.chat import ChatError, ChatService


class AskIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(max_length=20_000)  # the service enforces the real limit with a clear message
    conversation_id: int | None = Field(default=None, gt=0)
    agent: str | None = Field(default=None, max_length=24)
    repository: str | None = Field(default=None, max_length=255)
    keep_local: bool = False
    web: bool = False  # look the answer up on the web
    spoken: bool = False  # dictated: names in it may be misheard


async def _call(work: Awaitable[dict[str, Any]]) -> dict[str, Any]:
    try:
        return await work
    except ChatError as exc:
        raise HTTPException(exc.status, str(exc)) from None


def chat_router(service: ChatService, require_token: Callable[[str | None], None]) -> APIRouter:
    router = APIRouter(prefix="/api/chat")

    @router.get("/conversations")
    def conversations(limit: int = Query(default=50, ge=1, le=200),
                      x_nexus_token: str | None = Header(default=None)) -> list[dict[str, Any]]:
        require_token(x_nexus_token)
        return service.conversations(limit)

    @router.get("/conversations/{conversation_id}")
    async def conversation(conversation_id: int,
                           x_nexus_token: str | None = Header(default=None)) -> dict[str, Any]:
        require_token(x_nexus_token)
        return await _call(asyncio.to_thread(service.conversation, conversation_id))

    @router.post("/messages")
    async def ask(body: AskIn, x_nexus_token: str | None = Header(default=None)) -> dict[str, Any]:
        require_token(x_nexus_token)
        out = await _call(asyncio.to_thread(
            service.ask, body.text, conversation_id=body.conversation_id, agent=body.agent,
            repository=body.repository, keep_local=body.keep_local, spoken=body.spoken,
            use_web=body.web))
        service.launch(out["reply_id"])
        return out

    @router.post("/messages/{reply_id}/cancel")
    async def cancel(reply_id: int,
                     x_nexus_token: str | None = Header(default=None)) -> dict[str, Any]:
        require_token(x_nexus_token)
        return await _call(service.cancel(reply_id))

    @router.post("/conversations/{conversation_id}/delete")
    async def delete(conversation_id: int,
                     x_nexus_token: str | None = Header(default=None)) -> dict[str, Any]:
        require_token(x_nexus_token)
        return await _call(service.delete(conversation_id))

    return router
