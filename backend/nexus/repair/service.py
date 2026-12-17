"""Repair orchestration: finding → AI patch → sandbox verification → PR → merge gate → rollback."""

from __future__ import annotations

import asyncio
import base64
import logging
import re
import shutil
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

from sqlalchemy import select

from nexus import audit
from nexus.ai.models import RoutingFailure
from nexus.ai.router import AIRouter
from nexus.ai.structured import StructuredOutputError
from nexus.autonomy import approvals
from nexus.autonomy.approvals import ApprovalRequest
from nexus.config import Settings
from nexus.core.policy import (
    PolicyViolation,
    RiskAssessment,
    WritePolicy,
    classify_changes,
)
from nexus.db.models import RepairJob, Repository, RepositoryScan, ScanFinding
from nexus.db.session import Database
from nexus.execution.sandbox import DockerSandbox, SandboxError
from nexus.github.client import GitHubClient, GitHubError, RateLimitExhausted
from nexus.github.writer import GitHubWriter
from nexus.intelligence.scan_service import analyze_tree
from nexus.notify import Category, Event, Severity, notify
from nexus.repair.edits import (
    EditError,
    PatchResult,
    apply_edits,
    digest,
    normalise,
    render_diff,
)
from nexus.repair.generator import FindingContext, Proposal, propose_fix
from nexus.repair.merge_gate import GateInput, evaluate
from nexus.workspace.clones import CloneError, ensure_clone

log = logging.getLogger(__name__)
ACTOR = "repair"
FIXABLE = ("confirmed", "probable")
_COPY_IGNORE = shutil.ignore_patterns(".git", "node_modules", ".nexus", ".venv", "venv",
                                      "__pycache__", ".next", "dist", "build")


class RepairError(RuntimeError):
    pass


@dataclass
class RepairOutcome:
    job_id: int
    status: str
    risk_tier: str | None = None
    pr_url: str | None = None
    merge_sha: str | None = None
    reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()


@dataclass
class _Context:
    full_name: str
    repo_id: int
    default_branch: str
    private: bool
    size_kb: int
    finding: FindingContext
    fingerprint: str
    scan_head: str
    baseline: set[str]
    baseline_coverage: float
    related: list[str]
    category: str = "lint"


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:30] or "fix"


def _update(db: Database, job_id: int, **values: Any) -> None:
    with db.session() as s:
        job = s.get(RepairJob, job_id)
        if job is None:
            raise RepairError("repair job vanished")
        for key, value in values.items():
            setattr(job, key, value)


def announce(settings: Settings | None, db: Database, job_id: int, status: str,
             detail: str = "") -> None:
    """Tell the owner how a repair ended: failed, rolled back, PR opened or merged.

    Without settings (some library callers) nothing is sent; the audit log still has it.
    Never raises: a repair's outcome must not depend on its notification.
    """
    if settings is None:
        return
    try:
        job, repo, finding = _job_context(db, job_id)
    except RepairError:
        return
    full = repo.full_name
    what = f"{finding.rule} in {finding.path or full}" if finding else full
    pr = f"#{job.pr_number}" if job.pr_number else ""
    if status in ("failed", "rolled_back"):
        event = Event(Category.REPAIR_FAILED, Severity.WARNING,
                      f"Repair failed: {full}",
                      f"Repair #{job_id} ({what}) {status.replace('_', ' ')}: "
                      f"{detail or job.error or 'no valid patch'}")
    elif status == "pr_opened":
        event = Event(Category.PR_OPENED, Severity.SUCCESS,
                      f"Pull request opened: {full} {pr}",
                      f"Repair #{job_id} ({what}), risk {job.risk_tier or 'unknown'}. "
                      f"{job.pr_url or ''}")
    elif status == "merged":
        event = Event(Category.PR_MERGED, Severity.SUCCESS, f"Merged: {full} {pr}",
                      f"Repair #{job_id} ({what}) merged as {(job.merge_sha or '')[:12]}. "
                      f"{job.pr_url or ''}")
    else:
        return
    event.source, event.repository = "repair", full
    event.dedupe_key, event.dedupe_minutes = f"repair:{job_id}:{status}", 60 * 24 * 30
    notify(db, settings, event)


def _set_finding(db: Database, finding_id: int, status: str) -> None:
    with db.session() as s:
        row = s.get(ScanFinding, finding_id)
        if row is not None:
            row.status = status


def _load(db: Database, finding_id: int) -> tuple[_Context, int]:
    with db.session() as s:
        f = s.get(ScanFinding, finding_id)
        if f is None:
            raise RepairError(f"finding {finding_id} does not exist")
        if f.confidence not in FIXABLE:
            raise RepairError(f"finding {finding_id} is a {f.confidence}; only confirmed/probable "
                              "findings are repaired automatically")
        if f.status != "open":
            raise RepairError(f"finding {finding_id} is {f.status}")
        repo = s.get(Repository, f.repository_id)
        scan = s.get(RepositoryScan, f.scan_id)
        if repo is None or scan is None or not scan.head_sha or not repo.default_branch:
            raise RepairError("finding has no usable scan/repository")
        active = s.scalars(select(RepairJob.id).join(
            ScanFinding, RepairJob.finding_id == ScanFinding.id).where(
            RepairJob.repository_id == repo.id, ScanFinding.fingerprint == f.fingerprint,
            RepairJob.status.in_(("awaiting_approval", "pr_opened")))).first()
        if active is not None:
            raise RepairError(f"repair job {active} already has a pending change for this "
                              "finding (no duplicate fixes)")
        latest = s.scalars(select(RepositoryScan.id).where(
            RepositoryScan.repository_id == repo.id,
            RepositoryScan.status.in_(("succeeded", "partial"))).order_by(
            RepositoryScan.id.desc()).limit(1)).first()
        if latest != scan.id:
            raise RepairError("finding is not from the latest scan; rescan first")
        siblings = s.scalars(select(ScanFinding).where(ScanFinding.scan_id == scan.id)).all()
        baseline = {x.fingerprint for x in siblings if x.confidence in FIXABLE}
        related = [x.path for x in siblings if x.path and x.confidence in FIXABLE
                   and x.path != f.path][:2]
        ctx = _Context(
            repo.full_name, repo.id, repo.default_branch, repo.is_private, repo.size_kb,
            FindingContext(f.tool, f.rule, f.severity, f.message, f.path, f.line),
            f.fingerprint, scan.head_sha, baseline,
            float((scan.summary or {}).get("coverage", 1.0)), list(dict.fromkeys(related)),
            f.category)
        job = RepairJob(repository_id=repo.id, finding_id=f.id, base_sha=scan.head_sha)
        s.add(job)
        s.flush()
        f.status = "fixing"
        audit.append(s, ACTOR, "repair.started", repo.full_name,
                     {"job_id": job.id, "finding_id": f.id, "rule": f.rule})
        return ctx, job.id


def _fresh_copy(src: Path, dst: Path) -> None:
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(src, dst, ignore=_COPY_IGNORE, symlinks=True)


def _accepts_kw(fn: object, name: str) -> bool:
    import contextlib
    import inspect

    with contextlib.suppress(TypeError, ValueError):
        sig = inspect.signature(fn)  # type: ignore[arg-type]
        return any(
            p.kind == inspect.Parameter.VAR_KEYWORD or p.name == name
            for p in sig.parameters.values()
        )
    return False


def _verify(settings: Settings, ctx: _Context, root: Path,
            sandbox: DockerSandbox | None, *,
            cancel_event: Any = None,
            should_cancel: Any = None) -> tuple[bool, dict[str, Any], str]:
    kw: dict[str, Any] = {}
    if cancel_event is not None and _accepts_kw(analyze_tree, "cancel_event"):
        kw["cancel_event"] = cancel_event
    if should_cancel is not None and _accepts_kw(analyze_tree, "should_cancel"):
        kw["should_cancel"] = should_cancel
    analysis = analyze_tree(settings, root, deep=False, sandbox=sandbox, **kw)
    after = {f.fingerprint for f in analysis.findings if f.confidence in FIXABLE}
    introduced = sorted(after - ctx.baseline)
    target_gone = ctx.fingerprint not in after
    coverage_ok = analysis.coverage + 1e-6 >= ctx.baseline_coverage
    passed = target_gone and not introduced and coverage_ok
    evidence = {
        "passed": passed, "target_fixed": target_gone, "introduced": introduced,
        "also_fixed": sorted(ctx.baseline - after - {ctx.fingerprint}),
        "coverage": analysis.coverage, "baseline_coverage": ctx.baseline_coverage,
        "steps": [{k: v for k, v in st.items() if k in ("name", "exit_code", "timed_out",
                                                         "skipped", "duration_s")}
                  for st in analysis.steps],
    }
    problems = []
    if not target_gone:
        problems.append("the original problem is still reported")
    if introduced:
        msgs = [f"{f.tool} {f.rule} {f.path}:{f.line} {f.message[:120]}"
                for f in analysis.findings if f.fingerprint in introduced][:5]
        problems.append("new problems introduced: " + "; ".join(msgs))
    if not coverage_ok:
        problems.append("fewer checks could run than before (e.g. install broke)")
    return passed, evidence, "; ".join(problems)


def pr_body_from_job(finding: FindingContext, job: RepairJob, risk: Any) -> str:
    evidence = job.verification or {}
    steps = "\n".join(f"- `{st.get('name')}` exit={st.get('exit_code', '-')}"
                      f"{' skipped' if st.get('skipped') else ''}"
                      for st in evidence.get("steps", []))
    return (
        f"### Problem\n`{finding.tool}` **{finding.rule}** ({finding.severity}) at "
        f"`{finding.path or '-'}:{finding.line or '-'}`\n\n> {finding.message[:500]}\n\n"
        f"### Fix\n{job.explanation or ''}\n\n"
        f"### Risk: `{risk.tier}`\n" + "\n".join(f"- {r}" for r in risk.reasons) +
        f"\n\n### Verification (Docker sandbox, network-isolated)\n"
        f"- original finding gone: **{evidence.get('target_fixed')}**\n"
        f"- new confirmed/probable findings: **{len(evidence.get('introduced', []))}**\n"
        f"- coverage: {evidence.get('coverage')} "
        f"(baseline {evidence.get('baseline_coverage')})\n"
        f"{steps}\n\n### Diff\n```diff\n{(job.diff or '')[:20_000]}\n```\n\n"
        f"---\nOpened by NEXUS AI (model `{job.model}`, repair job {job.id}). Merged only "
        "through the merge gate, pinned to the verified commit SHA, and on a real repository "
        "only after a person approves."
    )


def context_to_dict(ctx: _Context) -> dict[str, Any]:
    """A repair context as plain JSON, so separate agents (and processes) can pass it on."""
    f = ctx.finding
    return {"full_name": ctx.full_name, "repo_id": ctx.repo_id,
            "default_branch": ctx.default_branch, "private": ctx.private,
            "size_kb": ctx.size_kb,
            "finding": {"tool": f.tool, "rule": f.rule, "severity": f.severity,
                        "message": f.message, "path": f.path, "line": f.line},
            "fingerprint": ctx.fingerprint, "scan_head": ctx.scan_head,
            "baseline": sorted(ctx.baseline), "baseline_coverage": ctx.baseline_coverage,
            "related": list(ctx.related), "category": ctx.category}


def context_from_dict(data: dict[str, Any]) -> _Context:
    f = data["finding"]
    return _Context(str(data["full_name"]), int(data["repo_id"]), str(data["default_branch"]),
                    bool(data["private"]), int(data["size_kb"]),
                    FindingContext(f["tool"], f["rule"], f["severity"], f["message"],
                                   f.get("path"), f.get("line")),
                    str(data["fingerprint"]), str(data["scan_head"]), set(data["baseline"]),
                    float(data["baseline_coverage"]), list(data["related"]),
                    str(data.get("category") or "lint"))


def start_repair(db: Database, finding_id: int) -> tuple[_Context, int]:
    """Claim an open finding for repair: checks it is fixable and not already in flight,
    creates the repair job and marks the finding `fixing`."""
    return _load(db, finding_id)


async def checked_clone(settings: Settings, ctx: _Context) -> Path:
    """The managed clone, at exactly the commit the finding was found on."""
    clone = await asyncio.to_thread(ensure_clone, settings.workspace_dir, ctx.full_name,
                                    ctx.default_branch, ctx.size_kb, settings.max_repo_size_mb)
    if clone.head_sha != ctx.scan_head:
        raise RepairError("repository moved since the scan; rescan before repairing")
    return clone.path


async def develop_patch(settings: Settings, db: Database, ctx: _Context, job_id: int, *,
                        router: AIRouter, clone_path: Path, job_dir: Path, attempt: int,
                        feedback: str | None) -> tuple[PatchResult, Proposal]:
    """Developer step: ask the model for edits and apply them to a fresh copy of the clone.
    Raises EditError when the edits cannot be applied. The applied contents are stored on the
    job (not yet verified: status stays `verifying` until the tester passes them)."""
    WritePolicy(settings, db).check_stop()
    _update(db, job_id, status="generating", attempts=attempt)
    await asyncio.to_thread(_fresh_copy, clone_path, job_dir)
    proposal = await propose_fix(router, job_dir, ctx.finding, ctx.full_name, ctx.private,
                                 ctx.related, feedback)
    patch = apply_edits(job_dir, proposal.edits)
    risk = classify_changes(patch.changes)
    _update(db, job_id, status="verifying", diff=patch.diff, diff_hash=patch.diff_hash,
            patch=dict(patch.contents), provider=proposal.provider, model=proposal.model,
            explanation=proposal.explanation, risk_tier=risk.tier, risk_reasons=risk.reasons,
            change_stats={"files": len(patch.changes),
                          "lines": sum(c.added + c.removed for c in patch.changes)})
    return patch, proposal


def block_critical(db: Database, finding_id: int, job_id: int, patch: PatchResult,
                   proposal: Proposal, outcome: RepairOutcome) -> bool:
    """Critical-risk changes are never automated: record and stop. True when blocked."""
    risk = classify_changes(patch.changes)
    if risk.tier != "critical":
        return False
    _update(db, job_id, status="blocked", risk_tier=risk.tier, risk_reasons=risk.reasons,
            diff=patch.diff, diff_hash=patch.diff_hash, provider=proposal.provider,
            model=proposal.model, explanation=proposal.explanation)
    outcome.status, outcome.risk_tier = "blocked", risk.tier
    outcome.reasons = ["blocked (critical risk, never automated): " + "; ".join(risk.reasons)]
    _set_finding(db, finding_id, "open")
    return True


async def materialize(job_id: int, db: Database, clone_path: Path, job_dir: Path) -> str:
    """Rebuild the patched tree from the stored contents (tester/security in another task or
    process). Returns the stored diff hash, which pins what was checked."""
    with db.session() as s:
        job = s.get(RepairJob, job_id)
        if job is None or not job.patch or not job.diff_hash:
            raise RepairError(f"repair job {job_id} has no stored patch")
        contents, digest = dict(job.patch), job.diff_hash
    await asyncio.to_thread(_fresh_copy, clone_path, job_dir)
    for rel, text in contents.items():
        target = job_dir / rel
        if not target.resolve().is_relative_to(job_dir.resolve()):
            raise RepairError(f"stored patch path escapes the workspace: {rel}")
        if text is None:
            target.unlink(missing_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(str(text), encoding="utf-8", newline="")
    return digest


def verify_patch(settings: Settings, ctx: _Context, root: Path,
                 sandbox: DockerSandbox | None, *,
                 cancel_event: Any = None,
                 should_cancel: Any = None) -> tuple[bool, dict[str, Any], str]:
    """Tester step: rescan the patched tree in the sandbox (see `_verify`)."""
    return _verify(settings, ctx, root, sandbox, cancel_event=cancel_event,
                   should_cancel=should_cancel)


def give_up(db: Database, job_id: int, finding_id: int, evidence: dict[str, Any],
            feedback: str | None, outcome: RepairOutcome, *,
            settings: Settings | None = None) -> RepairOutcome:
    _update(db, job_id, status="failed", verification=evidence,
            error=feedback or "no valid patch")
    _set_finding(db, finding_id, "open")
    outcome.status, outcome.reasons = "failed", [feedback or "no valid patch"]
    announce(settings, db, job_id, "failed", feedback or "no valid patch")
    return outcome


def record_proposal(db: Database, job_id: int, evidence: dict[str, Any]) -> RiskAssessment:
    """Mark the stored patch verified (status `proposed`) with its risk assessment."""
    with db.session() as s:
        job = s.get(RepairJob, job_id)
        if job is None or not job.diff or not job.risk_tier:
            raise RepairError(f"repair job {job_id} has no stored patch")
        risk = RiskAssessment(job.risk_tier, list(job.risk_reasons or []))
    _update(db, job_id, status="proposed", verification=evidence)
    return risk


async def route_proposal(settings: Settings, db: Database, ctx: _Context, finding_id: int,
                         job_id: int, outcome: RepairOutcome, *, risk: RiskAssessment,
                         files: int, lines: int, writer: GitHubWriter | None,
                         reader: GitHubClient | None) -> RepairOutcome:
    """DevOps step: the autonomy policy decides what happens to a verified patch: kept local
    (deny), an approval request (approval), or published now (allow)."""
    policy = WritePolicy(settings, db)
    with db.session() as s:
        job = s.get(RepairJob, job_id)
        if job is None or job.status != "proposed" or not job.diff_hash:
            raise RepairError(f"repair job {job_id} is not a verified proposal")
        diff_hash, explanation = job.diff_hash, job.explanation or ""
    outcome.status, outcome.risk_tier = "proposed", risk.tier
    decision = policy.autonomy.decide_publish(
        ctx.full_name, category=ctx.category, risk_tier=risk.tier, files=files, lines=lines)
    if decision.permission == "deny":
        outcome.reasons = ["verified patch kept as a local proposal: "
                           + "; ".join(decision.reasons[-2:])]
        _set_finding(db, finding_id, "open")
        return outcome
    if decision.permission == "approval":
        approval_id = _ask(db, settings, ctx.full_name, ApprovalRequest(
            kind="open_pr", repository=ctx.full_name, pin=diff_hash,
            subject_id=job_id, subject_key=ctx.fingerprint, risk_tier=risk.tier,
            title=f"Open a PR fixing {ctx.finding.rule} in "
                  f"{ctx.finding.path or ctx.full_name}",
            details={"finding_id": finding_id, "category": ctx.category,
                     "files": files, "lines": lines,
                     "why": decision.reasons, "explanation": explanation[:1000]}))
        _update(db, job_id, status="awaiting_approval")
        outcome.status = "awaiting_approval"
        # The specific reasons follow the mode line; when the mode alone asks, say so.
        why = decision.reasons[1:][-3:] or decision.reasons[:1]
        outcome.reasons = [f"approval #{approval_id} requested: " + "; ".join(why)]
        return outcome
    if writer is None or reader is None:
        outcome.reasons = ["dry run: no GitHub writer configured"]
        _set_finding(db, finding_id, "open")
        return outcome
    return await publish(settings, db, job_id, writer=writer, reader=reader)


def record_failure(db: Database, ctx: _Context, finding_id: int, job_id: int,
                   exc: BaseException, outcome: RepairOutcome, *,
                   settings: Settings | None = None) -> RepairOutcome:
    log.warning("repair job %s failed: %s", job_id, exc)
    _update(db, job_id, status="failed", error=str(exc)[:2000])
    _set_finding(db, finding_id, "open")
    with db.session() as s:
        audit.append(s, ACTOR, "repair.failed", ctx.full_name,
                     {"job_id": job_id, "error": str(exc)[:300]})
    outcome.status, outcome.reasons = "failed", [str(exc)]
    announce(settings, db, job_id, "failed", str(exc))
    return outcome


REPAIR_ERRORS = (RepairError, PolicyViolation, GitHubError, CloneError, SandboxError, EditError,
                 RoutingFailure, StructuredOutputError)


async def repair_finding(settings: Settings, db: Database, finding_id: int, *,
                         router: AIRouter, writer: GitHubWriter | None = None,
                         reader: GitHubClient | None = None,
                         sandbox: DockerSandbox | None = None,
                         max_attempts: int = 2) -> RepairOutcome:
    """The whole repair in one call (CLI, fixture E2E, `repair` jobs). The agent workflow runs
    the same steps as separate developer / tester / security / reviewer / devops tasks."""
    ctx, job_id = start_repair(db, finding_id)
    job_dir = settings.workspace_dir / "jobs" / f"job-{job_id}"
    outcome = RepairOutcome(job_id, "failed")
    try:
        clone_path = await checked_clone(settings, ctx)
        feedback: str | None = None
        patch: PatchResult | None = None
        evidence: dict[str, Any] = {}
        for attempt in range(1, max_attempts + 1):
            try:
                patch, proposal = await develop_patch(
                    settings, db, ctx, job_id, router=router, clone_path=clone_path,
                    job_dir=job_dir, attempt=attempt, feedback=feedback)
            except EditError as exc:
                feedback, patch = f"the edits could not be applied: {exc}", None
                continue
            if block_critical(db, finding_id, job_id, patch, proposal, outcome):
                return outcome
            passed, evidence, problems = await asyncio.to_thread(
                verify_patch, settings, ctx, job_dir, sandbox)
            if passed:
                break
            feedback, patch = problems, None
        if patch is None:
            return give_up(db, job_id, finding_id, evidence, feedback, outcome,
                           settings=settings)
        risk = record_proposal(db, job_id, evidence)
        return await route_proposal(
            settings, db, ctx, finding_id, job_id, outcome, risk=risk,
            files=len(patch.changes), lines=sum(c.added + c.removed for c in patch.changes),
            writer=writer, reader=reader)
    except REPAIR_ERRORS as exc:
        return record_failure(db, ctx, finding_id, job_id, exc, outcome, settings=settings)
    finally:
        if job_dir.exists():
            await asyncio.to_thread(shutil.rmtree, job_dir, True)


def _ask(db: Database, settings: Settings, full_name: str, req: ApprovalRequest) -> int:
    """Record an approval request and alert the owner once per request."""
    approval_id, created = approvals.request(db, req, ACTOR)
    if created:
        notify(db, settings, Event(
            Category.APPROVAL_REQUIRED, Severity.WARNING, f"Approval needed: {req.title}"[:160],
            f"Approval #{approval_id} ({req.kind}, risk {req.risk_tier or 'unknown'}) for "
            f"{full_name}. Review it on the Autonomy page or with "
            f"`nexus approvals show {approval_id}`.", source="autonomy",
            repository=full_name, dedupe_key=f"approval:{approval_id}",
            dedupe_minutes=60 * 24 * 30))
    return approval_id


def _job_context(db: Database, job_id: int) -> tuple[RepairJob, Repository, ScanFinding | None]:
    with db.session() as s:
        job = s.get(RepairJob, job_id)
        if job is None:
            raise RepairError(f"repair job {job_id} does not exist")
        repo = s.get(Repository, job.repository_id)
        if repo is None or not repo.default_branch:
            raise RepairError("repository missing")
        finding = s.get(ScanFinding, job.finding_id) if job.finding_id else None
        for row in (job, repo, finding):
            if row is not None:
                s.expunge(row)
        return job, repo, finding


async def publish(settings: Settings, db: Database, job_id: int, *, writer: GitHubWriter,
                  reader: GitHubClient) -> RepairOutcome:
    """Turn a verified proposal into a branch + pull request, then apply the merge policy.

    Runs right after verification when the policy allows it, or later for an approved proposal.
    The patch published is exactly the stored, verified one (pinned by its diff hash); if the
    default branch moved since verification, nothing is written and the repair must be redone.
    """
    job, repo, finding = _job_context(db, job_id)
    if job.status not in ("proposed", "awaiting_approval") or not job.patch \
            or not job.diff_hash or not job.base_sha:
        raise RepairError(f"repair job {job_id} has no verified proposal to publish "
                          f"(status {job.status})")
    policy = WritePolicy(settings, db)
    full, base = repo.full_name, repo.default_branch or "main"
    outcome = RepairOutcome(job_id, job.status, job.risk_tier)
    rule = finding.rule if finding else "finding"
    tool = finding.tool if finding else "nexus"
    path = finding.path if finding else None
    branch: str | None = None
    try:
        policy.check_repo(full)
        policy.check_operation("open_pr", full, job.diff_hash)
        remote_head = await writer.ref_sha(full, base)
        if remote_head != job.base_sha:
            raise RepairError("default branch moved since the patch was verified; "
                              "rescan and repair again (stale base)")
        await check_patch_integrity(reader, full, job)
        fingerprint = finding.fingerprint if finding else "00000000"
        name = f"nexus/fix/{_slug(rule)}-{fingerprint[:8]}-{job_id}"
        left = await writer.ref_sha(full, name)
        branch = name
        if left is not None:
            # An earlier publish of this same job was cut off (worker stopped, crash) after
            # creating its branch. Never adopt it (its content is unknown): start it over.
            await writer.delete_branch(full, name, base)
            with db.session() as s:
                audit.append(s, ACTOR, "repair.resumed", full,
                             {"job_id": job_id, "branch": name, "stale_head": left})
        await writer.create_branch(full, branch, job.base_sha, base, pin=job.diff_hash)
        commit = await writer.commit_files(
            full, branch, base, job.base_sha, dict(job.patch),
            f"fix({tool}): {rule} in {path or 'repository'}\n\n{job.explanation or ''}"
            f"\n\nNEXUS repair job {job_id}")
        risk = RiskAssessment(job.risk_tier or "critical", list(job.risk_reasons or []))
        ctx_finding = FindingContext(tool, rule, finding.severity if finding else "info",
                                     finding.message if finding else "", path,
                                     finding.line if finding else None)
        body = pr_body_from_job(ctx_finding, job, risk)
        pr = await writer.open_pull_request(
            full, branch, base, f"fix: {rule} in {path or full} (NEXUS)", body,
            pin=job.diff_hash)
        _update(db, job_id, status="pr_opened", branch=branch, head_sha=commit.sha,
                pr_number=int(pr["number"]), pr_url=str(pr["html_url"]))
        outcome.status, outcome.pr_url = "pr_opened", str(pr["html_url"])
        with db.session() as s:
            audit.append(s, ACTOR, "repair.pr_opened", full,
                         {"job_id": job_id, "pr": pr["number"], "risk": risk.tier})
        announce(settings, db, job_id, "pr_opened")
    except RateLimitExhausted as exc:
        return await _rate_limited(db, writer, job, full, base, branch, exc, outcome)
    except (RepairError, PolicyViolation, GitHubError) as exc:
        log.warning("publishing repair job %s failed: %s", job_id, exc)
        status = "failed"
        keep = policy.autonomy.effective(full).rollback == "keep_branch"
        if branch and not keep:
            try:
                await writer.delete_branch(full, branch, base)
                status = "rolled_back"
            except (GitHubError, PolicyViolation) as cleanup:
                log.error("rollback of %s failed: %s", branch, cleanup)
        _update(db, job_id, status=status, error=str(exc)[:2000])
        if job.finding_id:
            _set_finding(db, job.finding_id, "open")
        with db.session() as s:
            audit.append(s, ACTOR, f"repair.{status}", full,
                         {"job_id": job_id, "error": str(exc)[:300], "branch_kept": keep})
        outcome.status, outcome.reasons = status, [str(exc)]
        announce(settings, db, job_id, status, str(exc))
        return outcome
    merged = await try_merge(settings, db, job_id, writer=writer, reader=reader)
    outcome.status, outcome.merge_sha, outcome.reasons = (
        merged.status, merged.merge_sha, merged.reasons)
    return outcome


async def _base_text(reader: GitHubClient, full: str, path: str, sha: str) -> str:
    data = await reader.get_json(f"/repos/{full}/contents/{quote(path)}", {"ref": sha},
                                 allow=(404,))
    if data is None:
        return ""  # created by the patch
    if not isinstance(data, dict) or data.get("encoding") != "base64":
        raise RepairError(f"cannot read {path} at the verified base to check the patch")
    return normalise(base64.b64decode(str(data.get("content", ""))).decode("utf-8"))


async def check_patch_integrity(reader: GitHubClient, full: str, job: RepairJob) -> None:
    """What is committed must be exactly the diff that was verified and approved: the stored
    diff must match its hash (the approval's pin), and the stored file contents must produce
    that same diff against the base commit. Raises RepairError before anything is written."""
    diff, patch = job.diff or "", dict(job.patch or {})
    if digest(diff) != job.diff_hash:
        raise RepairError("the stored diff no longer matches the hash that was verified and "
                          "approved; nothing was written")
    if any(not isinstance(v, str) for v in patch.values()):
        raise RepairError("the stored patch has entries that are not file contents")
    originals = {path: await _base_text(reader, full, path, str(job.base_sha))
                 for path in patch}
    if render_diff(originals, patch) != diff:
        raise RepairError("the stored patch differs from the diff that was verified and "
                          "approved; nothing was written")


async def _rate_limited(db: Database, writer: GitHubWriter, job: RepairJob, full: str,
                        base: str, branch: str | None, exc: RateLimitExhausted,
                        outcome: RepairOutcome) -> RepairOutcome:
    """A rate limit is not a failed repair. Remove a half-made branch if GitHub lets us (a later
    publish cleans it up otherwise) and keep the job as it was, so an approval is not used up
    and the next cycle publishes it again. A proposal published without an approval goes back
    to being a local proposal and its finding reopens."""
    log.warning("publishing repair job %s hit the GitHub rate limit: %s", job.id, exc)
    if branch:
        try:
            await writer.delete_branch(full, branch, base)
        except (GitHubError, PolicyViolation) as cleanup:
            log.info("branch %s left for the next attempt: %s", branch, cleanup)
    if job.status == "proposed" and job.finding_id:
        _set_finding(db, job.finding_id, "open")
    with db.session() as s:
        audit.append(s, ACTOR, "repair.rate_limited", full,
                     {"job_id": job.id, "status_kept": job.status, "error": str(exc)[:300]})
    outcome.status = "rate_limited"
    outcome.reasons = [f"{exc}; nothing was used up, retried by the next cycle"]
    return outcome


def recover_interrupted_repairs(db: Database, *, older_than: timedelta = timedelta(hours=6),
                                now: datetime | None = None) -> int:
    """Repairs still `generating`/`verifying` long after their last update were cut off (the
    process that ran them stopped). Mark them failed and reopen their findings, so a finding is
    never stuck in `fixing`. Jobs of a repository with a repair goal still in progress are left
    to that goal: the agents resume their own work from checkpoints."""
    from nexus.db.models import AgentGoal

    cutoff = (now or datetime.now(UTC)) - older_than
    fixed = 0
    with db.session() as s:
        busy = {t.lower() for t in s.scalars(select(AgentGoal.target).where(
            AgentGoal.kind == "repair", AgentGoal.status.in_(("planned", "running")))) if t}
        rows = s.execute(select(RepairJob, Repository.full_name).join(
            Repository, Repository.id == RepairJob.repository_id).where(
            RepairJob.status.in_(("generating", "verifying")))).all()
        for job, name in rows:
            updated = job.updated_at if job.updated_at.tzinfo else \
                job.updated_at.replace(tzinfo=UTC)
            if name.lower() in busy or updated > cutoff:
                continue
            job.status, job.error = "failed", "interrupted: the process running it stopped"
            if job.finding_id:
                finding = s.get(ScanFinding, job.finding_id)
                if finding is not None and finding.status == "fixing":
                    finding.status = "open"
            audit.append(s, ACTOR, "repair.interrupted", name,
                         {"job_id": job.id, "was": "generating/verifying"})
            fixed += 1
    return fixed


def _diff_files(diff: str) -> dict[str, tuple[int, int]]:
    files: dict[str, tuple[int, int]] = {}
    current: str | None = None
    for line in diff.splitlines():
        if line.startswith("+++ b/"):
            current = line[6:]
            files.setdefault(current, (0, 0))
        elif current and line.startswith("+") and not line.startswith("+++"):
            a, r = files[current]
            files[current] = (a + 1, r)
        elif current and line.startswith("-") and not line.startswith("---"):
            a, r = files[current]
            files[current] = (a, r + 1)
    return files


async def try_merge(settings: Settings, db: Database, job_id: int, *, writer: GitHubWriter,
                    reader: GitHubClient) -> RepairOutcome:
    """Apply the merge policy to a PR NEXUS opened.

    allow    -> evaluate the merge gate; merge if every condition holds.
    approval -> ask a person once (pinned to the PR head SHA); merge through the gate once an
                approval for exactly that SHA exists.
    deny     -> leave the PR for people to review.
    """
    with db.session() as s:
        job = s.get(RepairJob, job_id)
        if job is None or job.status != "pr_opened" or not job.pr_number or not job.head_sha \
                or not job.branch:
            raise RepairError(f"job {job_id} has no open PR")
        repo = s.get(Repository, job.repository_id)
        if repo is None or not repo.default_branch:
            raise RepairError("repository missing")
        files = _diff_files(job.diff or "")
        full, risk_tier = repo.full_name, job.risk_tier or "critical"
        gi_parts = (repo.full_name, repo.default_branch, job.pr_number, job.branch,
                    job.head_sha, risk_tier, bool((job.verification or {}).get("passed")))
        finding_id, pr_url, prev_gate = job.finding_id, job.pr_url, dict(job.gate or {})
    policy = WritePolicy(settings, db)
    decision = policy.autonomy.decide_merge(full, risk_tier)
    outcome = RepairOutcome(job_id, "pr_opened", risk_tier, pr_url=pr_url)
    if decision.permission == "deny":
        outcome.reasons = ["left for people to review: " + "; ".join(decision.reasons[-2:])]
        return outcome
    head_sha = gi_parts[4]
    if decision.permission == "approval" and \
            policy.autonomy.approved("merge", full, head_sha) is None:
        latest = approvals.find(db, "merge", full, head_sha)
        if latest is not None and latest["status"] in ("rejected", "failed"):
            outcome.reasons = [f"merge {latest['status']} (approval #{latest['id']}); "
                               "the PR is left open for people"]
            return outcome
        approval_id = _ask(db, settings, full, ApprovalRequest(
            kind="merge", repository=full, pin=head_sha, subject_id=job_id,
            risk_tier=risk_tier, title=f"Merge NEXUS PR #{gi_parts[2]} in {full}",
            details={"pr_url": pr_url, "why": decision.reasons, "files": len(files)}))
        outcome.reasons = [f"waiting for merge approval #{approval_id}"]
        return outcome
    gi = GateInput(*gi_parts, files, await writer.login())
    gate = await evaluate(reader, policy, gi)
    _update(db, job_id, gate=gate.to_dict())
    outcome.reasons = gate.reasons
    if not gate.allowed:
        if not gate.pending and prev_gate.get("reasons") != gate.reasons:
            await writer.comment(gi.full_name, gi.pr_number,
                                 "NEXUS merge gate: not merging.\n\n" +
                                 "\n".join(f"- {r}" for r in gate.reasons))
        return outcome
    merge_sha = await writer.merge_pull_request(
        gi.full_name, gi.pr_number, gi.head_sha, f"fix: NEXUS repair job {job_id}")
    await writer.delete_branch(gi.full_name, gi.branch, gi.default_branch)
    _update(db, job_id, status="merged", merge_sha=merge_sha)
    if finding_id:
        _set_finding(db, finding_id, "fixed")
    with db.session() as s:
        audit.append(s, ACTOR, "repair.merged", gi.full_name,
                     {"job_id": job_id, "pr": gi.pr_number, "merge_sha": merge_sha,
                      "approved": decision.permission == "approval"})
    outcome.status, outcome.merge_sha = "merged", merge_sha
    announce(settings, db, job_id, "merged")
    return outcome
