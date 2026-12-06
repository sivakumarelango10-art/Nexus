"""Local FastAPI service (binds to 127.0.0.1). Read endpoints + a guarded discovery trigger."""

from __future__ import annotations

import asyncio
import os
from collections import Counter
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, ConfigDict
from sqlalchemy import or_, select

from nexus import __version__, audit
from nexus.config import Settings
from nexus.db.models import DiscoveryRun, Repository, RepositoryScan
from nexus.db.session import Database
from nexus.github.auth import resolve_credential
from nexus.github.client import GitHubClient
from nexus.inventory.service import DiscoverySummary, run_discovery


class LanguageOut(BaseModel):
    language: str
    bytes: int


class RepositoryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    full_name: str
    name: str
    owner: str
    html_url: str
    description: str | None
    homepage: str | None
    topics: list[str]
    visibility: str
    is_private: bool
    is_fork: bool
    is_archived: bool
    default_branch: str | None
    primary_language: str | None
    size_kb: int
    stargazers: int
    open_issues: int | None
    open_pr_count: int | None
    branch_count: int | None
    workflow_count: int | None
    default_branch_protected: bool | None
    last_commit_sha: str | None
    last_commit_at: datetime | None
    last_commit_message: str | None
    pushed_at: datetime | None
    can_push: bool | None
    category: str
    category_confidence: float
    category_reasons: list[str]
    category_tags: list[str] | None
    stack_signals: list[str] | None
    operational_class: str
    operational_reasons: list[str]
    classification_override: str | None
    effective_class: str
    access_status: str
    enrichment_status: str
    enriched_at: datetime | None
    first_seen_at: datetime
    last_seen_at: datetime
    languages: list[LanguageOut]


class RunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    started_at: datetime
    finished_at: datetime | None
    status: str
    auth_mode: str
    scope: str
    login: str | None
    repos_seen: int
    repos_new: int
    repos_missing: int
    repos_enriched: int
    api_calls: int
    rate_limit_remaining: int | None
    error: str | None


class ScanOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    started_at: datetime
    finished_at: datetime | None
    status: str
    head_sha: str | None
    deep: bool
    health_score: int | None
    summary: dict[str, Any] | None
    steps: list[dict[str, Any]] | None
    error: str | None


class FindingOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    tool: str
    rule: str
    severity: str
    confidence: str
    category: str
    message: str
    path: str | None
    line: int | None
    status: str
    first_seen_at: datetime


ClientFactory = Callable[[Settings], GitHubClient]


def default_client_factory(settings: Settings) -> GitHubClient:
    credential = resolve_credential(settings.github_auth_mode, os.environ)
    return GitHubClient(credential, settings.github_api_url, settings.http_timeout_s)


def create_app(settings: Settings | None = None, db: Database | None = None,
               client_factory: ClientFactory = default_client_factory) -> FastAPI:
    settings = settings or Settings.load()
    database = db or Database(settings.database_url)
    discovery_lock = asyncio.Lock()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        database.create_all()
        yield
        if db is None:
            database.dispose()

    app = FastAPI(title="NEXUS AI", version=__version__, lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:3000", "http://127.0.0.1:3000"],
        allow_methods=["GET", "POST"],
        allow_headers=["*"],
    )

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        with database.session() as s:
            s.execute(select(1))
        return {"status": "ok", "version": __version__, "database": "ok"}

    @app.get("/api/repositories", response_model=list[RepositoryOut])
    def list_repositories(
        category: str | None = None,
        operational_class: str | None = None,
        q: str | None = Query(default=None, max_length=100),
        include_missing: bool = False,
    ) -> list[Repository]:
        stmt = select(Repository).order_by(Repository.full_name)
        if not include_missing:
            stmt = stmt.where(Repository.access_status == "accessible")
        if category:
            stmt = stmt.where(Repository.category == category)
        if operational_class:
            stmt = stmt.where(
                or_(Repository.classification_override == operational_class,
                    (Repository.classification_override.is_(None))
                    & (Repository.operational_class == operational_class))
            )
        if q:
            like = f"%{q.lower()}%"
            stmt = stmt.where(
                or_(Repository.full_name.ilike(like), Repository.description.ilike(like))
            )
        with database.session() as s:
            return list(s.scalars(stmt).all())

    @app.get("/api/repositories/{owner}/{name}", response_model=RepositoryOut)
    def get_repository(owner: str, name: str) -> Repository:
        with database.session() as s:
            repo = s.scalars(
                select(Repository).where(Repository.full_name == f"{owner}/{name}")
            ).first()
            if repo is None:
                raise HTTPException(404, "repository not in inventory")
            return repo

    def _repo_id(owner: str, name: str) -> int:
        with database.session() as s:
            repo_id = s.scalars(select(Repository.id).where(
                Repository.full_name == f"{owner}/{name}")).first()
        if repo_id is None:
            raise HTTPException(404, "repository not in inventory")
        return repo_id

    @app.get("/api/repositories/{owner}/{name}/scans", response_model=list[ScanOut])
    def list_scans(owner: str, name: str,
                   limit: int = Query(default=10, ge=1, le=100)) -> list[RepositoryScan]:
        repo_id = _repo_id(owner, name)
        with database.session() as s:
            return list(s.scalars(select(RepositoryScan).where(
                RepositoryScan.repository_id == repo_id
            ).order_by(RepositoryScan.id.desc()).limit(limit)))

    @app.get("/api/repositories/{owner}/{name}/findings", response_model=list[FindingOut])
    def list_findings(owner: str, name: str,
                      min_confidence: str = Query(default="probable",
                                                  pattern="^(confirmed|probable|smell|info)$"),
                      ) -> list[Any]:
        from nexus.intelligence.scan_service import open_findings

        _repo_id(owner, name)
        return open_findings(database, f"{owner}/{name}", min_confidence)

    @app.get("/api/inventory/summary")
    def summary() -> dict[str, Any]:
        with database.session() as s:
            repos = s.scalars(select(Repository)).all()
            last_run = s.scalars(
                select(DiscoveryRun).order_by(DiscoveryRun.id.desc()).limit(1)
            ).first()
        active = [r for r in repos if r.access_status == "accessible"]
        return {
            "total": len(active),
            "missing": len(repos) - len(active),
            "by_category": dict(Counter(r.category for r in active).most_common()),
            "by_operational_class": dict(Counter(r.effective_class for r in active).most_common()),
            "by_language": dict(
                Counter(r.primary_language or "None" for r in active).most_common()
            ),
            "by_visibility": dict(Counter(r.visibility for r in active).most_common()),
            "enrichment": dict(Counter(r.enrichment_status for r in active).most_common()),
            "last_run": RunOut.model_validate(last_run).model_dump() if last_run else None,
        }

    @app.get("/api/discovery/runs", response_model=list[RunOut])
    def runs(limit: int = Query(default=20, ge=1, le=200)) -> list[DiscoveryRun]:
        with database.session() as s:
            return list(
                s.scalars(select(DiscoveryRun).order_by(DiscoveryRun.id.desc()).limit(limit))
            )

    @app.post("/api/discovery/runs")
    async def trigger_discovery(enrich: bool = True) -> dict[str, Any]:
        if discovery_lock.locked():
            raise HTTPException(409, "a discovery run is already in progress")
        async with discovery_lock, client_factory(settings) as client:
            result: DiscoverySummary = await run_discovery(
                database, client, settings.github_owner, enrich=enrich,
                rate_reserve=settings.rate_limit_reserve,
            )
        return result.to_dict()

    @app.get("/api/audit/verify")
    def verify_audit() -> dict[str, Any]:
        with database.session() as s:
            result = audit.verify(s)
        return {"ok": result.ok, "entries": result.entries, "first_bad_id": result.first_bad_id,
                "reason": result.reason}

    return app
