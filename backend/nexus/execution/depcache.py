"""Shared dependency cache for sandbox install steps.

Installing the same packages again on every scan is slow on a home connection. The cache keeps
the package managers' own download caches in named Docker volumes, one per ecosystem:

    nexus-cache-npm-v1    npm's content-addressed cache (cacache)
    nexus-cache-pnpm-v1   pnpm's content-addressed store
    nexus-cache-pip-v1    pip's cache, used only for NEXUS's own scanner tools

Safety rules (the cache is shared by every repository, so one repository must never be able to
change what another one installs):

* The volume is mounted **only** into install steps in which no repository-controlled code runs:
  lockfile installs with `--ignore-scripts`, and only when the project has no `.npmrc` (it can
  point npm at an arbitrary `git` binary), no `.pnpmfile.cjs`/`.mjs` (pnpm hooks run even with
  `--ignore-scripts`) and no pnpm config dependencies. Otherwise the step runs uncached.
* It is never mounted while repository code runs (tests, lint, type checks, builds).
* npm and pnpm verify every package against its integrity hash when reading it from the cache,
  so a damaged entry is refused, not used. An integrity error wipes that ecosystem's volume and
  the step runs once more without the cache.
* Volumes are versioned (`CACHE_VERSION`); bumping it abandons every old cache.
* Size is bounded (`NEXUS_DEP_CACHE_MAX_MB`): an ecosystem over its share is wiped (caches are
  reproducible downloads, never state). `NEXUS_DEP_CACHE=false` turns the cache off.

Hits and misses are counted per *cache key*: the ecosystem, image and the bytes of the lockfile.
A key seen before (with the same volume) is a hit; a changed lockfile is a new key, a miss.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import delete, select

from nexus.config import Settings
from nexus.db.models import SystemState
from nexus.db.session import Database
from nexus.execution.sandbox import NODE_IMAGE, PYTHON_IMAGE, DockerSandbox, SandboxError

log = logging.getLogger(__name__)
CACHE_VERSION = 1
PREFIX = "depcache:"
STATS_KEY = "depcache-stats"
TARGET = "/cache"
IMAGES = {"npm": NODE_IMAGE, "pnpm": NODE_IMAGE, "pip": PYTHON_IMAGE}
LOCKFILES = {"npm": "package-lock.json", "pnpm": "pnpm-lock.yaml"}
INTEGRITY_ERROR = re.compile(
    r"EINTEGRITY|ERR_PNPM_TARBALL_INTEGRITY|integrity checksum failed|"
    r"ERR_PNPM_BAD_TARBALL_SIZE|THESE PACKAGES DO NOT MATCH THE HASHES", re.IGNORECASE)


def volume_name(ecosystem: str) -> str:
    return f"nexus-cache-{ecosystem}-v{CACHE_VERSION}"


def cache_env(ecosystem: str) -> dict[str, str]:
    if ecosystem == "npm":
        return {"npm_config_cache": f"{TARGET}/npm"}
    if ecosystem == "pnpm":
        store = f"{TARGET}/store"
        return {"pnpm_config_store_dir": store, "npm_config_store_dir": store,
                "pnpm_config_cache_dir": f"{TARGET}/metadata",
                "npm_config_cache_dir": f"{TARGET}/metadata"}
    if ecosystem == "pip":
        return {"PIP_CACHE_DIR": f"{TARGET}/pip", "PIP_NO_CACHE_DIR": ""}  # "" unsets it
    raise ValueError(f"unknown cache ecosystem {ecosystem!r}")


def ineligible(ecosystem: str, project_dir: Path, root: Path) -> str | None:
    """Why this install may not use the shared cache (None: it may)."""
    if ecosystem == "pip":
        return None  # only NEXUS's fixed scanner-tool install uses it, run outside the repo
    lockfile = LOCKFILES.get(ecosystem)
    if lockfile is None:
        return f"{ecosystem} is not cached"
    if not (project_dir / lockfile).is_file():
        return f"no {lockfile}"
    for d in {project_dir, root}:
        if (d / ".npmrc").exists():
            return ".npmrc present (it can make the package manager run repository code)"
        if ecosystem == "pnpm":
            if (d / ".pnpmfile.cjs").exists() or (d / ".pnpmfile.mjs").exists():
                return ".pnpmfile present (pnpm hooks run during install)"
            ws = d / "pnpm-workspace.yaml"
            if ws.is_file():
                text = ws.read_text(encoding="utf-8", errors="replace")
                if "configDependencies" in text or "pnpmfile" in text.lower():
                    return "pnpm config dependencies or pnpmfile in pnpm-workspace.yaml"
    return None


def cache_key(ecosystem: str, image: str, material: bytes) -> str:
    h = hashlib.sha256()
    for part in (f"v{CACHE_VERSION}", ecosystem, image):
        h.update(part.encode() + b"\0")
    h.update(material)
    return h.hexdigest()[:40]


def key_material(ecosystem: str, project_dir: Path, script: str) -> bytes:
    if ecosystem == "pip":
        return script.encode()  # the fixed tool list
    return (project_dir / LOCKFILES[ecosystem]).read_bytes()


@dataclass(frozen=True)
class CacheUse:
    ecosystem: str
    key: str
    hit: bool
    mounts: tuple[tuple[str, str], ...]
    env: dict[str, str]

    def log_entry(self) -> dict[str, Any]:
        return {"ecosystem": self.ecosystem, "key": self.key[:12],
                "result": "hit" if self.hit else "miss"}


class DependencyCache:
    def __init__(self, settings: Settings, db: Database | None,
                 sandbox: DockerSandbox | None = None) -> None:
        self.settings, self.db = settings, db
        self.box = sandbox or DockerSandbox()

    @property
    def enabled(self) -> bool:
        return self.settings.dep_cache

    # ------------------------------------------------------------------ use
    def acquire(self, ecosystem: str, project_dir: Path, script: str,
                repository: str | None = None) -> CacheUse:
        """Make the volume ready and record the use. Raises SandboxError if Docker refuses."""
        image = IMAGES[ecosystem]
        key = cache_key(ecosystem, image, key_material(ecosystem, project_dir, script))
        self.box.ensure_owned_volume(volume_name(ecosystem), image)
        hit = self._record(ecosystem, key, repository)
        return CacheUse(ecosystem, key, hit, ((volume_name(ecosystem), TARGET),),
                        cache_env(ecosystem))

    def corrupted(self, ecosystem: str, detail: str) -> None:
        log.warning("dependency cache %s failed an integrity check; wiping it: %s",
                    ecosystem, detail[:200])
        self.wipe(ecosystem, reason="integrity")

    def wipe(self, ecosystem: str, reason: str) -> None:
        self.box.destroy(volume_name(ecosystem))
        if self.db is None:
            return
        with self.db.session() as s:
            for row in s.scalars(select(SystemState).where(SystemState.key.like(f"{PREFIX}%"))):
                if json.loads(row.value).get("ecosystem") == ecosystem:
                    s.delete(row)
            self._bump(s, f"wiped_{reason}")

    def enforce_limit(self) -> dict[str, Any]:
        """Wipe any ecosystem whose volume exceeds its share of NEXUS_DEP_CACHE_MAX_MB."""
        share = self.settings.dep_cache_max_mb / len(IMAGES)
        sizes: dict[str, float | None] = {}
        wiped: list[str] = []
        for eco, image in IMAGES.items():
            inspect = self.box._run([self.box._docker, "volume", "inspect",  # noqa: SLF001
                                     volume_name(eco)], timeout_s=30)
            if not inspect.ok:
                continue
            size = self.box.volume_size_mb(volume_name(eco), image)
            sizes[eco] = size
            if size is not None and size > share:
                self.wipe(eco, reason="size")
                wiped.append(eco)
        return {"sizes_mb": sizes, "share_mb": round(share), "wiped": wiped}

    # ------------------------------------------------------------------ stats
    def stats(self) -> dict[str, Any]:
        out: dict[str, Any] = {"enabled": self.enabled, "version": CACHE_VERSION,
                               "max_mb": self.settings.dep_cache_max_mb, "keys": {},
                               "counters": {}}
        if self.db is None:
            return out
        with self.db.session() as s:
            for row in s.scalars(select(SystemState).where(SystemState.key.like(f"{PREFIX}%"))):
                entry = json.loads(row.value)
                eco = out["keys"].setdefault(entry["ecosystem"], {"keys": 0, "hits": 0})
                eco["keys"] += 1
                eco["hits"] += int(entry.get("hits", 0))
            counters = s.get(SystemState, STATS_KEY)
            if counters is not None:
                out["counters"] = json.loads(counters.value)
        return out

    def clear(self) -> list[str]:
        for eco in IMAGES:
            self.box.destroy(volume_name(eco))
        if self.db is not None:
            with self.db.session() as s:
                s.execute(delete(SystemState).where(SystemState.key.like(f"{PREFIX}%")))
                self._bump(s, "cleared")
        return [volume_name(e) for e in IMAGES]

    # ------------------------------------------------------------------ internals
    def _record(self, ecosystem: str, key: str, repository: str | None) -> bool:
        if self.db is None:
            return False
        now = datetime.now(UTC).isoformat(timespec="seconds")
        with self.db.session() as s:
            row = s.get(SystemState, PREFIX + key)
            if row is None:
                s.add(SystemState(key=PREFIX + key, value=json.dumps({
                    "ecosystem": ecosystem, "hits": 0, "first_seen": now, "last_used": now,
                    "repository": repository})))
                self._bump(s, "misses")
                return False
            entry = json.loads(row.value)
            entry["hits"] = int(entry.get("hits", 0)) + 1
            entry["last_used"] = now
            row.value = json.dumps(entry)
            self._bump(s, "hits")
            return True

    @staticmethod
    def _bump(s: Any, counter: str) -> None:
        row = s.get(SystemState, STATS_KEY)
        data = json.loads(row.value) if row is not None else {}
        data[counter] = int(data.get(counter, 0)) + 1
        if row is None:
            s.add(SystemState(key=STATS_KEY, value=json.dumps(data)))
        else:
            row.value = json.dumps(data)


def is_integrity_error(text: str) -> bool:
    return bool(INTEGRITY_ERROR.search(text))


__all__ = ["DependencyCache", "SandboxError", "cache_env", "cache_key", "ineligible",
           "is_integrity_error", "volume_name"]
