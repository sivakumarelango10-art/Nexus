"""Job handlers, the worker loop and the daily cycle.

The STOP file (`data/STOP`) is checked before every job: when present, no new side effect starts.
Each handler is idempotent or guarded by the database (findings/jobs state), so a job that is
requeued after a crash resumes safely.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select

from nexus import audit
from nexus.config import Settings
from nexus.core.policy import PolicyViolation, WritePolicy
from nexus.db.models import AuditLog, RepairJob, Repository
from nexus.db.session import Database
from nexus.github.auth import resolve_credential
from nexus.github.client import GitHubClient
from nexus.github.writer import GitHubWriter
from nexus.notify.service import Category, Event, Severity, notify
from nexus.orchestrator.queue import ClaimedJob, JobQueue

log = logging.getLogger(__name__)
ACTOR = "orchestrator"


class Services:
    """Lazily opened clients shared by the handlers of one worker run."""

    def __init__(self, settings: Settings, db: Database) -> None:
        self.settings, self.db = settings, db
        self._stack = AsyncExitStack()
        self._reader: GitHubClient | None = None
        self._writer: GitHubWriter | None = None
        self._router: Any = None

    async def reader(self) -> GitHubClient:
        if self._reader is None:
            cred = resolve_credential(self.settings.github_auth_mode, os.environ)
            self._reader = await self._stack.enter_async_context(GitHubClient(
                cred, self.settings.github_api_url, self.settings.http_timeout_s))
        return self._reader

    async def writer(self) -> GitHubWriter:
        if self._writer is None:
            cred = resolve_credential(self.settings.github_auth_mode, os.environ)
            self._writer = await self._stack.enter_async_context(GitHubWriter(
                cred, WritePolicy(self.settings, self.db), self.db, self.settings.github_api_url))
            login = await self._writer.login()
            if login.lower() != self.settings.github_owner.lower():
                raise PolicyViolation(f"authenticated as {login}, not {self.settings.github_owner}")
        return self._writer

    def router(self) -> Any:
        if self._router is None:
            from nexus.ai.router import AIRouter

            self._router = AIRouter(self.settings, self.db)
        return self._router

    async def aclose(self) -> None:
        await self._stack.aclose()


Handler = Callable[[Services, ClaimedJob], Awaitable[dict[str, Any]]]


async def h_discover(sv: Services, _job: ClaimedJob) -> dict[str, Any]:
    from nexus.inventory.service import run_discovery

    result = await run_discovery(sv.db, await sv.reader(), sv.settings.github_owner,
                                 enrich=True, rate_reserve=sv.settings.rate_limit_reserve)
    return result.to_dict()


async def h_scan(sv: Services, job: ClaimedJob) -> dict[str, Any]:
    from nexus.intelligence.scan_service import scan_repository

    if not job.target:
        raise ValueError("scan job needs a target")
    queue = JobQueue(sv.db)
    report = await asyncio.to_thread(scan_repository, sv.settings, sv.db, job.target,
                                     should_cancel=lambda: queue.cancel_requested(job.id))
    if report.status == "cancelled":
        raise JobCancelled({"status": "cancelled", "scan_id": report.scan_id,
                            "error": report.error})
    if report.status == "failed":
        notify(sv.db, sv.settings, Event(
            Category.SCAN_FAILED, Severity.WARNING, f"Scan failed: {job.target}",
            report.error or "the scan did not complete", source="scanner",
            repository=job.target, job_id=job.id, dedupe_key=f"scan-failed:{job.target}",
            dedupe_minutes=60 * 24))
    else:
        _alert_critical_findings(sv, job, report.scan_id)
    return {"status": report.status, "result": report.result, "health": report.health_score,
            "coverage": report.coverage, "confidence": report.confidence}


def _alert_critical_findings(sv: Services, job: ClaimedJob, scan_id: int) -> None:
    """One alert per distinct set of critical findings; stays quiet once acknowledged."""
    import hashlib

    from nexus.db.models import ScanFinding

    with sv.db.session() as s:
        rows = list(s.scalars(select(ScanFinding).where(
            ScanFinding.scan_id == scan_id, ScanFinding.severity == "critical",
            ScanFinding.confidence.in_(("confirmed", "probable")))))
        found = sorted((f.fingerprint, f.tool, f.rule, f.path or "-") for f in rows)
    if not found:
        return
    digest = hashlib.sha256("|".join(f[0] for f in found).encode()).hexdigest()[:16]
    lines = [f"- {tool} {rule} ({path})" for _, tool, rule, path in found[:10]]
    notify(sv.db, sv.settings, Event(
        Category.SECURITY_ISSUE, Severity.CRITICAL,
        f"{len(found)} critical issue(s) in {job.target}",
        "Critical findings from the latest scan:\n" + "\n".join(lines), source="scanner",
        repository=job.target, job_id=job.id, dedupe_key=f"security:{job.target}:{digest}",
        dedupe_minutes=60 * 24 * 30, quiet_if_acknowledged=True))


async def h_repair(sv: Services, job: ClaimedJob) -> dict[str, Any]:
    from nexus.repair.fixture import next_fixable
    from nexus.repair.service import repair_finding

    if not job.target:
        raise ValueError("repair job needs a target")
    WritePolicy(sv.settings, sv.db).check_repo(job.target)  # never repair outside write scope
    finding = job.params.get("finding_id") or next_fixable(sv.db, job.target)
    if finding is None:
        return {"status": "nothing_to_fix"}
    out = await repair_finding(sv.settings, sv.db, int(finding), router=sv.router(),
                               writer=await sv.writer(), reader=await sv.reader())
    if out.status == "blocked":
        notify(sv.db, sv.settings, Event(
            Category.APPROVAL_REQUIRED, Severity.WARNING,
            f"Human review needed: fix for {job.target}",
            f"Repair #{out.job_id} was not committed (risk {out.risk_tier or 'unknown'}): "
            + "; ".join(out.reasons[:3]), source="repair", repository=job.target,
            job_id=job.id, dedupe_key=f"approval:repair:{out.job_id}",
            dedupe_minutes=60 * 24 * 30))
    return out.to_dict()


async def h_merge_pending(sv: Services, _job: ClaimedJob) -> dict[str, Any]:
    from nexus.repair.service import try_merge

    with sv.db.session() as s:
        ids = list(s.scalars(select(RepairJob.id).where(RepairJob.status == "pr_opened")))
    results = []
    for job_id in ids:
        out = await try_merge(sv.settings, sv.db, job_id, writer=await sv.writer(),
                              reader=await sv.reader())
        results.append({"job": job_id, "status": out.status})
    return {"evaluated": results}


async def h_create_project(sv: Services, _job: ClaimedJob) -> dict[str, Any]:
    from nexus.creator.service import best_idea, create_project, generate_ideas

    policy = WritePolicy(sv.settings, sv.db)
    policy.check_new_repo("weekly-budget-probe", private=True)  # cap check before AI spend
    idea = best_idea(sv.db, sv.settings.min_idea_score)
    if idea is None:
        await generate_ideas(sv.router(), sv.db)
        idea = best_idea(sv.db, sv.settings.min_idea_score)
    if idea is None:
        return {"status": "no idea above the score threshold"}
    full = await create_project(sv.db, idea, writer=await sv.writer(), reader=await sv.reader())
    return {"status": "created", "repository": full}


HANDLERS: dict[str, Handler] = {
    "discover": h_discover, "scan": h_scan, "repair": h_repair,
    "merge_pending": h_merge_pending, "create_project": h_create_project,
}
NON_RETRYABLE = (PolicyViolation, ValueError)


class JobCancelled(Exception):  # noqa: N818 - a control signal, not an error
    def __init__(self, result: dict[str, Any]) -> None:
        super().__init__("cancelled on request")
        self.result = result


async def run_worker(settings: Settings, db: Database, *, max_jobs: int | None = None,
                     handlers: dict[str, Handler] | None = None,
                     services: Services | None = None) -> dict[str, int]:
    queue = JobQueue(db)
    handlers = handlers or HANDLERS
    sv = services or Services(settings, db)
    stats = {"succeeded": 0, "failed": 0, "retried": 0, "stopped": 0}
    recovered = queue.recover_expired()
    if recovered:
        notify(db, settings, Event(
            Category.WORKER_CRASH, Severity.WARNING, "Recovered work from a stopped worker",
            f"{recovered} job(s) were still marked running after their lease expired, so a "
            "previous worker crashed or was closed. They were re-queued.", source="worker",
            dedupe_key="worker-recovered", dedupe_minutes=60))
    from nexus.intelligence.scan_service import recover_interrupted_scans

    interrupted = recover_interrupted_scans(db, queue.running_targets())
    if interrupted:
        log.warning("%s scan(s) were cut off by a stopped worker; marked failed", interrupted)
    try:
        while max_jobs is None or sum(stats.values()) < max_jobs:
            if settings.stop_file.exists():
                stats["stopped"] = 1
                log.warning("emergency stop present; worker exits before the next job")
                break
            job = queue.claim()
            if job is None:
                break
            handler = handlers.get(job.kind)
            try:
                if handler is None:
                    raise ValueError(f"unknown job kind {job.kind}")
                result = await _with_heartbeat(queue, job.id, handler(sv, job))
                queue.complete(job.id, result)
                stats["succeeded"] += 1
            except JobCancelled as cancelled:
                queue.mark_cancelled(job.id, cancelled.result)
                stats["cancelled"] = stats.get("cancelled", 0) + 1
                with db.session() as s:
                    audit.append(s, ACTOR, "job.cancelled", job.target, {"job_id": job.id})
            except Exception as exc:  # noqa: BLE001 - every failure is recorded on the job
                retry = not isinstance(exc, NON_RETRYABLE)
                state = queue.fail(job.id, f"{exc.__class__.__name__}: {exc}", retryable=retry)
                stats["retried" if state == "queued" else "failed"] += 1
                _alert_failure(settings, db, job, exc, state)
                log.warning("job %s (%s %s) failed: %s", job.id, job.kind, job.target, exc)
                if state == "queued":
                    continue
    finally:
        if services is None:
            await sv.aclose()
    with db.session() as s:
        audit.append(s, ACTOR, "worker.finished", None, dict(stats))
    return stats


async def _with_heartbeat(queue: JobQueue, job_id: int,
                          work: Awaitable[dict[str, Any]]) -> dict[str, Any]:
    """Keep the job's lease alive while a long scan runs, so no second worker re-claims it."""
    interval = max(5.0, queue.lease_s / 4)

    async def beat() -> None:
        while True:
            await asyncio.sleep(interval)
            try:
                await asyncio.to_thread(queue.heartbeat, job_id)
            except Exception:  # noqa: BLE001 - a missed beat is retried next interval
                log.debug("lease heartbeat failed", exc_info=True)

    pulse = asyncio.create_task(beat())
    try:
        return await work
    finally:
        pulse.cancel()


def _alert_failure(settings: Settings, db: Database, job: ClaimedJob, exc: Exception,
                   state: str) -> None:
    """Turn a job failure into the right alert. Auth and AI problems alert at once (retrying
    will not fix them); other failures alert only when the job has given up."""
    from nexus.ai.models import ProviderError, RoutingFailure
    from nexus.github.auth import CredentialError
    from nexus.github.client import GitHubError, RateLimitExhausted

    text = f"{exc.__class__.__name__}: {exc}"
    if isinstance(exc, CredentialError) or (
            isinstance(exc, GitHubError) and not isinstance(exc, RateLimitExhausted)
            and exc.status in (401, 403) and "rate limit" not in str(exc).lower()):
        event = Event(Category.GITHUB_AUTH, Severity.ERROR, "GitHub authentication failed",
                      f"{text}. Run `gh auth status` and `gh auth login` if it expired.",
                      source="github", dedupe_key="github-auth")
    elif isinstance(exc, (RoutingFailure, ProviderError)):
        quota = "429" in text or "quota" in text.lower() or "rate" in text.lower()
        title = "AI provider quota exhausted" if quota else "AI provider unavailable"
        event = Event(Category.AI_PROVIDER, Severity.ERROR, title,
                      f"{text}. Check Ollama is running (`ollama list`) or your cloud keys.",
                      source="ai", repository=job.target, job_id=job.id,
                      dedupe_key=f"ai:{'quota' if quota else 'down'}")
    elif state != "failed":
        return  # will be retried; alert only if it finally gives up
    elif job.kind == "scan":
        event = Event(Category.SCAN_FAILED, Severity.WARNING, f"Scan failed: {job.target}", text,
                      source="scanner", repository=job.target, job_id=job.id,
                      dedupe_key=f"scan-failed:{job.target}", dedupe_minutes=60 * 24)
    else:
        event = Event(Category.CYCLE_FAILED, Severity.WARNING,
                      f"Job failed: {job.kind.replace('_', ' ')}", text, source="worker",
                      repository=job.target, job_id=job.id,
                      dedupe_key=f"job-failed:{job.kind}:{job.target}")
    notify(db, settings, event)


def plan_daily_cycle(settings: Settings, db: Database) -> list[int]:
    """Enqueue today's work. Idempotent: duplicates of active jobs are skipped."""
    queue = JobQueue(db)
    ids: list[int | None] = [queue.enqueue("discover", priority=10)]
    policy = WritePolicy(settings, db)
    scope = policy.write_scope()
    with db.session() as s:
        repos = list(s.scalars(select(Repository).where(
            Repository.access_status == "accessible", Repository.is_archived.is_(False),
            Repository.default_branch.is_not(None))))
    oldest = sorted(repos, key=lambda r: (r.full_name.lower() not in scope,
                                          r.last_scanned_at or datetime.min.replace(tzinfo=UTC)))
    for repo in oldest[: settings.daily_scan_limit]:
        ids.append(queue.enqueue("scan", repo.full_name, priority=50))
    for repo in repos:
        if repo.full_name.lower() in scope:
            ids.append(queue.enqueue("repair", repo.full_name, priority=60, delay_s=1))
    ids.append(queue.enqueue("merge_pending", priority=70))
    if settings.auto_create_projects and _week_since_last_creation(db):
        ids.append(queue.enqueue("create_project", priority=90, max_attempts=1))
    with db.session() as s:
        audit.append(s, ACTOR, "cycle.planned", None, {"jobs": len([i for i in ids if i])})
    return [i for i in ids if i]


def _week_since_last_creation(db: Database) -> bool:
    since = (datetime.now(UTC) - timedelta(days=7)).isoformat()
    with db.session() as s:
        return s.scalars(select(AuditLog.id).where(
            AuditLog.action == "github.repo_created", AuditLog.created_at >= since)).first() is None
