"""SQLAlchemy models for Phase 1. See docs/DATA_MODEL.md."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.types import TypeDecorator


def utcnow() -> datetime:
    return datetime.now(UTC)


class UTCDateTime(TypeDecorator[datetime]):
    """Stores naive UTC (SQLite has no tz support) and always returns aware UTC datetimes."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Any) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("naive datetimes are not allowed; use timezone-aware UTC")
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect: Any) -> datetime | None:
        return value.replace(tzinfo=UTC) if value is not None else None


class Base(DeclarativeBase):
    type_annotation_map = {dict[str, Any]: JSON, list[Any]: JSON, datetime: UTCDateTime}


class Repository(Base):
    __tablename__ = "repositories"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    full_name: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(255))
    owner: Mapped[str] = mapped_column(String(255), index=True)
    html_url: Mapped[str] = mapped_column(String(512))
    description: Mapped[str | None] = mapped_column(Text)
    homepage: Mapped[str | None] = mapped_column(String(512))
    topics: Mapped[list[Any]] = mapped_column(default=list)

    visibility: Mapped[str] = mapped_column(String(16))
    is_private: Mapped[bool]
    is_fork: Mapped[bool]
    is_archived: Mapped[bool]
    is_disabled: Mapped[bool] = mapped_column(default=False)
    is_template: Mapped[bool] = mapped_column(default=False)

    default_branch: Mapped[str | None] = mapped_column(String(255))
    primary_language: Mapped[str | None] = mapped_column(String(64))
    size_kb: Mapped[int] = mapped_column(Integer, default=0)
    stargazers: Mapped[int] = mapped_column(Integer, default=0)
    open_issues: Mapped[int | None] = mapped_column(Integer)
    raw_open_issues_count: Mapped[int] = mapped_column(Integer, default=0)

    open_pr_count: Mapped[int | None] = mapped_column(Integer)
    branch_count: Mapped[int | None] = mapped_column(Integer)
    workflow_count: Mapped[int | None] = mapped_column(Integer)
    default_branch_protected: Mapped[bool | None]
    last_commit_sha: Mapped[str | None] = mapped_column(String(64))
    last_commit_at: Mapped[datetime | None]
    last_commit_message: Mapped[str | None] = mapped_column(String(300))

    pushed_at: Mapped[datetime | None]
    github_created_at: Mapped[datetime | None]
    github_updated_at: Mapped[datetime | None]

    can_push: Mapped[bool | None]
    can_admin: Mapped[bool | None]

    stack_signals: Mapped[list[Any] | None] = mapped_column(JSON)  # NULL = not scanned yet
    category: Mapped[str] = mapped_column(String(32), default="unknown")
    category_confidence: Mapped[float] = mapped_column(default=0.0)
    category_reasons: Mapped[list[Any]] = mapped_column(default=list)
    category_tags: Mapped[list[Any] | None] = mapped_column(JSON)
    health_score: Mapped[int | None] = mapped_column(Integer)
    last_scanned_at: Mapped[datetime | None]
    operational_class: Mapped[str] = mapped_column(String(32), default="read_only")
    operational_reasons: Mapped[list[Any]] = mapped_column(default=list)
    classification_override: Mapped[str | None] = mapped_column(String(32))

    access_status: Mapped[str] = mapped_column(String(16), default="accessible", index=True)
    enrichment_status: Mapped[str] = mapped_column(String(16), default="pending")
    enriched_at: Mapped[datetime | None]
    first_seen_at: Mapped[datetime] = mapped_column(default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(default=utcnow)

    languages: Mapped[list[RepositoryLanguage]] = relationship(
        back_populates="repository", cascade="all, delete-orphan", lazy="selectin"
    )

    @property
    def effective_class(self) -> str:
        return self.classification_override or self.operational_class


class RepositoryLanguage(Base):
    __tablename__ = "repository_languages"

    repository_id: Mapped[int] = mapped_column(
        ForeignKey("repositories.id", ondelete="CASCADE"), primary_key=True
    )
    language: Mapped[str] = mapped_column(String(64), primary_key=True)
    bytes: Mapped[int] = mapped_column(BigInteger)

    repository: Mapped[Repository] = relationship(back_populates="languages")


class DiscoveryRun(Base):
    __tablename__ = "discovery_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    started_at: Mapped[datetime] = mapped_column(default=utcnow)
    finished_at: Mapped[datetime | None]
    status: Mapped[str] = mapped_column(String(16), default="running")
    auth_mode: Mapped[str] = mapped_column(String(16))
    scope: Mapped[str] = mapped_column(String(32))
    login: Mapped[str | None] = mapped_column(String(255))
    repos_seen: Mapped[int] = mapped_column(Integer, default=0)
    repos_new: Mapped[int] = mapped_column(Integer, default=0)
    repos_missing: Mapped[int] = mapped_column(Integer, default=0)
    repos_enriched: Mapped[int] = mapped_column(Integer, default=0)
    api_calls: Mapped[int] = mapped_column(Integer, default=0)
    rate_limit_remaining: Mapped[int | None] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(Text)


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[str] = mapped_column(String(40))  # ISO-8601 string: hashed verbatim
    actor: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(64), index=True)
    target: Mapped[str | None] = mapped_column(String(255))
    details: Mapped[dict[str, Any]] = mapped_column(default=dict)
    prev_hash: Mapped[str] = mapped_column(String(64))
    hash: Mapped[str] = mapped_column(String(64), unique=True)


class RepositoryScan(Base):
    __tablename__ = "repository_scans"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    repository_id: Mapped[int] = mapped_column(
        ForeignKey("repositories.id", ondelete="CASCADE"), index=True
    )
    started_at: Mapped[datetime] = mapped_column(default=utcnow)
    finished_at: Mapped[datetime | None]
    # running|succeeded|partial|failed|empty (no commits yet)
    status: Mapped[str] = mapped_column(String(16), default="running")
    head_sha: Mapped[str | None] = mapped_column(String(64))
    deep: Mapped[bool] = mapped_column(default=False)
    profile: Mapped[dict[str, Any]] = mapped_column(default=dict)
    steps: Mapped[list[Any]] = mapped_column(default=list)
    summary: Mapped[dict[str, Any]] = mapped_column(default=dict)
    health_score: Mapped[int | None] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(Text)


class ScanFinding(Base):
    __tablename__ = "scan_findings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    scan_id: Mapped[int] = mapped_column(ForeignKey("repository_scans.id", ondelete="CASCADE"),
                                         index=True)
    repository_id: Mapped[int] = mapped_column(
        ForeignKey("repositories.id", ondelete="CASCADE"), index=True
    )
    tool: Mapped[str] = mapped_column(String(32))
    rule: Mapped[str] = mapped_column(String(128))
    severity: Mapped[str] = mapped_column(String(16), index=True)
    confidence: Mapped[str] = mapped_column(String(16), index=True)
    category: Mapped[str] = mapped_column(String(16))
    message: Mapped[str] = mapped_column(Text)
    path: Mapped[str | None] = mapped_column(String(512))
    line: Mapped[int | None] = mapped_column(Integer)
    fingerprint: Mapped[str] = mapped_column(String(32), index=True)
    first_seen_at: Mapped[datetime] = mapped_column(default=utcnow)
    # open | fixing | fixed | false_positive | accepted_risk (the last two are set by a person
    # and carried to later scans of the same fingerprint)
    status: Mapped[str] = mapped_column(String(16), default="open")
    evidence: Mapped[str | None] = mapped_column(Text, nullable=True)


class AIUsage(Base):
    __tablename__ = "ai_provider_usage"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow, index=True)
    provider: Mapped[str] = mapped_column(String(16), index=True)
    model: Mapped[str] = mapped_column(String(128))
    quota_group: Mapped[str] = mapped_column(String(128), index=True)
    task: Mapped[str] = mapped_column(String(64))
    ok: Mapped[bool]
    status_code: Mapped[int | None] = mapped_column(Integer)
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(String(300))


class RepairJob(Base):
    """One attempt to fix one finding: patch → sandbox verification → branch/PR → merge gate."""

    __tablename__ = "repair_jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    repository_id: Mapped[int] = mapped_column(
        ForeignKey("repositories.id", ondelete="CASCADE"), index=True
    )
    finding_id: Mapped[int | None] = mapped_column(
        ForeignKey("scan_findings.id", ondelete="SET NULL"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)
    # generating|verifying|failed|proposed|branch_pushed|awaiting_approval|
    # pr_opened|merged|rolled_back|blocked|uncertain
    status: Mapped[str] = mapped_column(String(32), default="generating", index=True)
    base_sha: Mapped[str | None] = mapped_column(String(64))
    risk_tier: Mapped[str | None] = mapped_column(String(16))
    risk_reasons: Mapped[list[Any]] = mapped_column(default=list)
    explanation: Mapped[str | None] = mapped_column(Text)
    diff: Mapped[str | None] = mapped_column(Text)
    diff_hash: Mapped[str | None] = mapped_column(String(64))
    verification: Mapped[dict[str, Any]] = mapped_column(default=dict)
    provider: Mapped[str | None] = mapped_column(String(64))
    model: Mapped[str | None] = mapped_column(String(128))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    branch: Mapped[str | None] = mapped_column(String(128))
    head_sha: Mapped[str | None] = mapped_column(String(64))
    pr_number: Mapped[int | None] = mapped_column(Integer)
    pr_url: Mapped[str | None] = mapped_column(String(300))
    merge_sha: Mapped[str | None] = mapped_column(String(64))
    gate: Mapped[dict[str, Any]] = mapped_column(default=dict)
    error: Mapped[str | None] = mapped_column(Text)
    # Verified file contents ({path: text | None for delete}) kept so an approved proposal can be
    # published later without regenerating it; pinned by `diff_hash`.
    patch: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    # {"files": n, "lines": m} of the stored patch (the autonomy size limits use these).
    change_stats: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    pushed_at: Mapped[datetime | None] = mapped_column(nullable=True)
    commit_parent_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    push_audit_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    branch_push_policy_snapshot: Mapped[dict[str, Any] | None] = mapped_column(
        JSON, nullable=True
    )
    last_operation_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    job_kind: Mapped[str | None] = mapped_column(String(24), nullable=True)
    subject_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    benefit: Mapped[str | None] = mapped_column(Text, nullable=True)


class RepositoryPolicy(Base):
    """Per-repository autonomy policy. Every field is optional: unset means "inherit". A policy
    can only make a repository stricter than the global limit and the hard rules allow."""

    __tablename__ = "repository_policies"

    full_name: Mapped[str] = mapped_column(String(255), primary_key=True)  # lower-case
    mode: Mapped[int | None] = mapped_column(Integer, nullable=True)  # 1..5, None = default
    operations: Mapped[dict[str, Any]] = mapped_column(default=dict)  # op -> deny|approval
    repair_categories: Mapped[list[Any] | None] = mapped_column(JSON, nullable=True)
    max_risk: Mapped[str | None] = mapped_column(String(8), nullable=True)  # low|medium
    max_files: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_lines: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_prs_per_day: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rollback: Mapped[str | None] = mapped_column(String(16), nullable=True)
    allow_unprotected_default_branch: Mapped[bool | None] = mapped_column(
        Boolean, nullable=True
    )
    note: Mapped[str | None] = mapped_column(String(300), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)
    updated_by: Mapped[str] = mapped_column(String(32), default="owner")


class Approval(Base):
    """A side effect NEXUS may perform only after a person says yes. Pinned to exactly what was
    reviewed (`pin`: diff hash, commit SHA, head SHA or repository name); a different change needs
    a new approval. pending -> approved|rejected|expired;
    approved -> executing -> executed|failed|uncertain."""

    __tablename__ = "approvals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow, index=True)
    kind: Mapped[str] = mapped_column(String(16), index=True)  # open_pr|merge|create_repo
    repository: Mapped[str] = mapped_column(String(255), index=True)  # lower-case full name
    subject_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    subject_key: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    pin: Mapped[str] = mapped_column(String(128))
    branch: Mapped[str | None] = mapped_column(String(128), nullable=True)
    commit_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    parent_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    base_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    diff_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    risk_tier: Mapped[str | None] = mapped_column(String(16), nullable=True)
    title: Mapped[str] = mapped_column(String(200))
    details: Mapped[dict[str, Any]] = mapped_column(default=dict)
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    requested_by: Mapped[str] = mapped_column(String(32))
    expires_at: Mapped[datetime]
    decided_by: Mapped[str | None] = mapped_column(String(32), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(nullable=True)
    reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    claimed_at: Mapped[datetime | None] = mapped_column(nullable=True)
    executed_at: Mapped[datetime | None] = mapped_column(nullable=True)
    result: Mapped[dict[str, Any]] = mapped_column(default=dict)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class OperationIntent(Base):
    """Durable pre-write intent and reconciliation state for external GitHub operations."""

    __tablename__ = "operation_intents"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    operation_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    kind: Mapped[str] = mapped_column(String(24), index=True)  # branch_push|open_pr|merge
    # pending|executing|succeeded|failed|uncertain|reconciliation_required
    status: Mapped[str] = mapped_column(String(32), default="pending", index=True)
    repository: Mapped[str] = mapped_column(String(255), index=True)
    job_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    approval_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    branch: Mapped[str | None] = mapped_column(String(128), nullable=True)
    base_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    parent_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    commit_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    diff_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    policy_snapshot: Mapped[dict[str, Any]] = mapped_column(default=dict)
    payload: Mapped[dict[str, Any]] = mapped_column(default=dict)
    result: Mapped[dict[str, Any]] = mapped_column(default=dict)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    audit_event_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)
    reconciled_at: Mapped[datetime | None] = mapped_column(nullable=True)


class ProjectIdea(Base):
    """Phase 7: AI-proposed project ideas, deterministic scores and the resulting repository."""

    __tablename__ = "project_ideas"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow, index=True)
    name: Mapped[str] = mapped_column(String(64), index=True)
    title: Mapped[str] = mapped_column(String(200))
    template: Mapped[str] = mapped_column(String(32))
    payload: Mapped[dict[str, Any]] = mapped_column(default=dict)
    score: Mapped[float] = mapped_column(default=0.0)
    score_reasons: Mapped[list[Any]] = mapped_column(default=list)
    status: Mapped[str] = mapped_column(String(16), default="proposed")  # proposed|created|rejected
    repo_full_name: Mapped[str | None] = mapped_column(String(255))
    roadmap: Mapped[list[Any]] = mapped_column(default=list)
    error: Mapped[str | None] = mapped_column(Text)


class Job(Base):
    """Durable work item (Phase 9). Leased by one worker at a time; expired leases are requeued."""

    __tablename__ = "jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(32), index=True)
    target: Mapped[str | None] = mapped_column(String(255), index=True)
    params: Mapped[dict[str, Any]] = mapped_column(default=dict)
    # queued|running|succeeded|failed|cancelled
    status: Mapped[str] = mapped_column(String(16), default="queued", index=True)
    priority: Mapped[int] = mapped_column(Integer, default=100)
    run_after: Mapped[datetime] = mapped_column(default=utcnow, index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3)
    lease_owner: Mapped[str | None] = mapped_column(String(64))
    lease_expires_at: Mapped[datetime | None]
    checkpoint: Mapped[dict[str, Any]] = mapped_column(default=dict)
    result: Mapped[dict[str, Any]] = mapped_column(default=dict)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)
    finished_at: Mapped[datetime | None]


class Notification(Base):
    """Operational alert (failure notifications). One row per distinct event; repeats of the same
    unacknowledged event within the dedupe window bump `occurrences` instead of alerting again."""

    __tablename__ = "notifications"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    category: Mapped[str] = mapped_column(String(32), index=True)
    severity: Mapped[str] = mapped_column(String(10), index=True)  # INFO..CRITICAL
    title: Mapped[str] = mapped_column(String(160))
    message: Mapped[str] = mapped_column(Text, default="")
    source: Mapped[str] = mapped_column(String(48))
    repository: Mapped[str | None] = mapped_column(String(255))
    job_id: Mapped[int | None] = mapped_column(Integer)
    dedupe_key: Mapped[str] = mapped_column(String(200), index=True)
    occurrences: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(default=utcnow, index=True)
    last_seen_at: Mapped[datetime] = mapped_column(default=utcnow)
    acknowledged_at: Mapped[datetime | None]
    acknowledged_by: Mapped[str | None] = mapped_column(String(32))

    deliveries: Mapped[list[NotificationDelivery]] = relationship(
        back_populates="notification", cascade="all, delete-orphan",
        order_by="NotificationDelivery.id")


class NotificationDelivery(Base):
    """Delivery of one notification to one external channel (desktop, email, telegram)."""

    __tablename__ = "notification_deliveries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    notification_id: Mapped[int] = mapped_column(
        ForeignKey("notifications.id", ondelete="CASCADE"), index=True)
    channel: Mapped[str] = mapped_column(String(16))
    # pending|sent|failed|cancelled
    status: Mapped[str] = mapped_column(String(10), default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(String(300))
    next_attempt_at: Mapped[datetime] = mapped_column(default=utcnow, index=True)
    delivered_at: Mapped[datetime | None]
    # what the provider confirmed, e.g. "SMTP accepted ..." or "telegram message_id 42": proof
    # of hand-over, not of reading (an SMTP 250 is not proof the mail reached the inbox)
    receipt: Mapped[str | None] = mapped_column(String(200))

    notification: Mapped[Notification] = relationship(back_populates="deliveries")


class CycleRun(Base):
    """One `nexus cycle` execution, with a heartbeat so interrupted runs are detectable."""

    __tablename__ = "cycle_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    trigger: Mapped[str] = mapped_column(String(16), default="manual")  # scheduled|manual|recovery
    scheduled_slot: Mapped[str | None] = mapped_column(String(16), index=True)
    # running|succeeded|failed|interrupted|skipped
    status: Mapped[str] = mapped_column(String(16), default="running", index=True)
    pid: Mapped[int | None] = mapped_column(Integer)
    started_at: Mapped[datetime] = mapped_column(default=utcnow, index=True)
    heartbeat_at: Mapped[datetime] = mapped_column(default=utcnow)
    finished_at: Mapped[datetime | None]
    summary: Mapped[dict[str, Any]] = mapped_column(default=dict)
    error: Mapped[str | None] = mapped_column(Text)


class SystemState(Base):
    """Small key/value store for operational markers (e.g. when schedule monitoring began)."""

    __tablename__ = "system_state"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)


# ---------------------------------------------------------------------- multi-agent (Stage 4)
class AgentGoal(Base):
    """One piece of work the manager plans and the agents carry out (e.g. review a repository,
    repair a finding). `active_key` is set while the goal runs, so the same work cannot be
    started twice; it is cleared when the goal finishes (SQLite allows many NULLs)."""

    __tablename__ = "agent_goals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(32), index=True)
    target: Mapped[str | None] = mapped_column(String(255), index=True)
    params: Mapped[dict[str, Any]] = mapped_column(default=dict)
    # planned|running|succeeded|failed|cancelled
    status: Mapped[str] = mapped_column(String(16), default="planned", index=True)
    active_key: Mapped[str | None] = mapped_column(String(255), unique=True, nullable=True)
    requested_by: Mapped[str] = mapped_column(String(64), default="system")
    ai_calls_budget: Mapped[int] = mapped_column(Integer, default=8)
    ai_calls_used: Mapped[int] = mapped_column(Integer, default=0)
    deadline_at: Mapped[datetime | None]
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False)
    summary: Mapped[dict[str, Any]] = mapped_column(default=dict)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(default=utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]


class AgentTask(Base):
    """One step of a goal, owned by one agent role. Leased like a job: a crashed owner's task is
    re-run from its checkpoint after the lease expires."""

    __tablename__ = "agent_tasks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    goal_id: Mapped[int] = mapped_column(ForeignKey("agent_goals.id", ondelete="CASCADE"),
                                         index=True)
    role: Mapped[str] = mapped_column(String(24), index=True)
    step: Mapped[str] = mapped_column(String(48))
    # waiting|ready|running|succeeded|failed|cancelled|skipped
    status: Mapped[str] = mapped_column(String(16), default="waiting", index=True)
    depends_on: Mapped[list[Any]] = mapped_column(default=list)
    run_when: Mapped[str] = mapped_column(String(8), default="success")  # success|always
    priority: Mapped[int] = mapped_column(Integer, default=100)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=2)
    timeout_s: Mapped[int] = mapped_column(Integer, default=900)
    run_after: Mapped[datetime] = mapped_column(default=utcnow)
    resources: Mapped[list[Any]] = mapped_column(default=list)
    lease_owner: Mapped[str | None] = mapped_column(String(64))
    lease_expires_at: Mapped[datetime | None]
    input: Mapped[dict[str, Any]] = mapped_column(default=dict)
    output: Mapped[dict[str, Any]] = mapped_column(default=dict)
    checkpoint: Mapped[dict[str, Any]] = mapped_column(default=dict)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]


class AgentMessage(Base):
    """A typed message between agents of one goal (see `nexus.agents.messages`). The unique
    (goal, dedupe_key) pair makes delivery idempotent: a retried task cannot send twice."""

    __tablename__ = "agent_messages"
    __table_args__ = (UniqueConstraint("goal_id", "dedupe_key", name="uq_agent_message_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    goal_id: Mapped[int] = mapped_column(ForeignKey("agent_goals.id", ondelete="CASCADE"),
                                         index=True)
    sender_task_id: Mapped[int | None] = mapped_column(Integer)
    sender_role: Mapped[str] = mapped_column(String(24))
    recipient: Mapped[str] = mapped_column(String(24), default="*")
    type: Mapped[str] = mapped_column(String(32), index=True)
    payload: Mapped[dict[str, Any]] = mapped_column(default=dict)
    dedupe_key: Mapped[str] = mapped_column(String(160))
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class AgentLock(Base):
    """Exclusive ownership of a shared resource (e.g. `clone:owner/repo`, the managed clone that
    scans and repairs both use). Expires with the owning task's lease."""

    __tablename__ = "agent_locks"

    resource: Mapped[str] = mapped_column(String(255), primary_key=True)
    task_id: Mapped[int] = mapped_column(Integer)
    owner: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime]


class MemoryEntry(Base):
    """One piece of long-term memory (docs/MEMORY_SYSTEM.md). Content is redacted and secret-free;
    `content_hash` de-duplicates; a correction supersedes the entry it corrects."""

    __tablename__ = "memory_entries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(24), index=True)
    repository: Mapped[str | None] = mapped_column(String(255), index=True, nullable=True)
    title: Mapped[str] = mapped_column(String(200))
    content: Mapped[str] = mapped_column(Text)
    content_hash: Mapped[str] = mapped_column(String(64), unique=True)
    key: Mapped[str | None] = mapped_column(String(160), index=True, nullable=True)
    source: Mapped[str] = mapped_column(String(64))
    source_ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    sources: Mapped[list[str]] = mapped_column(JSON, default=list)
    tags: Mapped[list[str]] = mapped_column(JSON, default=list)
    approved: Mapped[bool] = mapped_column(Boolean, default=False)
    seen_count: Mapped[int] = mapped_column(Integer, default=1)
    use_count: Mapped[int] = mapped_column(Integer, default=0)
    embedding: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    embedding_model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    superseded_by: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    correction_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(nullable=True)


class ChatConversation(Base):
    """One chat between the owner and the agents (docs/AGENT_CHAT.md). Kept until the owner
    deletes it. `is_private` is sticky: once private repository details are part of the
    conversation, every later answer in it comes from the local model."""

    __tablename__ = "chat_conversations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(String(120))
    is_private: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, index=True)


class ChatMessage(Base):
    """One question or answer. Text is redacted before storage; a question that contains a
    credential is refused and never stored."""

    __tablename__ = "chat_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("chat_conversations.id", ondelete="CASCADE"), index=True)
    role: Mapped[str] = mapped_column(String(16))  # user|assistant
    agent_role: Mapped[str | None] = mapped_column(String(24), nullable=True)
    # pending|done|cancelled|error
    status: Mapped[str] = mapped_column(String(16), default="done", index=True)
    content: Mapped[str] = mapped_column(Text, default="")
    # why this agent answers: {role, reason, confidence, method}
    route: Mapped[dict[str, Any]] = mapped_column(default=dict)
    # stored records the answer was given: [{kind, label, href}]
    sources: Mapped[list[Any]] = mapped_column(default=list)
    # {provider, model, latency_ms, private} or {method: "facts"} when no model was used
    model_info: Mapped[dict[str, Any]] = mapped_column(default=dict)
    # work the owner may start from this answer: {kind, repository}; never started by chat
    proposal: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    reply_to_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(nullable=True)


class SelfUpdate(Base):
    """One attempt to install a newer NEXUS (docs/SELF_CARE.md). The switch itself runs outside
    NEXUS and writes a journal file; its result is copied here afterwards."""

    __tablename__ = "self_updates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    from_sha: Mapped[str] = mapped_column(String(64))
    to_sha: Mapped[str] = mapped_column(String(64), index=True)
    # preparing|switching|installed|failed|rolled_back|rollback_failed
    # failed = nothing in the running installation was changed
    status: Mapped[str] = mapped_column(String(16), default="preparing", index=True)
    steps: Mapped[list[Any]] = mapped_column(default=list)  # [{name, status, seconds, detail}]
    error: Mapped[str | None] = mapped_column(Text)
    requested_by: Mapped[str] = mapped_column(String(64))
    pid: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Windows reuses process numbers; with its start time a number names one process
    pid_started: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(nullable=True)


class SelfProblem(Base):
    """One kind of crash in NEXUS's own code, grouped from its log (docs/SELF_CARE.md)."""

    __tablename__ = "self_problems"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64), unique=True)
    exception: Mapped[str] = mapped_column(String(120))
    path: Mapped[str] = mapped_column(String(255))  # inside the repository, e.g. backend/nexus/…
    function: Mapped[str] = mapped_column(String(120))
    line: Mapped[int] = mapped_column(Integer)
    message: Mapped[str] = mapped_column(Text, default="")  # redacted; stays on this PC
    frames: Mapped[list[Any]] = mapped_column(default=list)  # [{path, line, function}]
    occurrences: Mapped[int] = mapped_column(Integer, default=1)
    first_seen_at: Mapped[datetime]
    last_seen_at: Mapped[datetime] = mapped_column(index=True)
    goal_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    dismissed_at: Mapped[datetime | None] = mapped_column(nullable=True)
    dismissed_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
