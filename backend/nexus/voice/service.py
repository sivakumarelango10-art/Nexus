"""Voice for the chat page. Two rules hold here, on the server, whatever the page does:

- nothing about a private conversation is sent to the speech provider, neither the owner's
  recording nor a written answer;
- voice only turns speech into text and text into speech. It cannot send a message or start work.

Recordings and spoken audio are held in memory only and are never written to disk."""

from __future__ import annotations

import asyncio
import threading
from collections import OrderedDict
from collections.abc import Callable
from typing import Any, Protocol

from nexus import audit
from nexus.ai.keys import resolve_secret
from nexus.chat import context as ctxmod
from nexus.config import Settings
from nexus.db.models import ChatConversation, ChatMessage
from nexus.db.session import Database
from nexus.redaction import redact
from nexus.voice.sarvam import SarvamClient, Speech, SpeechError, Transcript
from nexus.voice.text import language_of, parts, speakable

KEY_NAME = "SARVAM_API_KEY"
SETUP = f"uv run nexus keys set {KEY_NAME}"
MAX_AUDIO_IN = 3_000_000  # 30 seconds of browser audio is well under 1 MB
MAX_SECONDS = 30
MAX_KEYTERMS = 50  # the API's limit
CACHE_ITEMS = 24  # spoken parts kept in memory, so hearing one again costs nothing
CONCURRENT = 2


class VoiceError(Exception):
    """A request voice refuses. `status` is the HTTP status the API answers with."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class SpeechClient(Protocol):
    async def transcribe(self, audio: bytes, mime: str, keyterms: list[str]) -> Transcript: ...

    async def speak(self, text: str, language: str, *, speaker: str, model: str) -> Speech: ...


def audio_type(data: bytes) -> str | None:
    """What the bytes really are, for the formats browsers record. The declared type is ignored."""
    if data.startswith(b"\x1a\x45\xdf\xa3"):
        return "audio/webm"
    if data.startswith(b"OggS"):
        return "audio/ogg"
    if data[4:8] == b"ftyp":
        return "audio/mp4"
    if data.startswith(b"RIFF") and data[8:12] == b"WAVE":
        return "audio/wav"
    return None


class VoiceService:
    def __init__(self, settings: Settings, db: Database,
                 client_factory: Callable[[], SpeechClient | None] | None = None) -> None:
        self.settings = settings
        self.db = db
        self._factory = client_factory or self._sarvam
        self._cache: OrderedDict[tuple[str, str, str, str], Speech] = OrderedDict()
        self._lock = threading.Lock()
        self._slots = asyncio.Semaphore(CONCURRENT)

    def _sarvam(self) -> SarvamClient | None:
        """Looked up on every use, so a key stored or removed later counts at once."""
        key, _source = resolve_secret(KEY_NAME, self.settings.env)
        return SarvamClient(key) if key else None

    def status(self) -> dict[str, Any]:
        ready = self._factory() is not None
        return {"available": ready, "provider": "Sarvam", "max_seconds": MAX_SECONDS,
                "setup": None if ready else SETUP}

    def _client(self) -> SpeechClient:
        client = self._factory()
        if client is None:
            raise VoiceError(503, f"Voice needs a Sarvam API key. Store it with: {SETUP}")
        return client

    # ------------------------------------------------------------------ speech to text
    async def transcribe(self, audio: bytes, *, conversation_id: int | None = None,
                         repository: str | None = None) -> dict[str, Any]:
        if not audio:
            raise VoiceError(422, "The recording is empty. Check your microphone and try again.")
        if len(audio) > MAX_AUDIO_IN:
            raise VoiceError(413, f"The recording is too long. Speak for up to {MAX_SECONDS} "
                                  "seconds at a time.")
        mime = audio_type(audio)
        if mime is None:
            raise VoiceError(415, "This is not an audio recording NEXUS can use.")
        terms = await asyncio.to_thread(self._may_be_sent, conversation_id, repository)
        client = await asyncio.to_thread(self._client)
        try:
            async with self._slots:
                heard = await client.transcribe(audio, mime, terms)
        except SpeechError as exc:
            raise VoiceError(exc.status, str(exc)) from None
        text = redact(heard.text)
        await asyncio.to_thread(self._audit, "voice.transcribed", conversation_id,
                                {"bytes": len(audio), "language": heard.language})
        if not text:
            raise VoiceError(422, "No speech was heard. Try again, closer to the microphone.")
        return {"text": text, "language": heard.language}

    def _may_be_sent(self, conversation_id: int | None, repository: str | None) -> list[str]:
        """Refuse a private context; otherwise the names that help spelling. Only public
        repository names: a hint is sent to the provider like the recording is."""
        repos = ctxmod.all_repositories(self.db)
        if conversation_id is not None:
            with self.db.session() as s:
                conv = s.get(ChatConversation, conversation_id)
                if conv is None:
                    raise VoiceError(404, "no such conversation")
                if conv.is_private:
                    raise VoiceError(409, "This conversation stays on this PC, so it cannot be "
                                          "dictated. Type your message instead.")
        if repository is not None and not any(
                r.full_name == repository and not r.private for r in repos):
            raise VoiceError(409, "This repository is private, so questions about it cannot be "
                                  "dictated. Type your message instead.")
        names = dict.fromkeys(["NEXUS", *(r.name for r in repos if not r.private)])
        return [n for n in names if 0 < len(n) <= 64][:MAX_KEYTERMS]

    # ------------------------------------------------------------------ reading aloud
    def plan(self, message_id: int) -> dict[str, Any]:
        """How to read an answer aloud: its parts, and whose voice. "device" means the page uses
        a voice installed on this PC, because the answer is private or no key is stored."""
        content, private = self._answer(message_id)
        text = speakable(content)
        ready = not private and self._factory() is not None
        return {"message_id": message_id, "engine": "sarvam" if ready else "device",
                "private": private, "language": language_of(text), "parts": parts(text)}

    def _answer(self, message_id: int) -> tuple[str, bool]:
        with self.db.session() as s:
            m = s.get(ChatMessage, message_id)
            conv = s.get(ChatConversation, m.conversation_id) if m else None
            if m is None or conv is None or m.role != "assistant":
                raise VoiceError(404, "no such answer")
            if m.status != "done":
                raise VoiceError(409, "this answer is not finished")
            info = m.model_info or {}
            # records listed without a model are listed so because policy keeps them from any AI
            private = bool(conv.is_private or info.get("private") or info.get("method") == "facts")
            return m.content, private

    async def speak(self, message_id: int, part: int) -> Speech:
        content, private = await asyncio.to_thread(self._answer, message_id)
        if private:
            raise VoiceError(409, "This answer stays on this PC, so it is not sent to Sarvam.")
        text = speakable(content)
        pieces = parts(text)
        if not 0 <= part < len(pieces):
            raise VoiceError(404, "there is nothing more to read")
        language = language_of(text)
        speaker, model = self.settings.voice_speaker, self.settings.voice_model
        key = (pieces[part], language, speaker, model)
        with self._lock:
            if key in self._cache:
                self._cache.move_to_end(key)
                return self._cache[key]
        client = await asyncio.to_thread(self._client)
        try:
            async with self._slots:
                speech = await client.speak(pieces[part], language, speaker=speaker, model=model)
        except SpeechError as exc:
            raise VoiceError(exc.status, str(exc)) from None
        with self._lock:
            self._cache[key] = speech
            while len(self._cache) > CACHE_ITEMS:
                self._cache.popitem(last=False)
        await asyncio.to_thread(self._audit, "voice.spoken", None, {
            "message": message_id, "part": part, "characters": len(pieces[part]), "model": model})
        return speech

    def _audit(self, action: str, conversation_id: int | None, details: dict[str, Any]) -> None:
        """What was used and how much, never what was said."""
        with self.db.session() as s:
            audit.append(s, "dashboard", action,
                         f"conversation:{conversation_id}" if conversation_id else None,
                         {"provider": "sarvam", **details})
