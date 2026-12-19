"""Read-only GitHub REST client with pagination, retries and rate-limit tracking.

Phase 1 guarantee: only GET and HEAD can be sent. Write operations will live in a separate,
policy-gated writer (Phase 5).
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx

from nexus import __version__
from nexus.github.auth import GitHubCredential

log = logging.getLogger(__name__)

API_VERSION = "2022-11-28"
READ_METHODS = frozenset({"GET", "HEAD"})
MAX_PAGES = 50
RATE_LIMIT_BODY_TOKENS = ("rate limit", "abuse detection", "too many requests")


class ReadOnlyViolation(RuntimeError):
    """Raised when code attempts a non-read request through the read-only client."""


class GitHubError(RuntimeError):
    def __init__(self, status: int, message: str, path: str) -> None:
        super().__init__(f"GitHub API {status} on {path}: {message}")
        self.status = status
        self.path = path


class RateLimitExhausted(GitHubError):
    pass


@dataclass
class RateLimitState:
    limit: int | None = None
    remaining: int | None = None
    reset_epoch: int | None = None


Sleep = Callable[[float], Awaitable[None]]


class GitHubClient:
    def __init__(
        self,
        credential: GitHubCredential,
        base_url: str = "https://api.github.com",
        timeout_s: float = 20.0,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Sleep = asyncio.sleep,
        max_attempts: int = 3,
    ) -> None:
        if credential.purpose in ("clone", "write"):
            raise ReadOnlyViolation(
                f"GitHub {credential.purpose}-scoped credential cannot be used with read client"
            )
        if credential.authenticated and credential.purpose != "read":
            raise ReadOnlyViolation(
                "authenticated GitHub read client requires an explicit 'read'-scoped "
                "credential (legacy untagged credentials are prohibited)"
            )
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": f"nexus-ai/{__version__}",
            **credential.headers(),
        }
        self.credential = credential
        self.rate = RateLimitState()
        self.calls = 0
        self._sleep = sleep
        self._max_attempts = max_attempts
        self._http = httpx.AsyncClient(
            base_url=base_url, headers=headers, timeout=timeout_s, transport=transport,
            follow_redirects=True,
        )

    async def __aenter__(self) -> GitHubClient:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    # ------------------------------------------------------------------ core
    async def request(
        self, method: str, path: str, params: dict[str, Any] | None = None
    ) -> httpx.Response:
        method = method.upper()
        if method not in READ_METHODS:
            raise ReadOnlyViolation(f"{method} {path} refused: client is read-only in Phase 1")

        attempt = 0
        while True:
            attempt += 1
            try:
                response = await self._http.request(method, path, params=params)
            except httpx.TransportError as exc:
                if attempt >= self._max_attempts:
                    raise GitHubError(0, f"network error: {exc.__class__.__name__}", path) from exc
                await self._sleep(2 ** (attempt - 1))
                continue

            self.calls += 1
            self._track_rate(response)

            if response.status_code >= 500 and attempt < self._max_attempts:
                await self._sleep(2 ** (attempt - 1))
                continue

            if response.status_code in (403, 429):
                msg = _message(response)
                msg_lower = msg.lower()
                retry_after = response.headers.get("retry-after")
                is_rate_msg = any(tok in msg_lower for tok in RATE_LIMIT_BODY_TOKENS)
                if self.rate.remaining == 0:
                    raise RateLimitExhausted(response.status_code, "primary rate limit hit", path)
                if retry_after is not None:
                    try:
                        parsed_delay = float(retry_after)
                        delay = (
                            parsed_delay
                            if math.isfinite(parsed_delay) and parsed_delay >= 0.0
                            else 61.0
                        )
                    except ValueError:
                        delay = 61.0
                    if delay <= 60 and attempt < self._max_attempts:
                        await self._sleep(delay)
                        continue
                    raise RateLimitExhausted(
                        response.status_code,
                        f"secondary rate limit, retry after {delay}s",
                        path,
                    )
                if response.status_code == 429 or is_rate_msg:
                    raise RateLimitExhausted(
                        response.status_code, f"GitHub rate limit: {msg}", path
                    )
            return response

    def _track_rate(self, response: httpx.Response) -> None:
        h = response.headers
        try:
            if "x-ratelimit-remaining" in h:
                self.rate.remaining = int(h["x-ratelimit-remaining"])
            if "x-ratelimit-limit" in h:
                self.rate.limit = int(h["x-ratelimit-limit"])
            if "x-ratelimit-reset" in h:
                self.rate.reset_epoch = int(h["x-ratelimit-reset"])
        except ValueError:
            log.warning("unparseable rate-limit headers on %s", response.request.url.path)

    # --------------------------------------------------------------- helpers
    async def get_json(
        self, path: str, params: dict[str, Any] | None = None, allow: tuple[int, ...] = ()
    ) -> Any | None:
        """GET and decode JSON. Statuses in ``allow`` return ``None`` instead of raising."""
        response = await self.request("GET", path, params)
        if response.status_code in allow:
            return None
        if response.status_code >= 400:
            raise GitHubError(response.status_code, _message(response), path)
        return response.json()

    async def paginate(self, path: str, params: dict[str, Any] | None = None) -> list[Any]:
        items: list[Any] = []
        next_url: str | None = path
        query: dict[str, Any] | None = {"per_page": 100, **(params or {})}
        pages = 0
        while next_url:
            pages += 1
            if pages > MAX_PAGES:
                log.warning("pagination stopped at %d pages for %s", MAX_PAGES, path)
                break
            response = await self.request("GET", next_url, query)
            if response.status_code >= 400:
                raise GitHubError(response.status_code, _message(response), path)
            page = response.json()
            if not isinstance(page, list):
                raise GitHubError(response.status_code, "expected a JSON array", path)
            items.extend(page)
            next_url = response.links.get("next", {}).get("url")
            query = None  # the `next` URL already carries the query string
        return items

    async def count(self, path: str, params: dict[str, Any] | None = None,
                    allow: tuple[int, ...] = (404, 409)) -> int | None:
        """Count list items cheaply: request one item per page and read ``rel="last"``."""
        response = await self.request("GET", path, {**(params or {}), "per_page": 1})
        if response.status_code in allow:
            return None
        if response.status_code >= 400:
            raise GitHubError(response.status_code, _message(response), path)
        last = response.links.get("last", {}).get("url")
        if last:
            page = parse_qs(urlparse(last).query).get("page", ["1"])[0]
            return int(page)
        data = response.json()
        return len(data) if isinstance(data, list) else 0

    async def authenticated_login(self) -> str | None:
        if not self.credential.authenticated:
            return None
        data = await self.get_json("/user")
        return str(data["login"]) if data else None

    async def rate_limit(self) -> dict[str, Any]:
        """``/rate_limit`` does not count against the primary limit."""
        data = await self.get_json("/rate_limit")
        return dict(data.get("resources", {}).get("core", {})) if data else {}


def _message(response: httpx.Response) -> str:
    try:
        data = response.json()
    except ValueError:
        data = None
    if isinstance(data, dict) and data.get("message") is not None:
        return str(data["message"])
    return response.text[:300] or response.reason_phrase
