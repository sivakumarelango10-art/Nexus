"""Shared HTTP plumbing for provider adapters."""

from __future__ import annotations

import math
import time
from typing import Any

import httpx

from nexus.ai.models import AIRequest, AIResponse, ProviderError


class Provider:
    name: str = "base"
    quota_group: str = "local"

    def __init__(
        self,
        transport: httpx.AsyncBaseTransport | None = None,
        *,
        model_cache_ttl_s: float = 3600.0,
    ) -> None:
        self._transport = transport
        self._models: list[str] | None = None
        self._models_loaded_at: float = 0.0
        self._model_cache_ttl_s = model_cache_ttl_s

    async def list_models(self) -> list[str]:
        raise NotImplementedError

    async def generate(self, request: AIRequest, model: str) -> AIResponse:
        raise NotImplementedError

    async def health_check(self) -> bool:
        try:
            return bool(await self.models(refresh=True))
        except ProviderError:
            return False

    async def models(self, *, refresh: bool = False) -> list[str]:
        now = time.monotonic()
        stale = (
            self._models is None
            or (now - self._models_loaded_at) >= self._model_cache_ttl_s
        )
        if refresh or stale:
            self._models = await self.list_models()
            self._models_loaded_at = now
        return list(self._models or [])

    def client(self, timeout_s: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=timeout_s, transport=self._transport)

    async def _post(self, url: str, payload: dict[str, Any], headers: dict[str, str],
                    timeout_s: float) -> tuple[dict[str, Any], int]:
        start = time.monotonic()
        try:
            async with self.client(timeout_s) as http:
                resp = await http.post(url, json=payload, headers=headers)
        except httpx.TimeoutException as exc:
            raise ProviderError(self.name, "timeout", None) from exc
        except httpx.TransportError as exc:
            raise ProviderError(self.name, f"network error: {exc.__class__.__name__}") from exc
        latency = int((time.monotonic() - start) * 1000)
        if resp.status_code == 429:
            delay = _parse_retry_after(resp.headers.get("retry-after"))
            raise ProviderError(self.name, "rate limited", 429, delay)
        if resp.status_code in (401, 403):
            raise ProviderError(self.name, "authentication/permission error", resp.status_code,
                                retryable=False)
        if resp.status_code >= 400:
            raise ProviderError(self.name, f"HTTP {resp.status_code}: {_err(resp)}",
                                resp.status_code, retryable=resp.status_code >= 500)
        try:
            return resp.json(), latency
        except ValueError as exc:
            raise ProviderError(self.name, "invalid JSON response") from exc

    async def _get(self, url: str, headers: dict[str, str],
                   timeout_s: float = 15) -> dict[str, Any]:
        try:
            async with self.client(timeout_s) as http:
                resp = await http.get(url, headers=headers)
        except httpx.HTTPError as exc:
            raise ProviderError(self.name, f"network error: {exc.__class__.__name__}") from exc
        if resp.status_code == 429:
            delay = _parse_retry_after(resp.headers.get("retry-after"))
            raise ProviderError(self.name, "rate limited", 429, delay)
        if resp.status_code in (401, 403):
            raise ProviderError(
                self.name,
                "authentication/permission error",
                resp.status_code,
                retryable=False,
            )
        if resp.status_code >= 400:
            raise ProviderError(self.name, f"HTTP {resp.status_code}: {_err(resp)}",
                                resp.status_code, retryable=resp.status_code >= 500)
        try:
            return resp.json()
        except ValueError as exc:
            raise ProviderError(self.name, "invalid JSON response") from exc


def _parse_retry_after(raw: str | None) -> float | None:
    if not raw:
        return None
    text = raw.strip()
    try:
        val = float(text)
    except ValueError:
        return None
    if not math.isfinite(val) or val < 0:
        return None
    return val


def _err(resp: httpx.Response) -> str:
    try:
        data = resp.json()
    except ValueError:
        return resp.text[:200]
    err = data.get("error") if isinstance(data, dict) else None
    if isinstance(err, dict):
        return str(err.get("message", err))[:200]
    return str(err or data)[:200]


def pick_model(available: list[str], preferred: str, hints: tuple[str, ...]) -> str | None:
    """Preferred model if offered, else the first available model matching a hint, in order."""
    if not available:
        return None
    if preferred in available:
        return preferred
    for hint in hints:
        matches = sorted((m for m in available if hint in m), reverse=True)
        if matches:
            return matches[0]
    return None
