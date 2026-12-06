import json
from pathlib import Path

import httpx
import pytest

from nexus.ai.keys import KeySlot, load_slots
from nexus.ai.models import AIRequest, RoutingFailure
from nexus.ai.router import AIRouter
from nexus.config import Settings
from tests.conftest import FAKE_TOKEN

pytestmark = pytest.mark.anyio
ISOLATED = Path(__file__).parent  # no .env here: tests never read the real one


class FakeAI:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict]] = []  # (host, path, body)
        self.groq_429 = False
        self.gemini_models = ["gemini-2.5-flash", "gemini-3-pro-preview"]
        self.ollama_up = True

    def handler(self, request: httpx.Request) -> httpx.Response:
        host, path = request.url.host, request.url.path
        body = json.loads(request.content) if request.content else {}
        self.calls.append((host, path, body))
        if host == "generativelanguage.googleapis.com":
            if path.endswith("/models"):
                return httpx.Response(200, json={"models": [
                    {"name": f"models/{m}", "supportedGenerationMethods": ["generateContent"]}
                    for m in self.gemini_models]})
            return httpx.Response(200, json={
                "candidates": [{"content": {"parts": [{"text": "gemini says hi"}]}}],
                "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 3}})
        if host == "api.groq.com":
            if path.endswith("/models"):
                return httpx.Response(200, json={"data": [
                    {"id": "llama-3.3-70b-versatile"}, {"id": "llama-3.1-8b-instant"}]})
            if self.groq_429:
                return httpx.Response(429, headers={"retry-after": "30"},
                                      json={"error": {"message": "rate"}})
            return httpx.Response(200, json={"choices": [{"message": {"content": "groq ok"}}],
                                             "usage": {"prompt_tokens": 4,
                                                       "completion_tokens": 2}})
        if host == "127.0.0.1":
            if not self.ollama_up:
                raise httpx.ConnectError("down", request=request)
            if path == "/api/tags":
                return httpx.Response(200, json={"models": [{"name": "qwen3:4b"}]})
            return httpx.Response(200, json={"message": {"content": "local ok"},
                                             "eval_count": 7})
        return httpx.Response(404)


def router(fake: FakeAI, slots: list[KeySlot], allowed: str = "", **env: str) -> AIRouter:
    settings = Settings.load(env={"NEXUS_CLOUD_AI_ALLOWED_REPOS": allowed, **env}, root=ISOLATED)
    return AIRouter(settings, None, httpx.MockTransport(fake.handler), slots=slots)


GEM = KeySlot("gemini", 1, "proj-a", "env", "AIza" + "x" * 35)
GEM_SAME_PROJECT = KeySlot("gemini", 2, "proj-a", "env", "AIza" + "y" * 35)
GROQ = KeySlot("groq", 1, "org-1", "env", "gsk_" + "z" * 40)
GROQ_SAME_ORG = KeySlot("groq", 2, "org-1", "env", "gsk_" + "w" * 40)
GROQ_OTHER_ORG = KeySlot("groq", 3, "org-2", "env", "gsk_" + "v" * 40)


async def test_private_request_stays_local() -> None:
    fake = FakeAI()
    resp = await router(fake, [GEM, GROQ]).generate(AIRequest("t", "code", privacy="private"))
    assert resp.provider == "ollama"
    assert {h for h, _, _ in fake.calls} == {"127.0.0.1"}


async def test_allowed_repo_may_use_cloud() -> None:
    fake = FakeAI()
    r = router(fake, [GEM, GROQ], allowed="o/r")
    resp = await r.generate(AIRequest("t", "x", complexity="high", privacy="private"), repo="o/r")
    assert resp.provider == "gemini"
    assert resp.model == "gemini-3-pro-preview"  # discovered: configured 2.5-pro not offered


async def test_429_cools_down_whole_quota_group_no_key_rotation() -> None:
    fake = FakeAI()
    fake.groq_429 = True
    r = router(fake, [GROQ, GROQ_SAME_ORG, GEM])
    resp = await r.generate(AIRequest("t", "x", complexity="medium", privacy="public"))
    assert resp.provider == "gemini"
    groq_posts = [b for h, p, b in fake.calls if h == "api.groq.com" and p.endswith("completions")]
    assert len(groq_posts) == 1  # the sibling key in the same org was NOT tried
    assert "provider:groq" in r.quota.cooldowns()
    # next request skips groq entirely while cooling down
    fake.calls.clear()
    await r.generate(AIRequest("t", "x", complexity="medium", privacy="public"))
    assert not any(h == "api.groq.com" for h, _, _ in fake.calls)


async def test_429_never_rotates_to_another_project_or_account_by_default() -> None:
    fake = FakeAI()
    fake.groq_429 = True
    r = router(fake, [GROQ, GROQ_OTHER_ORG, GEM])
    assert len(r.providers["groq"]) == 2  # two declared groups...
    resp = await r.generate(AIRequest("t", "x", complexity="medium", privacy="public"))
    assert resp.provider == "gemini"  # ...but the rate limit moves us to another provider
    groq_posts = [b for h, p, b in fake.calls if h == "api.groq.com" and p.endswith("completions")]
    assert len(groq_posts) == 1
    assert all(row.get("cooldown_s") for row in await r.status() if row["provider"] == "groq")


async def test_group_scope_is_an_explicit_opt_in() -> None:
    fake = FakeAI()
    fake.groq_429 = True
    r = router(fake, [GROQ, GROQ_OTHER_ORG], NEXUS_AI_QUOTA_SCOPE="group")
    assert r.quota_scope == "group"
    await r.generate(AIRequest("t", "x", complexity="medium", privacy="public"))
    groq_posts = [b for h, p, b in fake.calls if h == "api.groq.com" and p.endswith("completions")]
    assert len(groq_posts) == 2  # separately entitled org tried; same-org keys never are
    assert set(r.quota.cooldowns()) == {"org-1", "org-2"}


async def test_same_project_keys_collapse_to_one_provider() -> None:
    r = router(FakeAI(), [GEM, GEM_SAME_PROJECT])
    assert len(r.providers["gemini"]) == 1


async def test_prompt_is_redacted_before_sending() -> None:
    fake = FakeAI()
    await router(fake, [GROQ]).generate(
        AIRequest("t", f"token {FAKE_TOKEN}", privacy="public"))
    sent = json.dumps([b for _, _, b in fake.calls])
    assert FAKE_TOKEN not in sent


async def test_all_down_raises_routing_failure() -> None:
    fake = FakeAI()
    fake.ollama_up = False
    with pytest.raises(RoutingFailure):
        await router(fake, []).generate(AIRequest("t", "x"))


async def test_low_complexity_prefers_local() -> None:
    fake = FakeAI()
    resp = await router(fake, [GEM, GROQ]).generate(
        AIRequest("t", "x", complexity="low", privacy="public"))
    assert resp.provider == "ollama"


def test_slots_from_env_and_keys_hidden() -> None:
    env = {"GEMINI_API_KEY_01": "AIza" + "k" * 35, "GEMINI_QUOTA_GROUP_01": "p1",
           "GROQ_API_KEY_03": "gsk_" + "q" * 40}
    slots = load_slots(env, use_keyring=False)
    assert [(s.provider, s.slot, s.quota_group) for s in slots] == [
        ("gemini", 1, "p1"), ("groq", 3, "groq-default")]
    assert "AIza" not in repr(slots) and "gsk_" not in str(slots[1])


def test_benchmark_patch_check_is_structural() -> None:
    from nexus.ai.benchmark import patch_is_correct

    good = "```python\ndef average(values):\n    return sum(values) / len(values)\n```"
    guarded = ("<think>hmm + 1</think>def average(values):\n    if not values:\n"
               "        return 0\n    total = 0\n    for v in values:\n        total += v\n"
               "    return total / len(values)\n")
    still_bad = "def average(values):\n    return sum(values) / len(values) + 1\n"
    assert patch_is_correct(good)
    assert patch_is_correct(guarded)
    assert not patch_is_correct(still_bad)
    assert not patch_is_correct("The fix is to remove + 1.")
