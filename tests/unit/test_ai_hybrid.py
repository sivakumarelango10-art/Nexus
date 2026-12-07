"""Hybrid execution: outage circuit breaker, 429 backoff, local limits, context preserved on
fallback. Uses the same in-memory providers as test_ai_router.py; no real network."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from nexus.ai.models import AIRequest, RoutingFailure
from nexus.ai.router import AIRouter, QuotaManager
from tests.unit.test_ai_router import GEM, GROQ, FakeAI, router

pytestmark = pytest.mark.anyio


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class FlakyGroq(FakeAI):
    """Groq answers 503 (or times out) while `down` is set; everything else as FakeAI."""

    def __init__(self, mode: str = "503") -> None:
        super().__init__()
        self.down, self.mode = True, mode

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.groq.com" and self.down and \
                request.url.path.endswith("/chat/completions"):
            self.calls.append((request.url.host, request.url.path, json.loads(request.content)))
            if self.mode == "timeout":
                raise httpx.ReadTimeout("slow", request=request)
            return httpx.Response(503, json={"error": {"message": "overloaded"}})
        return super().handler(request)


def groq_calls(fake: FakeAI) -> int:
    return sum(1 for h, p, _ in fake.calls if h == "api.groq.com" and "chat" in p)


def with_clock(r: AIRouter) -> Clock:
    clock = Clock()
    r.quota.clock = clock
    return clock


@pytest.mark.parametrize("mode", ["503", "timeout"])
async def test_outage_opens_the_circuit_and_traffic_falls_back(mode: str) -> None:
    fake = FlakyGroq(mode)
    r = router(fake, [GROQ])
    clock = with_clock(r)
    req = AIRequest("summary", "public text", complexity="medium", privacy="public")
    for _ in range(3):
        resp = await r.generate(req)
        assert resp.provider == "ollama"  # each request still completes, on the local model
    assert groq_calls(fake) == 3
    assert r.quota.breaker("org-1") == "open"
    await r.generate(req)
    assert groq_calls(fake) == 3  # open: Groq is not even tried

    clock.t += 121  # cooldown over: one trial request (half-open)
    assert r.quota.breaker("org-1") == "half-open"
    await r.generate(req)
    assert groq_calls(fake) == 4
    assert r.quota.breaker("org-1") == "open"  # trial failed: reopened at once, for longer
    clock.t += 121
    assert r.quota.breaker("org-1") == "open"  # second opening lasts 240 s
    clock.t += 120
    fake.down = False
    resp = await r.generate(req)
    assert resp.provider == "groq"
    assert r.quota.breaker("org-1") == "closed"


async def test_rate_limit_is_not_an_outage_and_backs_off_exponentially() -> None:
    quota = QuotaManager(None, clock=Clock())
    assert [quota.rate_limit_delay("provider:groq", None) for _ in range(5)] == \
        [60.0, 120.0, 240.0, 480.0, 900.0]
    assert quota.rate_limit_delay("provider:groq", 7.0) == 7.0  # Retry-After wins
    quota.success("provider:groq")
    assert quota.rate_limit_delay("provider:groq", None) == 60.0
    assert quota.breaker("provider:groq") == "closed"


async def test_429_without_retry_after_cools_the_whole_provider_down() -> None:
    class NoHeader429(FakeAI):
        def handler(self, request: httpx.Request) -> httpx.Response:
            if request.url.host == "api.groq.com" and "chat" in request.url.path:
                self.calls.append(("api.groq.com", request.url.path, {}))
                return httpx.Response(429, json={"error": {"message": "slow down"}})
            return super().handler(request)

    fake = NoHeader429()
    r = router(fake, [GROQ])
    with_clock(r)
    resp = await r.generate(AIRequest("t", "x", complexity="medium", privacy="public"))
    assert resp.provider == "ollama"
    assert r.quota.cooldowns() == {"provider:groq": 60.0}
    assert r.quota.breaker("org-1") == "closed"


async def test_fallback_receives_the_same_redacted_context() -> None:
    fake = FlakyGroq()
    r = router(fake, [GROQ])
    secret = "ghp_" + "Q" * 36
    await r.generate(AIRequest("review", f"diff with token {secret}", system="be brief",
                               complexity="medium", privacy="public"))
    sent = [body for h, p, body in fake.calls if "chat" in p]
    groq_body, ollama_body = sent[0], sent[-1]
    groq_text = [m["content"] for m in groq_body["messages"]]
    ollama_text = [m["content"] for m in ollama_body["messages"]]
    assert groq_text == ollama_text  # the task context is preserved across the fallback
    assert secret not in json.dumps(sent)  # and redacted for every provider


async def test_every_provider_down_fails_clearly_with_each_attempt() -> None:
    fake = FlakyGroq()
    fake.ollama_up = False
    with pytest.raises(RoutingFailure) as info:
        await router(fake, [GROQ]).generate(
            AIRequest("t", "x", complexity="medium", privacy="public"))
    providers = [a.provider for a in info.value.attempts]
    assert "groq" in providers


async def test_local_model_requests_are_serialised_and_context_is_bounded() -> None:
    active, peak = 0, 0

    class SlowOllama(FakeAI):
        async def handle(self, request: httpx.Request) -> httpx.Response:
            nonlocal active, peak
            if request.url.path == "/api/chat":
                self.calls.append(("127.0.0.1", "/api/chat", json.loads(request.content)))
                active += 1
                peak = max(peak, active)
                await asyncio.sleep(0.05)
                active -= 1
                return httpx.Response(200, json={"message": {"content": "ok"}})
            return self.handler(request)

    fake = SlowOllama()
    settings_env = {"NEXUS_OLLAMA_NUM_CTX": "999999"}
    from nexus.config import Settings
    from tests.unit.test_ai_router import ISOLATED

    r = AIRouter(Settings.load(env=settings_env, root=ISOLATED), None,
                 httpx.MockTransport(fake.handle), slots=[])
    req = AIRequest("t", "x", privacy="private")
    await asyncio.gather(*(r.generate(req) for _ in range(4)))
    assert peak == 1  # NEXUS_OLLAMA_MAX_PARALLEL defaults to 1 on a 4 GB GPU
    chat = [b for _, p, b in fake.calls if p == "/api/chat"]
    assert {b["options"]["num_ctx"] for b in chat} == {32768}  # clamped


async def test_status_reports_breaker_state() -> None:
    fake = FlakyGroq()
    r = router(fake, [GEM, GROQ])
    with_clock(r)
    for _ in range(3):
        await r.generate(AIRequest("t", "x", complexity="medium", privacy="public"))
    rows = {row["provider"]: row for row in await r.status()}
    assert rows["groq"]["breaker"] == "open"
    assert rows["gemini"]["breaker"] == "closed"


@pytest.mark.parametrize("raw,answer", [
    ("<think>\nlet me reason\n</think>\n\nThe answer.", "The answer."),
    ("reasoning without opening tag</think>The answer.", "The answer."),
    ("<think>ran out of tokens while reasoning", ""),
    ("Plain answer.", "Plain answer."),
])
def test_local_reasoning_text_is_never_returned_as_the_answer(raw: str, answer: str) -> None:
    from nexus.ai.providers.adapters import strip_reasoning

    assert strip_reasoning(raw) == answer


async def test_reply_cut_off_while_reasoning_falls_back() -> None:
    class Thinker(FakeAI):
        def handler(self, request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/chat":
                return httpx.Response(200, json={"message": {"content": "<think>hmm..."}})
            return super().handler(request)

    with pytest.raises(RoutingFailure) as info:
        await router(Thinker(), []).generate(AIRequest("t", "x", privacy="private"))
    assert info.value.attempts[-1].error == "empty text"


async def test_failure_names_why_each_provider_was_unusable() -> None:
    fake = FakeAI()
    fake.ollama_up = False
    with pytest.raises(RoutingFailure) as info:
        await router(fake, [GROQ]).generate(AIRequest("t", "private code", privacy="private"))
    text = str(info.value)
    assert "tried: none" not in text
    assert "ollama/?: model discovery failed" in text and "ConnectError" in text
