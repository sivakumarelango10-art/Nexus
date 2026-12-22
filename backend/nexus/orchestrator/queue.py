"""SQLite-backed job queue with leases, retries with backoff and per-target exclusivity."""

from __future__ import annotations

import os
import socket
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import or_, select, update

from nexus import audit
from nexus.config import Settings
from nexus.core.policy import WritePolicy
from nexus.db.models import AgentLock, Job, Repository, RepositoryScan
from nexus.db.queries import update_switching
from nexus.db.session import Database

ACTIVE = ("queued", "running")
# These job kinds do nothing without GitHub; scans and agent work go on with local copies.
NEEDS_INTERNET = frozenset({
    "discover", "merge_pending", "create_project", "approval", "publish_pending"})


def worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"[:64]


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _local_worker_pid(owner: str | None, host: str) -> int | None:
    if not owner or ":" not in owner:
        return None
    owner_host, pid_raw = owner.rsplit(":", 1)
    if owner_host != host or not pid_raw.isdigit():
        return None
    return int(pid_raw)


def _consume_one_time_flag(job: Job) -> None:
    cp = dict(job.checkpoint or {})
    if "one_time_scan_target" in cp:
        cp.pop("one_time_scan_target", None)
        cp["one_time_scan_consumed"] = True
        job.checkpoint = cp


@dataclass(frozen=True)
class ClaimedJob:
    id: int
    kind: str
    target: str | None
    params: dict[str, Any]
    attempts: int
    checkpoint: dict[str, Any]


class JobQueue:
    def __init__(self, db: Database, lease_s: int = 3600, *,
                 settings: Settings | None = None) -> None:
        self.db = db
        self.lease_s = lease_s
        self.settings = settings

    def enqueue(self, kind: str, target: str | None = None, params: dict[str, Any] | None = None,
                priority: int = 100, delay_s: float = 0, max_attempts: int = 3, *,
                settings: Settings | None = None) -> int | None:
        """Add a job unless an identical (kind, target) job is already queued or running."""
        cfg = settings or self.settings
        if cfg is not None:
            policy = WritePolicy(cfg, self.db)
            policy.check_stop()
            if kind == "scan" and target:
                policy.check_scan_repo(target)
        with self.db.session() as s:
            dup = s.scalars(select(Job.id).where(
                Job.kind == kind, Job.target.is_(None) if target is None else Job.target == target,
                Job.status.in_(ACTIVE))).first()
            if dup is not None:
                return None
            job = Job(kind=kind, target=target, params=params or {}, priority=priority,
                      max_attempts=max_attempts,
                      run_after=datetime.now(UTC) + timedelta(seconds=delay_s))
            s.add(job)
            s.flush()
            return job.id

    def reconcile_stalled_jobs(
        self,
        *,
        now: datetime | None = None,
        alive: Callable[[int], bool] | None = None,
        host: str | None = None,
        actor: str = "orchestrator",
        job_ids: Sequence[int] | None = None,
        force: bool = False,
        requeue_incomplete: bool = True,
    ) -> dict[str, list[int]]:
        """Reconcile stalled `running` jobs whose leases expired or whose local worker PID exited.

        For `scan` jobs whose `RepositoryScan` already completed (`finished_at` populated), the
        job is finalized to match that scan instead of re-queueing it. Incomplete stalled jobs are
        returned to `queued`.
        """
        from nexus.orchestrator.cycle import pid_alive

        now = now or datetime.now(UTC)
        check_alive = alive or pid_alive
        local_host = host or socket.gethostname()
        reconciled: list[int] = []
        requeued: list[int] = []
        with self.db.session() as s:
            stmt = select(Job).where(Job.status == "running").order_by(Job.id)
            if job_ids is not None:
                stmt = stmt.where(Job.id.in_(list(job_ids)))
            jobs = list(s.scalars(stmt))
            for job in jobs:
                expired = job.lease_expires_at is not None and _utc(job.lease_expires_at) < now
                owner_pid = _local_worker_pid(job.lease_owner, local_host)
                dead_pid = (owner_pid is not None and owner_pid != os.getpid()
                            and not check_alive(owner_pid))
                if not force and not expired and not dead_pid:
                    continue
                if job.kind == "scan" and job.target:
                    scan = self._matching_finished_scan(s, job)
                    if scan is not None:
                        self._finalize_job_from_scan(s, job, scan, actor=actor,
                                                     dead_pid=owner_pid if dead_pid else None)
                        reconciled.append(job.id)
                        continue
                if not requeue_incomplete:
                    continue
                job.status = "queued"
                job.lease_owner = None
                job.lease_expires_at = None
                job.error = "lease expired; requeued from last checkpoint"
                audit.append(s, actor, "job.requeued_stale", job.target, {
                    "job_id": job.id,
                    "dead_pid": owner_pid if dead_pid else None,
                    "lease_expired": expired,
                })
                requeued.append(job.id)
        return {"reconciled": reconciled, "requeued": requeued}

    @staticmethod
    def _matching_finished_scan(s: Any, job: Job) -> RepositoryScan | None:
        if not job.target:
            return None
        since = _utc(job.created_at) - timedelta(seconds=5)
        return s.scalars(
            select(RepositoryScan)
            .join(Repository, Repository.id == RepositoryScan.repository_id)
            .where(
                Repository.full_name == job.target,
                RepositoryScan.started_at >= since,
                RepositoryScan.finished_at.is_not(None),
                RepositoryScan.status.in_(("succeeded", "partial", "empty", "cancelled", "failed")),
            )
            .order_by(RepositoryScan.id.desc())
            .limit(1)
        ).first()

    @staticmethod
    def _finalize_job_from_scan(s: Any, job: Job, scan: RepositoryScan, *, actor: str,
                                dead_pid: int | None) -> None:
        summary = dict(scan.summary or {})
        _consume_one_time_flag(job)
        cp = dict(job.checkpoint or {})
        cp["reconciled_from_scan"] = scan.id
        job.checkpoint = cp
        job.lease_owner = None
        job.lease_expires_at = None
        job.finished_at = scan.finished_at or datetime.now(UTC)
        if scan.status in ("succeeded", "partial", "empty"):
            job.status = "succeeded"
            job.result = {
                "status": scan.status,
                "result": summary.get("result"),
                "health": scan.health_score,
                "coverage": summary.get("coverage"),
                "confidence": summary.get("confidence"),
                "reconciled_scan_id": scan.id,
            }
            job.error = None
        elif scan.status == "cancelled":
            job.status = "cancelled"
            job.result = {"status": "cancelled", "scan_id": scan.id, "error": scan.error}
            job.error = None
        else:
            job.status = "failed"
            job.result = {"status": "failed", "scan_id": scan.id, "error": scan.error}
            job.error = (scan.error or "scan failed")[:2000]
        audit.append(s, actor, "job.reconciled", job.target, {
            "job_id": job.id,
            "scan_id": scan.id,
            "scan_status": scan.status,
            "to": job.status,
            "dead_pid": dead_pid,
        })

    def authorize_one_time_scans(self, job_ids: Sequence[int], *, actor: str,
                                 reason: str) -> list[int]:
        """Grant explicit one-time execution authorization to pre-existing queued scan jobs."""
        authorized: list[int] = []
        why = reason.strip()[:300]
        with self.db.session() as s:
            rows = list(s.scalars(
                select(Job).where(Job.id.in_(list(job_ids))).order_by(Job.id)
            ))
            for job in rows:
                if job.kind != "scan" or job.status != "queued" or not job.target:
                    continue
                cp = dict(job.checkpoint or {})
                cp["one_time_scan_target"] = job.target.lower()
                cp["one_time_reason"] = why
                job.checkpoint = cp
                audit.append(s, actor, "job.one_time_authorized", job.target,
                             {"job_id": job.id, "reason": why})
                authorized.append(job.id)
        return authorized

    def recover_expired(self, *, now: datetime | None = None,
                        alive: Callable[[int], bool] | None = None,
                        host: str | None = None) -> int:
        out = self.reconcile_stalled_jobs(now=now, alive=alive, host=host)
        return len(out["requeued"])

    def claim(self, owner: str | None = None) -> ClaimedJob | None:
        owner = owner or worker_id()
        now = datetime.now(UTC)
        with self.db.session() as s:
            if update_switching(s):
                return None
            busy = select(Job.target).where(Job.status == "running", Job.target.is_not(None))
            candidates = s.scalars(select(Job).where(
                Job.status == "queued", Job.run_after <= now,
                or_(Job.target.is_(None), Job.target.not_in(busy))).order_by(
                Job.priority, Job.id).limit(5)).all()
            # a repository clone an agent task holds is not used by a job at the same time
            locked = {r[6:].lower() for r in s.scalars(select(AgentLock.resource).where(
                AgentLock.resource.like("clone:%"), AgentLock.expires_at >= now))}
            for job in candidates:
                if job.target and job.target.lower() in locked:
                    continue
                # optimistic compare-and-set: only one worker can flip queued -> running
                result = s.execute(update(Job).where(Job.id == job.id, Job.status == "queued")
                                   .values(status="running", lease_owner=owner,
                                           attempts=Job.attempts + 1,
                                           lease_expires_at=now + timedelta(seconds=self.lease_s)))
                if getattr(result, "rowcount", 0) == 1:
                    s.flush()
                    s.refresh(job)
                    return ClaimedJob(job.id, job.kind, job.target, dict(job.params or {}),
                                      job.attempts, dict(job.checkpoint or {}))
        return None

    def checkpoint(self, job_id: int, data: dict[str, Any]) -> None:
        with self.db.session() as s:
            job = s.get(Job, job_id)
            if job is not None:
                job.checkpoint = {**(job.checkpoint or {}), **data}
                job.lease_expires_at = datetime.now(UTC) + timedelta(seconds=self.lease_s)

    def heartbeat(self, job_id: int) -> bool:
        """Extend a running job's lease while its handler is still working. False when the job
        is no longer this worker's to run (it was requeued or finished elsewhere)."""
        with self.db.session() as s:
            job = s.get(Job, job_id)
            if job is None or job.status != "running":
                return False
            job.lease_expires_at = datetime.now(UTC) + timedelta(seconds=self.lease_s)
            return True

    def running_targets(self) -> set[str]:
        with self.db.session() as s:
            return {t for t in s.scalars(select(Job.target).where(Job.status == "running"))
                    if t}

    def cancel(self, job_id: int) -> bool:
        """Cancel one queued job (see request_cancel for running ones)."""
        with self.db.session() as s:
            job = s.get(Job, job_id)
            if job is None or job.status != "queued":
                return False
            job.status, job.finished_at = "cancelled", datetime.now(UTC)
            return True

    def request_cancel(self, job_id: int) -> str:
        """Queued: cancelled now. Running: flagged; the handler stops at its next safe point
        (between sandbox steps, never mid-step). Returns cancelled | requested | <status>."""
        with self.db.session() as s:
            job = s.get(Job, job_id)
            if job is None:
                return "missing"
            if job.status == "queued":
                job.status, job.finished_at = "cancelled", datetime.now(UTC)
                return "cancelled"
            if job.status == "running":
                job.checkpoint = {**(job.checkpoint or {}), "cancel_requested": True}
                return "requested"
            return job.status

    def cancel_requested(self, job_id: int) -> bool:
        with self.db.session() as s:
            job = s.get(Job, job_id)
            return bool(job and job.status == "running"
                        and (job.checkpoint or {}).get("cancel_requested"))

    def mark_cancelled(self, job_id: int, result: dict[str, Any]) -> None:
        with self.db.session() as s:
            job = s.get(Job, job_id)
            if job is not None:
                _consume_one_time_flag(job)
                job.status, job.result, job.error = "cancelled", result, None
                job.finished_at, job.lease_owner, job.lease_expires_at = \
                    datetime.now(UTC), None, None

    def complete(self, job_id: int, result: dict[str, Any]) -> None:
        with self.db.session() as s:
            job = s.get(Job, job_id)
            if job is not None:
                _consume_one_time_flag(job)
                job.status, job.result, job.error = "succeeded", result, None
                job.finished_at, job.lease_owner, job.lease_expires_at = \
                    datetime.now(UTC), None, None

    def fail(self, job_id: int, error: str, retryable: bool = True) -> str:
        with self.db.session() as s:
            job = s.get(Job, job_id)
            if job is None:
                return "missing"
            job.error = error[:2000]
            job.lease_owner, job.lease_expires_at = None, None
            if retryable and job.attempts < job.max_attempts:
                job.status = "queued"
                job.run_after = datetime.now(UTC) + timedelta(minutes=5 * 2 ** (job.attempts - 1))
            else:
                _consume_one_time_flag(job)
                job.status, job.finished_at = "failed", datetime.now(UTC)
            return job.status

    def release(self, job_id: int, *, reason: str | None = None) -> None:
        """Give a claimed job back cleanly (e.g. emergency stop or Ctrl+C before finishing)."""
        with self.db.session() as s:
            job = s.get(Job, job_id)
            if job is not None and job.status == "running":
                job.status, job.lease_owner, job.lease_expires_at = "queued", None, None
                job.attempts = max(0, job.attempts - 1)
                if reason is not None:
                    job.error = reason[:2000]

    def defer(self, job_id: int, reason: str, minutes: int = 30) -> None:
        """Put a claimed job back for later without spending an attempt: the environment it
        needs (e.g. Docker) is down, which says nothing about the job itself."""
        with self.db.session() as s:
            job = s.get(Job, job_id)
            if job is not None and job.status == "running":
                job.status, job.lease_owner, job.lease_expires_at = "queued", None, None
                job.attempts = max(0, job.attempts - 1)
                job.error = f"deferred: {reason}"[:2000]
                job.run_after = datetime.now(UTC) + timedelta(minutes=minutes)

    def cancel_queued(self) -> int:
        with self.db.session() as s:
            result = s.execute(update(Job).where(Job.status == "queued").values(
                status="cancelled", finished_at=datetime.now(UTC)))
            return int(getattr(result, "rowcount", 0) or 0)

    def counts(self) -> dict[str, int]:
        with self.db.session() as s:
            rows = s.execute(select(Job.status, Job.id)).all()
        out: dict[str, int] = {}
        for status, _id in rows:
            out[status] = out.get(status, 0) + 1
        return out
