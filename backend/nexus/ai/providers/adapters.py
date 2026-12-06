"""Gemini, Groq and Ollama adapters (REST)."""

from __future__ import annotations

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


class OllamaProvider(Provider):
    name = "ollama"
    quota_group = "local"

    def __init__(self, base_url: str, transport: httpx.AsyncBaseTransport | None = None) -> None:
        super().__init__(transport)
        self.base_url = base_url.rstrip("/")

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
                        "num_predict": request.max_output_tokens, "num_ctx": 8192},
        }
        if request.json_mode:
            payload["format"] = "json"
        data, latency = await self._post(f"{self.base_url}/api/chat", payload, {},
                                         max(request.timeout_s, 300))
        text = str((data.get("message") or {}).get("content") or "")
        return AIResponse(text, self.name, model, self.quota_group, latency,
                          data.get("prompt_eval_count"), data.get("eval_count"))
