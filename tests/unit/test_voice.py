"""Voice: what may be sent to the speech provider, the Sarvam client, and text for reading aloud."""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from nexus.api.app import create_app
from nexus.chat import context as ctxmod
from nexus.config import Settings
from nexus.db.models import AgentGoal, AuditLog, ChatConversation, ChatMessage, Job
from nexus.db.session import Database
from nexus.voice import Speech, SpeechError, Transcript, VoiceService
from nexus.voice.sarvam import SarvamClient
from nexus.voice.service import MAX_AUDIO_IN, audio_type
from nexus.voice.text import language_of, parts, speakable
from tests.unit.test_chat import PRIVATE, PUBLIC, TOKEN, FakeAI, make

WEBM = b"\x1a\x45\xdf\xa3" + b"\x00" * 64
KEY = "sarvam-test-key-value"  # not a real key


class FakeSpeech:
    def __init__(self, text: str = "hello there", error: SpeechError | None = None) -> None:
        self.text, self.error = text, error
        self.heard: list[tuple[bytes, str, list[str]]] = []
        self.spoken: list[tuple[str, str, str, str]] = []

    async def transcribe(self, audio: bytes, mime: str, keyterms: list[str]) -> Transcript:
        self.heard.append((audio, mime, keyterms))
        if self.error:
            raise self.error
        return Transcript(self.text, "en-IN")

    async def speak(self, text: str, language: str, *, speaker: str, model: str) -> Speech:
        self.spoken.append((text, language, speaker, model))
        if self.error:
            raise self.error
        return Speech(b"mp3 " + text.encode(), "audio/mpeg")


class App:
    def __init__(self, http: TestClient, db: Database, settings: Settings) -> None:
        self.http, self.db, self.settings = http, db, settings

    def post(self, path: str, **kw: Any) -> Any:
        return self.http.post(f"/api/voice{path}", headers=TOKEN, **kw)

    def answer(self, text: str = "Yes. It works.", *, private: bool = False,
               status: str = "done", info: dict[str, Any] | None = None) -> tuple[int, int]:
        """→ (conversation id, answer id)"""
        with self.db.session() as s:
            c = ChatConversation(title="t", is_private=private)
            s.add(c)
            s.flush()
            m = ChatMessage(conversation_id=c.id, role="assistant", agent_role="manager",
                            status=status, content=text, model_info=info or {})
            s.add(m)
            s.flush()
            return c.id, m.id

    def audit(self) -> list[AuditLog]:
        with self.db.session() as s:
            return [a for a in s.scalars(select(AuditLog)) if a.action.startswith("voice.")]


@pytest.fixture
def voice_app(tmp_path: Path) -> Any:
    opened: list[TestClient] = []

    def build(speech: FakeSpeech | None) -> App:
        settings, db = make(tmp_path)
        http = TestClient(create_app(settings, db, health_interval_s=0,
                                     chat_ai_factory=FakeAI,
                                     voice_client_factory=lambda: speech))
        http.__enter__()
        opened.append(http)
        return App(http, db, settings)

    yield build
    for http in opened:
        http.__exit__(None, None, None)


# ------------------------------------------------------------------ what may leave this PC
def test_a_recording_for_a_private_conversation_is_never_sent(voice_app: Any) -> None:
    speech = FakeSpeech()
    app = voice_app(speech)
    cid, _ = app.answer(private=True)
    r = app.post(f"/transcribe?conversation_id={cid}", content=WEBM)
    assert r.status_code == 409 and "stays on this PC" in r.json()["detail"]
    r = app.post("/transcribe", params={"repository": PRIVATE}, content=WEBM)
    assert r.status_code == 409 and "private" in r.json()["detail"]
    assert app.post("/transcribe", params={"repository": "x/unknown"},
                    content=WEBM).status_code == 409
    assert speech.heard == []


@pytest.mark.parametrize("case", [
    {"private": True}, {"info": {"private": True}}, {"info": {"method": "facts"}}])
def test_a_private_answer_is_read_by_this_pc_only(voice_app: Any, case: dict[str, Any]) -> None:
    speech = FakeSpeech()
    app = voice_app(speech)
    _, mid = app.answer("Finding in lumen-ai.", **case)
    plan = app.post("/speech/plan", json={"message_id": mid}).json()
    assert (plan["engine"], plan["private"]) == ("device", True)
    assert plan["parts"] == ["Finding in lumen-ai."]
    assert app.post("/speech", json={"message_id": mid}).status_code == 409
    assert speech.spoken == []


def test_spelling_hints_never_contain_a_private_repository(voice_app: Any) -> None:
    speech = FakeSpeech()
    app = voice_app(speech)
    assert app.post("/transcribe", params={"repository": PUBLIC}, content=WEBM).status_code == 200
    assert speech.heard[0][2] == ["NEXUS", "atlas-web"]


@pytest.mark.parametrize(("text", "expected"), [
    ("what is wrong with lumen a i", True), ("check the loomen ai repo", True),
    ("Is LumenAI healthy", True), ("what about atlas web", False),
    ("how do I write a good test", False), ("", False)])
def test_misheard_private_names_are_recognised(text: str, expected: bool) -> None:
    repos = [ctxmod.RepoRef(PRIVATE, "lumen-ai", True), ctxmod.RepoRef(PUBLIC, "atlas-web", False)]
    assert ctxmod.sounds_private(repos, text) is expected


def test_a_dictated_message_with_a_misheard_private_name_stays_local(voice_app: Any) -> None:
    app = voice_app(FakeSpeech())
    text = "what is wrong with loomen a i"
    ids = [app.http.post("/api/chat/messages", json={"text": text, "spoken": spoken},
                         headers=TOKEN).json()["conversation_id"] for spoken in (True, False)]
    with app.db.session() as s:
        assert [s.get(ChatConversation, i).is_private for i in ids] == [True, False]


# ------------------------------------------------------------------ endpoints
def test_every_endpoint_needs_the_token(voice_app: Any) -> None:
    app = voice_app(FakeSpeech())
    assert app.http.get("/api/voice/status").status_code == 401
    assert app.http.post("/api/voice/transcribe", content=WEBM).status_code == 401
    for path in ("/speech", "/speech/plan"):
        assert app.http.post(f"/api/voice{path}", json={"message_id": 1}).status_code == 401


def test_dictation_returns_text_and_sends_or_starts_nothing(voice_app: Any) -> None:
    speech = FakeSpeech("review atlas-web and merge it")
    app = voice_app(speech)
    r = app.post("/transcribe", content=WEBM)
    assert r.json() == {"text": "review atlas-web and merge it", "language": "en-IN"}
    assert speech.heard[0][:2] == (WEBM, "audio/webm")
    with app.db.session() as s:
        for table in (ChatMessage, ChatConversation, AgentGoal, Job):
            assert s.scalars(select(table)).first() is None


def test_voice_works_while_stop_is_on(voice_app: Any) -> None:
    app = voice_app(FakeSpeech())
    app.settings.stop_file.parent.mkdir(parents=True, exist_ok=True)
    app.settings.stop_file.write_text("test", encoding="utf-8")
    assert app.post("/transcribe", content=WEBM).status_code == 200


@pytest.mark.parametrize(("body", "status"), [
    (b"", 422), (b"<html>not audio</html>", 415), (WEBM + bytes(MAX_AUDIO_IN), 413)])
def test_unusable_recordings_are_refused_before_sending(voice_app: Any, body: bytes,
                                                        status: int) -> None:
    speech = FakeSpeech()
    assert voice_app(speech).post("/transcribe", content=body).status_code == status
    assert speech.heard == []


def test_silence_and_a_missing_conversation_are_explained(voice_app: Any) -> None:
    app = voice_app(FakeSpeech(""))
    assert "No speech" in app.post("/transcribe", content=WEBM).json()["detail"]
    assert app.post("/transcribe?conversation_id=99", content=WEBM).status_code == 404


def test_a_spoken_credential_is_masked(voice_app: Any) -> None:
    app = voice_app(FakeSpeech("my token is ghp_" + "a" * 36))
    assert app.post("/transcribe", content=WEBM).json()["text"] == "my token is [REDACTED]"


def test_an_answer_is_read_in_parts_and_a_repeat_costs_nothing(voice_app: Any) -> None:
    speech = FakeSpeech()
    app = voice_app(speech)
    _, mid = app.answer("One sentence here. " * 60)
    plan = app.post("/speech/plan", json={"message_id": mid}).json()
    assert plan["engine"] == "sarvam" and len(plan["parts"]) == 2
    for _ in range(2):
        r = app.post("/speech", json={"message_id": mid, "part": 1})
        assert r.status_code == 200 and r.headers["content-type"] == "audio/mpeg"
        assert r.content == b"mp3 " + plan["parts"][1].encode()
    assert speech.spoken == [(plan["parts"][1], "en-IN", "simran_en_customer", "bulbul:v4-flash")]
    assert app.post("/speech", json={"message_id": mid, "part": 2}).status_code == 404


def test_only_finished_answers_can_be_read(voice_app: Any) -> None:
    app = voice_app(FakeSpeech())
    _, pending = app.answer(status="pending")
    assert app.post("/speech", json={"message_id": pending}).status_code == 409
    assert app.post("/speech", json={"message_id": 999}).status_code == 404


def test_without_a_key_chat_and_the_pc_voice_still_work(voice_app: Any) -> None:
    app = voice_app(None)
    status = app.http.get("/api/voice/status", headers=TOKEN).json()
    assert status["available"] is False
    assert status["setup"] == "uv run nexus keys set SARVAM_API_KEY"
    r = app.post("/transcribe", content=WEBM)
    assert r.status_code == 503 and "SARVAM_API_KEY" in r.json()["detail"]
    _, mid = app.answer()
    plan = app.post("/speech/plan", json={"message_id": mid}).json()
    assert (plan["engine"], plan["private"]) == ("device", False)
    assert app.http.post("/api/chat/messages", json={"text": "hi"}, headers=TOKEN).is_success


def test_the_audit_log_records_use_but_never_words(voice_app: Any) -> None:
    app = voice_app(FakeSpeech("the quick brown fox"))
    app.post("/transcribe", content=WEBM)
    _, mid = app.answer("A very particular answer.")
    app.post("/speech", json={"message_id": mid})
    rows = app.audit()
    assert [r.action for r in rows] == ["voice.transcribed", "voice.spoken"]
    logged = json.dumps([r.details for r in rows])
    assert "fox" not in logged and "particular" not in logged
    assert rows[1].details["characters"] == len("A very particular answer.")


def test_provider_problems_reach_the_owner_in_plain_words(voice_app: Any) -> None:
    app = voice_app(FakeSpeech(error=SpeechError(503, "The Sarvam credit is used up.")))
    r = app.post("/transcribe", content=WEBM)
    assert (r.status_code, r.json()["detail"]) == (503, "The Sarvam credit is used up.")


# ------------------------------------------------------------------ the Sarvam client
def client(handler: Any) -> SarvamClient:
    return SarvamClient(KEY, httpx.MockTransport(handler))


def test_transcribe_request_matches_the_documented_api() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"transcript": " என் phone number ",
                                         "language_code": "ta-IN"})

    out = asyncio.run(client(handler).transcribe(WEBM, "audio/webm", ["NEXUS"]))
    assert out == Transcript("என் phone number", "ta-IN")
    assert str(seen[0].url) == "https://api.sarvam.ai/speech-to-text"
    assert seen[0].headers["api-subscription-key"] == KEY
    body = seen[0].content
    for field in (b'name="model"\r\n\r\nsaaras:v4', b'name="mode"\r\n\r\ncodemix',
                  b'name="keyterms"\r\n\r\n["NEXUS"]', b'filename="speech.webm"', WEBM):
        assert field in body


def test_speak_request_matches_the_documented_api() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://api.sarvam.ai/text-to-speech"
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"audios": [base64.b64encode(b"sound").decode()]})

    out = asyncio.run(client(handler).speak("Hello", "en-IN", speaker="s", model="bulbul:v3"))
    assert out == Speech(b"sound", "audio/mpeg")
    assert seen[0] == {"text": "Hello", "language_code": "en-IN", "speaker": "s",
                       "model": "bulbul:v3", "output_audio_codec": "mp3",
                       "speech_sample_rate": 24000}


@pytest.mark.parametrize(("status", "answer", "words"), [
    (403, 503, "did not accept the API key"), (402, 503, "credit is used up"),
    (429, 429, "busy"), (400, 422, "could not use this recording"), (500, 502, "a problem")])
def test_errors_are_translated_and_the_key_never_appears(
        status: int, answer: int, words: str, caplog: pytest.LogCaptureFixture) -> None:
    c = client(lambda _r: httpx.Response(status, json={"error": {
        "code": "some_code", "message": f"echo {KEY}"}}))
    with pytest.raises(SpeechError) as err:
        asyncio.run(c.transcribe(WEBM, "audio/webm", []))
    assert err.value.status == answer and words in str(err.value)
    assert KEY not in str(err.value) + caplog.text + repr(c)


@pytest.mark.parametrize("body", [{}, {"audios": []}, {"audios": ["%%%"]}, {"audios": [None]}])
def test_a_malformed_speech_answer_is_an_error(body: dict[str, Any]) -> None:
    with pytest.raises(SpeechError):
        asyncio.run(client(lambda _r: httpx.Response(200, json=body)).speak(
            "x", "en-IN", speaker="s", model="m"))


def test_no_connection_is_explained() -> None:
    def handler(_r: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    with pytest.raises(SpeechError, match="could not be reached"):
        asyncio.run(client(handler).transcribe(WEBM, "audio/webm", []))


def test_the_key_can_be_stored_like_the_others_and_is_never_printed(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    from nexus import cli
    from nexus.ai import keys

    store: dict[str, str] = {}
    monkeypatch.setattr(keys, "keyring_set", store.__setitem__)
    monkeypatch.setattr(keys, "_keyring_get", store.get)
    monkeypatch.setattr("nexus.notify.channels._keyring_get", store.get)
    monkeypatch.setattr("getpass.getpass", lambda _prompt: KEY)
    monkeypatch.delenv("SARVAM_API_KEY", raising=False)
    settings, db = make(tmp_path)
    service = VoiceService(settings, db)
    assert service.status()["available"] is False
    assert cli._keys(settings, "set", "SARVAM_API_KEY") == 0
    assert store == {"SARVAM_API_KEY": KEY}
    assert service.status()["available"] is True  # no restart needed
    assert cli._keys(settings, "list", None) == 0
    out = capsys.readouterr().out
    assert "SARVAM_API_KEY" in out and "voice" in out and KEY not in out


# ------------------------------------------------------------------ text
def test_markdown_is_read_the_way_a_person_would() -> None:
    text = speakable("## Plan\n\n- run `pytest`\n- keep it **small**\n\n```py\nx = 1\n```\n"
                     "See https://example.com/a?b=1 or [the docs](https://x.y)\n<img src=x>")
    assert text.splitlines() == ["Plan.", "run pytest.", "keep it small.",
                                 "The code is on the screen.", "See a web address or the docs."]
    assert "secret()" not in speakable("```\nsecret()")  # an unclosed block is still code


@pytest.mark.parametrize(("text", "language"), [
    ("Hello there", "en-IN"), ("வணக்கம், எப்படி இருக்கீங்க?", "ta-IN"),
    ("मेरा phone number है", "hi-IN"), ("The word வணக்கம் means hello in the Tamil language, "
                                       "and people use it every day", "en-IN"), ("", "en-IN")])
def test_the_language_comes_from_the_letters(text: str, language: str) -> None:
    assert language_of(text) == language


def test_parts_lose_no_words_and_respect_the_limit() -> None:
    text = "Short one. " + "word " * 300 + "\nLast line."
    pieces = parts(text, 200)
    assert all(0 < len(p) <= 200 for p in pieces)
    assert " ".join(pieces).split() == text.split()
    assert parts("") == [] and parts("...") == []


def test_audio_is_recognised_by_its_bytes() -> None:
    assert audio_type(b"\x00\x00\x00\x20ftypmp42") == "audio/mp4"
    assert audio_type(b"OggS....") == "audio/ogg"
    assert audio_type(b"RIFF....WAVE") == "audio/wav"
    assert audio_type(b"RIFF....AVI ") is None
