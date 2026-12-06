"""Local embeddings through Ollama (`nomic-embed-text` by default). No paid service.

`nomic-embed-text` expects a task prefix: `search_document: ` for what is stored and
`search_query: ` for what is asked. Ollama returns L2-normalised vectors, so cosine similarity is
a dot product. When Ollama is unreachable, `embed` returns None and recall falls back to lexical
matching; entries stored meanwhile are embedded later by `nexus memory reindex`.
"""

from __future__ import annotations

import logging
import math
from array import array
from typing import Protocol

import httpx

from nexus.config import Settings

log = logging.getLogger(__name__)

DEFAULT_MODEL = "nomic-embed-text"


class Embedder(Protocol):
    model: str

    def embed(self, texts: list[str], *, query: bool) -> list[list[float]] | None: ...


class OllamaEmbedder:
    def __init__(self, base_url: str, model: str = DEFAULT_MODEL, *, timeout_s: float = 60,
                 transport: httpx.BaseTransport | None = None) -> None:
        self.base_url, self.model = base_url.rstrip("/"), model
        self._timeout, self._transport = timeout_s, transport
        self._down_until = 0.0

    def embed(self, texts: list[str], *, query: bool) -> list[list[float]] | None:
        import time

        if not texts:
            return []
        if time.monotonic() < self._down_until:
            return None
        prefix = "search_query: " if query else "search_document: "
        try:
            with httpx.Client(timeout=self._timeout, transport=self._transport) as http:
                resp = http.post(f"{self.base_url}/api/embed", json={
                    "model": self.model, "input": [prefix + t[:6000] for t in texts]})
            resp.raise_for_status()
            vectors = resp.json().get("embeddings")
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("embedding with %s failed: %s", self.model, exc.__class__.__name__)
            self._down_until = time.monotonic() + 60  # do not stall every call for a minute
            return None
        if not isinstance(vectors, list) or len(vectors) != len(texts):
            return None
        return [normalise([float(x) for x in v]) for v in vectors]


def normalise(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vector)) or 1.0
    return [x / norm for x in vector]


def pack(vector: list[float]) -> bytes:
    return array("f", vector).tobytes()


def unpack(blob: bytes) -> list[float]:
    out = array("f")
    out.frombytes(blob)
    return out.tolist()


def cosine(a: list[float], b: list[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    return sum(x * y for x, y in zip(a, b, strict=True))


_cache: dict[tuple[str, str], OllamaEmbedder] = {}


def embedder_for(settings: Settings) -> Embedder | None:
    """The configured embedder, or None when embeddings are switched off."""
    env = settings.env
    if (env.get("NEXUS_MEMORY_EMBEDDINGS") or "ollama").strip().lower() == "off":
        return None
    base = env.get("OLLAMA_BASE_URL") or "http://127.0.0.1:11434"
    model = env.get("NEXUS_MEMORY_EMBED_MODEL") or DEFAULT_MODEL
    key = (base, model)
    if key not in _cache:
        _cache[key] = OllamaEmbedder(base, model)
    return _cache[key]
