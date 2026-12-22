"""Voice endpoints for the chat page. All need the token. None sends a message or starts work."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from nexus.voice import VoiceError, VoiceService
from nexus.voice.service import MAX_AUDIO_IN


class SpeechIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message_id: int = Field(gt=0)
    part: int = Field(default=0, ge=0, le=1000)


async def _limited_body(request: Request) -> bytes:
    """Stop reading once the limit is passed, whatever Content-Length claims."""
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > MAX_AUDIO_IN:
            break
    return bytes(data)


def voice_router(service: VoiceService, require_token: Callable[[str | None], None]) -> APIRouter:
    router = APIRouter(prefix="/api/voice")

    @router.get("/status")
    def status(x_nexus_token: str | None = Header(default=None)) -> dict[str, Any]:
        require_token(x_nexus_token)
        return service.status()

    @router.post("/transcribe")
    async def transcribe(request: Request, conversation_id: int | None = Query(default=None, gt=0),
                         repository: str | None = Query(default=None, max_length=255),
                         x_nexus_token: str | None = Header(default=None)) -> dict[str, Any]:
        require_token(x_nexus_token)
        try:
            return await service.transcribe(await _limited_body(request),
                                            conversation_id=conversation_id, repository=repository)
        except VoiceError as exc:
            raise HTTPException(exc.status, str(exc)) from None

    @router.post("/speech/plan")
    async def plan(body: SpeechIn, x_nexus_token: str | None = Header(default=None)
                   ) -> dict[str, Any]:
        require_token(x_nexus_token)
        try:
            return await asyncio.to_thread(service.plan, body.message_id)
        except VoiceError as exc:
            raise HTTPException(exc.status, str(exc)) from None

    @router.post("/speech")
    async def speech(body: SpeechIn, x_nexus_token: str | None = Header(default=None)) -> Response:
        require_token(x_nexus_token)
        try:
            spoken = await service.speak(body.message_id, body.part)
        except VoiceError as exc:
            raise HTTPException(exc.status, str(exc)) from None
        return Response(spoken.audio, media_type=spoken.mime,
                        headers={"Cache-Control": "no-store"})

    return router
