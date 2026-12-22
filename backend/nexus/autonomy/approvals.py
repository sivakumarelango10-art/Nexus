"""Approval workflow: NEXUS asks, a person decides, NEXUS acts only on exactly what was approved.

An approval is pinned (`pin`) to what the person reviewed: the diff hash of a proposed patch, the
head SHA of a pull request, or the name of a new repository. Execution re-checks every policy at
that moment (emergency stop, mode, write scope) and the GitHub writer checks the pin again before
the request is sent, so an approval can never authorise a different change.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from nexus import audit
from nexus.core.policy.autonomy import APPROVAL_KINDS, MIN_REASON
from nexus.db.models import Approval, OperationIntent, RepairJob, ScanFinding
from nexus.db.queries import approval_waiting
from nexus.db.session import Database
from nexus.db.validators import (
    UNICODE_WHITESPACE_STR,
    is_nonempty_text,
    is_valid_actor_identifier,
    is_valid_canonical_timestamp,
    parse_canonical_timestamp,
)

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
    branch: str | None = None
    commit_sha: str | None = None
    parent_sha: str | None = None
    base_sha: str | None = None
    diff_hash: str | None = None


def is_overdue(row: Approval, now: datetime | None = None) -> bool:
    """Still stored as pending, but too late to answer: shown and counted as expired."""
    return row.status == "pending" and row.expires_at < (now or datetime.now(UTC))


def to_dict(row: Approval) -> dict[str, Any]:
    return {"id": row.id, "kind": row.kind, "repository": row.repository,
            "subject_id": row.subject_id, "pin": row.pin,
            "branch": row.branch, "commit_sha": row.commit_sha,
            "parent_sha": row.parent_sha, "base_sha": row.base_sha,
            "diff_hash": row.diff_hash, "risk_tier": row.risk_tier,
            "title": row.title, "details": row.details,
            "status": "expired" if is_overdue(row) else row.status,
            "requested_by": row.requested_by, "created_at": row.created_at,
            "expires_at": row.expires_at, "decided_by": row.decided_by,
            "decided_at": row.decided_at, "reason": row.reason,
            "claimed_at": row.claimed_at, "executed_at": row.executed_at,
            "result": row.result, "error": row.error}


def _bindings_match(
    row: Approval,
    *,
    subject_id: int | None = None,
    branch: str | None = None,
    commit_sha: str | None = None,
    parent_sha: str | None = None,
    base_sha: str | None = None,
    diff_hash: str | None = None,
) -> bool:
    """Require symmetric exact matches whenever either DB row or caller binds a field."""
    checks = (
        (row.subject_id, subject_id),
        (row.branch, branch),
        (row.commit_sha, commit_sha),
        (row.parent_sha, parent_sha),
        (row.base_sha, base_sha),
        (row.diff_hash, diff_hash),
    )
    return all(
        (expected is None and actual is None)
        or (expected is not None and actual is not None and expected == actual)
        for expected, actual in checks
    )


def request(db: Database, req: ApprovalRequest, requested_by: str,
            ttl_days: int = DEFAULT_TTL_DAYS) -> tuple[int, bool]:
    """Record a pending approval; returns (id, created). An identical active request
    is reused, conflicting active bindings or executed/uncertain replays are rejected."""
    if req.kind not in APPROVAL_KINDS:
        raise ApprovalError(f"unknown approval kind {req.kind!r}")
    repo = req.repository.lower()
    with db.session() as s:
        existing = s.scalars(select(Approval).where(
            Approval.kind == req.kind, Approval.repository == repo, Approval.pin == req.pin,
            Approval.status.in_(("pending", "approved", "executing")))).first()
        if existing is not None and is_overdue(existing):
            _expire(s, existing)  # nobody answered in time: ask again with a new request
            existing = None
        if existing is not None:
            if not _bindings_match(
                existing,
                subject_id=req.subject_id,
                branch=req.branch,
                commit_sha=req.commit_sha,
                parent_sha=req.parent_sha,
                base_sha=req.base_sha,
                diff_hash=req.diff_hash,
            ):
                raise ApprovalError(
                    f"active approval {existing.id} for {req.kind} {repo} pin {req.pin[:12]} "
                    "has different target bindings"
                )
            return existing.id, False
        prior = s.scalars(
            select(Approval)
            .where(
                Approval.kind == req.kind,
                Approval.repository == repo,
                Approval.pin == req.pin,
                Approval.status.in_(("executed", "uncertain")),
            )
            .order_by(Approval.id.desc())
        ).first()
        if prior is not None:
            raise ApprovalError(
                f"approval {prior.id} for {req.kind} {repo} pin {req.pin[:12]} "
                f"is already {prior.status} and cannot be replayed"
            )
        row = Approval(kind=req.kind, repository=repo, subject_id=req.subject_id,
                       subject_key=req.subject_key, pin=req.pin,
                       branch=req.branch, commit_sha=req.commit_sha,
                       parent_sha=req.parent_sha, base_sha=req.base_sha,
                       diff_hash=req.diff_hash, risk_tier=req.risk_tier,
                       title=req.title[:200], details=req.details or {},
                       requested_by=requested_by[:32],
                       expires_at=datetime.now(UTC) + timedelta(days=ttl_days))
        s.add(row)
        s.flush()
        audit.append(s, requested_by, "approval.requested", repo,
                     {"approval_id": row.id, "kind": req.kind, "pin": req.pin[:16],
                      "branch": req.branch, "commit_sha": (req.commit_sha or "")[:12] or None,
                      "risk": req.risk_tier, "subject_id": req.subject_id})
        return row.id, True


def decide(db: Database, approval_id: int, decision: str, actor: str,
           reason: str) -> dict[str, Any]:
    """Approve or reject a pending approval. A reason is required either way."""
    if decision not in DECISIONS:
        raise ApprovalError("decision must be approve or reject")
    if not is_valid_actor_identifier(actor):
        raise ApprovalError("a valid deciding actor without control whitespace is required")
    actor_clean = actor.strip()
    if not is_nonempty_text(reason):
        raise ApprovalError(f"a reason of at least {MIN_REASON} characters is required")
    why = reason.strip()
    if len(why) < MIN_REASON:
        raise ApprovalError(f"a reason of at least {MIN_REASON} characters is required")
    now = datetime.now(UTC)
    with db.session() as s:
        row = s.get(Approval, approval_id)
        if row is None:
            raise ApprovalError(f"approval {approval_id} does not exist")
        too_late = is_overdue(row, now)
        if too_late:
            _expire(s, row)
        elif row.status != "pending":
            raise ApprovalError(f"approval {approval_id} is already {row.status}")
        if not too_late:
            row.status = "approved" if decision == "approve" else "rejected"
            row.decided_by, row.decided_at, row.reason = actor_clean[:32], now, why[:500]
            if row.status == "rejected":
                _release_subject(s, row)
            audit.append(s, actor_clean, f"approval.{row.status}", row.repository,
                         {"approval_id": row.id, "kind": row.kind, "pin": row.pin[:16],
                          "reason": why[:300]})
        result = to_dict(row)
    if too_late:  # raised after the commit: inside the session it would undo the expiry
        raise ApprovalError(f"approval {approval_id} expired; NEXUS will ask again")
    return result


def _release_subject(s: Any, row: Approval) -> None:
    """A rejected or expired PR approval keeps any already-pushed branch while reopening the
    finding and removing the awaiting_approval lock."""
    if row.kind != "open_pr" or row.subject_id is None:
        return
    job = s.get(RepairJob, row.subject_id)
    if job is not None and job.status == "awaiting_approval":
        job.status = "branch_pushed" if (job.branch and job.head_sha) else "proposed"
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


def claim_atomic(
    db: Database,
    approval_id: int | None = None,
    *,
    kind: str,
    repository: str,
    pin: str,
    subject_id: int | None = None,
    branch: str | None = None,
    commit_sha: str | None = None,
    parent_sha: str | None = None,
    base_sha: str | None = None,
    diff_hash: str | None = None,
    now: datetime | None = None,
    intent_operation_id: str | None = None,
    intent_job_id: int | None = None,
    intent_policy_snapshot: dict[str, Any] | None = None,
    intent_payload: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Atomically claim one approved, unexpired approval (`approved -> executing`).

    Returns the claimed approval dict for the single winner, or None if already claimed,
    expired, missing, or mismatched on any pinned binding field. When ``intent_operation_id``
    is provided, records the executing ``OperationIntent`` in the same transaction.
    """
    if not pin:
        return None
    if kind == "branch_push" and subject_id is not None and (
        not branch or commit_sha is not None or not parent_sha or not base_sha or not diff_hash
    ):
        return None
    if kind in ("open_pr", "merge") and subject_id is not None and (
        not branch or not commit_sha or not parent_sha or not base_sha or not diff_hash
    ):
        return None
    ts = now or datetime.now(UTC)
    repo = repository.strip().lower()
    conds: list[Any] = [
        Approval.kind == kind,
        Approval.repository == repo,
        Approval.pin == pin,
        Approval.status == "approved",
        Approval.decided_by.is_not(None),
        func.length(func.trim(Approval.decided_by, UNICODE_WHITESPACE_STR)) > 0,
        Approval.decided_at.is_not(None),
        Approval.expires_at >= ts,
    ]
    if approval_id is not None:
        conds.append(Approval.id == approval_id)
    for col, val in (
        (Approval.subject_id, subject_id),
        (Approval.branch, branch),
        (Approval.commit_sha, commit_sha),
        (Approval.parent_sha, parent_sha),
        (Approval.base_sha, base_sha),
        (Approval.diff_hash, diff_hash),
    ):
        conds.append(col.is_(None) if val is None else col == val)

    with db.session() as s:
        if approval_id is None:
            target_subq = (
                select(Approval.id)
                .where(*conds)
                .order_by(Approval.id.desc())
                .limit(1)
                .scalar_subquery()
            )
            where_clause: tuple[Any, ...] = (
                Approval.id == target_subq,
                Approval.status == "approved",
                Approval.expires_at >= ts,
            )
        else:
            where_clause = tuple(conds)

        stmt = (
            update(Approval)
            .where(*where_clause)
            .values(status="executing", claimed_at=ts)
        )
        res = cast(CursorResult[Any], s.execute(stmt))
        if res.rowcount != 1:
            return None
        row = (
            s.get(Approval, approval_id)
            if approval_id is not None
            else s.scalars(
                select(Approval).where(
                    Approval.kind == kind,
                    Approval.repository == repo,
                    Approval.pin == pin,
                    Approval.status == "executing",
                    Approval.claimed_at == ts,
                ).order_by(Approval.id.desc())
            ).first()
        )
        if row is None or not is_valid_actor_identifier(row.decided_by) \
                or not is_valid_canonical_timestamp(row.decided_at) \
                or parse_canonical_timestamp(row.expires_at) is None \
                or not _bindings_match(
                    row,
                    subject_id=subject_id,
                    branch=branch,
                    commit_sha=commit_sha,
                    parent_sha=parent_sha,
                    base_sha=base_sha,
                    diff_hash=diff_hash,
                ):
            s.rollback()
            return None
        existing_blocking = s.scalars(select(OperationIntent).where(
            OperationIntent.approval_id == row.id,
            OperationIntent.status.in_(
                ("pending", "executing", "succeeded", "uncertain", "reconciliation_required")
            ),
        ).limit(1)).first()
        if existing_blocking is not None:
            s.rollback()
            return None
        if intent_operation_id is not None:
            job_id = intent_job_id if intent_job_id is not None else subject_id
            s.add(OperationIntent(
                operation_id=intent_operation_id,
                kind=kind,
                status="executing",
                repository=repo,
                job_id=job_id,
                approval_id=row.id,
                branch=branch,
                base_sha=base_sha,
                parent_sha=parent_sha,
                commit_sha=commit_sha,
                diff_hash=diff_hash,
                policy_snapshot=intent_policy_snapshot or {},
                payload=intent_payload or {},
            ))
            if job_id is not None and kind in ("branch_push", "open_pr", "merge"):
                jr = s.get(RepairJob, job_id)
                if jr is not None:
                    jr.last_operation_id = intent_operation_id
        audit.append(s, "autonomy", "approval.claimed", repo, {
            "approval_id": row.id, "kind": row.kind, "pin": row.pin[:16],
            "branch": row.branch, "commit_sha": (row.commit_sha or "")[:12] or None,
            "operation_id": intent_operation_id,
        })
        return to_dict(row)


def mark_executed_in_session(
    s: Session,
    approval_id: int,
    result: dict[str, Any] | None = None,
    error: str | None = None,
    *,
    allow_uncertain: bool = False,
) -> None:
    """Finalize a claimed/uncertain approval inside an existing SQLAlchemy transaction."""
    row = s.get(Approval, approval_id)
    if row is None:
        return
    if row.status in ("executed", "rejected", "expired", "failed"):
        raise ApprovalError(
            f"approval {approval_id} is terminal ({row.status}) and cannot be overwritten"
        )
    if row.status == "pending":
        raise ApprovalError(
            f"approval {approval_id} is pending and has not been decided/claimed"
        )
    if error is not None and not is_nonempty_text(error):
        raise ApprovalError("failure error description must be non-empty valid text")
    has_error = bool(error and error.strip())
    if row.status == "approved" and not has_error:
        raise ApprovalError(
            f"approval {approval_id} must be atomically claimed before marking executed"
        )
    if row.status == "executing" and not is_valid_canonical_timestamp(row.claimed_at):
        raise ApprovalError(f"approval {approval_id} has missing or invalid claimed_at timestamp")
    if not is_valid_actor_identifier(row.decided_by) or not is_valid_canonical_timestamp(
        row.decided_at
    ):
        raise ApprovalError(f"approval {approval_id} has invalid decision metadata")
    if row.status == "uncertain" and not allow_uncertain:
        raise ApprovalError(
            f"approval {approval_id} is uncertain and requires reconciliation"
        )
    intents = list(s.scalars(
        select(OperationIntent).where(OperationIntent.approval_id == approval_id)
    ))
    if intents:
        if any(
            it.kind != row.kind or it.repository.strip().lower() != row.repository.strip().lower()
            for it in intents
        ):
            raise ApprovalError(f"approval {approval_id} has mismatched OperationIntent target")
        if any(it.status in ("pending", "uncertain", "reconciliation_required") for it in intents):
            raise ApprovalError(
                f"approval {approval_id} has unresolved OperationIntent; reconcile first"
            )
        if not has_error:
            for it in intents:
                if it.status == "failed":
                    is_superseded_rl = (
                        (it.error or "").strip().lower().startswith("rate_limited:")
                        and any(
                            other.id > it.id and other.status == "succeeded"
                            for other in intents
                        )
                    )
                    if not is_superseded_rl:
                        raise ApprovalError(
                            f"approval {approval_id} has conflicting failed OperationIntent"
                        )
            active_exec = [it for it in intents if it.status == "executing"]
            if active_exec and any(
                other.id != active_exec[0].id and other.status in ("executing", "succeeded")
                for other in intents
            ):
                raise ApprovalError(
                    f"approval {approval_id} has conflicting executing OperationIntent rows"
                )
            if not any(it.status in ("executing", "succeeded") for it in intents):
                raise ApprovalError(
                    f"approval {approval_id} has no executing/succeeded OperationIntent"
                )
        if has_error and any(it.status == "succeeded" for it in intents):
            raise ApprovalError(
                f"approval {approval_id} cannot be marked failed when an OperationIntent succeeded"
            )
    err_clean = error.strip()[:2000] if (error and has_error) else None
    row.status = "failed" if has_error else "executed"
    row.executed_at = datetime.now(UTC)
    row.result, row.error = result or {}, err_clean
    audit.append(
        s,
        "autonomy",
        f"approval.{row.status}",
        row.repository,
        {"approval_id": row.id, "kind": row.kind, "error": (err_clean or "")[:300] or None},
    )


def mark_executed(db: Database, approval_id: int, result: dict[str, Any] | None = None,
                  error: str | None = None, *, allow_uncertain: bool = False) -> None:
    with db.session() as s:
        mark_executed_in_session(
            s, approval_id, result, error=error, allow_uncertain=allow_uncertain
        )


def mark_uncertain_in_session(
    s: Session,
    approval_id: int,
    result: dict[str, Any] | None = None,
    *,
    error: str,
) -> None:
    """Freeze an approval as uncertain inside an existing SQLAlchemy transaction."""
    row = s.get(Approval, approval_id)
    if row is None:
        return
    if row.status in ("executed", "rejected", "expired", "failed"):
        return
    if row.status not in ("executing", "uncertain"):
        raise ApprovalError(
            f"approval {approval_id} cannot become uncertain from status {row.status!r}"
        )
    row.status = "uncertain"
    row.executed_at = datetime.now(UTC)
    row.result, row.error = result or {}, error[:2000]
    audit.append(
        s,
        "autonomy",
        "approval.uncertain",
        row.repository,
        {"approval_id": row.id, "kind": row.kind, "error": error[:300]},
    )


def mark_uncertain(db: Database, approval_id: int, result: dict[str, Any] | None = None,
                   *, error: str) -> None:
    """Freeze an approval whose external effect timed out or is unknown; never auto-reused."""
    with db.session() as s:
        mark_uncertain_in_session(s, approval_id, result, error=error)


def requeue_rate_limited_in_session(
    s: Session,
    approval_id: int,
    reason: str,
    *,
    kind: str | None = None,
    repository: str | None = None,
    pin: str | None = None,
    subject_id: int | None = None,
    branch: str | None = None,
    commit_sha: str | None = None,
    parent_sha: str | None = None,
    base_sha: str | None = None,
    diff_hash: str | None = None,
    operation_id: str | None = None,
    now: datetime | None = None,
) -> str:
    """Return an explicitly rate-limited claim to `approved` inside an existing transaction.

    Verifies expiry, approval binding, and OperationIntent state (`failed` with `rate_limited:`
    marker, never `succeeded` / `uncertain` / `reconciliation_required`).
    """
    ts = now or datetime.now(UTC)
    row = s.get(Approval, approval_id)
    if row is None or row.status != "executing":
        return row.status if row is not None else "missing"

    if kind is not None and row.kind != kind:
        raise ApprovalError(f"approval {approval_id} kind mismatch ({row.kind!r} != {kind!r})")
    if repository is not None and row.repository != repository.strip().lower():
        raise ApprovalError(f"approval {approval_id} repository mismatch")
    if pin is not None and row.pin != pin:
        raise ApprovalError(f"approval {approval_id} pin mismatch")
    if any(
        x is not None
        for x in (subject_id, branch, commit_sha, parent_sha, base_sha, diff_hash)
    ) and not _bindings_match(
        row,
        subject_id=subject_id,
        branch=branch,
        commit_sha=commit_sha,
        parent_sha=parent_sha,
        base_sha=base_sha,
        diff_hash=diff_hash,
    ):
        raise ApprovalError(f"approval {approval_id} target binding mismatch on requeue")

    if row.expires_at < ts:
        blocking_intent = s.scalars(select(OperationIntent).where(
            OperationIntent.approval_id == approval_id,
            OperationIntent.status.in_(("succeeded", "uncertain", "reconciliation_required")),
        ).limit(1)).first()
        if blocking_intent is not None:
            raise ApprovalError(
                f"approval {approval_id} has {blocking_intent.status} intent "
                "and cannot expire/requeue"
            )
        _expire(s, row)
        return "expired"

    intents = list(s.scalars(select(OperationIntent).where(
        OperationIntent.approval_id == approval_id,
    ).order_by(OperationIntent.id.desc())))
    if not intents:
        raise ApprovalError(
            f"approval {approval_id} has no tracked OperationIntent; refusing blind requeue"
        )
    non_failed = [it for it in intents if it.status != "failed"]
    if operation_id is not None:
        target_intent = next((it for it in intents if it.operation_id == operation_id), None)
        if target_intent is None:
            raise ApprovalError(
                f"operation_id {operation_id!r} is not bound to approval {approval_id}"
            )
        if any(it.operation_id != operation_id and it.status != "failed" for it in intents):
            raise ApprovalError(
                f"approval {approval_id} has another active/uncertain OperationIntent"
            )
        if target_intent.status in ("succeeded", "uncertain", "reconciliation_required"):
            raise ApprovalError(
                f"approval {approval_id} has {target_intent.status} intent and cannot be requeued"
            )
        if target_intent.status == "executing":
            target_intent.status = "failed"
            target_intent.error = f"rate_limited: {reason}"[:2000]
        elif not str(target_intent.error or "").lower().startswith("rate_limited:"):
            raise ApprovalError(
                f"approval {approval_id} intent failed for non-rate-limit reason; cannot requeue"
            )
    else:
        if non_failed:
            raise ApprovalError(
                f"approval {approval_id} has {non_failed[0].status} intent and cannot be requeued"
            )
        latest = intents[0]
        if not str(latest.error or "").lower().startswith("rate_limited:"):
            raise ApprovalError(
                f"approval {approval_id} failed for non-rate-limit reason; cannot requeue"
            )

    s.flush()
    row.status = "approved"
    row.claimed_at = None
    row.executed_at = None
    audit.append(
        s,
        "autonomy",
        "approval.rate_limited_requeued",
        row.repository,
        {
            "approval_id": row.id,
            "kind": row.kind,
            "operation_id": operation_id,
            "reason": reason[:300],
        },
    )
    return "approved"


def requeue_rate_limited(
    db: Database,
    approval_id: int,
    reason: str,
    *,
    kind: str | None = None,
    repository: str | None = None,
    pin: str | None = None,
    subject_id: int | None = None,
    branch: str | None = None,
    commit_sha: str | None = None,
    parent_sha: str | None = None,
    base_sha: str | None = None,
    diff_hash: str | None = None,
    operation_id: str | None = None,
    now: datetime | None = None,
) -> str:
    """Return an explicitly rate-limited claim (no remote effect occurred) to `approved`."""
    with db.session() as s:
        return requeue_rate_limited_in_session(
            s,
            approval_id,
            reason,
            kind=kind,
            repository=repository,
            pin=pin,
            subject_id=subject_id,
            branch=branch,
            commit_sha=commit_sha,
            parent_sha=parent_sha,
            base_sha=base_sha,
            diff_hash=diff_hash,
            operation_id=operation_id,
            now=now,
        )


def list_approvals(db: Database, status: str | None = None,
                   limit: int = 100) -> list[dict[str, Any]]:
    with db.session() as s:
        q = select(Approval).order_by(Approval.id.desc()).limit(limit)
        now = datetime.now(UTC)
        if status == "pending":
            q = q.where(*approval_waiting(now))
        elif status == "expired":
            q = q.where(or_(Approval.status == "expired",
                            and_(Approval.status == "pending", Approval.expires_at < now)))
        elif status:
            q = q.where(Approval.status == status)
        return [to_dict(r) for r in s.scalars(q)]


def pending_count(db: Database) -> int:
    with db.session() as s:
        return int(s.scalar(select(func.count(Approval.id)).where(*approval_waiting())) or 0)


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
