"""Typed request/response objects for the AI router."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

Complexity = Literal["low", "medium", "high"]
Privacy = Literal["public", "private"]


@dataclass(frozen=True)
class AIRequest:
    task: str  # e.g. "explain_failure", "generate_patch", "review", "project_idea"
    prompt: str
    system: str | None = None
    complexity: Complexity = "medium"
    privacy: Privacy = "private"  # private code never leaves the machine unless allowed
    max_output_tokens: int = 2048
    temperature: float = 0.2
    json_mode: bool = False
    timeout_s: float = 120.0
    exclude_models: tuple[str, ...] = ()


@dataclass(frozen=True)
class AIResponse:
    text: str
    provider: str
    model: str
    quota_group: str
    latency_ms: int
    input_tokens: int | None = None
    output_tokens: int | None = None


@dataclass
class ProviderError(Exception):
    provider: str
    message: str
    status: int | None = None
    retry_after_s: float | None = None
    retryable: bool = True

    def __str__(self) -> str:
        return f"{self.provider}: {self.message} (status={self.status})"


@dataclass
class RouteAttempt:
    provider: str
    model: str
    quota_group: str
    ok: bool
    error: str | None = None


@dataclass
class RoutingFailure(Exception):
    task: str
    attempts: list[RouteAttempt] = field(default_factory=list)

    def __str__(self) -> str:
        tried = ", ".join(f"{a.provider}/{a.model}: {a.error}" for a in self.attempts) or "none"
        return f"no AI provider could serve '{self.task}' (tried: {tried})"
