"""The daily cycle with reliable run tracking.

Every `nexus cycle` is recorded as a CycleRun with a heartbeat. That lets NEXUS tell apart:
  succeeded / failed   the run finished (failed = an exception ended it)
  running              still executing and its heartbeat is fresh
  interrupted          the process ended without finishing (shutdown, crash, kill)
  skipped              another cycle held the lock, so this one did not start
  missed               no run started within the grace period after the scheduled time
An interrupted run is never marked successful. A database lock row (primary-key insert)
guarantees only one cycle runs at a time, across processes.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import sys
import time as time_mod
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, time, timedelta
from typing import Any

from sqlalchemy import and_, delete, or_, select, text
from sqlalchemy.exc import IntegrityError

from nexus import audit
from nexus.config import Settings
from nexus.db.models import CycleRun, Job, Notification, SystemState
from nexus.db.session import Database
from nexus.notify.service import Category, Event, Severity, deliver_pending, notify
from nexus.redaction import redact

log = logging.getLogger(__name__)
LOCK_KEY = "cycle_lock"
MONITOR_KEY = "schedule_monitor_since"
RECOVERY_CLAIM_PREFIX = "cycle_recovery:"
HEARTBEAT_S = 30.0


def pid_alive(pid: int) -> bool:
    """True if a process with this id is running. Never sends a signal (on Windows,
    os.kill(pid, 0) would be CTRL_C_EVENT)."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _scheduled_time(settings: Settings) -> time:
    hour, _, minute = settings.cycle_time.partition(":")
    return time(int(hour), int(minute or 0))


def _local_tz() -> Any:
    return datetime.now().astimezone().tzinfo


def acquire_lock(db: Database, run_id: int) -> bool:
    try:
        with db.session() as s:
            s.add(SystemState(key=LOCK_KEY, value=str(run_id)))
        return True
    except IntegrityError:
        return False


def release_lock(db: Database, run_id: int) -> None:
    with db.session() as s:
        s.execute(delete(SystemState).where(SystemState.key == LOCK_KEY,
                                            SystemState.value == str(run_id)))


def check_cycle_health(db: Database, settings: Settings, now: datetime | None = None,
                       alive: Any = pid_alive,
                       errors: list[str] | None = None) -> dict[str, int]:
    """Detect interrupted, unresponsive and missed cycles and stalled jobs. Never raises.

    All-zero counts only mean "healthy" when ``errors`` stays empty: a check that could not
    run (database locked or not reachable yet) is reported there, never as a clean result.
    """
    found = {"interrupted": 0, "unresponsive": 0, "missed": 0, "stalled_jobs": 0}
    try:
        now = now or datetime.now(UTC)
        _check_running(db, settings, now, alive, found)
        _check_missed(db, settings, now, found)
        _check_stalled_jobs(db, settings, now, found)
        from nexus.inventory.service import close_abandoned_runs

        close_abandoned_runs(db, settings.github_owner, now)
    except Exception as exc:  # noqa: BLE001 - health checks must never take NEXUS down
        log.exception("cycle health check failed")
        if errors is not None:
            errors.append(describe_error(exc))
    return found


def describe_error(exc: BaseException) -> str:
    """One redacted line for an exception: its class and first message line, no traceback."""
    orig = getattr(exc, "orig", None) or exc  # SQLAlchemy wraps the driver's error
    first = (str(orig).strip().splitlines() or [""])[0]
    return redact(f"{type(orig).__name__}: {first}")[:300]


def wait_for_database(db: Database, attempts: int = 3, delay_s: float = 5.0,
                      sleep: Callable[[float], None] | None = None) -> str | None:
    """Readiness probe for the sign-in health check: open the database, bring the schema up to
    date and run one query, retrying a few times. Returns None when ready, otherwise the last
    error. A database that is locked or not reachable yet (still starting, drive not mounted)
    is "not ready", which is an infrastructure state: it is never reported as corruption."""
    last = ""
    for attempt in range(max(1, attempts)):
        try:
            db.create_all()
            with db.session() as s:
                s.execute(text("SELECT 1"))
            return None
        except Exception as exc:  # noqa: BLE001 - reported to the caller, not raised
            last = describe_error(exc)
            log.warning("database not ready (attempt %d of %d): %s", attempt + 1, attempts, last)
        if attempt + 1 < attempts:
            (sleep or time_mod.sleep)(delay_s)
    return last


def _check_running(db: Database, settings: Settings, now: datetime, alive: Any,
                   found: dict[str, int]) -> None:
    stale = timedelta(minutes=settings.cycle_stale_minutes)
    events: list[Event] = []
    with db.session() as s:
        for run in s.scalars(select(CycleRun).where(CycleRun.status == "running")):
            if run.pid != os.getpid() and (run.pid is None or not alive(run.pid)):
                run.status = "interrupted"
                run.finished_at = now
                run.error = ("the cycle process ended without finishing "
                             "(Windows shutdown or restart, crash, or the process was killed)")
                s.execute(delete(SystemState).where(SystemState.key == LOCK_KEY,
                                                    SystemState.value == str(run.id)))
                found["interrupted"] += 1
                events.append(Event(
                    Category.CYCLE_INTERRUPTED, Severity.ERROR,
                    "Nightly cycle was interrupted",
                    f"Cycle #{run.id} started {run.started_at:%Y-%m-%d %H:%M} UTC and stopped "
                    f"without finishing (last heartbeat {run.heartbeat_at:%H:%M} UTC). It was "
                    "not counted as successful; queued work resumes at the next cycle.",
                    source="scheduler", dedupe_key=f"cycle-interrupted:{run.id}",
                    dedupe_minutes=60 * 24 * 30))
            elif now - run.heartbeat_at > stale:
                found["unresponsive"] += 1
                minutes = int((now - run.heartbeat_at).total_seconds() // 60)
                events.append(Event(
                    Category.CYCLE_UNRESPONSIVE, Severity.WARNING,
                    "Nightly cycle is not responding",
                    f"Cycle #{run.id} (process {run.pid}) is still alive but has not reported "
                    f"for {minutes} minutes. If the PC was asleep it continues on its own.",
                    source="scheduler", dedupe_key=f"cycle-unresponsive:{run.id}",
                    dedupe_minutes=60 * 24))
        lock = s.get(SystemState, LOCK_KEY)
        if lock is not None:
            holder = s.get(CycleRun, int(lock.value)) if lock.value.isdigit() else None
            if holder is None or holder.status != "running":
                s.delete(lock)  # lock left behind by a run that is no longer running
    for event in events:
        notify(db, settings, event)


def _slot_covered(s: Any, slot: datetime, grace: timedelta, slot_date: str) -> bool:
    """True if a non-skipped cycle started, overlapped, or targeted this scheduled slot."""
    start_lo = slot - timedelta(minutes=5)
    start_hi = slot + grace
    return s.scalars(select(CycleRun.id).where(
        CycleRun.status != "skipped",
        or_(
            and_(CycleRun.started_at >= start_lo, CycleRun.started_at <= start_hi),
            and_(CycleRun.status == "running", CycleRun.started_at <= start_hi),
            and_(CycleRun.status.in_(("succeeded", "failed")),
                 CycleRun.finished_at.is_not(None),
                 CycleRun.started_at <= start_hi, CycleRun.finished_at >= start_lo),
            and_(CycleRun.status == "interrupted",
                 CycleRun.started_at <= start_hi, CycleRun.heartbeat_at >= start_lo),
            CycleRun.scheduled_slot == slot_date,
        ),
    )).first() is not None


def _active_running_run(s: Any, alive: Any) -> CycleRun | None:
    lock = s.get(SystemState, LOCK_KEY)
    if lock is not None and lock.value.isdigit():
        holder = s.get(CycleRun, int(lock.value))
        if holder is not None and holder.status == "running" and (
            holder.pid == os.getpid() or (holder.pid is not None and alive(holder.pid))
        ):
            return holder
    for run in s.scalars(select(CycleRun).where(CycleRun.status == "running")):
        if run.pid == os.getpid() or (run.pid is not None and alive(run.pid)):
            return run
    return None


def _slot_completed(s: Any, slot_date: str, slot: datetime, next_slot: datetime) -> bool:
    return s.scalars(select(CycleRun.id).where(
        CycleRun.status == "succeeded",
        or_(
            CycleRun.scheduled_slot == slot_date,
            and_(CycleRun.started_at >= slot - timedelta(minutes=5),
                 CycleRun.started_at < next_slot),
        ),
    )).first() is not None


def _slot_recovery_claimed(s: Any, slot_date: str) -> bool:
    if s.get(SystemState, f"{RECOVERY_CLAIM_PREFIX}{slot_date}") is not None:
        return True
    return s.scalars(select(CycleRun.id).where(
        CycleRun.trigger == "recovery",
        CycleRun.scheduled_slot == slot_date,
        CycleRun.status != "skipped",
    )).first() is not None


def _claim_recovery_slot(db: Database, slot_date: str, now: datetime) -> bool:
    try:
        with db.session() as s:
            s.add(SystemState(key=f"{RECOVERY_CLAIM_PREFIX}{slot_date}", value=now.isoformat()))
        return True
    except IntegrityError:
        return False


def _release_recovery_claim(db: Database, slot_date: str) -> None:
    with db.session() as s:
        s.execute(delete(SystemState).where(
            SystemState.key == f"{RECOVERY_CLAIM_PREFIX}{slot_date}",
        ))


def _check_missed(db: Database, settings: Settings, now: datetime,
                  found: dict[str, int]) -> None:
    with db.session() as s:
        marker = s.get(SystemState, MONITOR_KEY)
        if marker is None:
            s.add(SystemState(key=MONITOR_KEY, value=now.isoformat()))
            return  # monitoring starts now; earlier days are not judged
        since = datetime.fromisoformat(marker.value)
    tz = _local_tz()
    grace = timedelta(hours=settings.cycle_grace_hours)
    at = _scheduled_time(settings)
    local_now = now.astimezone(tz)
    first_day = max(since.astimezone(tz).date(), (local_now - timedelta(days=7)).date())
    day = first_day
    while day <= local_now.date():
        slot = datetime.combine(day, at, tzinfo=tz).astimezone(UTC)
        day += timedelta(days=1)
        if slot < since or slot + grace > now:
            continue
        local = slot.astimezone(tz)
        slot_date = f"{local:%Y-%m-%d}"
        key = f"cycle-missed:{slot_date}"
        with db.session() as s:
            covered = _slot_covered(s, slot, grace, slot_date)
            reported = s.scalars(select(Notification.id).where(
                Notification.dedupe_key == key)).first()
        if covered or reported is not None:
            continue  # ran, interrupted, or this day was already reported (once per day)
        found["missed"] += 1
        notify(db, settings, Event(
            Category.CYCLE_MISSED, Severity.ERROR, "Scheduled cycle did not run",
            f"No cycle started between {local:%Y-%m-%d %H:%M} and "
            f"{(local + grace):%H:%M} local time. Usual causes: the PC was off or asleep, "
            "you were signed out, or it was on battery. Run `uv run nexus cycle` to catch up.",
            source="scheduler", dedupe_key=key,
            dedupe_minutes=60 * 24 * 30, quiet_if_acknowledged=True))


def assess_recovery(db: Database, settings: Settings, now: datetime | None = None,
                    alive: Any = pid_alive) -> dict[str, Any]:
    """Inspect interrupted vs missed cycles and evaluate catch-up recovery safeguards."""
    now = now or datetime.now(UTC)
    tz = _local_tz()
    grace = timedelta(hours=settings.cycle_grace_hours)
    catchup = timedelta(hours=settings.cycle_catchup_hours)
    at = _scheduled_time(settings)
    local_now = now.astimezone(tz)

    with db.session() as s:
        marker = s.get(SystemState, MONITOR_KEY)
        since = datetime.fromisoformat(marker.value) if marker is not None else None
        cycle_running = _active_running_run(s, alive) is not None
        week_ago = now - timedelta(days=7)
        interrupted_rows = list(s.scalars(select(CycleRun).where(
            CycleRun.status == "interrupted", CycleRun.started_at >= week_ago,
        ).order_by(CycleRun.id.desc())))
        interrupted_runs = [
            {"run_id": r.id, "trigger": r.trigger, "scheduled_slot": r.scheduled_slot,
             "started_at": r.started_at.isoformat(),
             "finished_at": r.finished_at.isoformat() if r.finished_at else None}
            for r in interrupted_rows
        ]
        missed_slots: list[dict[str, Any]] = []
        if since is not None:
            first_day = max(since.astimezone(tz).date(), (local_now - timedelta(days=7)).date())
            day = first_day
            while day <= local_now.date():
                slot = datetime.combine(day, at, tzinfo=tz).astimezone(UTC)
                next_slot = datetime.combine(day + timedelta(days=1), at, tzinfo=tz).astimezone(UTC)
                day += timedelta(days=1)
                if slot < since or slot + grace > now:
                    continue
                local = slot.astimezone(tz)
                slot_date = f"{local:%Y-%m-%d}"
                if _slot_covered(s, slot, grace, slot_date):
                    continue  # covered on time or interrupted (not a missed slot)
                catchup_end = slot + catchup
                reason: str | None = None
                if settings.stop_file.exists():
                    reason = "emergency_stop"
                elif cycle_running:
                    reason = "cycle_already_running"
                elif _slot_completed(s, slot_date, slot, next_slot):
                    reason = "already_completed"
                elif _slot_recovery_claimed(s, slot_date):
                    reason = "already_attempted"
                elif settings.cycle_catchup_hours <= settings.cycle_grace_hours:
                    reason = "catchup_window_disabled"
                elif now > catchup_end:
                    reason = "outside_catchup_window"
                missed_slots.append({
                    "slot_date": slot_date,
                    "scheduled_at": local.isoformat(),
                    "grace_ended_at": (slot + grace).astimezone(tz).isoformat(),
                    "catchup_until": catchup_end.astimezone(tz).isoformat(),
                    "eligible": reason is None,
                    "blocked_reason": reason,
                })
    eligible = [m["slot_date"] for m in missed_slots if m["eligible"]]
    return {
        "auto_recover_enabled": settings.cycle_auto_recover,
        "monitoring_active": since is not None,
        "grace_hours": settings.cycle_grace_hours,
        "catchup_hours": settings.cycle_catchup_hours,
        "cycle_running": cycle_running,
        "interrupted_runs": interrupted_runs,
        "missed_slots": missed_slots,
        "recommended_slot": eligible[-1] if eligible else None,
    }


async def recover_missed_cycles(
    db: Database,
    settings: Settings,
    *,
    now: datetime | None = None,
    allow_disabled: bool = False,
    max_jobs: int | None = None,
    alive: Any = pid_alive,
    runner: Callable[..., Awaitable[int]] | None = None,
) -> dict[str, Any]:
    """Evaluate missed-cycle safeguards and run at most one catch-up cycle if permitted."""
    now = now or datetime.now(UTC)
    health = check_cycle_health(db, settings, now=now, alive=alive)
    plan = assess_recovery(db, settings, now=now, alive=alive)
    if not settings.cycle_auto_recover and not allow_disabled:
        return {"action": "disabled", "recovered_slot": None, "exit_code": None,
                "health": health, "plan": plan}
    slot_date = plan["recommended_slot"]
    if slot_date is None:
        return {"action": "none", "recovered_slot": None, "exit_code": None,
                "health": health, "plan": plan}
    if not _claim_recovery_slot(db, slot_date, now):
        return {"action": "duplicate_blocked", "recovered_slot": None, "exit_code": None,
                "health": health, "plan": plan}
    exec_cycle = runner or run_cycle
    code = await exec_cycle(settings, db, trigger="recovery", max_jobs=max_jobs,
                            scheduled_slot=slot_date)
    if code == 3:
        _release_recovery_claim(db, slot_date)
        return {"action": "duplicate_blocked", "recovered_slot": None, "exit_code": code,
                "health": health, "plan": plan}
    return {"action": "ran", "recovered_slot": slot_date, "exit_code": code,
            "health": health, "plan": plan}


def _check_stalled_jobs(db: Database, settings: Settings, now: datetime,
                        found: dict[str, int]) -> None:
    with db.session() as s:
        stalled = list(s.scalars(select(Job).where(
            Job.status == "running", Job.lease_expires_at.is_not(None),
            Job.lease_expires_at < now)))
        rows = [(j.id, j.kind, j.target, j.lease_owner) for j in stalled]
    for job_id, kind, target, owner in rows:
        found["stalled_jobs"] += 1
        notify(db, settings, Event(
            Category.WORKER_CRASH, Severity.WARNING, "Worker stopped responding",
            f"Job #{job_id} ({kind}) held by {owner or 'a worker'} passed its lease without "
            "finishing. The worker crashed, was closed or is stuck; the job is re-queued "
            "automatically by the next worker run.",
            source="worker", repository=target, job_id=job_id,
            dedupe_key=f"job-stalled:{job_id}", dedupe_minutes=60 * 24))


async def _heartbeat(db: Database, run_id: int, pauses: list[int]) -> None:
    last = datetime.now(UTC)
    while True:
        await asyncio.sleep(HEARTBEAT_S)
        now = datetime.now(UTC)
        gap = (now - last).total_seconds()
        if gap > HEARTBEAT_S * 4:  # the process was frozen: the PC slept or hibernated
            pauses.append(round(gap / 60))
        last = now
        try:
            with db.session() as s:
                run = s.get(CycleRun, run_id)
                if run is not None:
                    run.heartbeat_at = now
        except Exception:  # noqa: BLE001 - a missed heartbeat only delays detection
            log.warning("cycle heartbeat write failed", exc_info=True)


def integrity_problem(db: Database) -> str | None:
    """None when the database and the audit chain are intact, else a description."""
    with db.session() as s:
        result = s.execute(text("PRAGMA quick_check")).scalar()
        if result != "ok":
            return f"SQLite quick_check reported: {str(result)[:200]}"
        verdict = audit.verify(s)
        if not verdict.ok:
            return f"audit hash chain broken at entry {verdict.first_bad_id}: {verdict.reason}"
    return None


def _infer_scheduled_slot(settings: Settings, now: datetime) -> str:
    tz = _local_tz()
    local_now = now.astimezone(tz)
    today_slot = datetime.combine(local_now.date(), _scheduled_time(settings), tzinfo=tz)
    if local_now >= today_slot - timedelta(minutes=5):
        return f"{today_slot:%Y-%m-%d}"
    return f"{(today_slot - timedelta(days=1)):%Y-%m-%d}"


async def run_cycle(settings: Settings, db: Database, *, trigger: str = "manual",
                    max_jobs: int | None = None, scheduled_slot: str | None = None) -> int:
    """Run one tracked daily cycle. Exit code: 0 ok, 1 failed or jobs failed, 2 finished with
    work deferred (the Docker sandbox was unavailable), 3 skipped."""
    from nexus.db import backup as backup_mod
    from nexus.orchestrator import worker as worker_mod

    check_cycle_health(db, settings)
    slot = scheduled_slot or (_infer_scheduled_slot(settings, datetime.now(UTC))
                              if trigger == "scheduled" else None)
    with db.session() as s:
        run = CycleRun(trigger=trigger, scheduled_slot=slot, pid=os.getpid())
        s.add(run)
        s.flush()
        run_id = run.id
    if not acquire_lock(db, run_id):
        _finish(db, run_id, "skipped", {}, "another cycle is already running")
        notify(db, settings, Event(
            Category.CYCLE_SKIPPED, Severity.WARNING, "Cycle not started: one is already running",
            "A second cycle was requested while another was still running, so it was skipped.",
            source="scheduler", dedupe_key="cycle-skipped"))
        return 3

    notify(db, settings, Event(Category.CYCLE_STARTED, Severity.INFO, "Nightly cycle started",
                               f"Cycle #{run_id} ({trigger}).", source="scheduler",
                               dedupe_key=f"cycle-started:{run_id}"))
    pauses: list[int] = []
    beat = asyncio.create_task(_heartbeat(db, run_id, pauses))
    summary: dict[str, Any] = {"trigger": trigger}
    if slot:
        summary["scheduled_slot"] = slot
    status, error, code = "failed", None, 1
    try:
        problem = integrity_problem(db)
        if problem:
            notify(db, settings, Event(
                Category.DB_INTEGRITY, Severity.CRITICAL, "Database integrity check failed",
                f"{problem}. The cycle was stopped before doing any work. Restore from "
                "data/backups (docs/BACKUP_AND_RECOVERY.md).", source="scheduler",
                dedupe_key="db-integrity"))
            raise RuntimeError(problem)
        try:
            summary["backup"] = backup_mod.backup_database(settings, db).to_dict()
        except Exception as exc:  # noqa: BLE001 - reported, never blocks the cycle
            summary["backup"] = {"error": f"{exc.__class__.__name__}: {exc}"}
            print(f"backup failed: {exc.__class__.__name__}: {exc}", file=sys.stderr)
            notify(db, settings, Event(
                Category.BACKUP_FAILED, Severity.ERROR, "Database backup failed",
                f"{exc.__class__.__name__}: {exc}. The cycle continued without a new backup.",
                source="backup", dedupe_key="backup-failed"))
        try:
            from nexus.logging_setup import rotate_logs

            summary["logs"] = rotate_logs(settings.log_dir)
        except Exception as exc:  # noqa: BLE001 - housekeeping never blocks the cycle
            summary["logs"] = {"error": exc.__class__.__name__}
        summary["planned"] = len(worker_mod.plan_daily_cycle(settings, db))
        summary["docker"] = await asyncio.to_thread(_docker_preflight, settings, db)
        stats = await worker_mod.run_worker(settings, db, max_jobs=max_jobs)
        summary["jobs"] = stats
        if summary["docker"].get("available"):
            summary["dep_cache"] = await asyncio.to_thread(_cache_housekeeping, settings, db)
        status = "succeeded"
        code = 1 if stats.get("failed") else (2 if stats.get("deferred") else 0)
    except (asyncio.CancelledError, KeyboardInterrupt, SystemExit) as exc:
        status, error = "interrupted", f"stopped by {exc.__class__.__name__}"
        raise
    except Exception as exc:  # noqa: BLE001 - recorded and reported below
        status, error = "failed", f"{exc.__class__.__name__}: {exc}"
        log.exception("cycle %s failed", run_id)
    finally:
        beat.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await beat
        if pauses:
            summary["paused_minutes"] = pauses
        _finish(db, run_id, status, summary, error)
        release_lock(db, run_id)
        _report(db, settings, run_id, status, summary, error)
    return code


def _cache_housekeeping(settings: Settings, db: Database) -> dict[str, Any]:
    """Keep the shared dependency cache under NEXUS_DEP_CACHE_MAX_MB after the worker is done.
    Housekeeping never fails a cycle: an error is recorded in the summary instead."""
    if not settings.dep_cache:
        return {"skipped": "NEXUS_DEP_CACHE is off"}
    from nexus.execution.depcache import DependencyCache

    try:
        return DependencyCache(settings, db).enforce_limit()
    except Exception as exc:  # noqa: BLE001 - recorded, never blocks the cycle
        return {"error": f"{exc.__class__.__name__}: {exc}"[:300]}


def _docker_preflight(settings: Settings, db: Database) -> dict[str, Any]:
    """Scans need the Docker sandbox. Start Docker Desktop if allowed; if it stays down, say
    so once. The scans are then deferred by the worker (never recorded as failed scans)."""
    from nexus.execution.docker_host import ensure_docker

    try:
        state = ensure_docker(settings).to_dict()
    except Exception as exc:  # noqa: BLE001 - the worker still defers scans on its own
        state = {"available": False, "started": False, "detail": f"check failed: {exc}"}
    if not state["available"]:
        notify(db, settings, Event(
            Category.SANDBOX_UNAVAILABLE, Severity.WARNING,
            "Docker is not running: scans postponed",
            f"{state['detail']}. Repository scans and repair verification need the Docker "
            "sandbox (untrusted code never runs on this PC directly), so they stay queued and "
            "run once Docker is up. Start Docker Desktop, then `uv run nexus worker`.",
            source="scheduler", dedupe_key="sandbox-unavailable", dedupe_minutes=12 * 60))
    return state


def _finish(db: Database, run_id: int, status: str, summary: dict[str, Any],
            error: str | None) -> None:
    with db.session() as s:
        run = s.get(CycleRun, run_id)
        if run is not None:
            run.status, run.summary, run.error = status, summary, error
            run.finished_at = run.heartbeat_at = datetime.now(UTC)
        audit.append(s, "scheduler", f"cycle.{status}", None,
                     {"run": run_id, "error": error, **{k: v for k, v in summary.items()
                                                       if k in ("planned", "jobs")}})


def _report(db: Database, settings: Settings, run_id: int, status: str,
            summary: dict[str, Any], error: str | None) -> None:
    jobs = summary.get("jobs") or {}
    paused = summary.get("paused_minutes")
    note = f" The PC slept during the run ({sum(paused)} min paused)." if paused else ""
    if status == "succeeded":
        failed, stopped = jobs.get("failed", 0), jobs.get("stopped", 0)
        deferred, bad_scans = jobs.get("deferred", 0), jobs.get("scans_failed", 0)
        detail = (f"{jobs.get('succeeded', 0)} jobs succeeded, {failed} failed, "
                  f"{jobs.get('retried', 0)} retried, {deferred} deferred.")
        scans = {k[6:]: v for k, v in jobs.items() if k.startswith("scans_")}
        if scans:
            detail += " Scans: " + ", ".join(f"{v} {k}" for k, v in sorted(scans.items())) + "."
        detail += note
        if stopped:
            event = Event(Category.CYCLE_COMPLETED, Severity.WARNING,
                          "Cycle ended early: emergency stop is on", detail, source="scheduler")
        elif failed:
            event = Event(Category.CYCLE_COMPLETED, Severity.WARNING,
                          f"Nightly cycle finished with {failed} failed job(s)", detail,
                          source="scheduler")
        elif deferred:
            event = Event(Category.CYCLE_COMPLETED, Severity.WARNING,
                          f"Nightly cycle finished with {deferred} job(s) postponed", detail,
                          source="scheduler")
        elif bad_scans:
            event = Event(Category.CYCLE_COMPLETED, Severity.WARNING,
                          f"Nightly cycle finished: {bad_scans} scan(s) failed", detail,
                          source="scheduler")
        else:
            event = Event(Category.CYCLE_COMPLETED, Severity.SUCCESS,
                          "Nightly cycle completed", detail, source="scheduler")
    elif status == "interrupted":
        event = Event(Category.CYCLE_INTERRUPTED, Severity.ERROR, "Nightly cycle was interrupted",
                      f"{error}. Not counted as successful.{note}", source="scheduler")
    else:
        event = Event(Category.CYCLE_FAILED, Severity.ERROR, "Nightly cycle failed",
                      f"{error}{note}", source="scheduler")
    event.dedupe_key = f"cycle-{status}:{run_id}"
    notify(db, settings, event)
    with contextlib.suppress(Exception):
        from nexus.notify.service import cleanup

        cleanup(db, settings)
    deliver_pending(db, settings)  # retries anything still pending
