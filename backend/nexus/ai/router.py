"""Central AI router: one interface over Gemini, Groq and Ollama.

Policy (deterministic, see docs/AI_PROVIDER_ROUTING.md):
  * private content → Ollama only, unless the repository is in NEXUS_CLOUD_AI_ALLOWED_REPOS
  * every prompt is secret-redacted before it is sent anywhere
  * a 429 cools down the whole *provider* by default (NEXUS_AI_QUOTA_SCOPE=provider): no other
    key, project or account of that provider is tried to get around the limit; a different
    provider (or local Ollama) serves the request instead. Extra quota groups are standby for
    outages (5xx, network), never for rate limits. NEXUS_AI_QUOTA_SCOPE=group is an explicit
    opt-in for groups that are genuinely separate entitlements (e.g. separately billed
    organisations); it is the operator's responsibility that this complies with provider terms
  * models are discovered at runtime; configured names are preferences, not assumptions
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import select

from nexus.ai.keys import KeySlot, load_slots
from nexus.ai.models import AIRequest, AIResponse, ProviderError, RouteAttempt, RoutingFailure
from nexus.ai.providers.adapters import GeminiProvider, GroqProvider, OllamaProvider
from nexus.ai.providers.base import Provider, pick_model
from nexus.config import Settings
from nexus.db.models import AIUsage
from nexus.db.session import Database
from nexus.redaction import redact

log = logging.getLogger(__name__)

# Preference order per complexity. Each entry: (provider, model tier)
ROUTES: dict[str, list[tuple[str, str]]] = {
    "high": [("gemini", "deep"), ("groq", "deep"), ("gemini", "fast"), ("ollama", "local")],
    "medium": [("groq", "deep"), ("gemini", "fast"), ("groq", "fast"), ("ollama", "local")],
    "low": [("ollama", "local"), ("groq", "fast"), ("gemini", "fast")],
}
MODEL_HINTS = {
    ("gemini", "deep"): ("pro", "flash"),
    ("gemini", "fast"): ("flash-lite", "flash"),
    ("groq", "deep"): ("70b", "gpt-oss-120b", "qwen", "llama-4"),
    ("groq", "fast"): ("8b", "instant", "gpt-oss-20b"),
    ("ollama", "local"): ("coder", "qwen", "llama"),
}


CLOUD = ("gemini", "groq")
OFFLINE_PAUSE_S = 60.0


@dataclass
class Candidate:
    provider: Provider
    tier: str


class QuotaManager:
    """Cooldowns per quota group (in-memory), a circuit breaker for outages, and persistent
    usage records.

    * 429: cool down for the provider's Retry-After, or back off 60 s, 120 s, … 15 min when it
      sends none. Never counted as an outage and never a reason to try another key.
    * outage (timeout, network error, 5xx): after `threshold` consecutive failures the group's
      circuit opens for `breaker_s` (doubling on each reopening, at most 15 min). After the
      cooldown one trial request goes through (half-open); a failure reopens it at once, a
      success closes it.
    """

    def __init__(self, db: Database | None, clock: Callable[[], float] = time.monotonic, *,
                 threshold: int = 3, breaker_s: float = 120.0, max_s: float = 900.0) -> None:
        self.db = db
        self.clock = clock
        self.threshold, self.breaker_s, self.max_s = max(1, threshold), breaker_s, max_s
        self._cooldown_until: dict[str, float] = {}
        self._failures: dict[str, int] = {}
        self._opens: dict[str, int] = {}
        self._rate_hits: dict[str, int] = {}

    def available(self, group: str) -> bool:
        return self.clock() >= self._cooldown_until.get(group, 0.0)

    def cooldown(self, group: str, seconds: float) -> None:
        self._cooldown_until[group] = self.clock() + max(seconds, 1.0)

    def failure(self, group: str) -> bool:
        """Record an outage-type failure; True when this opened (or reopened) the circuit."""
        count = self._failures.get(group, 0) + 1
        self._failures[group] = count
        if count < self.threshold:
            return False
        opens = self._opens.get(group, 0) + 1
        self._opens[group] = opens
        self.cooldown(group, min(self.max_s, self.breaker_s * 2 ** (opens - 1)))
        self._failures[group] = self.threshold - 1  # half-open after the cooldown
        return True

    def success(self, group: str) -> None:
        for book in (self._failures, self._opens, self._rate_hits):
            book.pop(group, None)

    def rate_limit_delay(self, key: str, retry_after_s: float | None) -> float:
        hits = self._rate_hits.get(key, 0) + 1
        self._rate_hits[key] = hits
        if retry_after_s:
            return retry_after_s
        return min(self.max_s, 60.0 * 2 ** (hits - 1))

    def breaker(self, group: str) -> str:
        if self._opens.get(group):
            return "open" if not self.available(group) else "half-open"
        return "closed"

    def cooldowns(self) -> dict[str, float]:
        now = self.clock()
        return {g: round(t - now, 1) for g, t in self._cooldown_until.items() if t > now}

    def record(self, provider: str, model: str, group: str, task: str, ok: bool,
               response: AIResponse | None = None, error: ProviderError | None = None) -> None:
        if self.db is None:
            return
        with self.db.session() as s:
            s.add(AIUsage(
                provider=provider, model=model, quota_group=group, task=task, ok=ok,
                status_code=error.status if error else 200,
                latency_ms=response.latency_ms if response else None,
                input_tokens=response.input_tokens if response else None,
                output_tokens=response.output_tokens if response else None,
                error=redact(str(error))[:300] if error else None,
            ))


class AIRouter:
    def __init__(self, settings: Settings, db: Database | None = None,
                 transport: httpx.AsyncBaseTransport | None = None,
                 slots: list[KeySlot] | None = None, use_keyring: bool = True,
                 online: Callable[[], bool] | None = None) -> None:
        self.settings = settings
        self._online = online or self._probe_internet
        env = settings.env
        self.quota = QuotaManager(
            db, threshold=_int(env.get("NEXUS_AI_BREAKER_THRESHOLD"), 3),
            breaker_s=float(_int(env.get("NEXUS_AI_BREAKER_COOLDOWN_S"), 120)))
        scope = (env.get("NEXUS_AI_QUOTA_SCOPE") or "provider").strip().lower()
        self.quota_scope = scope if scope in ("provider", "group") else "provider"
        self.preferred = {
            ("gemini", "deep"): env.get("GEMINI_MODEL_DEEP") or "gemini-2.5-pro",
            ("gemini", "fast"): env.get("GEMINI_MODEL_FAST") or "gemini-2.5-flash",
            ("groq", "deep"): env.get("GROQ_MODEL_DEEP") or "llama-3.3-70b-versatile",
            ("groq", "fast"): env.get("GROQ_MODEL_FAST") or "llama-3.1-8b-instant",
            ("ollama", "local"): env.get("OLLAMA_MODEL") or "qwen3:4b",
        }
        self._discovery_errors: dict[str, str] = {}
        slots = slots if slots is not None else load_slots(env, use_keyring=use_keyring)
        self.providers: dict[str, list[Provider]] = {"gemini": [], "groq": [], "ollama": []}
        # One provider instance per *quota group*: first key of a group represents the group.
        seen_groups: set[str] = set()
        for slot in slots:
            if slot.quota_group in seen_groups:
                continue
            seen_groups.add(slot.quota_group)
            if slot.provider == "gemini":
                self.providers["gemini"].append(GeminiProvider(slot, transport))
            elif slot.provider == "groq":
                self.providers["groq"].append(GroqProvider(slot, transport))
        self.providers["ollama"].append(OllamaProvider(
            env.get("OLLAMA_BASE_URL") or "http://127.0.0.1:11434", transport,
            max_parallel=_int(env.get("NEXUS_OLLAMA_MAX_PARALLEL"), 1),
            num_ctx=_int(env.get("NEXUS_OLLAMA_NUM_CTX"), 8192)))

        self._resume_cooldowns(db)

    def _resume_cooldowns(self, db: Database | None) -> None:
        """A new worker process does not ask a provider again that just said "no credit left"
        (402, asked hourly) or "too many requests" (429, five minutes)."""
        if db is None:
            return
        now = datetime.now(UTC)
        with db.session() as s:
            rows = list(s.execute(select(AIUsage.quota_group, AIUsage.status_code,
                                         AIUsage.created_at).where(
                AIUsage.created_at >= now - timedelta(hours=1)).order_by(AIUsage.id)))
        latest = {group: (status, at) for group, status, at in rows}
        for provider in (p for name in CLOUD for p in self.providers[name]):
            status, at = latest.get(provider.quota_group, (None, now))
            wait = {402: 3600.0, 429: 300.0}.get(status or 0, 0.0)
            at = at if at.tzinfo else at.replace(tzinfo=UTC)
            left = wait - (now - at).total_seconds()
            if left > 0:
                key = (f"provider:{provider.name}"
                       if status == 429 and self.quota_scope == "provider"
                       else provider.quota_group)
                self.quota.cooldown(key, left)

    # ---------------------------------------------------------------- quota
    def usable(self, provider: Provider) -> bool:
        return (self.quota.available(provider.quota_group)
                and self.quota.available(f"provider:{provider.name}"))

    def rate_limited(self, provider: Provider, retry_after_s: float | None) -> float:
        """A 429 is the provider saying "slow down": honour it for every key we hold there."""
        key = (f"provider:{provider.name}" if self.quota_scope == "provider"
               else provider.quota_group)
        seconds = self.quota.rate_limit_delay(key, retry_after_s)
        self.quota.cooldown(key, seconds)
        return seconds

    # ---------------------------------------------------------------- planning
    def cloud_allowed(self, request: AIRequest, repo: str | None) -> bool:
        if request.privacy == "public":
            return True
        if not repo:
            return False
        # GitHub names ignore letter case, so "Owner/Repo" and "owner/repo" are one repository
        allowed = {entry.lower() for entry in self.settings.cloud_ai_allowed_repos}
        return "*" in allowed or repo.lower() in allowed

    def candidates(self, request: AIRequest, repo: str | None = None) -> list[Candidate]:
        allow_cloud = self.cloud_allowed(request, repo)
        out: list[Candidate] = []
        for provider_name, tier in ROUTES[request.complexity]:
            if provider_name != "ollama" and not allow_cloud:
                continue
            for provider in self.providers[provider_name]:
                if self.usable(provider):
                    out.append(Candidate(provider, tier))
        if not any(c.provider.name == "ollama" for c in out):
            out += [Candidate(p, "local") for p in self.providers["ollama"]]
        return out

    async def resolve_model(self, provider: Provider, tier: str) -> str | None:
        preferred = self.preferred[(provider.name, tier)]
        try:
            available = await provider.models()
        except ProviderError as exc:
            log.warning("model discovery failed for %s: %s", provider.name, exc)
            self._discovery_errors[provider.quota_group] = f"model discovery failed: {exc}"
            if exc.status == 429:
                self.rate_limited(provider, exc.retry_after_s)
            elif exc.status in (401, 402, 403):
                self.quota.cooldown(provider.quota_group, 3600)
            elif exc.retryable:
                await self._outage(provider, exc)
            return None
        return pick_model(available, preferred, MODEL_HINTS[(provider.name, tier)])

    # ---------------------------------------------------------------- execution
    async def generate(self, request: AIRequest, repo: str | None = None) -> AIResponse:
        safe = AIRequest(**{**request.__dict__, "prompt": redact(request.prompt),
                            "system": redact(request.system) if request.system else None})
        failure = RoutingFailure(request.task)
        tried: set[tuple[str, str]] = set()
        outage_counts: dict[tuple[str, str], int] = {}
        unavailable_models: set[tuple[str, str]] = set()
        excluded = frozenset(m for m in safe.exclude_models if m)
        deferred: list[tuple[Candidate, str]] = []
        all_candidates = self.candidates(safe, repo)
        for cand in all_candidates:
            provider = cand.provider
            if not self.usable(provider):
                continue
            model = await self.resolve_model(provider, cand.tier)
            if model is None:
                if (provider.quota_group, "?") not in tried:
                    tried.add((provider.quota_group, "?"))
                    failure.attempts.append(RouteAttempt(
                        provider.name, "?", provider.quota_group, False,
                        self._discovery_errors.get(provider.quota_group, "no suitable model")))
                continue
            if model in excluded:
                deferred.append((cand, model))
                continue
            response = await self._try_candidate(
                safe, provider, model, tried, outage_counts, unavailable_models, failure
            )
            if response is not None:
                return response
        for cand, model in deferred:
            provider = cand.provider
            if not self.usable(provider):
                continue
            response = await self._try_candidate(
                safe, provider, model, tried, outage_counts, unavailable_models, failure
            )
            if response is not None:
                return response
        raise failure

    async def _try_candidate(
        self,
        safe: AIRequest,
        provider: Provider,
        model: str,
        tried: set[tuple[str, str]],
        outage_counts: dict[tuple[str, str], int],
        unavailable_models: set[tuple[str, str]],
        failure: RoutingFailure,
    ) -> AIResponse | None:
        model_key = (provider.name, model)
        if model_key in unavailable_models or outage_counts.get(model_key, 0) >= 2:
            return None
        if (provider.quota_group, model) in tried:
            return None
        tried.add((provider.quota_group, model))
        try:
            response = await provider.generate(safe, model)
        except ProviderError as exc:
            failure.attempts.append(RouteAttempt(provider.name, model, provider.quota_group,
                                                 False, str(exc)))
            self.quota.record(provider.name, model, provider.quota_group, safe.task,
                              False, error=exc)
            if exc.status == 429:
                self.rate_limited(provider, exc.retry_after_s)
            elif exc.status in (401, 402, 403):  # wrong key or no credit left: ask hourly
                self.quota.cooldown(provider.quota_group, 3600)
            elif exc.status == 404:
                unavailable_models.add(model_key)
            elif exc.retryable:  # timeout, network error, 5xx: the provider is unwell
                outage_counts[model_key] = outage_counts.get(model_key, 0) + 1
                await self._outage(provider, exc)
            return None
        if not response.text.strip():
            empty_err = ProviderError(provider.name, "empty text", retryable=False)
            failure.attempts.append(RouteAttempt(provider.name, model, provider.quota_group,
                                                 False, "empty text"))
            self.quota.record(provider.name, model, provider.quota_group, safe.task,
                              False, response=response, error=empty_err)
            return None
        self.quota.record(provider.name, model, provider.quota_group, safe.task, True,
                          response=response)
        self.quota.success(provider.quota_group)
        self.quota.success(f"provider:{provider.name}")
        return response

    def _probe_internet(self) -> bool:
        from nexus.orchestrator.conditions import internet_available

        return internet_available(self.settings, 3.0)

    async def _outage(self, provider: Provider, exc: ProviderError) -> None:
        # No answer at all from a cloud provider: if the PC is offline, skip every cloud provider
        # for a minute, so the local model answers at once and nobody's outage is counted.
        if exc.status is None and provider.name in CLOUD and \
                not await asyncio.to_thread(self._online):
            log.info("offline: using the local model for the next %.0f s", OFFLINE_PAUSE_S)
            for name in CLOUD:
                self.quota.cooldown(f"provider:{name}", OFFLINE_PAUSE_S)
            return
        if self.quota.failure(provider.quota_group):
            log.warning("circuit opened for %s (%s): repeated timeouts/5xx/network errors",
                        provider.name, provider.quota_group)

    async def status(self) -> list[dict[str, object]]:
        rows: list[dict[str, object]] = []
        for name, providers in self.providers.items():
            if not providers:
                rows.append({"provider": name, "configured": False})
            for p in providers:
                try:
                    models = await p.models(refresh=True)
                    healthy, err = True, None
                except ProviderError as exc:
                    models, healthy, err = [], False, str(exc)
                rows.append({
                    "provider": name, "configured": True, "quota_group": p.quota_group,
                    "healthy": healthy, "models": len(models),
                    "cooldown_s": max((v for k, v in self.quota.cooldowns().items()
                                       if k in (p.quota_group, f"provider:{name}")),
                                      default=None),
                    "quota_scope": self.quota_scope,
                    "breaker": self.quota.breaker(p.quota_group),
                    "resolved": {tier: pick_model(models, self.preferred[(name, tier)],
                                                  MODEL_HINTS[(name, tier)])
                                 for (pn, tier) in MODEL_HINTS if pn == name},
                    "error": err,
                })
        return rows


def _int(value: str | None, default: int) -> int:
    try:
        return int(value) if value not in (None, "") else default
    except ValueError:
        return default
