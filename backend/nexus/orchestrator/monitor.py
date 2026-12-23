"""Continuous monitoring between the daily checks (owner request, 2026-12-23).

The API's health loop calls `tick` every few minutes while NEXUS runs; there is no schedule of
its own. Each call does at most one thing, in this order:

1. queued work that is due but has no worker (for example after a restart or once the internet is
   back) gets a worker;
2. verified fixes that could not be pushed while offline are queued for publishing;
3. a repository whose newest scan found something, and where NEXUS may prepare patches, gets a
   repair goal (once per repository and day);
4. the allowed repository that waited longest is scanned again.

Nothing here decides permissions: the scan allowlist, the autonomy policy and every limit are
enforced where the work runs. During an emergency stop, on a low battery, while any worker or
cycle is active, or while an update of NEXUS is being installed it does nothing.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select

from nexus.config import Settings
from nexus.core.policy import WritePolicy
from nexus.core.policy.autonomy import is_scan_allowed
from nexus.db.models import (
    AgentGoal,
    Job,
    RepairJob,
    Repository,
    RepositoryScan,
    ScanFinding,
    SystemState,
)
from nexus.db.queries import update_switching
from nexus.db.session import Database
from nexus.orchestrator.conditions import Conditions
from nexus.orchestrator.queue import NEEDS_INTERNET, JobQueue
from nexus.repair.service import HELD_NOTE
from nexus.timeutil import IST

log = logging.getLogger(__name__)
COUNT_KEY = "monitor_scans:"

Launcher = Callable[[Settings, Database], int | None]


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def tick(settings: Settings, db: Database, *, launcher: Launcher | None = None,
         conditions: Callable[[Settings], Conditions] | None = None,
         now: datetime | None = None) -> dict[str, Any]:
    from nexus.autonomy.control import spawn_worker, worker_active
    from nexus.orchestrator import conditions as conditions_mod

    now = now or datetime.now(UTC)
    if settings.monitor_hours <= 0:
        return {"action": "disabled"}
    if settings.stop_file.exists():
        return {"action": "stopped"}
    with db.session() as s:
        if update_switching(s):
            return {"action": "updating"}
    if worker_active(db, settings):
        return {"action": "busy"}
    cond = (conditions or conditions_mod.recovery_conditions)(settings)
    if cond.blocked_reason == "on_battery":
        return {"action": "waiting", "reason": "on_battery"}
    start = launcher or spawn_worker
    queue = JobQueue(db, settings=settings)

    due = _due_jobs(db, now, online=cond.online)
    if due:
        return {"action": "resumed_queue", "jobs": due, "pid": start(settings, db)}
    if cond.online and _held_pushes(db):
        queue.enqueue("publish_pending", priority=20)
        return {"action": "publishing", "pid": start(settings, db)}

    allowed = _allowed(settings, db)
    target = _repair_candidate(settings, db, allowed, now)
    if target is not None:
        from nexus.agents.workflows import start_goal

        _goal, created = start_goal(settings, db, "repair", target, requested_by="monitor")
        queue.enqueue("agents", priority=60, max_attempts=2)
        return {"action": "repair", "target": target, "created": created,
                "pid": start(settings, db)}

    if _scans_today(db, now) >= settings.monitor_daily_scans:
        return {"action": "daily_limit"}
    repo = _stalest(settings, db, allowed, now)
    if repo is None:
        return {"action": "up_to_date"}
    if queue.enqueue("scan", repo, priority=50) is None:
        return {"action": "busy"}
    _count_scan(db, now)
    return {"action": "scan", "target": repo, "pid": start(settings, db)}


def _due_jobs(db: Database, now: datetime, *, online: bool) -> int:
    query = select(func.count(Job.id)).where(Job.status == "queued", Job.run_after <= now)
    if not online:
        query = query.where(Job.kind.not_in(NEEDS_INTERNET))
    with db.session() as s:
        return int(s.scalar(query) or 0)


def _held_pushes(db: Database) -> bool:
    with db.session() as s:
        return s.scalars(select(RepairJob.id).where(
            RepairJob.status == "proposed", RepairJob.error.like(f"{HELD_NOTE}%")
        ).limit(1)).first() is not None


def _allowed(settings: Settings, db: Database) -> list[Repository]:
    with db.session() as s:
        rows = list(s.scalars(select(Repository).where(
            Repository.access_status == "accessible", Repository.is_archived.is_(False),
            Repository.default_branch.is_not(None))))
        s.expunge_all()
    return [r for r in rows if is_scan_allowed(settings, r.full_name)]


def _repair_candidate(settings: Settings, db: Database, allowed: list[Repository],
                      now: datetime) -> str | None:
    policies = {p.full_name.lower(): p
                for p in WritePolicy(settings, db).autonomy.effective_all()}
    day_ago = now - timedelta(days=1)
    with db.session() as s:
        for repo in allowed:
            pol = policies.get(repo.full_name.lower())
            if pol is None or pol.permission("propose_patch") != "allow":
                continue
            recent_goal = s.scalars(select(AgentGoal.id).where(
                AgentGoal.kind == "repair", func.lower(AgentGoal.target) == repo.full_name.lower(),
                AgentGoal.created_at >= day_ago).limit(1)).first()
            if recent_goal is not None:
                continue
            scan = s.scalars(select(RepositoryScan).where(
                RepositoryScan.repository_id == repo.id).order_by(
                RepositoryScan.id.desc()).limit(1)).first()
            if scan is None or scan.status not in ("succeeded", "partial") \
                    or _utc(scan.started_at) < day_ago:
                continue
            found = s.scalars(select(ScanFinding.id).where(
                ScanFinding.scan_id == scan.id, ScanFinding.status == "open",
                ScanFinding.confidence.in_(("confirmed", "probable"))).limit(1)).first()
            if found is not None:
                return repo.full_name
    return None


def _stalest(settings: Settings, db: Database, allowed: list[Repository],
             now: datetime) -> str | None:
    """Changed repositories first, then the one scanned longest ago. A repository whose last
    scan job is recent is left alone, also when that scan failed."""
    cutoff = now - timedelta(hours=settings.monitor_hours)
    with db.session() as s:
        tried = {str(t).lower() for t in s.scalars(select(Job.target).where(
            Job.kind == "scan", Job.created_at >= cutoff, Job.target.is_not(None)))}
    waiting = [r for r in allowed if r.full_name.lower() not in tried
               and (r.last_scanned_at is None or _utc(r.last_scanned_at) < cutoff)]
    if not waiting:
        return None
    oldest = datetime.min.replace(tzinfo=UTC)

    def order(r: Repository) -> tuple[bool, datetime]:
        scanned = _utc(r.last_scanned_at) if r.last_scanned_at else oldest
        changed = r.last_commit_at is not None and _utc(r.last_commit_at) > scanned
        return (not changed, scanned)

    return min(waiting, key=order).full_name


def _day_key(now: datetime) -> str:
    return COUNT_KEY + now.astimezone(IST).date().isoformat()


def _scans_today(db: Database, now: datetime) -> int:
    with db.session() as s:
        row = s.get(SystemState, _day_key(now))
        return int(row.value) if row is not None else 0


def _count_scan(db: Database, now: datetime) -> None:
    with db.session() as s:
        row = s.get(SystemState, _day_key(now))
        if row is None:
            s.add(SystemState(key=_day_key(now), value="1"))
        else:
            row.value = str(int(row.value) + 1)
