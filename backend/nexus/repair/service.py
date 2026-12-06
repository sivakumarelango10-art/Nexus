"""Repair orchestration: finding → AI patch → sandbox verification → PR → merge gate → rollback."""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy import select

from nexus import audit
from nexus.ai.models import RoutingFailure
from nexus.ai.router import AIRouter
from nexus.ai.structured import StructuredOutputError
from nexus.config import Settings
from nexus.core.policy import PolicyViolation, WritePolicy, classify_changes
from nexus.db.models import RepairJob, Repository, RepositoryScan, ScanFinding
from nexus.db.session import Database
from nexus.execution.sandbox import DockerSandbox, SandboxError
from nexus.github.client import GitHubClient, GitHubError
from nexus.github.writer import GitHubWriter
from nexus.intelligence.scan_service import analyze_tree
from nexus.repair.edits import EditError, PatchResult, apply_edits
from nexus.repair.generator import FindingContext, propose_fix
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


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:30] or "fix"


def _update(db: Database, job_id: int, **values: Any) -> None:
    with db.session() as s:
        job = s.get(RepairJob, job_id)
        if job is None:
            raise RepairError("repair job vanished")
        for key, value in values.items():
            setattr(job, key, value)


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
            float((scan.summary or {}).get("coverage", 1.0)), list(dict.fromkeys(related)))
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


def _verify(settings: Settings, ctx: _Context, root: Path,
            sandbox: DockerSandbox | None) -> tuple[bool, dict[str, Any], str]:
    analysis = analyze_tree(settings, root, deep=False, sandbox=sandbox)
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


def pr_body(ctx: _Context, explanation: str, patch: PatchResult, risk: Any,
            evidence: dict[str, Any], model: str) -> str:
    steps = "\n".join(f"- `{st.get('name')}` exit={st.get('exit_code', '-')}"
                      f"{' skipped' if st.get('skipped') else ''}" for st in evidence["steps"])
    f = ctx.finding
    return (
        f"### Problem\n`{f.tool}` **{f.rule}** ({f.severity}) at `{f.path or '-'}:{f.line or '-'}`"
        f"\n\n> {f.message[:500]}\n\n### Fix\n{explanation}\n\n"
        f"### Risk: `{risk.tier}`\n" + "\n".join(f"- {r}" for r in risk.reasons) +
        f"\n\n### Verification (Docker sandbox, network-isolated)\n"
        f"- original finding gone: **{evidence['target_fixed']}**\n"
        f"- new confirmed/probable findings: **{len(evidence['introduced'])}**\n"
        f"- coverage: {evidence['coverage']} (baseline {evidence['baseline_coverage']})\n"
        f"{steps}\n\n### Diff\n```diff\n{patch.diff[:20_000]}\n```\n\n"
        f"---\nOpened by NEXUS AI (model `{model}`). Only low-risk, sandbox-verified changes are "
        "merged automatically, pinned to the verified commit SHA."
    )


async def repair_finding(settings: Settings, db: Database, finding_id: int, *,
                         router: AIRouter, writer: GitHubWriter | None = None,
                         reader: GitHubClient | None = None,
                         sandbox: DockerSandbox | None = None,
                         max_attempts: int = 2) -> RepairOutcome:
    ctx, job_id = _load(db, finding_id)
    policy = WritePolicy(settings, db)
    job_dir = settings.workspace_dir / "jobs" / f"job-{job_id}"
    outcome = RepairOutcome(job_id, "failed")
    branch: str | None = None
    try:
        clone = await asyncio.to_thread(ensure_clone, settings.workspace_dir, ctx.full_name,
                                        ctx.default_branch, ctx.size_kb,
                                        settings.max_repo_size_mb)
        if clone.head_sha != ctx.scan_head:
            raise RepairError("repository moved since the scan; rescan before repairing")

        feedback: str | None = None
        patch: PatchResult | None = None
        evidence: dict[str, Any] = {}
        proposal = None
        for attempt in range(1, max_attempts + 1):
            policy.check_stop()
            _update(db, job_id, status="generating", attempts=attempt)
            await asyncio.to_thread(_fresh_copy, clone.path, job_dir)
            proposal = await propose_fix(router, job_dir, ctx.finding, ctx.full_name,
                                         ctx.private, ctx.related, feedback)
            try:
                patch = apply_edits(job_dir, proposal.edits)
            except EditError as exc:
                feedback, patch = f"the edits could not be applied: {exc}", None
                continue
            risk = classify_changes(patch.changes)
            if risk.tier in ("high", "critical"):
                _update(db, job_id, status="blocked", risk_tier=risk.tier,
                        risk_reasons=risk.reasons, diff=patch.diff, diff_hash=patch.diff_hash,
                        provider=proposal.provider, model=proposal.model,
                        explanation=proposal.explanation)
                outcome.status, outcome.risk_tier = "blocked", risk.tier
                outcome.reasons = ["needs human review: " + "; ".join(risk.reasons)]
                _set_finding(db, finding_id, "open")
                return outcome
            _update(db, job_id, status="verifying")
            passed, evidence, problems = await asyncio.to_thread(
                _verify, settings, ctx, job_dir, sandbox)
            if passed:
                break
            feedback, patch = problems, None
        if patch is None or proposal is None:
            _update(db, job_id, status="failed", verification=evidence,
                    error=feedback or "no valid patch")
            _set_finding(db, finding_id, "open")
            outcome.reasons = [feedback or "no valid patch"]
            return outcome

        risk = classify_changes(patch.changes)
        _update(db, job_id, status="proposed", risk_tier=risk.tier, risk_reasons=risk.reasons,
                diff=patch.diff, diff_hash=patch.diff_hash, verification=evidence,
                provider=proposal.provider, model=proposal.model,
                explanation=proposal.explanation)
        outcome.status, outcome.risk_tier = "proposed", risk.tier

        try:
            policy.check_repo(ctx.full_name)
        except PolicyViolation as exc:
            outcome.reasons = [f"verified patch kept as a local proposal: {exc}"]
            _set_finding(db, finding_id, "open")
            return outcome
        if writer is None or reader is None:
            outcome.reasons = ["dry run: no GitHub writer configured"]
            _set_finding(db, finding_id, "open")
            return outcome

        remote_head = await writer.ref_sha(ctx.full_name, ctx.default_branch)
        if remote_head != ctx.scan_head:
            raise RepairError("default branch moved during repair; aborting (stale base)")
        branch = f"nexus/fix/{_slug(ctx.finding.rule)}-{ctx.fingerprint[:8]}-{job_id}"
        await writer.create_branch(ctx.full_name, branch, ctx.scan_head, ctx.default_branch)
        commit = await writer.commit_files(
            ctx.full_name, branch, ctx.default_branch, ctx.scan_head,
            dict(patch.contents),
            f"fix({ctx.finding.tool}): {ctx.finding.rule} in {ctx.finding.path or 'repository'}"
            f"\n\n{proposal.explanation}\n\nNEXUS repair job {job_id}")
        pr = await writer.open_pull_request(
            ctx.full_name, branch, ctx.default_branch,
            f"fix: {ctx.finding.rule} in {ctx.finding.path or ctx.full_name} (NEXUS)",
            pr_body(ctx, proposal.explanation, patch, risk, evidence, proposal.model))
        _update(db, job_id, status="pr_opened", branch=branch, head_sha=commit.sha,
                pr_number=int(pr["number"]), pr_url=str(pr["html_url"]))
        outcome.status, outcome.pr_url = "pr_opened", str(pr["html_url"])
        with db.session() as s:
            audit.append(s, ACTOR, "repair.pr_opened", ctx.full_name,
                         {"job_id": job_id, "pr": pr["number"], "risk": risk.tier})
        if risk.auto_mergeable and settings.auto_merge:
            merged = await try_merge(settings, db, job_id, writer=writer, reader=reader)
            outcome.status, outcome.merge_sha = merged.status, merged.merge_sha
            outcome.reasons = merged.reasons
        else:
            outcome.reasons = [f"risk {risk.tier}: waiting for human review"]
        return outcome
    except (RepairError, PolicyViolation, GitHubError, CloneError, SandboxError, EditError,
            RoutingFailure, StructuredOutputError) as exc:
        log.warning("repair job %s failed: %s", job_id, exc)
        status = "failed"
        if branch and writer is not None:
            try:
                await writer.delete_branch(ctx.full_name, branch, ctx.default_branch)
                status = "rolled_back"
            except (GitHubError, PolicyViolation) as cleanup:
                log.error("rollback of %s failed: %s", branch, cleanup)
        _update(db, job_id, status=status, error=str(exc)[:2000])
        _set_finding(db, finding_id, "open")
        with db.session() as s:
            audit.append(s, ACTOR, f"repair.{status}", ctx.full_name,
                         {"job_id": job_id, "error": str(exc)[:300]})
        outcome.status, outcome.reasons = status, [str(exc)]
        return outcome
    finally:
        if job_dir.exists():
            await asyncio.to_thread(shutil.rmtree, job_dir, True)


async def try_merge(settings: Settings, db: Database, job_id: int, *, writer: GitHubWriter,
                    reader: GitHubClient) -> RepairOutcome:
    """Evaluate the merge gate for a PR NEXUS opened; merge if every condition holds."""
    with db.session() as s:
        job = s.get(RepairJob, job_id)
        if job is None or job.status != "pr_opened" or not job.pr_number or not job.head_sha \
                or not job.branch:
            raise RepairError(f"job {job_id} has no open PR")
        repo = s.get(Repository, job.repository_id)
        if repo is None or not repo.default_branch:
            raise RepairError("repository missing")
        files: dict[str, tuple[int, int]] = {}
        for line in (job.diff or "").splitlines():
            if line.startswith("+++ b/"):
                files[line[6:]] = (0, 0)
        current: str | None = None
        for line in (job.diff or "").splitlines():
            if line.startswith("+++ b/"):
                current = line[6:]
            elif current and line.startswith("+") and not line.startswith("+++"):
                a, r = files[current]
                files[current] = (a + 1, r)
            elif current and line.startswith("-") and not line.startswith("---"):
                a, r = files[current]
                files[current] = (a, r + 1)
        gi = GateInput(repo.full_name, repo.default_branch, job.pr_number, job.branch,
                       job.head_sha, job.risk_tier or "critical",
                       bool((job.verification or {}).get("passed")), files,
                       await writer.login())
        finding_id = job.finding_id
    policy = WritePolicy(settings, db)
    decision = await evaluate(reader, policy, gi)
    _update(db, job_id, gate=decision.to_dict())
    outcome = RepairOutcome(job_id, "pr_opened", gi.risk_tier, reasons=decision.reasons)
    if not decision.allowed:
        if not decision.pending:
            await writer.comment(gi.full_name, gi.pr_number,
                                 "NEXUS merge gate: not merging automatically.\n\n" +
                                 "\n".join(f"- {r}" for r in decision.reasons))
        return outcome
    merge_sha = await writer.merge_pull_request(
        gi.full_name, gi.pr_number, gi.head_sha, f"fix: NEXUS repair job {job_id}")
    await writer.delete_branch(gi.full_name, gi.branch, gi.default_branch)
    _update(db, job_id, status="merged", merge_sha=merge_sha)
    if finding_id:
        _set_finding(db, finding_id, "fixed")
    with db.session() as s:
        audit.append(s, ACTOR, "repair.merged", gi.full_name,
                     {"job_id": job_id, "pr": gi.pr_number, "merge_sha": merge_sha})
    outcome.status, outcome.merge_sha = "merged", merge_sha
    return outcome
