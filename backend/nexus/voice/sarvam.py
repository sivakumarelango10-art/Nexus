"""Sarvam AI speech client: one request per recording and per spoken part.

The key travels only in the request header. Provider error texts are never passed on: the owner
gets a plain explanation, the log gets the status and error code."""

from __future__ import annotations

import base64
import binascii
import json
import logging
from dataclasses import dataclass, field

import httpx

from nexus.redaction import redact

log = logging.getLogger("nexus.voice")

BASE_URL = "https://api.sarvam.ai"
STT_MODEL = "saaras:v4"
MAX_SPOKEN_CHARS = 2500  # the API's limit for one text-to-speech request
MAX_AUDIO_OUT = 20_000_000


class SpeechError(Exception):
    """The provider could not do it. `status` is the HTTP status the NEXUS API answers with."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Transcript:
    text: str
    language: str | None


@dataclass(frozen=True)
class Speech:
    audio: bytes
    mime: str


@dataclass(frozen=True)
class SarvamClient:
    _key: str = field(repr=False)
    transport: httpx.AsyncBaseTransport | None = field(default=None, repr=False)

    async def transcribe(self, audio: bytes, mime: str, keyterms: list[str]) -> Transcript:
        # codemix keeps English words, so also repository names, in Latin letters
        data = {"model": STT_MODEL, "mode": "codemix", "language_code": "unknown"}
        if keyterms:
            data["keyterms"] = json.dumps(keyterms, ensure_ascii=False)
        body = await self._post("/speech-to-text", 45, data=data, files={
            "file": (f"speech.{mime.split('/')[1]}", audio, mime)})
        text = body.get("transcript")
        if not isinstance(text, str):
            raise SpeechError(502, "Sarvam sent an answer NEXUS does not understand.")
        language = body.get("language_code")
        return Transcript(text.strip(), language if isinstance(language, str) else None)

    async def speak(self, text: str, language: str, *, speaker: str, model: str) -> Speech:
        if not 0 < len(text) <= MAX_SPOKEN_CHARS:
            raise ValueError("text length is outside the API's limit")
        body = await self._post("/text-to-speech", 45, json={
            "text": text, "language_code": language, "speaker": speaker, "model": model,
            "output_audio_codec": "mp3", "speech_sample_rate": 24000})
        audios = body.get("audios")
        try:
            audio = base64.b64decode(audios[0], validate=True)  # type: ignore[index]
        except (TypeError, KeyError, IndexError, ValueError, binascii.Error):
            audio = b""
        if not audio or len(audio) > MAX_AUDIO_OUT:
            raise SpeechError(502, "Sarvam sent an answer NEXUS does not understand.")
        return Speech(audio, "audio/mpeg")

    async def _post(self, path: str, timeout_s: float, **kw: object) -> dict[str, object]:
        try:
            async with httpx.AsyncClient(timeout=timeout_s, transport=self.transport) as http:
                resp = await http.post(BASE_URL + path, headers={
                    "api-subscription-key": self._key}, **kw)  # type: ignore[arg-type]
        except httpx.HTTPError as exc:
            log.warning("sarvam %s: %s", path, exc.__class__.__name__)
            raise SpeechError(502, "Sarvam could not be reached. Check the internet "
                                   "connection and try again.") from None
        try:
            body = resp.json()
        except ValueError:
            body = None
        if resp.status_code != 200:
            raise _failure(path, resp.status_code, body)
        if not isinstance(body, dict):
            raise SpeechError(502, "Sarvam sent an answer NEXUS does not understand.")
        return body


def _failure(path: str, status: int, body: object) -> SpeechError:
    error = body.get("error") if isinstance(body, dict) else None
    code = str(error.get("code") or "")[:60] if isinstance(error, dict) else ""
    log.warning("sarvam %s: HTTP %s %s", path, status, redact(code))
    if status in (401, 403):
        return SpeechError(503, "Sarvam did not accept the API key. Store it again with: "
                                "uv run nexus keys set SARVAM_API_KEY")
    if status == 402:
        return SpeechError(503, "The Sarvam credit is used up. Top it up in your Sarvam account.")
    if status == 429:
        return SpeechError(429, "Sarvam is busy or your limit is reached. Try again in a moment.")
    if status in (400, 413, 422):
        return SpeechError(422, "Sarvam could not use this recording. Try again, up to 30 seconds."
                           if path == "/speech-to-text" else "Sarvam could not read this aloud.")
    return SpeechError(502, "Sarvam has a problem right now. Try again in a moment.")
