"""SQLite-backed job queue with leases, retries with backoff and per-target exclusivity."""

from __future__ import annotations

import os
import socket
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import or_, select, update

from nexus.db.models import AgentLock, Job
from nexus.db.session import Database

ACTIVE = ("queued", "running")


def worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"[:64]


@dataclass(frozen=True)
class ClaimedJob:
    id: int
    kind: str
    target: str | None
    params: dict[str, Any]
    attempts: int
    checkpoint: dict[str, Any]


class JobQueue:
    def __init__(self, db: Database, lease_s: int = 3600) -> None:
        self.db = db
        self.lease_s = lease_s

    def enqueue(self, kind: str, target: str | None = None, params: dict[str, Any] | None = None,
                priority: int = 100, delay_s: float = 0, max_attempts: int = 3) -> int | None:
        """Add a job unless an identical (kind, target) job is already queued or running."""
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

    def recover_expired(self) -> int:
        now = datetime.now(UTC)
        with self.db.session() as s:
            result = s.execute(update(Job).where(
                Job.status == "running", Job.lease_expires_at < now).values(
                status="queued", lease_owner=None, lease_expires_at=None,
                error="lease expired; requeued from last checkpoint"))
            return int(getattr(result, "rowcount", 0) or 0)

    def claim(self, owner: str | None = None) -> ClaimedJob | None:
        owner = owner or worker_id()
        now = datetime.now(UTC)
        with self.db.session() as s:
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
                job.status, job.result, job.error = "cancelled", result, None
                job.finished_at, job.lease_owner, job.lease_expires_at = \
                    datetime.now(UTC), None, None

    def complete(self, job_id: int, result: dict[str, Any]) -> None:
        with self.db.session() as s:
            job = s.get(Job, job_id)
            if job is not None:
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
                job.status, job.finished_at = "failed", datetime.now(UTC)
            return job.status

    def release(self, job_id: int) -> None:
        """Give a claimed job back untouched (e.g. emergency stop before it started)."""
        with self.db.session() as s:
            job = s.get(Job, job_id)
            if job is not None and job.status == "running":
                job.status, job.lease_owner, job.lease_expires_at = "queued", None, None
                job.attempts = max(0, job.attempts - 1)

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
