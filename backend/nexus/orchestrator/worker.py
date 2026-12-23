"""Job handlers, the worker loop and the daily cycle.

The STOP file (`data/STOP`) is checked before every job: when present, no new side effect starts.
Each handler is idempotent or guarded by the database (findings/jobs state), so a job that is
requeued after a crash resumes safely.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import os
import threading
import time
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import select

from nexus import audit
from nexus.config import Settings
from nexus.core.policy import PolicyViolation, WritePolicy, is_scan_allowed
from nexus.db.models import Approval, AuditLog, OperationIntent, RepairJob, Repository
from nexus.db.session import Database
from nexus.execution.sandbox import SandboxUnavailable
from nexus.github.auth import resolve_read_credential, resolve_write_credential
from nexus.github.client import GitHubClient, RateLimitExhausted
from nexus.github.writer import GitHubWriter
from nexus.notify.service import Category, Event, Severity, notify
from nexus.orchestrator.queue import NEEDS_INTERNET, ClaimedJob, JobQueue
from nexus.workspace.clones import clone_exists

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
        self._online_checked: tuple[float, bool] | None = None

    async def reader(self) -> GitHubClient:
        if self._reader is None:
            cred = resolve_read_credential(self.settings.github_auth_mode, os.environ)
            self._reader = await self._stack.enter_async_context(GitHubClient(
                cred, self.settings.github_api_url, self.settings.http_timeout_s))
        return self._reader

    async def writer(self) -> GitHubWriter:
        if self._writer is None:
            cred = resolve_write_credential(self.settings.github_auth_mode, os.environ)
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

    def online(self) -> bool:
        """Is GitHub reachable? Cached for a minute, like `docker_ok`."""
        from nexus.orchestrator import conditions

        now = time.monotonic()
        if self._online_checked is None or now - self._online_checked[0] > 60:
            self._online_checked = (now, conditions.internet_available(self.settings))
        return self._online_checked[1]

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


async def _run_in_thread(
    fn: Callable[..., Any],
    cancel_event: threading.Event,
    /,
    *args: Any,
    _shutdown_wait_s: float = 12.0,
    **kwargs: Any,
) -> Any:
    """Run blocking work on a dedicated daemon thread so task cancellation sets `cancel_event`,
    joins up to `_shutdown_wait_s` for subprocess/Docker cleanup, and never blocks `asyncio.run()`'s
    default executor teardown indefinitely."""
    loop = asyncio.get_running_loop()
    done: asyncio.Future[Any] = loop.create_future()

    def target() -> None:
        try:
            out = fn(*args, **kwargs)
        except BaseException as exc:
            if not done.done():
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(
                        lambda e=exc: done.set_exception(e) if not done.done() else None)
        else:
            if not done.done():
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(
                        lambda r=out: done.set_result(r) if not done.done() else None)

    thread = threading.Thread(target=target, name="nexus-worker-blocking", daemon=True)
    thread.start()
    try:
        return await done
    except (asyncio.CancelledError, KeyboardInterrupt):
        cancel_event.set()
        thread.join(timeout=_shutdown_wait_s)
        raise


def _accepts_cancel_event(handler: Any) -> bool:
    with contextlib.suppress(TypeError, ValueError):
        sig = inspect.signature(handler)
        return any(
            p.kind == inspect.Parameter.VAR_KEYWORD or p.name == "cancel_event"
            for p in sig.parameters.values()
        )
    return False


async def h_scan(sv: Services, job: ClaimedJob, *,
                 cancel_event: threading.Event | None = None) -> dict[str, Any]:
    from nexus.intelligence.scan_service import DOCKER_DOWN, scan_repository

    if not job.target:
        raise ValueError("scan job needs a target")
    if sv.settings.stop_file.exists():
        raise JobCancelled({"status": "cancelled", "error": "emergency stop is active"})
    one_time = bool(
        job.checkpoint.get("one_time_scan_target")
        and str(job.checkpoint.get("one_time_scan_target")).lower() == job.target.lower()
    )
    if not one_time:
        WritePolicy(sv.settings, sv.db).check_scan_repo(job.target)
    if not clone_exists(sv.settings.workspace_dir, job.target) and \
            not await asyncio.to_thread(sv.online):
        raise WaitingForInternet("no local copy of this repository yet")
    if not sv.docker_ok():  # wait for the sandbox; do not record a scan that never ran
        raise SandboxUnavailable(DOCKER_DOWN)
    queue = JobQueue(sv.db, settings=sv.settings)
    ev = cancel_event or threading.Event()
    report = await _run_in_thread(
        scan_repository, ev, sv.settings, sv.db, job.target,
        cancel_event=ev,
        should_cancel=lambda: ev.is_set() or sv.settings.stop_file.exists()
        or queue.cancel_requested(job.id),
        allow_one_time=one_time,
    )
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
    out: dict[str, Any] = {
        "status": report.status,
        "result": report.result,
        "health": report.health_score,
        "coverage": report.coverage,
        "confidence": report.confidence,
    }
    if report.status == "failed" and report.error:
        from nexus.redaction import redact

        out["error"] = redact(report.error)[:300]
    return out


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
    from nexus.repair.service import repair_or_improve_repository

    if not job.target:
        raise ValueError("repair job needs a target")
    # the autonomy policy decides whether NEXUS may even prepare a patch for this repository
    WritePolicy(sv.settings, sv.db).check_operation("propose_patch", job.target)
    eff = WritePolicy(sv.settings, sv.db).autonomy.effective(job.target)
    authorized = eff.write_authorized or eff.branch_push_authorized
    finding_arg = job.params.get("finding_id")
    _, out = await repair_or_improve_repository(
        sv.settings,
        sv.db,
        job.target,
        finding_id=int(finding_arg) if finding_arg is not None else None,
        router=sv.router(),
        writer=await sv.writer() if authorized else None,
        reader=await sv.reader() if authorized else None,
    )
    if out.status == "no_worthwhile_improvement":
        return {"status": "no_worthwhile_improvement", "reasons": out.reasons}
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
    GitHub writer checks the approval's claim & pin before sending anything."""
    from nexus.autonomy import approvals
    from nexus.creator.service import CreatorError, create_approved_project
    from nexus.repair.service import (
        RepairError,
        merge_approved_pr,
        open_approved_pr,
        push_feature_branch,
    )

    approval_id = int(job.params.get("approval_id") or 0)
    row = approvals.get(sv.db, approval_id)
    if row is None:
        raise ValueError(f"approval {approval_id} does not exist")
    if row["status"] != "approved":
        return {"status": "skipped", "reason": f"approval is {row['status']}"}
    try:
        if row["kind"] == "branch_push":
            out = await push_feature_branch(
                sv.settings,
                sv.db,
                int(row["subject_id"]),
                writer=await sv.writer(),
                reader=await sv.reader(),
                approval_id=approval_id,
            )
            result, ok = out.to_dict(), out.status == "branch_pushed"
        elif row["kind"] == "open_pr":
            subj_id = int(row["subject_id"])
            writer, reader = await sv.writer(), await sv.reader()
            # Ensure a verified feature branch exists before opening PR if approved directly
            out = await open_approved_pr(
                sv.settings, sv.db, subj_id,
                writer=writer, reader=reader, approval_id=approval_id,
            )
            result: dict[str, Any] = out.to_dict()
            ok = out.status == "pr_opened"
        elif row["kind"] == "merge":
            out = await merge_approved_pr(
                sv.settings, sv.db, int(row["subject_id"]),
                writer=await sv.writer(), reader=await sv.reader(), approval_id=approval_id,
            )
            result, ok = out.to_dict(), out.status == "merged"
            if not ok and out.status == "pr_opened" and any(
                    "still running" in r or "not reported" in r or "mergeability" in r
                    for r in out.reasons):
                return {"status": "waiting", "reasons": out.reasons}  # retried next cycle
        elif row["kind"] == "create_repo":
            out_dict = await create_approved_project(
                sv.settings,
                sv.db,
                int(row["subject_id"]),
                approval_id=approval_id,
                writer=await sv.writer(),
                reader=await sv.reader(),
            )
            if out_dict.get("status") == "skipped":
                return out_dict
            result = out_dict
            ok = out_dict.get("status") == "created"
        else:
            raise ValueError(f"unknown approval kind {row['kind']}")
        if result.get("status") == "rate_limited":
            return {"status": "waiting", "reasons": result.get("reasons", [])}
        if result.get("status") == "uncertain":
            return {"status": "uncertain", "reasons": result.get("reasons", [])}
    except RateLimitExhausted as exc:
        # transient: leave approval intact if not claimed yet, or require reconciliation
        return {"status": "waiting", "reasons": [f"GitHub rate limit: {exc}"]}
    except (PolicyViolation, RepairError, CreatorError) as exc:
        latest = approvals.get(sv.db, approval_id)
        if latest and latest["status"] == "approved":
            with contextlib.suppress(approvals.ApprovalError):
                approvals.mark_executed(sv.db, approval_id, error=f"refused by policy: {exc}")
        raise
    return {"approval_id": approval_id, "kind": row["kind"], "ok": ok, **result}


async def h_publish_pending(sv: Services, _job: ClaimedJob) -> dict[str, Any]:
    """Push verified fixes that were finished while the PC was offline."""
    from nexus.repair.service import publish_held

    return await publish_held(sv.settings, sv.db, sv)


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
    "publish_pending": h_publish_pending,
}
NON_RETRYABLE = (PolicyViolation, ValueError)


class WaitingForInternet(Exception):  # noqa: N818 - the job is fine, the connection is not
    """The PC is offline: the job goes back to the queue without spending an attempt."""


class JobCancelled(Exception):  # noqa: N818 - a control signal, not an error
    def __init__(self, result: dict[str, Any]) -> None:
        super().__init__("cancelled on request")
        self.result = result


def _has_executing_operations(db: Database) -> bool:
    with db.session() as s:
        has_intent = s.scalars(
            select(OperationIntent.id).where(OperationIntent.status == "executing").limit(1)
        ).first() is not None
        if has_intent:
            return True
        return s.scalars(
            select(Approval.id).where(Approval.status == "executing").limit(1)
        ).first() is not None


async def run_worker(settings: Settings, db: Database, *, max_jobs: int | None = None,
                     handlers: dict[str, Handler] | None = None,
                     services: Services | None = None) -> dict[str, int]:
    from nexus.autonomy.control import acquire_worker_lock, release_worker_lock
    from nexus.intelligence.scan_service import recover_interrupted_scans
    from nexus.repair.service import (
        recover_interrupted_repairs,
        recover_stale_executing_operations,
    )

    queue = JobQueue(db, settings=settings)
    using_default_handlers = handlers is None
    handlers = handlers or HANDLERS
    sv = services or Services(settings, db)
    stats = {"succeeded": 0, "failed": 0, "retried": 0, "stopped": 0}
    processed = 0
    if not acquire_worker_lock(settings):
        stats["busy"] = 1
        log.warning("another NEXUS worker already holds worker.lock; skipping startup")
        return stats
    try:
        if settings.stop_file.exists():
            stats["stopped"] = 1
            log.warning("emergency stop present; worker exits before recovery or claiming jobs")
            return stats
        stalled = queue.reconcile_stalled_jobs()
        recovered = len(stalled["requeued"])
        if recovered:
            notify(db, settings, Event(
                Category.WORKER_CRASH, Severity.WARNING, "Recovered work from a stopped worker",
                f"{recovered} job(s) were still marked running after their lease expired or worker "
                "stopped, so a previous worker crashed or was closed. They were re-queued.",
                source="worker", dedupe_key="worker-recovered", dedupe_minutes=60))
        if (recovered or stalled["reconciled"]) and using_default_handlers \
                and not queue.running_targets() and sv.docker_ok():
            from nexus.execution.sandbox import DockerSandbox

            cleaned = DockerSandbox().cleanup_orphans()
            if cleaned["containers"] or cleaned["volumes"]:
                log.warning("cleaned orphaned sandbox artifacts: %s", cleaned)
        interrupted = recover_interrupted_scans(db, queue.running_targets())
        if interrupted:
            log.warning("%s scan(s) were cut off by a stopped worker; marked failed", interrupted)
        cut_off = recover_interrupted_repairs(db)
        if cut_off:
            log.warning("%s repair(s) were cut off by a stopped process; findings reopened",
                        cut_off)
        if _has_executing_operations(db):
            recovery_reader: GitHubClient | None = sv._reader
            if recovery_reader is None:
                with contextlib.suppress(Exception):
                    recovery_reader = await sv.reader()
            stale_ops = await recover_stale_executing_operations(
                db,
                recovery_reader,
                skip_repositories=queue.running_targets(),
            )
            if stale_ops["reconciled"] or stale_ops["frozen"]:
                log.warning(
                    "recovered stale executing operations: %s reconciled, %s frozen",
                    len(stale_ops["reconciled"]),
                    stale_ops["frozen"],
                )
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
            cancel_event = threading.Event()
            try:
                if handler is None:
                    raise ValueError(f"unknown job kind {job.kind}")
                if using_default_handlers and job.kind in NEEDS_INTERNET \
                        and not await asyncio.to_thread(sv.online):
                    raise WaitingForInternet(f"{job.kind} needs GitHub")
                coro = (handler(sv, job, cancel_event=cancel_event)  # type: ignore[call-arg]
                        if _accepts_cancel_event(handler) else handler(sv, job))
                result = await _with_heartbeat(
                    queue, job.id, coro,
                    cancel_event=cancel_event, stop_file=settings.stop_file,
                )
                queue.complete(job.id, result)
                stats["succeeded"] += 1
                if job.kind == "scan":  # a scan job can succeed with a failed scan inside
                    key = f"scans_{result.get('status', 'unknown')}"
                    stats[key] = stats.get(key, 0) + 1
            except SandboxUnavailable as exc:
                queue.defer(job.id, str(exc))
                stats["deferred"] = stats.get("deferred", 0) + 1
                log.warning("job %s (%s %s) deferred: %s", job.id, job.kind, job.target, exc)
            except WaitingForInternet as exc:
                queue.defer(job.id, f"offline: {exc}", minutes=10)
                stats["deferred"] = stats.get("deferred", 0) + 1
                log.info("job %s (%s %s) waits for the internet", job.id, job.kind, job.target)
            except JobCancelled as cancelled:
                queue.mark_cancelled(job.id, cancelled.result)
                stats["cancelled"] = stats.get("cancelled", 0) + 1
                with db.session() as s:
                    audit.append(s, ACTOR, "job.cancelled", job.target, {"job_id": job.id})
            except (asyncio.CancelledError, KeyboardInterrupt) as exc:
                cancel_event.set()
                stats["interrupted"] = stats.get("interrupted", 0) + 1
                if settings.stop_file.exists() or queue.cancel_requested(job.id):
                    queue.mark_cancelled(
                        job.id,
                        {"status": "cancelled", "error": f"interrupted: {exc.__class__.__name__}"},
                    )
                    stats["cancelled"] = stats.get("cancelled", 0) + 1
                    with db.session() as s:
                        audit.append(s, ACTOR, "job.cancelled", job.target,
                                     {"job_id": job.id, "reason": exc.__class__.__name__})
                else:
                    settled = queue.reconcile_stalled_jobs(
                        job_ids=[job.id], force=True, requeue_incomplete=False)
                    if job.id not in settled["reconciled"]:
                        queue.release(job.id, reason=f"interrupted by {exc.__class__.__name__}")
                recover_interrupted_scans(db, queue.running_targets())
                raise
            except Exception as exc:  # noqa: BLE001 - every failure is recorded on the job
                retry = not isinstance(exc, NON_RETRYABLE)
                state = queue.fail(job.id, f"{exc.__class__.__name__}: {exc}", retryable=retry)
                stats["retried" if state == "queued" else "failed"] += 1
                _alert_failure(settings, db, job, exc, state)
                # With the traceback: a bug in NEXUS shows up under "Updates & self-repair".
                log.error("job %s (%s %s) failed: %s", job.id, job.kind, job.target, exc,
                          exc_info=exc)
                if state == "queued":
                    continue
    finally:
        release_worker_lock(settings)
        if services is None:
            await sv.aclose()
        with db.session() as s:
            audit.append(s, ACTOR, "worker.finished", None, dict(stats))
    return stats


async def _with_heartbeat(queue: JobQueue, job_id: int,
                          work: Awaitable[dict[str, Any]], *,
                          cancel_event: threading.Event | None = None,
                          stop_file: Path | None = None) -> dict[str, Any]:
    """Keep the job's lease alive and signal cancellation promptly on STOP or job cancel."""
    interval = min(60.0, max(5.0, queue.lease_s / 4))
    watch_stop = cancel_event is not None or stop_file is not None
    tick = min(interval, 1.0) if watch_stop else interval

    async def beat() -> None:
        last_beat = time.monotonic()
        last_cancel_poll = 0.0
        while True:
            await asyncio.sleep(tick)
            now = time.monotonic()
            if watch_stop:
                if stop_file is not None and stop_file.exists():
                    if cancel_event is not None:
                        cancel_event.set()
                    continue
                if now - last_cancel_poll >= min(interval, 2.0):
                    last_cancel_poll = now
                    try:
                        if await asyncio.to_thread(queue.cancel_requested, job_id) \
                                and cancel_event is not None:
                            cancel_event.set()
                    except Exception:  # noqa: BLE001
                        log.debug("cancel check failed", exc_info=True)
            if now - last_beat >= interval:
                last_beat = now
                try:
                    alive = await asyncio.to_thread(queue.heartbeat, job_id)
                    if not alive and cancel_event is not None:
                        cancel_event.set()
                except Exception:  # noqa: BLE001 - a missed beat is retried next interval
                    log.debug("lease heartbeat failed", exc_info=True)

    pulse = asyncio.create_task(beat())
    try:
        return await work
    finally:
        pulse.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await pulse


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
                      f"{text}. Check your configured GitHub token "
                      "(NEXUS_GITHUB_READ_TOKEN for metadata reads or writer credentials).",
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
    if settings.stop_file.exists():
        log.warning("emergency stop active; daily cycle planner skips enqueueing")
        return []
    from nexus.autonomy.approvals import expire_stale

    queue = JobQueue(db, settings=settings)
    expired = expire_stale(db)
    ids: list[int | None] = [queue.enqueue("discover", priority=10)]
    policy = WritePolicy(settings, db)
    scope = policy.write_scope()
    effective = {p.full_name: p for p in policy.autonomy.effective_all()}
    with db.session() as s:
        repos = list(s.scalars(select(Repository).where(
            Repository.access_status == "accessible", Repository.is_archived.is_(False),
            Repository.default_branch.is_not(None))))
    allowed_repos = [r for r in repos if is_scan_allowed(settings, r.full_name)]
    oldest = sorted(allowed_repos,
                    key=lambda r: (r.full_name.lower() not in scope,
                                   r.last_scanned_at or datetime.min.replace(tzinfo=UTC)))
    for repo in oldest[: settings.daily_scan_limit]:
        ids.append(queue.enqueue("scan", repo.full_name, priority=50))
    # Repairs are agent goals (manager → research → developer → tester → security →
    # reviewer → devops → documentation); one `agents` job runs every active goal.
    from nexus.agents.workflows import active_goal_count, start_goal

    repairing, new_goals = [], 0
    for repo in allowed_repos:
        pol = effective.get(repo.full_name.lower())
        if pol is not None and pol.permission("propose_patch") == "allow":
            repairing.append(repo.full_name)
            _goal, created = start_goal(settings, db, "repair", repo.full_name,
                                        requested_by="planner")
            new_goals += int(created)
    if active_goal_count(db):
        ids.append(queue.enqueue("agents", priority=60, delay_s=0, max_attempts=2))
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
