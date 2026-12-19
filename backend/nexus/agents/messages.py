"""Typed messages between agents.

Every message an agent sends is one of these models. It is validated when sent and again when
read, so a malformed or unknown message fails loudly instead of being half-understood. Payloads
never contain secrets: repository content reaches them only as paths, rule names and counts,
and free text is redacted (`nexus.redaction`) before it is stored.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError


class MessageError(ValueError):
    """An unknown message type or a payload that does not match its schema."""


class _Message(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class FindingRef(_Message):
    id: int
    tool: str
    rule: str
    severity: str
    confidence: str
    category: str
    path: str | None = None
    line: int | None = None
    status: str = "open"


class PastRepair(_Message):
    job_id: int
    status: str
    rule: str | None = None
    error: str | None = None


class ResearchBrief(_Message):
    """Research → everyone: what is already known before work starts."""

    repository: str
    facts: dict[str, Any] = Field(default_factory=dict)
    open_findings: list[FindingRef] = Field(default_factory=list)
    history: list[PastRepair] = Field(default_factory=list)
    memory: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class ScanReport(_Message):
    """Repository analyst → architect, security, reviewer."""

    repository: str
    scan_id: int | None
    fresh: bool
    status: str
    result: str | None = None
    health: int | None = None
    coverage: float | None = None
    confidence: str | None = None
    head_sha: str | None = None
    counts: dict[str, int] = Field(default_factory=dict)
    findings: list[FindingRef] = Field(default_factory=list)


class ArchitectureProfile(_Message):
    """Architect → reviewer, documentation (and long-term memory)."""

    repository: str
    head_sha: str | None
    languages: dict[str, int] = Field(default_factory=dict)
    frameworks: list[str] = Field(default_factory=list)
    package_managers: list[str] = Field(default_factory=list)
    projects: list[dict[str, Any]] = Field(default_factory=list)
    ci: list[str] = Field(default_factory=list)
    containers: bool = False
    layout: list[str] = Field(default_factory=list)
    summary: str = ""
    summary_model: str | None = None


class SecurityReport(_Message):
    """Security → reviewer, devops."""

    repository: str
    subject: Literal["repository", "patch"]
    verdict: Literal["pass", "attention", "fail"]
    critical: int = 0
    high: int = 0
    secrets: int = 0
    issues: list[str] = Field(default_factory=list)
    repair_job_id: int | None = None
    diff_hash: str | None = None


class RepairStarted(_Message):
    """Manager → developer, tester, security, reviewer, devops: the repair being worked on."""

    repair_job_id: int
    finding_id: int | None = None
    context: dict[str, Any]


class PatchProposal(_Message):
    """Developer → tester."""

    repair_job_id: int
    attempt: int
    applied: bool
    diff_hash: str | None = None
    files: int = 0
    lines: int = 0
    risk_tier: str | None = None
    blocked: bool = False
    explanation: str = ""
    model: str | None = None
    feedback: str | None = None


class VerificationReport(_Message):
    """Tester → security, reviewer, manager (replanning)."""

    repair_job_id: int
    attempt: int
    passed: bool
    diff_hash: str | None = None
    target_fixed: bool = False
    introduced: list[str] = Field(default_factory=list)
    coverage: float | None = None
    baseline_coverage: float | None = None
    problems: str = ""


class ReviewCheck(_Message):
    name: str
    ok: bool
    blocking: bool = True
    detail: str = ""


class ReviewVerdict(_Message):
    """Independent reviewer → devops, documentation."""

    subject: Literal["repository", "patch"]
    verdict: Literal["approve", "request_changes", "comment"]
    checks: list[ReviewCheck] = Field(default_factory=list)
    repair_job_id: int | None = None
    diff_hash: str | None = None
    ai_model: str | None = None
    independent_model: bool | None = None
    concerns: list[str] = Field(default_factory=list)


class DevOpsReport(_Message):
    """DevOps → documentation."""

    repository: str
    subject: Literal["repository", "patch"]
    status: str
    ci_workflows: list[str] = Field(default_factory=list)
    default_branch_ci: str | None = None
    outcome: dict[str, Any] = Field(default_factory=dict)


class DocReport(_Message):
    """Documentation → manager."""

    path: str
    memory_entries: int = 0


MESSAGE_TYPES: dict[str, type[_Message]] = {
    cls.__name__: cls for cls in (
        ResearchBrief, ScanReport, ArchitectureProfile, SecurityReport, RepairStarted,
        PatchProposal, VerificationReport, ReviewVerdict, DevOpsReport, DocReport)
}

AnyMessage = _Message


def encode(message: _Message) -> tuple[str, dict[str, Any]]:
    name = type(message).__name__
    if name not in MESSAGE_TYPES:
        raise MessageError(f"unknown message type {name}")
    return name, message.model_dump(mode="json")


def decode(type_name: str, payload: dict[str, Any]) -> _Message:
    cls = MESSAGE_TYPES.get(type_name)
    if cls is None:
        raise MessageError(f"unknown message type {type_name!r}")
    try:
        return cls.model_validate(payload)
    except ValidationError as exc:
        raise MessageError(f"invalid {type_name}: {exc.errors()[:3]}") from exc
