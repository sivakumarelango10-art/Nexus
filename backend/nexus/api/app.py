"""Local FastAPI service (binds to 127.0.0.1). Read endpoints + a guarded discovery trigger."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import os
from collections import Counter
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy import or_, select

from nexus import __version__, audit
from nexus.agents.workflows import agents_overview, goal_detail
from nexus.api.routes.chat import chat_router
from nexus.api.routes.self_care import self_care_router
from nexus.api.routes.voice import voice_router
from nexus.chat import ChatService
from nexus.config import Settings
from nexus.db.models import (
    AuditLog,
    DiscoveryRun,
    Job,
    ProjectIdea,
    RepairJob,
    Repository,
    RepositoryScan,
)
from nexus.db.session import Database
from nexus.db.validators import UNICODE_WHITESPACE_STR
from nexus.github.auth import CredentialError, resolve_read_credential
from nexus.github.client import GitHubClient
from nexus.inventory.service import DiscoverySummary, run_discovery
from nexus.maintenance import Maintenance
from nexus.notify.service import summary as notify_summary
from nexus.redaction import redact
from nexus.research import ResearchService
from nexus.updater import Updater
from nexus.voice import VoiceService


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
    evidence: str | None = None


class TriageIn(BaseModel):
    status: str
    reason: str = ""


class ReasonIn(BaseModel):
    reason: str = ""


class GlobalAutonomyIn(BaseModel):
    reason: str = ""
    mode: int | None = None
    default_mode: int | None = None
    operations: dict[str, str] | None = None


class RepoPolicyIn(BaseModel):
    """Only the fields present in the request change; an explicit null resets one to inherit."""

    reason: str = ""
    mode: int | None = None
    operations: dict[str, str] | None = None
    repair_categories: list[str] | None = None
    max_risk: str | None = None
    max_files: int | None = None
    max_lines: int | None = None
    max_prs_per_day: int | None = None
    rollback: str | None = None
    note: str | None = None


class DecisionIn(BaseModel):
    decision: str
    reason: str = ""


class GoalIn(BaseModel):
    kind: str
    repository: str
    finding_id: int | None = None
    rescan: bool = False
    reason: str = ""


class MemoryIn(BaseModel):
    kind: str
    content: str
    title: str | None = None
    repository: str | None = None


class CorrectionIn(BaseModel):
    content: str
    reason: str = ""


AGENT_STATES = {"discover": "discovering", "scan": "scanning", "repair": "repairing",
                "merge_pending": "reviewing", "create_project": "creating",
                "approval": "repairing", "agents": "coordinating"}


def build_state(settings: Settings, database: Database) -> dict[str, Any]:
    """Everything the command center renders, derived only from real backend records."""
    with database.session() as s:
        running = s.scalars(select(Job).where(Job.status == "running").order_by(Job.id)).first()
        jobs = list(s.scalars(select(Job).order_by(Job.id.desc()).limit(12)))
        repairs = list(s.scalars(select(RepairJob).order_by(RepairJob.id.desc()).limit(8)))
        ideas = list(s.scalars(select(ProjectIdea).order_by(ProjectIdea.score.desc()).limit(5)))
        repos = list(s.scalars(select(Repository).where(
            Repository.access_status == "accessible")))
        counts: dict[str, int] = {}
        for (status,) in s.execute(select(Job.status)).all():
            counts[status] = counts.get(status, 0) + 1
        names = {r.id: r.full_name for r in repos}
        stopped = settings.stop_file.exists()
        agent = "stopped" if stopped else (
            AGENT_STATES.get(running.kind, "working") if running else "idle")
        scored = [r.health_score for r in repos if r.health_score is not None]
        return {
            "version": __version__,
            "agent": {"state": agent, "job": running.kind if running else None,
                      "target": running.target if running else None,
                      "since": running.updated_at.isoformat() if running else None},
            "stop": stopped,
            "queue": counts,
            "jobs": [{"id": j.id, "kind": j.kind, "target": j.target, "status": j.status,
                      "attempts": j.attempts, "error": (j.error or "")[:200],
                      "updated_at": j.updated_at.isoformat()} for j in jobs],
            "repairs": [{"id": r.id, "repository": names.get(r.repository_id), "status": r.status,
                         "risk": r.risk_tier, "pr_url": r.pr_url, "model": r.model,
                         "updated_at": r.updated_at.isoformat()} for r in repairs],
            "ideas": [{"id": i.id, "name": i.name, "title": i.title, "score": i.score,
                       "status": i.status, "repository": i.repo_full_name} for i in ideas],
            "portfolio": {
                "repositories": len(repos), "scanned": len(scored),
                "average_health": round(sum(scored) / len(scored), 1) if scored else None,
                "by_category": dict(Counter(r.category for r in repos).most_common()),
            },
            "notifications": notify_summary(database),
            "autonomy": _autonomy_brief(settings, database),
            "agents": agents_overview(database),
        }


def _autonomy_brief(settings: Settings, database: Database) -> dict[str, Any]:
    from nexus.autonomy.approvals import pending_count
    from nexus.core.policy import AutonomyPolicy

    g = AutonomyPolicy(settings, database).global_settings()
    return {"mode": g["mode"], "mode_name": g["mode_name"], "default_mode": g["default_mode"],
            "pending_approvals": pending_count(database)}


log = logging.getLogger(__name__)
ClientFactory = Callable[[Settings], GitHubClient]


def default_client_factory(settings: Settings) -> GitHubClient:
    credential = resolve_read_credential(settings.github_auth_mode, os.environ)
    return GitHubClient(credential, settings.github_api_url, settings.http_timeout_s)


RECOVERY_REQUEST_KEY = "cycle_recovery_requested_at"  # same key as launch.REQUEST_KEY
RECOVERY_COOLDOWN = timedelta(minutes=2)


def create_app(settings: Settings | None = None, db: Database | None = None,
               client_factory: ClientFactory = default_client_factory,
               health_interval_s: float = 300,
               recovery_launcher: Callable[[Settings], int] | None = None,
               worker_launcher: Callable[[Settings, Database], int | None] | None = None,
               chat_ai_factory: Callable[[], Any] | None = None,
               voice_client_factory: Callable[[], Any] | None = None,
               research: ResearchService | None = None,
               updater: Updater | None = None) -> FastAPI:
    settings = settings or Settings.load()
    database = db or Database(settings.database_url)
    discovery_lock = asyncio.Lock()
    chat = ChatService(settings, database, chat_ai_factory, research)
    voice = VoiceService(settings, database, voice_client_factory)
    updater = updater or Updater(settings, database, client_factory=client_factory)
    maintenance = Maintenance(settings, database, worker_launcher=worker_launcher)

    async def health_loop() -> None:
        """Startup + periodic: detect missed/interrupted cycles and stalled jobs, retry
        pending alert deliveries. Runs in a thread; any error is logged, never raised."""
        from nexus.autonomy.approvals import expire_stale
        from nexus.notify.service import cleanup, deliver_pending
        from nexus.orchestrator.cycle import check_cycle_health

        def once() -> None:
            check_cycle_health(database, settings)
            expire_stale(database)  # also while no cycle runs, e.g. during an emergency stop
            if settings.cycle_auto_recover:
                from nexus.orchestrator.cycle import assess_recovery
                from nexus.orchestrator.launch import request_automatic_recovery

                plan = assess_recovery(database, settings)
                request_automatic_recovery(database, settings, plan, actor="api",
                                           launcher=recovery_launcher)
            from nexus.ops import daily_contribution
            from nexus.orchestrator import monitor

            updater.settle()  # the result of an update that restarted NEXUS
            daily_contribution.check_sync(database, settings)  # 30-min cooldown inside
            monitor.tick(settings, database, launcher=worker_launcher)
            deliver_pending(database, settings)
            cleanup(database, settings)

        while True:
            try:
                await asyncio.to_thread(once)
            except Exception:  # noqa: BLE001
                log.exception("health loop pass failed")
            await asyncio.sleep(health_interval_s)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        database.create_all()
        task = asyncio.create_task(health_loop()) if health_interval_s > 0 else None
        yield
        await chat.shutdown()
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        if db is None:
            database.dispose()

    app = FastAPI(title="NEXUS AI", version=__version__, lifespan=lifespan)
    allowed_api_hosts = {
        "127.0.0.1", "localhost", "::1", "[::1]", "testserver",
        settings.api_host.strip().lower(),
    }

    @app.middleware("http")
    async def reject_dns_rebinding(request: Request, call_next: Callable[..., Any]) -> Any:
        raw_host = (request.headers.get("host") or "").strip().lower()
        if raw_host:
            host_only = (
                raw_host[: raw_host.index("]") + 1]
                if raw_host.startswith("[") and "]" in raw_host
                else raw_host.split(":", 1)[0]
            )
            if host_only not in allowed_api_hosts:
                return JSONResponse(status_code=403, content={"detail": "host not allowed"})
        return await call_next(request)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:3000", "http://127.0.0.1:3000"],
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type", "X-Nexus-Token"],
    )

    @app.exception_handler(Exception)
    async def crashed(request: Request, exc: Exception) -> JSONResponse:
        """A bug: keep the traceback in NEXUS's own log, where self-repair reads it."""
        log.error("%s %s failed", request.method, request.url.path, exc_info=exc)
        return JSONResponse(status_code=500, content={"detail": "NEXUS had an internal error; "
                                                      "see Updates & self-repair"})

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        with database.session() as s:
            s.execute(select(1))
        return {"status": "ok", "version": __version__, "database": "ok"}

    @app.get("/api/diagnostics")
    def diagnostics(probe: bool = Query(default=False)) -> dict[str, Any]:
        """The `nexus doctor` report. Without `probe` it reads the database, files and the
        number of stored AI keys; with it, it also asks Docker, Ollama and Windows Task
        Scheduler (a few seconds)."""
        from nexus.ops.diagnostics import collect

        return collect(settings, database, probe=probe)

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

    def require_token(token: str | None) -> None:
        """Every state-changing endpoint needs X-Nexus-Token. Fails closed: without a configured
        NEXUS_API_TOKEN these endpoints are disabled, because a custom header is also what stops
        other websites in the user's browser from calling them (no CORS preflight otherwise)."""
        expected = settings.api_token
        if not expected:
            raise HTTPException(503, "control endpoints are disabled: set NEXUS_API_TOKEN")
        if not token or not hmac.compare_digest(token.encode(), expected.encode()):
            raise HTTPException(401, "missing or invalid X-Nexus-Token")

    app.include_router(chat_router(chat, require_token))
    app.include_router(voice_router(voice, require_token))
    app.include_router(self_care_router(updater, maintenance, require_token))

    @app.post("/api/findings/{finding_id}/triage")
    def triage(finding_id: int, body: TriageIn,
               x_nexus_token: str | None = Header(default=None)) -> dict[str, Any]:
        """Mark a finding false_positive / accepted_risk (with a reason) or reopen it."""
        from nexus.intelligence.triage import TriageError, triage_finding

        require_token(x_nexus_token)
        try:
            return triage_finding(database, finding_id, body.status, body.reason,
                                  actor="dashboard")
        except TriageError as exc:
            raise HTTPException(404 if "does not exist" in str(exc) else 400, str(exc)) from None

    @app.post("/api/discovery/runs")
    async def trigger_discovery(enrich: bool = True,
                                x_nexus_token: str | None = Header(default=None)
                                ) -> dict[str, Any]:
        require_token(x_nexus_token)
        if discovery_lock.locked():
            raise HTTPException(409, "a discovery run is already in progress")
        try:
            client = client_factory(settings)
        except CredentialError as exc:
            raise HTTPException(503, redact(str(exc))) from None
        async with discovery_lock, client:
            result: DiscoverySummary = await run_discovery(
                database, client, settings.github_owner, enrich=enrich,
                rate_reserve=settings.rate_limit_reserve,
            )
        return result.to_dict()

    @app.get("/api/state")
    def state() -> dict[str, Any]:
        return build_state(settings, database)

    @app.get("/api/events")
    async def events(request: Request) -> StreamingResponse:
        async def stream() -> AsyncIterator[str]:
            last = ""
            ticks = 0
            while not await request.is_disconnected():
                payload = json.dumps(await asyncio.to_thread(build_state, settings, database),
                                     default=str)
                if payload != last:
                    last = payload
                    yield f"event: state\ndata: {payload}\n\n"
                elif ticks % 5 == 0:
                    # an event, not a comment: the page can tell a quiet stream from a dead one
                    yield "event: ping\ndata: {}\n\n"
                ticks += 1
                await asyncio.sleep(2)

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.get("/api/jobs")
    def jobs(limit: int = Query(default=50, ge=1, le=500)) -> list[dict[str, Any]]:
        with database.session() as s:
            return [{"id": j.id, "kind": j.kind, "target": j.target, "status": j.status,
                     "attempts": j.attempts, "max_attempts": j.max_attempts, "error": j.error,
                     "result": j.result, "created_at": j.created_at, "updated_at": j.updated_at}
                    for j in s.scalars(select(Job).order_by(Job.id.desc()).limit(limit))]

    @app.post("/api/jobs/{job_id}/cancel")
    def cancel_job(job_id: int,
                   x_nexus_token: str | None = Header(default=None)) -> dict[str, Any]:
        """Cancel a queued job, or ask a running scan to stop between sandbox steps."""
        from nexus.orchestrator.queue import JobQueue

        require_token(x_nexus_token)
        state = JobQueue(database).request_cancel(job_id)
        with database.session() as s:
            audit.append(s, "dashboard", "job.cancel_requested", None,
                         {"job_id": job_id, "state": state})
        if state == "missing":
            raise HTTPException(404, "no such job")
        if state not in ("cancelled", "requested"):
            raise HTTPException(409, f"job is {state}")
        return {"id": job_id, "state": state}

    @app.get("/api/repairs")
    def repairs(limit: int = Query(default=50, ge=1, le=500)) -> list[dict[str, Any]]:
        with database.session() as s:
            return [{"id": r.id, "repository_id": r.repository_id, "finding_id": r.finding_id,
                     "status": r.status, "risk_tier": r.risk_tier, "risk_reasons": r.risk_reasons,
                     "explanation": r.explanation, "diff": r.diff, "pr_url": r.pr_url,
                     "merge_sha": r.merge_sha, "gate": r.gate, "verification": r.verification,
                     "model": r.model, "error": r.error, "updated_at": r.updated_at}
                    for r in s.scalars(select(RepairJob).order_by(RepairJob.id.desc())
                                       .limit(limit))]

    @app.get("/api/ideas")
    def ideas() -> list[dict[str, Any]]:
        with database.session() as s:
            return [{"id": i.id, "name": i.name, "title": i.title, "template": i.template,
                     "score": i.score, "score_reasons": i.score_reasons, "status": i.status,
                     "repository": i.repo_full_name, "roadmap": i.roadmap}
                    for i in s.scalars(select(ProjectIdea).order_by(ProjectIdea.score.desc()))]

    @app.get("/api/policy")
    def policy() -> dict[str, Any]:
        from nexus.core.policy import WritePolicy

        wp = WritePolicy(settings, database)
        s_scope = wp.scan_scope()
        return {
            "write_scope": sorted(wp.write_scope()),
            "scan_scope": sorted(s_scope) if s_scope is not None else None,
            "auto_merge": settings.auto_merge, "max_prs_per_day": settings.max_prs_per_day,
            "max_new_repos_per_week": settings.max_new_repos_per_week,
            "new_repo_visibility": settings.new_repo_visibility,
            "sandbox": {"cpus": settings.sandbox_cpus, "memory": settings.sandbox_memory,
                        "timeout_s": settings.sandbox_timeout_s},
            "stop": settings.stop_file.exists(),
        }

    ai_cache: dict[str, Any] = {}

    # ------------------------------------------------------------------ autonomy
    from nexus.autonomy import approvals as approval_store
    from nexus.core.policy import AutonomyError, AutonomyPolicy
    from nexus.core.policy import autonomy as autonomy_rules

    def autonomy() -> AutonomyPolicy:
        return AutonomyPolicy(settings, database)

    def repo_name(owner: str, name: str) -> str:
        full = f"{owner}/{name}"
        if not all(part and len(part) <= 100 and all(c.isalnum() or c in "-_." for c in part)
                   for part in (owner, name)):
            raise HTTPException(400, "invalid repository name")
        return full

    @app.get("/api/autonomy")
    def autonomy_overview() -> dict[str, Any]:
        pol = autonomy()
        return {
            "global": pol.global_settings(),
            "create_repo": pol.global_operation("create_repo").to_dict(),
            "modes": [{"mode": m, "name": n, "summary": autonomy_rules.MODE_SUMMARY[m],
                       "operations": autonomy_rules.MODE_DEFAULTS[m]}
                      for m, n in autonomy_rules.MODES.items()],
            "operations": list(autonomy_rules.OPERATIONS),
            "categories": list(autonomy_rules.REPAIR_CATEGORIES),
            "defaults": {**autonomy_rules.DEFAULT_LIMITS,
                         "repair_categories": list(autonomy_rules.DEFAULT_REPAIR_CATEGORIES)},
            "repositories": [e.to_dict() for e in pol.effective_all()],
        }

    @app.get("/api/autonomy/repositories/{owner}/{name}")
    def autonomy_repo(owner: str, name: str) -> dict[str, Any]:
        return autonomy().effective(repo_name(owner, name)).to_dict()

    @app.post("/api/autonomy/global")
    def autonomy_global(body: GlobalAutonomyIn,
                        x_nexus_token: str | None = Header(default=None)) -> dict[str, Any]:
        require_token(x_nexus_token)
        try:
            return autonomy().set_global("dashboard", body.reason, mode=body.mode,
                                         default_mode=body.default_mode,
                                         operations=body.operations)
        except AutonomyError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post("/api/autonomy/repositories/{owner}/{name}")
    def autonomy_set_repo(owner: str, name: str, body: RepoPolicyIn,
                          x_nexus_token: str | None = Header(default=None)) -> dict[str, Any]:
        require_token(x_nexus_token)
        fields = {k: getattr(body, k) for k in body.model_fields_set if k != "reason"}
        try:
            return autonomy().set_repository(repo_name(owner, name), "dashboard", body.reason,
                                             fields=fields)
        except AutonomyError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post("/api/autonomy/repositories/{owner}/{name}/reset")
    def autonomy_reset_repo(owner: str, name: str, body: ReasonIn,
                            x_nexus_token: str | None = Header(default=None)) -> dict[str, Any]:
        require_token(x_nexus_token)
        full = repo_name(owner, name)
        try:
            removed = autonomy().reset_repository(full, "dashboard", body.reason)
        except AutonomyError as exc:
            raise HTTPException(400, str(exc)) from None
        return {"removed": removed, "effective": autonomy().effective(full).to_dict()}

    @app.post("/api/autonomy/kill")
    def autonomy_kill(body: ReasonIn,
                      x_nexus_token: str | None = Header(default=None)) -> dict[str, Any]:
        from nexus.autonomy.control import kill_switch

        require_token(x_nexus_token)
        if len(body.reason.strip()) < autonomy_rules.MIN_REASON:
            raise HTTPException(400, "a reason of at least 5 characters is required")
        try:
            return kill_switch(settings, database, "dashboard", body.reason.strip())
        except AutonomyError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get("/api/approvals")
    def list_approvals(status: str | None = Query(default=None, max_length=10),
                       limit: int = Query(default=50, ge=1, le=200)) -> list[dict[str, Any]]:
        rows = approval_store.list_approvals(database, status, limit)
        jobs = [r["subject_id"] for r in rows if r["kind"] in ("branch_push", "open_pr", "merge")
                and r["subject_id"]]
        with database.session() as s:
            diffs = {j.id: (j.diff or "")[:20_000] for j in s.scalars(
                select(RepairJob).where(RepairJob.id.in_(jobs)))} if jobs else {}
        for r in rows:
            r["diff"] = diffs.get(r["subject_id"]) if r["kind"] != "create_repo" else None
        return rows

    @app.post("/api/approvals/{approval_id}/decide")
    def decide_approval(approval_id: int, body: DecisionIn,
                        x_nexus_token: str | None = Header(default=None)) -> dict[str, Any]:
        from nexus.autonomy.control import spawn_worker
        from nexus.core.policy import PolicyViolation
        from nexus.orchestrator.queue import JobQueue

        require_token(x_nexus_token)
        if body.decision == "approve" and settings.stop_file.exists():
            # approved now, it could not be queued and would never be carried out
            raise HTTPException(409, "the emergency stop is on, so an approved action could not "
                                     "run; clear the stop first, then approve")
        try:
            row = approval_store.decide(database, approval_id, body.decision, "dashboard",
                                        body.reason)
        except approval_store.ApprovalError as exc:
            text = str(exc)
            code = 404 if "does not exist" in text else 409 if (
                "already" in text or "expired" in text) else 400
            raise HTTPException(code, text) from None
        job_id = worker_pid = None
        if row["status"] == "approved":
            try:
                job_id = JobQueue(database, settings=settings).enqueue(
                    "approval", f"approval#{approval_id}", {"approval_id": approval_id},
                    priority=5)
            except PolicyViolation as exc:
                raise HTTPException(409, str(exc)) from None
            worker_pid = (worker_launcher or spawn_worker)(settings, database)
        return {"approval": row, "job_id": job_id, "worker_started": worker_pid is not None}

    @app.post("/api/approvals/{approval_id}/renew")
    def renew_approval(approval_id: int, body: ReasonIn,
                       x_nexus_token: str | None = Header(default=None)) -> dict[str, Any]:
        """Ask again for a new repository whose request expired unanswered. Other kinds are
        pinned to a diff or commit, so NEXUS has to prepare those again itself."""
        from nexus.creator.service import CreatorError, request_creation

        require_token(x_nexus_token)
        old = approval_store.get(database, approval_id)
        if old is None:
            raise HTTPException(404, f"approval {approval_id} does not exist")
        if old["kind"] != "create_repo" or old["status"] != "expired" or not old["subject_id"]:
            raise HTTPException(409, "only an expired request for a new repository can be asked "
                                     "again; NEXUS asks again itself for other changes")
        try:
            new_id = request_creation(database, settings, int(old["subject_id"]))
        except (CreatorError, approval_store.ApprovalError) as exc:
            raise HTTPException(409, str(exc)) from None
        with database.session() as s:
            audit.append(s, "dashboard", "approval.renewed", old["repository"],
                         {"approval_id": new_id, "replaces": approval_id,
                          "reason": body.reason.strip()[:300]})
        return {"approval": approval_store.get(database, new_id)}

    @app.get("/api/agents")
    def agents() -> dict[str, Any]:
        return agents_overview(database)

    @app.get("/api/agents/goals/{goal_id}")
    def agent_goal(goal_id: int) -> dict[str, Any]:
        detail = goal_detail(database, goal_id)
        if detail is None:
            raise HTTPException(404, "no such goal")
        return detail

    @app.post("/api/agents/goals")
    def start_agent_goal(body: GoalIn,
                         x_nexus_token: str | None = Header(default=None)) -> dict[str, Any]:
        from nexus.agents.workflows import start_goal
        from nexus.autonomy.control import spawn_worker
        from nexus.core.policy import PolicyViolation
        from nexus.orchestrator.queue import JobQueue

        require_token(x_nexus_token)
        if len(body.reason.strip()) < 5:
            raise HTTPException(400, "a reason of at least 5 characters is required")
        if body.kind not in ("repo_review", "repair"):
            raise HTTPException(400, "kind must be repo_review or repair")
        with database.session() as s:
            repo = s.scalars(select(Repository).where(
                Repository.full_name == body.repository)).first()
            if repo is None:
                raise HTTPException(404, "repository is not in the inventory")
            full = repo.full_name
        params: dict[str, Any] = {"reason": body.reason.strip()[:300]}
        if body.finding_id is not None:
            params["finding_id"] = body.finding_id
        if body.rescan:
            params["rescan"] = True
        try:
            goal_id, created = start_goal(settings, database, body.kind, full,
                                          requested_by="dashboard", params=params)
            job_id = JobQueue(database, settings=settings).enqueue(
                "agents", priority=40, max_attempts=2)
        except PolicyViolation as exc:
            raise HTTPException(409, str(exc)) from None
        worker_pid = (worker_launcher or spawn_worker)(settings, database)
        return {"goal_id": goal_id, "created": created, "job_id": job_id,
                "worker_started": worker_pid is not None}

    @app.post("/api/agents/goals/{goal_id}/cancel")
    def cancel_agent_goal(goal_id: int, body: ReasonIn,
                          x_nexus_token: str | None = Header(default=None)) -> dict[str, Any]:
        from nexus.agents.store import AgentStore

        require_token(x_nexus_token)
        if len(body.reason.strip()) < 5:
            raise HTTPException(400, "a reason of at least 5 characters is required")
        result = AgentStore(database).cancel_goal(goal_id, "dashboard", body.reason.strip())
        if result == "missing":
            raise HTTPException(404, "no such goal")
        if result not in ("requested",):
            raise HTTPException(409, f"goal is already {result}")
        return {"goal_id": goal_id, "result": result}

    @app.get("/api/fleet")
    def fleet(days: int = Query(default=7, ge=1, le=90)) -> dict[str, Any]:
        from nexus.intelligence.fleet import fleet_status

        return fleet_status(database, fresh_days=days)

    @app.get("/api/memory")
    def memory(q: str = Query(default="", max_length=500),
               repository: str | None = Query(default=None, max_length=255),
               kind: str | None = Query(default=None, max_length=24),
               limit: int = Query(default=30, ge=1, le=200)) -> dict[str, Any]:
        from nexus.memory import service as mem
        from nexus.memory.embeddings import embedder_for

        if kind is not None and kind not in mem.KINDS:
            raise HTTPException(400, "unknown memory kind")
        if q.strip():
            found = mem.recall(database, q, repository=repository, embedder=embedder_for(settings),
                               kinds=[kind] if kind else None, limit=min(limit, 50),
                               touch=False)
            return {"mode": "search", "entries": [r.to_dict() for r in found]}
        return {"mode": "list", "entries": mem.list_entries(database, repository=repository,
                                                            kind=kind, limit=limit)}

    @app.get("/api/memory/stats")
    def memory_stats() -> dict[str, Any]:
        from nexus.memory import service as mem

        return {**mem.stats(database), "kinds": mem.KINDS}

    @app.post("/api/memory")
    def add_memory(body: MemoryIn,
                   x_nexus_token: str | None = Header(default=None)) -> dict[str, Any]:
        from nexus.memory import service as mem
        from nexus.memory.embeddings import embedder_for

        require_token(x_nexus_token)
        if body.kind not in mem.KINDS or body.kind == "execution":
            raise HTTPException(400, "kind must be one of the memory kinds (not execution)")
        repo = None
        if body.repository:
            with database.session() as s:
                found = s.scalars(select(Repository).where(
                    Repository.full_name == body.repository)).first()
                if found is None:
                    raise HTTPException(404, "repository is not in the inventory")
                repo = found.full_name
        try:
            entry_id, created = mem.remember(
                database, kind=body.kind, title=body.title or body.content[:80],
                content=body.content, source="user:dashboard", repository=repo, approved=True,
                embedder=embedder_for(settings), actor="dashboard")
        except mem.MemoryError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"id": entry_id, "created": created}

    @app.post("/api/memory/{entry_id}/correct")
    def correct_memory(entry_id: int, body: CorrectionIn,
                       x_nexus_token: str | None = Header(default=None)) -> dict[str, Any]:
        from nexus.memory import service as mem
        from nexus.memory.embeddings import embedder_for

        require_token(x_nexus_token)
        try:
            new_id = mem.correct(database, entry_id, body.content, reason=body.reason,
                                 actor="dashboard", embedder=embedder_for(settings))
        except KeyError as exc:
            raise HTTPException(404, "no such memory") from exc
        except mem.MemoryError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"id": entry_id, "corrected_by": new_id}

    @app.post("/api/memory/{entry_id}/forget")
    def forget_memory(entry_id: int, body: ReasonIn,
                      x_nexus_token: str | None = Header(default=None)) -> dict[str, Any]:
        from nexus.memory import service as mem

        require_token(x_nexus_token)
        try:
            done = mem.forget(database, entry_id, reason=body.reason, actor="dashboard")
        except mem.MemoryError as exc:
            raise HTTPException(400, str(exc)) from exc
        if not done:
            raise HTTPException(404, "no such memory")
        return {"id": entry_id, "forgotten": True}

    @app.get("/api/autonomy/history")
    def autonomy_history(limit: int = Query(default=50, ge=1, le=500)) -> list[dict[str, Any]]:
        with database.session() as s:
            rows = s.scalars(select(AuditLog).where(or_(
                AuditLog.action.like("autonomy.%"), AuditLog.action.like("approval.%"),
                AuditLog.action.like("emergency.%"))).order_by(AuditLog.id.desc()).limit(limit))
            return [{"id": a.id, "at": a.created_at, "actor": a.actor, "action": a.action,
                     "target": a.target, "details": a.details} for a in rows]

    @app.get("/api/ai/status")
    async def ai_status() -> dict[str, Any]:
        """Provider health (cached 60 s so the dashboard never hammers providers)."""
        import time

        from nexus.ai.router import AIRouter

        now = time.monotonic()
        if ai_cache.get("at", -1e9) + 60 < now:
            router = AIRouter(settings, database)
            ai_cache.update(at=now, providers=await router.status())
        return {"providers": ai_cache["providers"]}

    @app.post("/api/control/stop")
    def stop(x_nexus_token: str | None = Header(default=None)) -> dict[str, Any]:
        require_token(x_nexus_token)
        settings.stop_file.parent.mkdir(parents=True, exist_ok=True)
        settings.stop_file.write_text("stopped from dashboard\n", encoding="utf-8")
        with database.session() as s:
            audit.append(s, "api", "emergency.stop", None, {})
        return {"stop": True}

    @app.post("/api/control/resume")
    async def resume(
        request: Request,
        x_nexus_token: str | None = Header(default=None),
        x_nexus_proxy_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Clear the emergency stop. Requires a JSON object `{"reason": "...", "confirm": true}`
        (`reason`: non-empty, 1–500 characters after trimming Unicode whitespace, redacted before
        audit storage; `confirm`: strict boolean `true`; unexpected/forged fields such as `actor`,
        `source`, or `principal` are rejected with HTTP 400). Optionally accepts server-side header
        `X-Nexus-Proxy-Token: <NEXUS_DASHBOARD_PROXY_TOKEN>` to cryptographically verify
        dashboard-proxy attribution (`source_verified: true`). Verifies `STOP` is actually absent
        after unlinking and records `emergency.resume_requested`, `emergency.resume`,
        `emergency.resume_noop`, `emergency.resume_rejected`, or `emergency.resume_failed` in the
        audit chain.
        """
        max_reason = 500
        max_body_bytes = 16_384
        allowed_fields = frozenset({"reason", "confirm"})
        forged_id_fields = frozenset({
            "actor", "source", "principal", "requested_by", "identity", "user",
        })
        now_iso = datetime.now(UTC).isoformat()
        client_host = request.client.host if request.client else None
        proxy_expected = settings.dashboard_proxy_token
        source_verified = bool(
            proxy_expected
            and x_nexus_proxy_token
            and hmac.compare_digest(x_nexus_proxy_token.encode(), proxy_expected.encode())
        )
        request_source = "dashboard_proxy" if source_verified else "direct_api_or_local_proxy"
        audit_actor = "dashboard_proxy" if source_verified else "api"

        def record_resume_event(
            action: str,
            *,
            outcome: str,
            previous_stop: bool,
            resulting_stop: bool,
            confirm: bool | None,
            reason: str | None,
            principal: str,
            extra: dict[str, Any] | None = None,
        ) -> None:
            details: dict[str, Any] = {
                "operation": "resume",
                "outcome": outcome,
                "previous_stop": previous_stop,
                "resulting_stop": resulting_stop,
                "confirm": confirm,
                "reason": redact(reason) if reason is not None else None,
                "authenticated_principal": principal,
                "request_source": request_source,
                "source_verified": source_verified,
                "client_host": client_host,
                "timestamp": now_iso,
            }
            if extra:
                details.update(extra)
            with database.session() as s:
                audit.append(s, audit_actor, action, None, details)

        try:
            require_token(x_nexus_token)
        except HTTPException as exc:
            stopped_now = settings.stop_file.exists()
            record_resume_event(
                "emergency.resume_rejected",
                outcome="control_disabled" if exc.status_code == 503 else "unauthorized",
                previous_stop=stopped_now,
                resulting_stop=stopped_now,
                confirm=None,
                reason=None,
                principal="unauthenticated",
                extra={"status_code": exc.status_code},
            )
            raise

        principal = "api_token_owner"
        stopped_before = settings.stop_file.exists()
        raw_body = await request.body()
        if not raw_body or len(raw_body) > max_body_bytes:
            record_resume_event(
                "emergency.resume_rejected",
                outcome="invalid_body",
                previous_stop=stopped_before,
                resulting_stop=stopped_before,
                confirm=None,
                reason=None,
                principal=principal,
            )
            raise HTTPException(
                400, "resume requires a JSON object containing reason and confirm: true"
            )

        def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            out: dict[str, Any] = {}
            for key, value in pairs:
                if key in out:
                    raise ValueError("duplicate key")
                out[key] = value
            return out

        try:
            parsed: Any = json.loads(raw_body.decode("utf-8"), object_pairs_hook=_no_duplicates)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            parsed = None
        if not isinstance(parsed, dict):
            record_resume_event(
                "emergency.resume_rejected",
                outcome="invalid_body",
                previous_stop=stopped_before,
                resulting_stop=stopped_before,
                confirm=None,
                reason=None,
                principal=principal,
            )
            raise HTTPException(
                400, "resume requires a JSON object containing reason and confirm: true"
            )

        unexpected_raw = sorted(set(str(k) for k in parsed) - allowed_fields)
        if unexpected_raw:
            forged = sorted(set(unexpected_raw) & forged_id_fields)
            safe_keys = [redact(k)[:64] for k in unexpected_raw[:20]]
            record_resume_event(
                "emergency.resume_rejected",
                outcome="unexpected_fields",
                previous_stop=stopped_before,
                resulting_stop=stopped_before,
                confirm=None,
                reason=None,
                principal=principal,
                extra={"unexpected_fields": safe_keys, "forged_identity_fields": forged},
            )
            raise HTTPException(
                400, f"unexpected fields in resume request: {', '.join(safe_keys)}"
            )

        raw_confirm = parsed.get("confirm")
        confirm_val = raw_confirm if isinstance(raw_confirm, bool) else None
        if raw_confirm is not True:
            record_resume_event(
                "emergency.resume_rejected",
                outcome="missing_confirmation",
                previous_stop=stopped_before,
                resulting_stop=stopped_before,
                confirm=confirm_val,
                reason=None,
                principal=principal,
            )
            raise HTTPException(
                400, "explicit confirmation (confirm: true) is required to resume NEXUS"
            )

        raw_reason = parsed.get("reason")
        trimmed = raw_reason.strip(UNICODE_WHITESPACE_STR) if isinstance(raw_reason, str) else ""
        if not isinstance(raw_reason, str) or not trimmed:
            record_resume_event(
                "emergency.resume_rejected",
                outcome="missing_reason",
                previous_stop=stopped_before,
                resulting_stop=stopped_before,
                confirm=True,
                reason=None,
                principal=principal,
            )
            raise HTTPException(400, "a non-empty reason is required to resume NEXUS")
        if len(trimmed) > max_reason:
            record_resume_event(
                "emergency.resume_rejected",
                outcome="reason_too_long",
                previous_stop=stopped_before,
                resulting_stop=stopped_before,
                confirm=True,
                reason=None,
                principal=principal,
                extra={"reason_length": len(trimmed)},
            )
            raise HTTPException(400, f"reason must be at most {max_reason} characters")

        safe_reason = redact(trimmed)
        if not stopped_before:
            record_resume_event(
                "emergency.resume_noop",
                outcome="already_resumed",
                previous_stop=False,
                resulting_stop=False,
                confirm=True,
                reason=safe_reason,
                principal=principal,
            )
            return {
                "stop": False,
                "previous_stop": False,
                "status": "already_resumed",
                "reason": safe_reason,
            }

        record_resume_event(
            "emergency.resume_requested",
            outcome="requested",
            previous_stop=True,
            resulting_stop=True,
            confirm=True,
            reason=safe_reason,
            principal=principal,
        )
        try:
            settings.stop_file.unlink(missing_ok=True)
        except OSError as exc:
            stopped_after = settings.stop_file.exists()
            record_resume_event(
                "emergency.resume_failed",
                outcome="failed",
                previous_stop=True,
                resulting_stop=stopped_after,
                confirm=True,
                reason=safe_reason,
                principal=principal,
                extra={"error": redact(str(exc))[:300]},
            )
            raise HTTPException(
                500, "failed to clear emergency stop; STOP remains active"
            ) from None

        stopped_after = settings.stop_file.exists()
        if stopped_after:
            record_resume_event(
                "emergency.resume_failed",
                outcome="failed",
                previous_stop=True,
                resulting_stop=True,
                confirm=True,
                reason=safe_reason,
                principal=principal,
                extra={"error": "STOP file still present after unlink"},
            )
            raise HTTPException(500, "failed to clear emergency stop; STOP remains active")

        record_resume_event(
            "emergency.resume",
            outcome="resumed",
            previous_stop=True,
            resulting_stop=False,
            confirm=True,
            reason=safe_reason,
            principal=principal,
        )
        return {
            "stop": False,
            "previous_stop": True,
            "status": "resumed",
            "reason": safe_reason,
        }

    @app.get("/api/notifications")
    def list_notifications(status: str = Query(default="all", pattern="^(all|unread)$"),
                           limit: int = Query(default=50, ge=1, le=200)) -> list[dict[str, Any]]:
        from nexus.db.models import Notification
        from nexus.notify.service import to_dict

        with database.session() as s:
            query = select(Notification)
            if status == "unread":
                query = query.where(Notification.acknowledged_at.is_(None))
            rows = s.scalars(query.order_by(Notification.last_seen_at.desc(),
                                            Notification.id.desc()).limit(limit))
            return [to_dict(n) for n in rows]

    @app.get("/api/notifications/summary")
    def notifications_summary() -> dict[str, Any]:
        from nexus.notify.service import channel_minimums

        return {**notify_summary(database),
                "channels": {"dashboard": "INFO",
                             **{k: v.value for k, v in channel_minimums(settings).items()}},
                "muted": list(settings.notify_muted)}

    @app.get("/api/cycles")
    def cycles(limit: int = Query(default=10, ge=1, le=60)) -> list[dict[str, Any]]:
        from nexus.db.models import CycleRun

        with database.session() as s:
            rows = s.scalars(select(CycleRun).order_by(CycleRun.id.desc()).limit(limit))
            return [{"id": r.id, "trigger": r.trigger, "status": r.status,
                     "started_at": r.started_at.isoformat(),
                     "finished_at": r.finished_at.isoformat() if r.finished_at else None,
                     "heartbeat_at": r.heartbeat_at.isoformat(), "summary": r.summary,
                     "error": (r.error or "")[:300]} for r in rows]

    @app.get("/api/contributions")
    def contributions(limit: int = Query(default=30, ge=1, le=366)) -> dict[str, Any]:
        """The daily contribution check: one record per IST day, newest first."""
        from nexus.ops.daily_contribution import history

        return {"enabled": settings.daily_check, "time": settings.cycle_time,
                "days": history(database, limit)}

    @app.get("/api/cycles/recovery")
    def cycle_recovery() -> dict[str, Any]:
        """Interrupted runs and missed scheduled slots, with whether each can be caught up."""
        from nexus.db.models import SystemState
        from nexus.orchestrator.cycle import assess_recovery

        plan = assess_recovery(database, settings)
        with database.session() as s:
            row = s.get(SystemState, RECOVERY_REQUEST_KEY)
            plan["requested_at"] = row.value if row is not None else None
        plan["emergency_stop"] = settings.stop_file.exists()
        return plan

    @app.post("/api/cycles/recover", status_code=202)
    def recover_cycle(x_nexus_token: str | None = Header(default=None)) -> dict[str, Any]:
        """Start one catch-up cycle for the most recent eligible missed slot, in its own process.
        The safeguards are checked here and again by the recovery process itself."""
        from nexus.db.models import SystemState
        from nexus.orchestrator.cycle import assess_recovery
        from nexus.orchestrator.launch import spawn_recovery

        require_token(x_nexus_token)
        plan = assess_recovery(database, settings)
        slot = plan["recommended_slot"]
        if slot is None:
            reasons = sorted({str(m["blocked_reason"]) for m in plan["missed_slots"]
                              if m["blocked_reason"]})
            detail = "no missed cycle can be recovered now"
            raise HTTPException(409, f"{detail} ({', '.join(reasons)})" if reasons else detail)
        now = datetime.now(UTC)
        with database.session() as s:
            row = s.get(SystemState, RECOVERY_REQUEST_KEY)
            if row is not None:
                try:
                    last = datetime.fromisoformat(row.value)
                except ValueError:
                    last = None
                if last is not None and now - last < RECOVERY_COOLDOWN:
                    raise HTTPException(429, "a recovery was just requested; wait two minutes")
                row.value = now.isoformat()
            else:
                s.add(SystemState(key=RECOVERY_REQUEST_KEY, value=now.isoformat()))
            audit.append(s, "dashboard", "cycle.recovery.requested", None, {"slot": slot})
        try:
            pid = (recovery_launcher or spawn_recovery)(settings)
        except Exception as exc:  # noqa: BLE001
            log.exception("could not start the recovery cycle")
            raise HTTPException(500, "could not start the recovery cycle") from exc
        return {"started": True, "slot": slot, "pid": pid}

    @app.post("/api/notifications/{notification_id}/ack")
    def ack_one(notification_id: int,
                x_nexus_token: str | None = Header(default=None)) -> dict[str, Any]:
        from nexus.db.models import Notification
        from nexus.notify.service import acknowledge

        require_token(x_nexus_token)
        with database.session() as s:
            if s.get(Notification, notification_id) is None:
                raise HTTPException(404, "notification not found")
        return {"acknowledged": acknowledge(database, [notification_id], "dashboard")}

    @app.post("/api/notifications/ack-all")
    def ack_all(x_nexus_token: str | None = Header(default=None)) -> dict[str, Any]:
        from nexus.notify.service import acknowledge

        require_token(x_nexus_token)
        return {"acknowledged": acknowledge(database, None, "dashboard")}

    @app.post("/api/notifications/test")
    def test_notification(severity: str = Query(default="WARNING",
                                                pattern="^(INFO|SUCCESS|WARNING|ERROR|CRITICAL)$"),
                          x_nexus_token: str | None = Header(default=None)) -> dict[str, Any]:
        from nexus.db.models import Notification
        from nexus.notify.service import Category, Event, Severity, notify, to_dict

        require_token(x_nexus_token)
        stamp = datetime.now(UTC).strftime("%H:%M:%S")
        nid = notify(database, settings, Event(
            Category.TEST, Severity(severity), "NEXUS TEST notification",
            f"TEST only, no action needed. Sent from the dashboard at {stamp} UTC to check "
            "delivery.", source="dashboard",
            dedupe_key=f"test:{stamp}"))
        if nid is None:
            raise HTTPException(500, "notification could not be recorded")
        with database.session() as s:
            row = s.get(Notification, nid)
            return to_dict(row) if row else {}

    @app.get("/api/integrations")
    def integrations() -> dict[str, Any]:
        """Status of every integration from the database and files; never a secret value."""
        from nexus.ops.integrations import overview

        return overview(settings, database)

    @app.post("/api/integrations/{target}/test")
    async def test_integration(target: str,
                               x_nexus_token: str | None = Header(default=None)
                               ) -> dict[str, Any]:
        """A real connection test with an audit receipt. GitHub: `/rate_limit` + `/user`
        (read-only, free). AI: a fresh provider health pass. Platform: live doctor probes."""
        from nexus.ops import integrations as ig

        require_token(x_nexus_token)
        if target == "github":
            try:
                client = client_factory(settings)
            except CredentialError as exc:
                result = {
                    "ok": False,
                    "mode": settings.github_auth_mode,
                    "error": redact(str(exc))[:200],
                }
            else:
                result = await ig.test_github(client)
            receipt = {k: result.get(k) for k in ("mode", "authenticated", "remaining", "limit",
                                                  "error")}
        elif target == "ai":
            import time

            from nexus.ai.router import AIRouter

            providers = await AIRouter(settings, database).status()
            ai_cache.update(at=time.monotonic(), providers=providers)
            result = {**ig.summarize_ai(providers), "providers": providers}
            receipt = {k: result[k] for k in ("configured", "healthy")}
        elif target == "platform":
            from nexus.ops.diagnostics import collect

            report = await asyncio.to_thread(collect, settings, database, probe=True)
            result = ig.summarize_platform(report)
            receipt = {k: result[k] for k in ("failed", "warnings")}
        else:
            raise HTTPException(404, "unknown integration")
        await asyncio.to_thread(ig.record_test, database, target, bool(result["ok"]), receipt)
        return {"target": target, "tested_at": datetime.now(UTC).isoformat(timespec="seconds"),
                **result}

    @app.get("/api/audit/verify")
    def verify_audit() -> dict[str, Any]:
        with database.session() as s:
            result = audit.verify(s)
        return {"ok": result.ok, "entries": result.entries, "first_bad_id": result.first_bad_id,
                "reason": result.reason}

    return app
