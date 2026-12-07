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
from nexus.db.models import Approval, AuditLog, RepairJob, Repository
from nexus.db.session import Database
from nexus.execution.sandbox import SandboxUnavailable
from nexus.github.auth import resolve_credential
from nexus.github.client import GitHubClient, RateLimitExhausted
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
        self._docker_checked: tuple[float, bool] | None = None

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

    def docker_ok(self, *, refresh: bool = False) -> bool:
        """Is the Docker engine reachable? Cached for a minute so a queue of scans does not
        ask Docker once per job while it is down."""
        import time

        from nexus.execution.sandbox import DockerSandbox

        now = time.monotonic()
        if refresh or self._docker_checked is None or now - self._docker_checked[0] > 60:
            self._docker_checked = (now, DockerSandbox().available())
        return self._docker_checked[1]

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
    from nexus.intelligence.scan_service import DOCKER_DOWN

    if not sv.docker_ok():  # wait for the sandbox; do not record a scan that never ran
        raise SandboxUnavailable(DOCKER_DOWN)
    queue = JobQueue(sv.db)
    report = await asyncio.to_thread(scan_repository, sv.settings, sv.db, job.target,
                                     should_cancel=lambda: queue.cancel_requested(job.id))
    if report.status == "cancelled":
        raise JobCancelled({"status": "cancelled", "scan_id": report.scan_id,
                            "error": report.error})
    if report.status == "failed" and not sv.docker_ok(refresh=True):
        raise SandboxUnavailable(DOCKER_DOWN)  # Docker went away mid-scan: try again later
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
    # the autonomy policy decides whether NEXUS may even prepare a patch for this repository
    WritePolicy(sv.settings, sv.db).check_operation("propose_patch", job.target)
    finding = job.params.get("finding_id") or next_fixable(sv.db, job.target)
    if finding is None:
        return {"status": "nothing_to_fix"}
    authorized = job.target.lower() in WritePolicy(sv.settings, sv.db).write_scope()
    out = await repair_finding(sv.settings, sv.db, int(finding), router=sv.router(),
                               writer=await sv.writer() if authorized else None,
                               reader=await sv.reader() if authorized else None)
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
    from nexus.repair.service import RepairError, try_merge

    with sv.db.session() as s:
        ids = list(s.scalars(select(RepairJob.id).where(RepairJob.status == "pr_opened")))
    results = []
    for job_id in ids:
        try:
            out = await try_merge(sv.settings, sv.db, job_id, writer=await sv.writer(),
                                  reader=await sv.reader())
        except (RepairError, PolicyViolation) as exc:
            results.append({"job": job_id, "status": "skipped", "reason": str(exc)[:200]})
            continue
        results.append({"job": job_id, "status": out.status, "reasons": out.reasons[:2]})
    return {"evaluated": results}


async def h_create_project(sv: Services, _job: ClaimedJob) -> dict[str, Any]:
    from nexus.creator.service import best_idea, generate_ideas, request_creation

    policy = WritePolicy(sv.settings, sv.db)
    if policy.autonomy.global_operation("create_repo").permission == "deny":
        return {"status": "skipped", "reason": "project creation is not permitted in this mode"}
    policy.check_new_repo("weekly-budget-probe", private=True)  # cap check before AI spend
    idea = best_idea(sv.db, sv.settings.min_idea_score)
    if idea is None:
        if policy.autonomy.global_operation("ai_analysis").permission != "allow":
            return {"status": "skipped", "reason": "AI analysis is not permitted in this mode"}
        await generate_ideas(sv.router(), sv.db)
        idea = best_idea(sv.db, sv.settings.min_idea_score)
    if idea is None:
        return {"status": "no idea above the score threshold"}
    # a new repository always needs a person's approval; the approved job creates it
    approval_id = request_creation(sv.db, sv.settings, idea)
    return {"status": "awaiting_approval", "approval_id": approval_id, "idea_id": idea}


async def h_approval(sv: Services, job: ClaimedJob) -> dict[str, Any]:
    """Carry out one action a person approved. Every policy is checked again now, and the
    GitHub writer checks the approval's pin before sending anything."""
    from nexus.autonomy import approvals
    from nexus.creator.service import create_project
    from nexus.repair.service import publish, try_merge

    approval_id = int(job.params.get("approval_id") or 0)
    row = approvals.get(sv.db, approval_id)
    if row is None:
        raise ValueError(f"approval {approval_id} does not exist")
    if row["status"] != "approved":
        return {"status": "skipped", "reason": f"approval is {row['status']}"}
    try:
        if row["kind"] == "open_pr":
            out = await publish(sv.settings, sv.db, int(row["subject_id"]),
                                writer=await sv.writer(), reader=await sv.reader())
            result: dict[str, Any] = out.to_dict()
            ok = out.status in ("pr_opened", "merged")
        elif row["kind"] == "merge":
            out = await try_merge(sv.settings, sv.db, int(row["subject_id"]),
                                  writer=await sv.writer(), reader=await sv.reader())
            result, ok = out.to_dict(), out.status == "merged"
            if not ok and out.status == "pr_opened" and any(
                    "still running" in r or "not reported" in r or "mergeability" in r
                    for r in out.reasons):
                return {"status": "waiting", "reasons": out.reasons}  # retried next cycle
        elif row["kind"] == "create_repo":
            full = await create_project(sv.db, int(row["subject_id"]),
                                        writer=await sv.writer(), reader=await sv.reader())
            result, ok = {"repository": full}, True
        else:
            raise ValueError(f"unknown approval kind {row['kind']}")
        if result.get("status") == "rate_limited":
            return {"status": "waiting", "reasons": result.get("reasons", [])}
    except RateLimitExhausted as exc:
        # transient: the approval stays approved and the next cycle carries it out
        return {"status": "waiting", "reasons": [f"GitHub rate limit: {exc}"]}
    except PolicyViolation as exc:
        approvals.mark_executed(sv.db, approval_id, error=f"refused by policy: {exc}")
        raise
    approvals.mark_executed(sv.db, approval_id, result,
                            None if ok else "; ".join(result.get("reasons", []) or ["failed"]))
    return {"approval_id": approval_id, "kind": row["kind"], "ok": ok, **result}


async def h_agents(sv: Services, job: ClaimedJob) -> dict[str, Any]:
    """Run every active agent goal until there is nothing left to do now."""
    from nexus.agents.workflows import build_runtime

    runtime = build_runtime(sv.settings, sv.db, sv)
    return await runtime.run(until_idle=True,
                             max_seconds=float(job.params.get("max_seconds", 6 * 3600)))


HANDLERS: dict[str, Handler] = {
    "discover": h_discover, "scan": h_scan, "repair": h_repair,
    "merge_pending": h_merge_pending, "create_project": h_create_project,
    "approval": h_approval, "agents": h_agents,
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
    processed = 0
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
    from nexus.repair.service import recover_interrupted_repairs

    cut_off = recover_interrupted_repairs(db)
    if cut_off:
        log.warning("%s repair(s) were cut off by a stopped process; findings reopened", cut_off)
    try:
        while max_jobs is None or processed < max_jobs:
            if settings.stop_file.exists():
                stats["stopped"] = 1
                log.warning("emergency stop present; worker exits before the next job")
                break
            job = queue.claim()
            if job is None:
                break
            handler = handlers.get(job.kind)
            processed += 1
            try:
                if handler is None:
                    raise ValueError(f"unknown job kind {job.kind}")
                result = await _with_heartbeat(queue, job.id, handler(sv, job))
                queue.complete(job.id, result)
                stats["succeeded"] += 1
                if job.kind == "scan":  # a scan job can succeed with a failed scan inside
                    key = f"scans_{result.get('status', 'unknown')}"
                    stats[key] = stats.get(key, 0) + 1
            except SandboxUnavailable as exc:
                queue.defer(job.id, str(exc))
                stats["deferred"] = stats.get("deferred", 0) + 1
                log.warning("job %s (%s %s) deferred: %s", job.id, job.kind, job.target, exc)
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
    from nexus.autonomy.approvals import expire_stale

    queue = JobQueue(db)
    expired = expire_stale(db)
    ids: list[int | None] = [queue.enqueue("discover", priority=10)]
    policy = WritePolicy(settings, db)
    scope = policy.write_scope()
    effective = {p.full_name: p for p in policy.autonomy.effective_all()}
    with db.session() as s:
        repos = list(s.scalars(select(Repository).where(
            Repository.access_status == "accessible", Repository.is_archived.is_(False),
            Repository.default_branch.is_not(None))))
    oldest = sorted(repos, key=lambda r: (r.full_name.lower() not in scope,
                                          r.last_scanned_at or datetime.min.replace(tzinfo=UTC)))
    for repo in oldest[: settings.daily_scan_limit]:
        ids.append(queue.enqueue("scan", repo.full_name, priority=50))
    # Repairs are agent goals (manager → research → developer → tester → security →
    # reviewer → devops → documentation); one `agents` job runs every active goal.
    from nexus.agents.workflows import active_goal_count, start_goal

    repairing, new_goals = [], 0
    for repo in repos:
        pol = effective.get(repo.full_name.lower())
        if pol is not None and pol.permission("propose_patch") == "allow":
            repairing.append(repo.full_name)
            _goal, created = start_goal(settings, db, "repair", repo.full_name,
                                        requested_by="planner")
            new_goals += int(created)
    if active_goal_count(db):
        ids.append(queue.enqueue("agents", priority=60, delay_s=1, max_attempts=2))
    ids.append(queue.enqueue("merge_pending", priority=70))
    with db.session() as s:
        approved = list(s.scalars(select(Approval.id).where(Approval.status == "approved")))
    for approval_id in approved:  # approved earlier but not carried out yet (e.g. worker off)
        ids.append(queue.enqueue("approval", f"approval#{approval_id}",
                                   {"approval_id": approval_id}, priority=65))
    if settings.auto_create_projects and _week_since_last_creation(db) and \
            policy.autonomy.global_operation("create_repo").permission != "deny" and \
            not _creation_pending(db):
        ids.append(queue.enqueue("create_project", priority=90, max_attempts=1))
    with db.session() as s:
        audit.append(s, ACTOR, "cycle.planned", None, {
            "jobs": len([i for i in ids if i]), "repair_candidates": len(repairing),
            "repair_goals_started": new_goals,
            "approvals_expired": expired, "approved_waiting": len(approved)})
    return [i for i in ids if i]


def _creation_pending(db: Database) -> bool:
    with db.session() as s:
        return s.scalars(select(Approval.id).where(
            Approval.kind == "create_repo",
            Approval.status.in_(("pending", "approved")))).first() is not None


def _week_since_last_creation(db: Database) -> bool:
    since = (datetime.now(UTC) - timedelta(days=7)).isoformat()
    with db.session() as s:
        return s.scalars(select(AuditLog.id).where(
            AuditLog.action == "github.repo_created", AuditLog.created_at >= since)).first() is None
