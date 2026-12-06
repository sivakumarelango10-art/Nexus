"""Approval workflow: NEXUS asks, a person decides, NEXUS acts only on exactly what was approved.

An approval is pinned (`pin`) to what the person reviewed: the diff hash of a proposed patch, the
head SHA of a pull request, or the name of a new repository. Execution re-checks every policy at
that moment (emergency stop, mode, write scope) and the GitHub writer checks the pin again before
the request is sent, so an approval can never authorise a different change.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select

from nexus import audit
from nexus.core.policy.autonomy import APPROVAL_KINDS, MIN_REASON
from nexus.db.models import Approval, RepairJob, ScanFinding
from nexus.db.session import Database

DEFAULT_TTL_DAYS = 7
REJECTION_MEMORY_DAYS = 30
DECISIONS = ("approve", "reject")


class ApprovalError(ValueError):
    pass


@dataclass(frozen=True)
class ApprovalRequest:
    kind: str
    repository: str
    pin: str
    title: str
    subject_id: int | None = None
    subject_key: str | None = None
    risk_tier: str | None = None
    details: dict[str, Any] | None = None


def to_dict(row: Approval) -> dict[str, Any]:
    return {"id": row.id, "kind": row.kind, "repository": row.repository,
            "subject_id": row.subject_id, "pin": row.pin, "risk_tier": row.risk_tier,
            "title": row.title, "details": row.details, "status": row.status,
            "requested_by": row.requested_by, "created_at": row.created_at,
            "expires_at": row.expires_at, "decided_by": row.decided_by,
            "decided_at": row.decided_at, "reason": row.reason,
            "executed_at": row.executed_at, "result": row.result, "error": row.error}


def request(db: Database, req: ApprovalRequest, requested_by: str,
            ttl_days: int = DEFAULT_TTL_DAYS) -> tuple[int, bool]:
    """Record a pending approval; returns (id, created). An identical pending or approved request
    is reused, so retries never create duplicate approvals."""
    if req.kind not in APPROVAL_KINDS:
        raise ApprovalError(f"unknown approval kind {req.kind!r}")
    repo = req.repository.lower()
    with db.session() as s:
        existing = s.scalars(select(Approval).where(
            Approval.kind == req.kind, Approval.repository == repo, Approval.pin == req.pin,
            Approval.status.in_(("pending", "approved")))).first()
        if existing is not None:
            return existing.id, False
        row = Approval(kind=req.kind, repository=repo, subject_id=req.subject_id,
                       subject_key=req.subject_key, pin=req.pin, risk_tier=req.risk_tier,
                       title=req.title[:200], details=req.details or {},
                       requested_by=requested_by[:32],
                       expires_at=datetime.now(UTC) + timedelta(days=ttl_days))
        s.add(row)
        s.flush()
        audit.append(s, requested_by, "approval.requested", repo,
                     {"approval_id": row.id, "kind": req.kind, "pin": req.pin[:16],
                      "risk": req.risk_tier, "subject_id": req.subject_id})
        return row.id, True


def decide(db: Database, approval_id: int, decision: str, actor: str,
           reason: str) -> dict[str, Any]:
    """Approve or reject a pending approval. A reason is required either way."""
    if decision not in DECISIONS:
        raise ApprovalError("decision must be approve or reject")
    why = (reason or "").strip()
    if len(why) < MIN_REASON:
        raise ApprovalError(f"a reason of at least {MIN_REASON} characters is required")
    now = datetime.now(UTC)
    with db.session() as s:
        row = s.get(Approval, approval_id)
        if row is None:
            raise ApprovalError(f"approval {approval_id} does not exist")
        if row.status == "pending" and row.expires_at < now:
            _expire(s, row)
            raise ApprovalError(f"approval {approval_id} expired; NEXUS will ask again")
        if row.status != "pending":
            raise ApprovalError(f"approval {approval_id} is already {row.status}")
        row.status = "approved" if decision == "approve" else "rejected"
        row.decided_by, row.decided_at, row.reason = actor[:32], now, why[:500]
        if row.status == "rejected":
            _release_subject(s, row)
        audit.append(s, actor, f"approval.{row.status}", row.repository,
                     {"approval_id": row.id, "kind": row.kind, "pin": row.pin[:16],
                      "reason": why[:300]})
        return to_dict(row)


def _release_subject(s: Any, row: Approval) -> None:
    """A rejected or expired patch proposal goes back to a local proposal; its finding reopens."""
    if row.kind != "open_pr" or row.subject_id is None:
        return
    job = s.get(RepairJob, row.subject_id)
    if job is not None and job.status == "awaiting_approval":
        job.status = "proposed"
        if job.finding_id:
            finding = s.get(ScanFinding, job.finding_id)
            if finding is not None and finding.status == "fixing":
                finding.status = "open"


def _expire(s: Any, row: Approval) -> None:
    row.status = "expired"
    _release_subject(s, row)
    audit.append(s, "autonomy", "approval.expired", row.repository,
                 {"approval_id": row.id, "kind": row.kind})


def expire_stale(db: Database) -> int:
    now = datetime.now(UTC)
    with db.session() as s:
        rows = list(s.scalars(select(Approval).where(
            Approval.status.in_(("pending", "approved")), Approval.expires_at < now)))
        for row in rows:
            _expire(s, row)
        return len(rows)


def mark_executed(db: Database, approval_id: int, result: dict[str, Any] | None = None,
                  error: str | None = None) -> None:
    with db.session() as s:
        row = s.get(Approval, approval_id)
        if row is None:
            return
        row.status = "failed" if error else "executed"
        row.executed_at = datetime.now(UTC)
        row.result, row.error = result or {}, (error or None) and error[:2000]
        audit.append(s, "autonomy", f"approval.{row.status}", row.repository,
                     {"approval_id": row.id, "kind": row.kind,
                      "error": (error or "")[:300] or None})


def list_approvals(db: Database, status: str | None = None,
                   limit: int = 100) -> list[dict[str, Any]]:
    with db.session() as s:
        q = select(Approval).order_by(Approval.id.desc()).limit(limit)
        if status:
            q = q.where(Approval.status == status)
        return [to_dict(r) for r in s.scalars(q)]


def get(db: Database, approval_id: int) -> dict[str, Any] | None:
    with db.session() as s:
        row = s.get(Approval, approval_id)
        return to_dict(row) if row else None


def recently_rejected(db: Database, kind: str, repository: str, subject_key: str) -> bool:
    """Was a change for this subject (e.g. a finding fingerprint) rejected recently? NEXUS does
    not keep asking about something a person already said no to."""
    since = datetime.now(UTC) - timedelta(days=REJECTION_MEMORY_DAYS)
    with db.session() as s:
        return s.scalars(select(Approval.id).where(
            Approval.kind == kind, Approval.repository == repository.lower(),
            Approval.subject_key == subject_key, Approval.status == "rejected",
            Approval.decided_at >= since)).first() is not None


def find(db: Database, kind: str, repository: str, pin: str) -> dict[str, Any] | None:
    """The latest approval of any status for exactly this change."""
    with db.session() as s:
        row = s.scalars(select(Approval).where(
            Approval.kind == kind, Approval.repository == repository.lower(),
            Approval.pin == pin).order_by(Approval.id.desc())).first()
        return to_dict(row) if row else None
