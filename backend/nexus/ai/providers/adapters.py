"""Gemini, Groq and Ollama adapters (REST)."""

from __future__ import annotations

import asyncio
import re
import weakref
from typing import Any

import httpx

from nexus.ai.keys import KeySlot
from nexus.ai.models import AIRequest, AIResponse, ProviderError
from nexus.ai.providers.base import Provider

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta"
GROQ_URL = "https://api.groq.com/openai/v1"


class GeminiProvider(Provider):
    name = "gemini"

    def __init__(self, key: KeySlot, transport: httpx.AsyncBaseTransport | None = None) -> None:
        super().__init__(transport)
        self._key = key
        self.quota_group = key.quota_group

    def _headers(self) -> dict[str, str]:
        return {"x-goog-api-key": self._key.secret}

    async def list_models(self) -> list[str]:
        data = await self._get(f"{GEMINI_URL}/models?pageSize=200", self._headers())
        return sorted(
            str(m["name"]).removeprefix("models/") for m in data.get("models", [])
            if "generateContent" in (m.get("supportedGenerationMethods") or [])
        )

    async def generate(self, request: AIRequest, model: str) -> AIResponse:
        payload: dict[str, Any] = {
            "contents": [{"role": "user", "parts": [{"text": request.prompt}]}],
            "generationConfig": {"temperature": request.temperature,
                                 "maxOutputTokens": request.max_output_tokens},
        }
        if request.system:
            payload["systemInstruction"] = {"parts": [{"text": request.system}]}
        if request.json_mode:
            payload["generationConfig"]["responseMimeType"] = "application/json"
        data, latency = await self._post(f"{GEMINI_URL}/models/{model}:generateContent",
                                         payload, self._headers(), request.timeout_s)
        candidates = data.get("candidates") or []
        if not candidates:
            reason = (data.get("promptFeedback") or {}).get("blockReason", "no candidates")
            raise ProviderError(self.name, f"empty response ({reason})", retryable=False)
        parts = (candidates[0].get("content") or {}).get("parts") or []
        text = "".join(str(p.get("text", "")) for p in parts if not p.get("thought"))
        usage = data.get("usageMetadata") or {}
        return AIResponse(text, self.name, model, self.quota_group, latency,
                          usage.get("promptTokenCount"), usage.get("candidatesTokenCount"))


class GroqProvider(Provider):
    name = "groq"

    def __init__(self, key: KeySlot, transport: httpx.AsyncBaseTransport | None = None) -> None:
        super().__init__(transport)
        self._key = key
        self.quota_group = key.quota_group

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._key.secret}"}

    async def list_models(self) -> list[str]:
        data = await self._get(f"{GROQ_URL}/models", self._headers())
        return sorted(str(m["id"]) for m in data.get("data", []) if m.get("active", True))

    async def generate(self, request: AIRequest, model: str) -> AIResponse:
        messages = []
        if request.system:
            messages.append({"role": "system", "content": request.system})
        messages.append({"role": "user", "content": request.prompt})
        payload: dict[str, Any] = {"model": model, "messages": messages,
                                   "temperature": request.temperature,
                                   "max_completion_tokens": request.max_output_tokens}
        if request.json_mode:
            payload["response_format"] = {"type": "json_object"}
        data, latency = await self._post(f"{GROQ_URL}/chat/completions", payload,
                                         self._headers(), request.timeout_s)
        choice = (data.get("choices") or [{}])[0]
        text = str((choice.get("message") or {}).get("content") or "")
        usage = data.get("usage") or {}
        return AIResponse(text, self.name, model, self.quota_group, latency,
                          usage.get("prompt_tokens"), usage.get("completion_tokens"))


_THINK = re.compile(r"<think>.*?</think>", re.DOTALL)


def strip_reasoning(text: str) -> str:
    """Local reasoning models (qwen3, deepseek-r1) sometimes print their chain of thought in a
    <think> block even with `think: false`. Only the answer is returned; a reply that is cut
    off inside the block is empty, so the router falls back instead of using half a thought."""
    text = _THINK.sub("", text)
    if "</think>" in text:  # opening tag was part of the prompt template
        text = text.rsplit("</think>", 1)[1]
    if text.lstrip().startswith("<think>"):
        return ""
    return text.strip()


_Slots = dict[str, asyncio.Semaphore]
_LOCAL_SLOTS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _Slots] = (
    weakref.WeakKeyDictionary())


def local_slots(base_url: str, limit: int) -> asyncio.Semaphore:
    """One limiter per Ollama server and event loop, shared by every router in the process:
    agents running in parallel must not load models side by side on a 4 GB GPU."""
    per_loop = _LOCAL_SLOTS.setdefault(asyncio.get_running_loop(), {})
    return per_loop.setdefault(base_url, asyncio.Semaphore(max(1, limit)))


class OllamaProvider(Provider):
    name = "ollama"
    quota_group = "local"

    def __init__(self, base_url: str, transport: httpx.AsyncBaseTransport | None = None, *,
                 max_parallel: int = 1, num_ctx: int = 8192) -> None:
        super().__init__(transport)
        self.base_url = base_url.rstrip("/")
        self.max_parallel = max(1, max_parallel)
        self.num_ctx = max(2048, min(num_ctx, 32768))

    async def list_models(self) -> list[str]:
        data = await self._get(f"{self.base_url}/api/tags", {}, timeout_s=5)
        return sorted(str(m["name"]) for m in data.get("models", []))

    async def generate(self, request: AIRequest, model: str) -> AIResponse:
        messages = []
        if request.system:
            messages.append({"role": "system", "content": request.system})
        messages.append({"role": "user", "content": request.prompt})
        payload: dict[str, Any] = {
            "model": model, "messages": messages, "stream": False, "think": False,
            "options": {"temperature": request.temperature,
                        "num_predict": request.max_output_tokens, "num_ctx": self.num_ctx},
        }
        if request.json_mode:
            payload["format"] = "json"
        # queue here, not inside Ollama: the HTTP timeout then measures generation only
        async with local_slots(self.base_url, self.max_parallel):
            data, latency = await self._post(f"{self.base_url}/api/chat", payload, {},
                                             max(request.timeout_s, 300))
        text = strip_reasoning(str((data.get("message") or {}).get("content") or ""))
        return AIResponse(text, self.name, model, self.quota_group, latency,
                          data.get("prompt_eval_count"), data.get("eval_count"))
