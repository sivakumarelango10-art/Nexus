"""Repair orchestration: finding → AI patch → sandbox verification → PR → merge gate → rollback."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import re
import shutil
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from sqlalchemy import func, select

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
from nexus.core.policy.write_policy import BRANCH_NAMESPACES
from nexus.db.models import (
    AgentMessage,
    Approval,
    OperationIntent,
    ProjectIdea,
    RepairJob,
    Repository,
    RepositoryScan,
    ScanFinding,
)
from nexus.db.session import Database
from nexus.execution.sandbox import DockerSandbox, SandboxError
from nexus.github.client import GitHubClient, GitHubError, RateLimitExhausted
from nexus.github.protection import verify_live_protection
from nexus.github.writer import GitHubWriter
from nexus.intelligence.scan_service import analyze_tree
from nexus.notify import Category, Event, Severity, notify
from nexus.orchestrator import conditions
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
from nexus.repair.verification import (
    build_verification_evidence,
    validate_verification_evidence,
)
from nexus.workspace.clones import CloneError, ensure_clone
from nexus.workspace.clones import git as run_git

if TYPE_CHECKING:
    from nexus.repair.improvements import ImprovementCandidate

log = logging.getLogger(__name__)
ACTOR = "repair"
FIXABLE = ("confirmed", "probable")
_COPY_IGNORE = shutil.ignore_patterns(".git", "node_modules", ".nexus", ".venv", "venv",
                                      "__pycache__", ".next", "dist", "build")


class RepairError(RuntimeError):
    pass


HELD_NOTE = "waiting for the internet: "  # start of RepairJob.error while its push is held


@dataclass
class RepairOutcome:
    job_id: int
    status: str
    risk_tier: str | None = None
    pr_url: str | None = None
    merge_sha: str | None = None
    branch: str | None = None
    head_sha: str | None = None
    operation_id: str | None = None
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
    job_kind: str = "defect"
    improvement: dict[str, Any] | None = None
    allowed_paths: tuple[str, ...] = ()
    baseline_collected_tests: tuple[str, ...] | None = None


def _extract_collected_from_steps(
    steps: Iterable[dict[str, Any]],
    profile: dict[str, Any] | None = None,
    *,
    allow_empty_no_tests: bool = True,
) -> list[str] | None:
    """Return collected pytest node IDs from step logs, or ``None`` if unavailable."""
    step_list = list(steps)
    pytest_steps = [st for st in step_list if str(st.get("name") or "").startswith("pytest:")]
    if not pytest_steps:
        if allow_empty_no_tests:
            py_list = (profile or {}).get("python") or []
            if (
                isinstance(py_list, list)
                and py_list
                and all(isinstance(p, dict) and not p.get("has_tests") for p in py_list)
            ):
                return []
        return None
    collected: list[str] = []
    for st in pytest_steps:
        if (
            st.get("skipped")
            or st.get("timed_out")
            or st.get("cancelled")
            or st.get("output_valid", True) is False
        ):
            return None
        code = st.get("exit_code")
        if code == 5:
            continue
        if code != 0:
            return None
        col = st.get("collected_tests")
        if not isinstance(col, list):
            return None
        collected.extend(str(x) for x in col)
    return list(dict.fromkeys(collected))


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


def _set_finding(db: Database, finding_id: int | None, status: str) -> None:
    if finding_id is None:
        return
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
        base_col = _extract_collected_from_steps(
            list(scan.steps or []),
            scan.profile if isinstance(scan.profile, dict) else None,
            allow_empty_no_tests=True,
        )
        ctx = _Context(
            repo.full_name, repo.id, repo.default_branch, repo.is_private, repo.size_kb,
            FindingContext(f.tool, f.rule, f.severity, f.message, f.path, f.line),
            f.fingerprint, scan.head_sha, baseline,
            float((scan.summary or {}).get("coverage", 1.0)), list(dict.fromkeys(related)),
            f.category,
            baseline_collected_tests=tuple(base_col) if base_col is not None else None)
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
            diff_hash: str = "",
            changed_paths: Iterable[str] | None = None,
            baseline_root: Path | None = None,
            cancel_event: Any = None,
            should_cancel: Any = None) -> tuple[bool, dict[str, Any], str]:
    from nexus.repair.test_validation import (
        compare_collected_test_ids,
        is_python_test_path,
    )

    kw: dict[str, Any] = {}
    if cancel_event is not None and _accepts_kw(analyze_tree, "cancel_event"):
        kw["cancel_event"] = cancel_event
    if should_cancel is not None and _accepts_kw(analyze_tree, "should_cancel"):
        kw["should_cancel"] = should_cancel
    analysis = analyze_tree(settings, root, deep=True, sandbox=sandbox, **kw)
    after = {f.fingerprint for f in analysis.findings if f.confidence in FIXABLE}
    introduced = sorted(after - ctx.baseline)
    also_fixed = sorted(ctx.baseline - after - {ctx.fingerprint})
    target_gone = ctx.fingerprint not in after

    changed_list = [str(p) for p in changed_paths] if changed_paths is not None else None
    py_test_changed = bool(changed_list and any(is_python_test_path(p) for p in changed_list))
    pytest_collection: dict[str, Any] | None = None
    col_reasons: list[str] = []
    if py_test_changed:
        candidate_ids = _extract_collected_from_steps(
            analysis.steps, analysis.profile, allow_empty_no_tests=False
        )
        baseline_ids: list[str] | None = (
            list(ctx.baseline_collected_tests)
            if ctx.baseline_collected_tests is not None
            else None
        )
        if baseline_ids is None and baseline_root is not None and baseline_root.is_dir():
            base_analysis = analyze_tree(settings, baseline_root, deep=True, sandbox=sandbox, **kw)
            baseline_ids = _extract_collected_from_steps(
                base_analysis.steps, base_analysis.profile, allow_empty_no_tests=True
            )
        col_ok, col_reasons, pytest_collection = compare_collected_test_ids(
            baseline_ids,
            candidate_ids,
            require_new_tests=(ctx.job_kind == "improvement" and ctx.category == "tests"),
        )
        if not col_ok:
            log.info("pytest collection comparison failed for %s: %s",
                     ctx.full_name, "; ".join(col_reasons[:3]))

    # Track test failures separately from pre-existing baseline failures.
    test_after = {
        f.fingerprint: f for f in analysis.findings
        if f.confidence in FIXABLE and f.category == "test"
    }
    test_after_fps = set(test_after)
    new_test_fps = sorted(test_after_fps - ctx.baseline)
    preexisting_test_fps = sorted(test_after_fps & ctx.baseline)

    passed, evidence, problems = build_verification_evidence(
        profile=analysis.profile,
        steps=analysis.steps,
        base_sha=ctx.scan_head,
        diff_hash=diff_hash,
        target_fixed=target_gone,
        introduced=introduced,
        also_fixed=also_fixed,
        coverage=analysis.coverage,
        baseline_coverage=ctx.baseline_coverage,
        secret_scan_meta=getattr(analysis, "secret_scan_meta", None),
        changed_paths=changed_list,
        pytest_collection=pytest_collection,
    )
    if test_after_fps or preexisting_test_fps:
        evidence["test_comparison"] = {
            "new_failures": [
                f"{test_after[fp].tool} {test_after[fp].path or '-'}: "
                f"{test_after[fp].message[:450]}"
                for fp in new_test_fps[:8]
            ],
            "preexisting_failures": [
                f"{test_after[fp].tool} {test_after[fp].path or '-'}: "
                f"{test_after[fp].message[:200]}"
                for fp in preexisting_test_fps[:8]
            ],
        }
    if col_reasons:
        passed = False
        problems = [*problems, *[r for r in col_reasons if r not in problems]]
    if introduced:
        msgs = [f"{f.tool} {f.rule} {f.path}:{f.line} {f.message[:450]}"
                for f in analysis.findings if f.fingerprint in introduced][:8]
        problems = [*problems, "new problems introduced: " + "; ".join(msgs)]
    if preexisting_test_fps:
        problems = [
            *problems,
            f"pre-existing test failure(s) unchanged from baseline: {len(preexisting_test_fps)}",
        ]
    return passed, evidence, "; ".join(dict.fromkeys(problems))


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
    out: dict[str, Any] = {
        "full_name": ctx.full_name, "repo_id": ctx.repo_id,
        "default_branch": ctx.default_branch, "private": ctx.private,
        "size_kb": ctx.size_kb,
        "finding": {"tool": f.tool, "rule": f.rule, "severity": f.severity,
                    "message": f.message, "path": f.path, "line": f.line},
        "fingerprint": ctx.fingerprint, "scan_head": ctx.scan_head,
        "baseline": sorted(ctx.baseline), "baseline_coverage": ctx.baseline_coverage,
        "related": list(ctx.related), "category": ctx.category,
        "job_kind": ctx.job_kind, "allowed_paths": list(ctx.allowed_paths),
    }
    if ctx.improvement is not None:
        out["improvement"] = dict(ctx.improvement)
    if ctx.baseline_collected_tests is not None:
        out["baseline_collected_tests"] = list(ctx.baseline_collected_tests)
    return out


def context_from_dict(data: dict[str, Any]) -> _Context:
    f = data["finding"]
    raw_col = data.get("baseline_collected_tests")
    return _Context(str(data["full_name"]), int(data["repo_id"]), str(data["default_branch"]),
                    bool(data["private"]), int(data["size_kb"]),
                    FindingContext(f["tool"], f["rule"], f["severity"], f["message"],
                                   f.get("path"), f.get("line")),
                    str(data["fingerprint"]), str(data["scan_head"]), set(data["baseline"]),
                    float(data["baseline_coverage"]), list(data["related"]),
                    str(data.get("category") or "lint"),
                    str(data.get("job_kind") or "defect"),
                    dict(data["improvement"]) if data.get("improvement") else None,
                    tuple(str(p) for p in (data.get("allowed_paths") or ())),
                    tuple(str(x) for x in raw_col) if isinstance(raw_col, list) else None)


def start_repair(db: Database, finding_id: int) -> tuple[_Context, int]:
    """Claim an open finding for repair: checks it is fixable and not already in flight,
    creates the repair job and marks the finding `fixing`."""
    return _load(db, finding_id)


async def _remote_open_nexus_refs(
    reader: GitHubClient | None, full_name: str
) -> tuple[list[str], list[str]]:
    """Best-effort list of open remote ``nexus/*`` branches and open PR head refs."""
    if reader is None:
        return [], []
    owner, name = full_name.split("/", 1)
    branches: list[str] = []
    pr_heads: list[str] = []
    try:
        br_data = await reader.get_json(
            f"/repos/{quote(owner)}/{quote(name)}/branches",
            params={"per_page": 100},
            allow=(404,),
        )
        if isinstance(br_data, list):
            branches = [
                str(b["name"])
                for b in br_data
                if isinstance(b, dict) and str(b.get("name") or "").startswith("nexus/")
            ]
    except Exception:  # noqa: BLE001 - best-effort remote duplicate check
        log.debug("remote branch duplicate check skipped for %s", full_name, exc_info=True)
    try:
        pr_data = await reader.get_json(
            f"/repos/{quote(owner)}/{quote(name)}/pulls",
            params={"state": "open", "per_page": 100},
            allow=(404,),
        )
        if isinstance(pr_data, list):
            pr_heads = [
                str((p.get("head") or {}).get("ref") or "")
                for p in pr_data
                if isinstance(p, dict)
                and str((p.get("head") or {}).get("ref") or "").startswith("nexus/")
            ]
    except Exception:  # noqa: BLE001 - best-effort remote duplicate check
        log.debug("remote PR duplicate check skipped for %s", full_name, exc_info=True)
    return branches, pr_heads


async def start_improvement_job(
    settings: Settings,
    db: Database,
    full_name: str,
    *,
    router: AIRouter,
    ignore_job_ids: Iterable[int] = (),
    reader: GitHubClient | None = None,
    choose: Callable[[Path], ImprovementCandidate] | None = None,
) -> tuple[_Context | None, int | None, str | None]:
    """Inspect a clean repository, justify at most one non-duplicate improvement, and open a job.

    Returns ``(ctx, job_id, None)`` when a scoped improvement is justified and recorded with its
    expected benefit, or ``(None, None, reason)`` when no worthwhile change should be made.
    With ``choose`` the change is already known (a crash NEXUS recorded in itself): it builds the
    candidate from the clean clone, and no model selects anything.
    """
    from nexus.repair.improvements import (
        release_stale_improvement_orphans,
        select_improvement,
    )

    WritePolicy(settings, db).check_operation("propose_patch", full_name)

    with db.session() as s:
        repo = s.scalars(select(Repository).where(Repository.full_name == full_name)).first()
        if repo is None or not repo.default_branch:
            return None, None, "repository missing or has no default branch"
        latest = s.scalars(
            select(RepositoryScan)
            .where(
                RepositoryScan.repository_id == repo.id,
                RepositoryScan.status.in_(("succeeded", "partial")),
            )
            .order_by(RepositoryScan.id.desc())
            .limit(1)
        ).first()
        if latest is None or not latest.head_sha:
            return None, None, "repository has no completed baseline scan; run a scan first"
        siblings = list(s.scalars(select(ScanFinding).where(ScanFinding.scan_id == latest.id)))
        baseline = {x.fingerprint for x in siblings if x.confidence in FIXABLE}
        baseline_cov = float((latest.summary or {}).get("coverage", 1.0))
        base_col = _extract_collected_from_steps(
            list(latest.steps or []),
            latest.profile if isinstance(latest.profile, dict) else None,
            allow_empty_no_tests=True,
        )
        repo_id = repo.id
        default_branch = repo.default_branch
        is_private = repo.is_private
        size_kb = repo.size_kb

    release_stale_improvement_orphans(
        db, repo_id, full_name, stale_minutes=settings.cycle_stale_minutes
    )

    clone = await asyncio.to_thread(
        ensure_clone,
        settings.workspace_dir,
        full_name,
        default_branch,
        size_kb,
        settings.max_repo_size_mb,
        auth_mode=settings.github_auth_mode,
    )
    if clone.head_sha != latest.head_sha:
        return None, None, "repository moved since the scan; rescan before selecting improvements"

    remote_branches, remote_pr_heads = await _remote_open_nexus_refs(reader, full_name)
    if choose is not None:
        candidate: ImprovementCandidate | None = choose(clone.path)
        decline_reason: str | None = None
    else:
        candidate, decline_reason = await select_improvement(
            settings,
            db,
            full_name=full_name,
            repo_id=repo_id,
            root=clone.path,
            head_sha=clone.head_sha,
            private=is_private,
            router=router,
            ignore_job_ids=tuple(ignore_job_ids),
            remote_open_branches=remote_branches,
            remote_open_pr_heads=remote_pr_heads,
        )
    if candidate is None:
        return None, None, decline_reason or "no worthwhile improvement identified"

    cand_dict = candidate.to_dict()
    with db.session() as s:
        job = RepairJob(
            repository_id=repo_id,
            finding_id=None,
            base_sha=clone.head_sha,
            job_kind="improvement",
            subject_key=candidate.subject_key,
            benefit=candidate.expected_benefit,
            explanation=candidate.expected_benefit,
            gate=cand_dict,
        )
        s.add(job)
        s.flush()
        audit.append(s, ACTOR, "improvement.selected", full_name, {
            "job_id": job.id,
            "subject_key": candidate.subject_key,
            "category": candidate.category,
            "target_path": candidate.target_path,
            "expected_benefit": candidate.expected_benefit[:300],
            "base_sha": clone.head_sha,
        })
        job_id = job.id

    ctx = _Context(
        full_name=full_name,
        repo_id=repo_id,
        default_branch=default_branch,
        private=is_private,
        size_kb=size_kb,
        finding=FindingContext(
            tool="improve",
            rule=candidate.title,
            severity="info",
            message=candidate.expected_benefit,
            path=candidate.target_path,
            line=None,
        ),
        fingerprint=candidate.subject_key,
        scan_head=clone.head_sha,
        baseline=baseline,
        baseline_coverage=baseline_cov,
        related=[p for p in candidate.scope_paths if p != candidate.target_path][:3],
        category=candidate.category,
        job_kind="improvement",
        improvement=cand_dict,
        allowed_paths=candidate.scope_paths,
        baseline_collected_tests=tuple(base_col) if base_col is not None else None,
    )
    return ctx, job_id, None


async def checked_clone(settings: Settings, ctx: _Context) -> Path:
    """The managed clone, at exactly the commit the finding was found on."""
    clone = await asyncio.to_thread(ensure_clone, settings.workspace_dir, ctx.full_name,
                                    ctx.default_branch, ctx.size_kb, settings.max_repo_size_mb,
                                    auth_mode=settings.github_auth_mode,
                                    online=lambda: conditions.internet_available(settings))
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
    from nexus.repair.test_validation import validate_python_test_patch

    py_ok, py_reasons = validate_python_test_patch(patch, require_new_tests=False)
    if not py_ok:
        raise EditError("; ".join(py_reasons[:4]))
    risk = classify_changes(patch.changes)
    _update(db, job_id, status="verifying", diff=patch.diff, diff_hash=patch.diff_hash,
            patch=dict(patch.contents), provider=proposal.provider, model=proposal.model,
            explanation=proposal.explanation, risk_tier=risk.tier, risk_reasons=risk.reasons,
            change_stats={"files": len(patch.changes),
                          "lines": sum(c.added + c.removed for c in patch.changes)})
    return patch, proposal


async def develop_improvement_patch(
    settings: Settings,
    db: Database,
    ctx: _Context,
    job_id: int,
    *,
    router: AIRouter,
    clone_path: Path,
    job_dir: Path,
    attempt: int,
    feedback: str | None,
    ignore_job_ids: Iterable[int] = (),
) -> tuple[PatchResult, Proposal]:
    """Developer step for improvements: edit only in isolated job_dir and reject trivial diffs."""
    from nexus.repair.improvements import (
        ImprovementCandidate,
        has_duplicate_patch,
        propose_improvement_edits,
        validate_meaningful_improvement_diff,
    )

    WritePolicy(settings, db).check_stop()
    _update(db, job_id, status="generating", attempts=attempt)
    await asyncio.to_thread(_fresh_copy, clone_path, job_dir)
    imp = dict(ctx.improvement or {})
    candidate = ImprovementCandidate(
        actionable=True,
        category=str(imp.get("category") or ctx.category),
        title=str(imp.get("title") or ctx.finding.rule),
        target_path=str(imp.get("target_path") or ctx.finding.path or ""),
        expected_benefit=str(imp.get("expected_benefit") or ctx.finding.message),
        scope_paths=tuple(imp.get("scope_paths") or ctx.allowed_paths or ()),
        rationale=str(imp.get("rationale") or ""),
        subject_key=str(imp.get("subject_key") or ctx.fingerprint),
    )
    edits, explanation, provider, model = await propose_improvement_edits(
        router, job_dir, candidate, ctx.full_name, ctx.private, feedback
    )
    patch = apply_edits(job_dir, edits)
    meaningful, reject_reasons = validate_meaningful_improvement_diff(patch, candidate)
    if not meaningful:
        raise EditError("; ".join(reject_reasons[:4]))
    dup_patch, dup_reason = has_duplicate_patch(
        db, ctx.repo_id, patch, ignore_job_ids=(job_id, *ignore_job_ids)
    )
    if dup_patch:
        raise EditError(dup_reason or "duplicate patch already exists in repository history")
    risk = classify_changes(patch.changes)
    combined_explanation = (
        f"{explanation} (Benefit: {candidate.expected_benefit})"
        if candidate.expected_benefit and candidate.expected_benefit not in explanation
        else explanation
    )[:500]
    _update(
        db,
        job_id,
        status="verifying",
        diff=patch.diff,
        diff_hash=patch.diff_hash,
        patch=dict(patch.contents),
        provider=provider,
        model=model,
        explanation=combined_explanation,
        risk_tier=risk.tier,
        risk_reasons=risk.reasons,
        change_stats={"files": len(patch.changes),
                      "lines": sum(c.added + c.removed for c in patch.changes)},
    )
    return patch, Proposal(edits, combined_explanation, provider, model)


def block_critical(db: Database, finding_id: int | None, job_id: int, patch: PatchResult,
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
                 diff_hash: str = "",
                 changed_paths: Iterable[str] | None = None,
                 baseline_root: Path | None = None,
                 cancel_event: Any = None,
                 should_cancel: Any = None) -> tuple[bool, dict[str, Any], str]:
    """Tester step: rescan the patched tree in the sandbox (see `_verify`)."""
    return _verify(settings, ctx, root, sandbox, diff_hash=diff_hash,
                   changed_paths=changed_paths, baseline_root=baseline_root,
                   cancel_event=cancel_event, should_cancel=should_cancel)


def give_up(db: Database, job_id: int, finding_id: int | None, evidence: dict[str, Any],
            feedback: str | None, outcome: RepairOutcome, *,
            settings: Settings | None = None,
            terminal_status: str = "failed") -> RepairOutcome:
    _update(db, job_id, status=terminal_status, verification=evidence,
            error=feedback or "no valid patch")
    _set_finding(db, finding_id, "open")
    outcome.status, outcome.reasons = terminal_status, [feedback or "no valid patch"]
    if terminal_status == "failed":
        announce(settings, db, job_id, "failed", feedback or "no valid patch")
    return outcome


def record_proposal(db: Database, job_id: int, evidence: dict[str, Any]) -> RiskAssessment:
    """Validate structured VerificationEvidence v2 and record `proposed` + audit proof."""
    with db.session() as s:
        job = s.get(RepairJob, job_id)
        if (
            job is None or not job.diff or not job.risk_tier
            or not job.diff_hash or not job.base_sha
        ):
            raise RepairError(f"repair job {job_id} has no stored patch")
        repo = s.get(Repository, job.repository_id)
        if repo is None:
            raise RepairError("repository missing")
        valid, reasons = validate_verification_evidence(
            evidence,
            expected_base_sha=job.base_sha,
            expected_diff_hash=job.diff_hash,
        )
        if not valid:
            raise RepairError(
                f"verification evidence failed strict validation for job {job_id}: "
                + "; ".join(reasons[:5])
            )
        job.status = "proposed"
        job.verification = evidence
        risk = RiskAssessment(job.risk_tier, list(job.risk_reasons or []))
        audit.append(s, ACTOR, "contribution.verified", repo.full_name, {
            "job_id": job.id,
            "base_sha": job.base_sha,
            "diff_hash": job.diff_hash,
            "required_checks": list(evidence.get("required_checks") or []),
            "profile_kind": evidence.get("profile_kind"),
        })
    return risk


def _deterministic_branch(namespace: str, rule: str, fingerprint: str, job_id: int) -> str:
    ns = namespace if namespace in BRANCH_NAMESPACES else "fix"
    return f"nexus/{ns}/{_slug(rule)}-{fingerprint[:8]}-{job_id}"


def _job_metadata(job: RepairJob, finding: ScanFinding | None) -> tuple[str, str, str | None, str]:
    """Extract (rule, tool, target_path, message) uniformly for defect or improvement jobs."""
    if finding is not None:
        return finding.rule, finding.tool, finding.path, finding.message
    gate = dict(job.gate or {})
    if job.job_kind == "improvement":
        return (
            str(gate.get("title") or "improvement"),
            str(gate.get("category") or "improve"),
            gate.get("target_path"),
            str(job.benefit or job.explanation or ""),
        )
    return "finding", "nexus", None, ""


def _commit_message(tool: str, rule: str, path: str | None, job: RepairJob) -> str:
    prefix = f"improve({tool})" if job.job_kind == "improvement" else f"fix({tool})"
    body = job.explanation or ""
    if job.job_kind == "improvement" and job.benefit and job.benefit not in body:
        body = f"{body}\n\nBenefit: {job.benefit}".strip()
    return (
        f"{prefix}: {rule} in {path or 'repository'}\n\n"
        f"{body}\n\n"
        f"NEXUS repair job {job.id}\n"
        f"NEXUS-Job: {job.id}\n"
        f"NEXUS-Base: {job.base_sha}\n"
        f"NEXUS-Diff: {job.diff_hash}"
    )


def has_unresolved_uncertain_operations(
    db: Database, full_name: str, job_id: int | None = None
) -> bool:
    key = full_name.strip().lower()
    with db.session() as s:
        q = select(OperationIntent.id).where(
            func.lower(OperationIntent.repository) == key,
            OperationIntent.status.in_(("uncertain", "reconciliation_required", "executing")),
        )
        if job_id is not None:
            q = q.where(OperationIntent.job_id == job_id)
        return s.scalars(q.limit(1)).first() is not None


def _ensure_no_uncertain(db: Database, full_name: str, _job_id: int | None = None) -> None:
    if has_unresolved_uncertain_operations(db, full_name, job_id=None):
        raise RepairError(
            f"unresolved uncertain/executing remote operation exists for {full_name}; "
            "reconcile before any further remote write"
        )


def prepare_feature_branch(
    settings: Settings,
    db: Database,
    job_id: int,
    *,
    namespace: str = "fix",
    clone_path: Path | None = None,
) -> dict[str, Any]:
    """Validate local worktree cleanliness, verification evidence, and deterministic branch spec."""
    policy = WritePolicy(settings, db)
    policy.check_stop()
    policy.require_audit_intact()
    job, repo, finding = _job_context(db, job_id)
    if job.status != "proposed" or not job.patch or not job.diff_hash or not job.base_sha:
        raise RepairError(
            f"repair job {job_id} is not a verified local proposal (status {job.status})"
        )
    valid, reasons = validate_verification_evidence(
        job.verification,
        expected_base_sha=job.base_sha,
        expected_diff_hash=job.diff_hash,
    )
    if not valid:
        raise RepairError("verification evidence is invalid: " + "; ".join(reasons[:5]))
    if digest(job.diff or "") != job.diff_hash:
        raise RepairError("stored diff no longer matches verified diff_hash")
    if clone_path is not None:
        st = run_git("status", "--porcelain", cwd=clone_path)
        if st.strip():
            raise RepairError("local worktree is dirty; isolated clean worktree is required")
        head = run_git("rev-parse", "HEAD", cwd=clone_path).strip()
        if head != job.base_sha:
            raise RepairError(f"worktree HEAD {head} != verified base_sha {job.base_sha}")
    rule, tool, target_path, _ = _job_metadata(job, finding)
    fp = finding.fingerprint if finding else (job.subject_key or "00000000")
    ns = "improve" if job.job_kind == "improvement" else namespace
    branch = _deterministic_branch(ns, rule, fp, job_id)
    base = repo.default_branch or "main"
    policy.check_branch(branch, base)
    msg = _commit_message(tool, rule, target_path, job)
    with db.session() as s:
        row = s.get(RepairJob, job_id)
        if row is not None:
            row.branch = branch
        audit.append(s, ACTOR, "contribution.prepared", repo.full_name, {
            "job_id": job_id, "branch": branch,
            "base_sha": job.base_sha, "diff_hash": job.diff_hash,
        })
    return {
        "job_id": job_id,
        "repository": repo.full_name,
        "branch": branch,
        "default_branch": base,
        "base_sha": job.base_sha,
        "diff_hash": job.diff_hash,
        "message": msg,
        "files": sorted(job.patch),
    }


async def route_proposal(settings: Settings, db: Database, ctx: _Context, finding_id: int | None,
                         job_id: int, outcome: RepairOutcome, *, risk: RiskAssessment,
                         files: int, lines: int, writer: GitHubWriter | None,
                         reader: GitHubClient | None) -> RepairOutcome:
    """DevOps step: keep local proposal if branch pushing is disabled, push an isolated branch if
    enabled, and ask human approval before PR creation or merge."""
    policy = WritePolicy(settings, db)
    with db.session() as s:
        job = s.get(RepairJob, job_id)
        if job is None or job.status != "proposed" or not job.diff_hash:
            raise RepairError(f"repair job {job_id} is not a verified proposal")
        explanation = job.explanation or ""
        base_sha = job.base_sha or ctx.scan_head
    outcome.status, outcome.risk_tier = "proposed", risk.tier
    branch_dec = policy.autonomy.decide_branch_push(
        ctx.full_name,
        category=ctx.category,
        risk_tier=risk.tier,
        files=files,
        lines=lines,
    )
    if branch_dec.permission == "deny":
        outcome.reasons = [
            "verified patch kept as a local proposal: "
            + "; ".join(branch_dec.reasons[-2:])
        ]
        _set_finding(db, finding_id, "open")
        return outcome
    ns = "improve" if ctx.job_kind == "improvement" else "fix"
    if branch_dec.permission == "approval":
        with db.session() as s:
            repo_row = s.get(Repository, ctx.repo_id)
            default_branch = (repo_row.default_branch if repo_row else None) or "main"
            job_row = s.get(RepairJob, job_id)
            existing_branch = job_row.branch if job_row else None
            diff_hash = (job_row.diff_hash if job_row and job_row.diff_hash else job.diff_hash)
        branch = existing_branch or _deterministic_branch(
            ns, ctx.finding.rule, ctx.fingerprint, job_id
        )
        policy.check_branch(branch, default_branch)
        action_verb = (
            f"improving {ctx.improvement['title']}"
            if ctx.job_kind == "improvement" and ctx.improvement
            else f"fixing {ctx.finding.rule}"
        )
        approval_id = _ask(db, settings, ctx.full_name, ApprovalRequest(
            kind="branch_push",
            repository=ctx.full_name,
            pin=diff_hash,
            subject_id=job_id,
            subject_key=ctx.fingerprint,
            branch=branch,
            commit_sha=None,
            parent_sha=base_sha,
            base_sha=base_sha,
            diff_hash=diff_hash,
            risk_tier=risk.tier,
            title=f"Push feature branch for {action_verb} in "
                  f"{ctx.finding.path or ctx.full_name}",
            details={
                "finding_id": finding_id,
                "job_kind": ctx.job_kind,
                "category": ctx.category,
                "benefit": (ctx.improvement or {}).get("expected_benefit"),
                "branch": branch,
                "base_sha": base_sha,
                "diff_hash": diff_hash,
                "risk_tier": risk.tier,
                "risk_reasons": risk.reasons,
                "files": files,
                "lines": lines,
                "why": branch_dec.reasons,
                "explanation": explanation[:1000],
            },
        ))
        _update(db, job_id, status="awaiting_approval", branch=branch)
        outcome.status = "awaiting_approval"
        outcome.branch = branch
        why = branch_dec.reasons[1:][-3:] or branch_dec.reasons[:1]
        outcome.reasons = [
            f"approval #{approval_id} requested to push branch {branch} "
            f"(risk={risk.tier}, base={base_sha[:12]}): " + "; ".join(why)
        ]
        return outcome
    if writer is None or reader is None:
        outcome.reasons = ["dry run: no GitHub writer configured"]
        _set_finding(db, finding_id, "open")
        return outcome
    pushed = await push_feature_branch(
        settings, db, job_id, writer=writer, reader=reader, namespace=ns
    )
    if pushed.status != "branch_pushed" or not pushed.branch or not pushed.head_sha:
        return pushed
    decision = policy.autonomy.decide_publish(
        ctx.full_name, category=ctx.category, risk_tier=risk.tier, files=files, lines=lines)
    if decision.permission == "deny":
        return pushed
    if decision.permission == "approval":
        action_verb = (
            f"improving {ctx.improvement['title']}"
            if ctx.job_kind == "improvement" and ctx.improvement
            else f"fixing {ctx.finding.rule}"
        )
        approval_id = _ask(db, settings, ctx.full_name, ApprovalRequest(
            kind="open_pr", repository=ctx.full_name, pin=pushed.head_sha,
            subject_id=job_id, subject_key=ctx.fingerprint,
            branch=pushed.branch, commit_sha=pushed.head_sha,
            parent_sha=base_sha, base_sha=base_sha, diff_hash=job.diff_hash,
            risk_tier=risk.tier,
            title=f"Open a PR {action_verb} in "
                  f"{ctx.finding.path or ctx.full_name}",
            details={"finding_id": finding_id, "job_kind": ctx.job_kind,
                     "category": ctx.category,
                     "benefit": (ctx.improvement or {}).get("expected_benefit"),
                     "branch": pushed.branch, "commit_sha": pushed.head_sha,
                     "branch_url": f"https://github.com/{ctx.full_name}/tree/{pushed.branch}",
                     "commit_url": f"https://github.com/{ctx.full_name}/commit/{pushed.head_sha}",
                     "diff_hash": job.diff_hash,
                     "files": files, "lines": lines,
                     "why": decision.reasons, "explanation": explanation[:1000]}))
        _update(db, job_id, status="awaiting_approval")
        outcome.status = "awaiting_approval"
        outcome.branch = pushed.branch
        outcome.head_sha = pushed.head_sha
        why = decision.reasons[1:][-3:] or decision.reasons[:1]
        outcome.reasons = [
            f"approval #{approval_id} requested for branch {pushed.branch} at "
            f"{pushed.head_sha[:12]} "
            f"(https://github.com/{ctx.full_name}/commit/{pushed.head_sha}): "
            + "; ".join(why)
        ]
        return outcome
    return await open_approved_pr(settings, db, job_id, writer=writer, reader=reader)


def hold_push(db: Database, full_name: str, job_id: int, exc: GitHubError) -> str | None:
    """GitHub could not be reached before anything was sent: keep the verified patch as a
    proposal and publish it later (`publish_held`). None when it is not that kind of failure."""
    if exc.status != 0:
        return None
    note = f"{HELD_NOTE}{exc}"[:500]
    with db.session() as s:
        job = s.get(RepairJob, job_id)
        if job is None or job.status != "proposed":
            return None
        job.error = note
        audit.append(s, ACTOR, "repair.push_held", full_name, {"job_id": job_id})
    return note


async def publish_held(settings: Settings, db: Database, services: Any) -> dict[str, Any]:
    """Publish verified patches whose push had to wait for the internet, oldest first.

    Goes through `route_proposal`, so every policy, protection and "did the default branch move"
    check runs again now. A patch that no longer fits is closed and its finding reopened, so the
    next scan starts from the current code; nothing is ever forced onto the remote."""
    with db.session() as s:
        rows = s.execute(select(RepairJob.id, RepairJob.finding_id).where(
            RepairJob.status == "proposed", RepairJob.error.like(f"{HELD_NOTE}%"))
            .order_by(RepairJob.id)).all()
        contexts = {int(m.payload["repair_job_id"]): dict(m.payload["context"])
                    for m in s.scalars(select(AgentMessage).where(
                        AgentMessage.type == "RepairStarted"))
                    if int(m.payload.get("repair_job_id") or 0) in {r[0] for r in rows}}
    results: dict[str, str] = {}
    for job_id, finding_id in rows:
        if settings.stop_file.exists():
            break
        if job_id not in contexts:
            _update(db, job_id, status="failed", error="its repair context is gone; repair again")
            _set_finding(db, finding_id, "open")
            results[str(job_id)] = "failed"
            continue
        ctx = context_from_dict(contexts[job_id])
        outcome = RepairOutcome(job_id, "proposed")
        try:
            with db.session() as s:
                job = s.get_one(RepairJob, job_id)
                stats = dict(job.change_stats or {})
                risk = RiskAssessment(job.risk_tier or "critical", list(job.risk_reasons or []))
            eff = WritePolicy(settings, db).autonomy.effective(ctx.full_name)
            allowed = eff.write_authorized or eff.branch_push_authorized
            writer = await services.writer() if allowed else None
            reader = await services.reader() if allowed else None
            outcome = await route_proposal(
                settings, db, ctx, finding_id, job_id, outcome, risk=risk,
                files=int(stats.get("files", 0)), lines=int(stats.get("lines", 0)),
                writer=writer, reader=reader)
            with db.session() as s:  # settled: never picked up again
                job = s.get(RepairJob, job_id)
                if job is not None and (job.error or "").startswith(HELD_NOTE):
                    job.error = None
        except REPAIR_ERRORS as exc:
            if isinstance(exc, GitHubError) and hold_push(db, ctx.full_name, job_id, exc):
                results[str(job_id)] = "waiting"
                break  # offline again: the rest would fail the same way
            outcome = record_failure(db, ctx, finding_id, job_id, exc, outcome,
                                     settings=settings)
        results[str(job_id)] = outcome.status
    return {"published": results}


def record_failure(db: Database, ctx: _Context, finding_id: int | None, job_id: int,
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
    WritePolicy(settings, db).check_stop()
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
                verify_patch, settings, ctx, job_dir, sandbox, diff_hash=patch.diff_hash,
                changed_paths=[c.path for c in patch.changes],
                baseline_root=clone_path)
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


async def improve_repository(
    settings: Settings,
    db: Database,
    full_name: str,
    *,
    router: AIRouter,
    writer: GitHubWriter | None = None,
    reader: GitHubClient | None = None,
    sandbox: DockerSandbox | None = None,
    max_attempts: int = 2,
    ignore_job_ids: Iterable[int] = (),
) -> RepairOutcome:
    """Controlled defect-free improvement flow: inspect -> justify -> patch -> verify -> route."""
    WritePolicy(settings, db).check_operation("propose_patch", full_name)
    ctx, job_id, decline_reason = await start_improvement_job(
        settings, db, full_name, router=router, ignore_job_ids=ignore_job_ids, reader=reader
    )
    if ctx is None or job_id is None:
        return RepairOutcome(
            0,
            "no_worthwhile_improvement",
            reasons=[decline_reason or "no worthwhile improvement identified"],
        )
    job_dir = settings.workspace_dir / "jobs" / f"job-{job_id}"
    outcome = RepairOutcome(job_id, "failed")
    rejected_meaningless = False
    try:
        clone_path = await checked_clone(settings, ctx)
        feedback: str | None = None
        patch: PatchResult | None = None
        evidence: dict[str, Any] = {}
        for attempt in range(1, max_attempts + 1):
            rejected_meaningless = False
            try:
                patch, proposal = await develop_improvement_patch(
                    settings, db, ctx, job_id,
                    router=router, clone_path=clone_path, job_dir=job_dir,
                    attempt=attempt, feedback=feedback,
                    ignore_job_ids=ignore_job_ids,
                )
            except EditError as exc:
                rejected_meaningless = True
                feedback, patch = f"the edits could not be applied or were rejected: {exc}", None
                continue
            if block_critical(db, None, job_id, patch, proposal, outcome):
                return outcome
            passed, evidence, problems = await asyncio.to_thread(
                verify_patch,
                settings,
                ctx,
                job_dir,
                sandbox,
                diff_hash=patch.diff_hash,
                changed_paths=[c.path for c in patch.changes],
                baseline_root=clone_path,
            )
            if passed:
                break
            feedback, patch = problems, None
        if patch is None:
            terminal = "skipped" if rejected_meaningless else "failed"
            with db.session() as s:
                audit.append(
                    s,
                    ACTOR,
                    "improvement.rejected" if rejected_meaningless else "improvement.failed",
                    full_name,
                    {"job_id": job_id, "reason": (feedback or "no valid patch")[:300]},
                )
            return give_up(
                db, job_id, None, evidence, feedback, outcome,
                settings=settings, terminal_status=terminal,
            )
        risk = record_proposal(db, job_id, evidence)
        return await route_proposal(
            settings, db, ctx, None, job_id, outcome, risk=risk,
            files=len(patch.changes), lines=sum(c.added + c.removed for c in patch.changes),
            writer=writer, reader=reader,
        )
    except REPAIR_ERRORS as exc:
        return record_failure(db, ctx, None, job_id, exc, outcome, settings=settings)
    finally:
        if job_dir.exists():
            await asyncio.to_thread(shutil.rmtree, job_dir, True)


async def repair_or_improve_repository(
    settings: Settings,
    db: Database,
    full_name: str,
    *,
    finding_id: int | None = None,
    router: AIRouter,
    writer: GitHubWriter | None = None,
    reader: GitHubClient | None = None,
    sandbox: DockerSandbox | None = None,
    ignore_job_ids: Iterable[int] = (),
) -> tuple[int | None, RepairOutcome]:
    """Prioritize genuine defects first; otherwise run justified improvement selection."""
    from nexus.repair.fixture import next_fixable

    WritePolicy(settings, db).check_operation("propose_patch", full_name)
    fid = finding_id if finding_id is not None else next_fixable(db, full_name)
    if fid is not None:
        return int(fid), await repair_finding(
            settings, db, int(fid), router=router, writer=writer, reader=reader, sandbox=sandbox
        )
    return None, await improve_repository(
        settings,
        db,
        full_name,
        router=router,
        writer=writer,
        reader=reader,
        sandbox=sandbox,
        ignore_job_ids=ignore_job_ids,
    )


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


def _record_uncertain_intent(
    db: Database,
    operation_id: str,
    *,
    job_id: int,
    approval_id: int | None,
    full_name: str,
    error: str,
    status: str = "uncertain",
) -> None:
    with db.session() as s:
        intent = s.scalars(
            select(OperationIntent).where(OperationIntent.operation_id == operation_id)
        ).first()
        if intent is not None:
            intent.status = status
            intent.error = error[:2000]
        job = s.get(RepairJob, job_id)
        if job is not None:
            job.status = "uncertain"
            job.last_operation_id = operation_id
            job.error = error[:2000]
        audit.append(s, ACTOR, "contribution.uncertain", full_name, {
            "job_id": job_id, "operation_id": operation_id,
            "approval_id": approval_id, "intent_status": status, "error": error[:300],
        })
        if approval_id is not None:
            approvals.mark_uncertain_in_session(s, approval_id, error=error)


def _record_failed_intent(
    db: Database,
    operation_id: str,
    *,
    approval_id: int | None,
    error: str,
) -> None:
    with db.session() as s:
        ir = s.scalars(
            select(OperationIntent).where(OperationIntent.operation_id == operation_id)
        ).first()
        if ir is not None:
            ir.status = "failed"
            ir.error = error[:2000]
        s.flush()
        if approval_id is not None:
            approvals.mark_executed_in_session(s, approval_id, error=error)


def _record_rate_limited_intent(
    db: Database,
    operation_id: str,
    *,
    approval_id: int | None,
    kind: str,
    full_name: str,
    pin: str,
    job_id: int,
    branch: str,
    commit_sha: str | None,
    parent_sha: str,
    base_sha: str,
    diff_hash: str,
    error: str,
) -> None:
    with db.session() as s:
        ir = s.scalars(
            select(OperationIntent).where(OperationIntent.operation_id == operation_id)
        ).first()
        if ir is not None:
            ir.status = "failed"
            ir.error = f"rate_limited: {error}"[:2000]
        if approval_id is not None:
            approvals.requeue_rate_limited_in_session(
                s,
                approval_id,
                error,
                kind=kind,
                repository=full_name,
                pin=pin,
                subject_id=job_id,
                branch=branch,
                commit_sha=commit_sha,
                parent_sha=parent_sha,
                base_sha=base_sha,
                diff_hash=diff_hash,
                operation_id=operation_id,
            )


async def push_feature_branch(
    settings: Settings,
    db: Database,
    job_id: int,
    *,
    writer: GitHubWriter,
    reader: GitHubClient,
    namespace: str = "fix",
    approval_id: int | None = None,
) -> RepairOutcome:
    """Push a verified patch to an isolated `nexus/{fix,chore,improve}/*` branch only.

    Enforces `decide_branch_push()` limits: patches above `max_risk` / `max_files` / `max_lines`
    or outside approved categories require an atomically claimed one-time `branch_push` approval
    pinned to the exact diff hash, base SHA, branch, and job ID.

    Never opens a pull request, never merges, and never deletes existing remote branches.
    """
    policy = WritePolicy(settings, db)
    policy.check_stop()
    policy.require_audit_intact()

    job, repo, finding = _job_context(db, job_id)
    full = repo.full_name
    base = repo.default_branch or "main"
    _ensure_no_uncertain(db, full)

    allowed_statuses = ("proposed", "awaiting_approval") if approval_id is not None else (
        "proposed",
    )
    if job.status not in allowed_statuses or not job.patch or not job.diff_hash or not job.base_sha:
        raise RepairError(
            f"repair job {job_id} is not ready for branch push (status {job.status})"
        )
    valid, reasons = validate_verification_evidence(
        job.verification,
        expected_base_sha=job.base_sha,
        expected_diff_hash=job.diff_hash,
    )
    if not valid:
        raise RepairError("verification evidence is invalid: " + "; ".join(reasons[:5]))
    if not policy.has_audit_event(
        "contribution.verified", full, job_id=job_id, diff_hash=job.diff_hash
    ):
        raise PolicyViolation(
            f"prerequisite audit record contribution.verified missing for job {job_id}"
        )

    policy.check_branch_push_repo(full)
    rule, tool, target_path, _ = _job_metadata(job, finding)
    fp = finding.fingerprint if finding else (job.subject_key or "00000000")
    ns = "improve" if job.job_kind == "improvement" else namespace
    branch = job.branch or _deterministic_branch(ns, rule, fp, job_id)
    policy.check_branch(branch, base)

    stats = job.change_stats or {}
    gate_data = dict(job.gate or {})
    job_category = (
        finding.category
        if finding is not None
        else str(
            gate_data.get("category")
            or ("tests" if job.job_kind == "improvement" else "lint")
        )
    )
    push_decision = policy.autonomy.decide_branch_push(
        full,
        category=job_category,
        risk_tier=job.risk_tier or "critical",
        files=int(stats.get("files", len(job.patch))),
        lines=int(stats.get("lines", 0)),
    )
    if push_decision.permission == "deny":
        raise PolicyViolation(
            f"branch_push on {full} is not permitted: " + "; ".join(push_decision.reasons[-2:])
        )
    if push_decision.permission == "approval" and approval_id is None:
        why_push = "; ".join(push_decision.reasons[1:] or push_decision.reasons)
        raise PolicyViolation(
            f"branch_push on {full} requires a one-time human approval "
            f"(risk={job.risk_tier}, reasons: {why_push})"
        )

    prot = await verify_live_protection(reader, settings, db, full, branch)
    if not prot.verified:
        with db.session() as s:
            audit.append(s, ACTOR, "contribution.push_blocked", full, {
                "job_id": job_id, "branch": branch, "status": prot.status,
                "reason": prot.reason[:300],
            })
        raise PolicyViolation(f"live protection check failed ({prot.status}): {prot.reason}")
    live_base = prot.default_branch or base
    if prot.default_head_sha != job.base_sha:
        raise RepairError(
            "default branch moved since patch verification; rescan and repair again"
        )
    await check_patch_integrity(reader, full, job)

    commit_msg = _commit_message(tool, rule, target_path, job)
    operation_id = uuid.uuid4().hex
    policy_snap = {
        "effective": policy.autonomy.effective(full).to_dict(),
        "protection": prot.to_dict(),
        "branch_push_decision": push_decision.to_dict(),
        "approval_id": approval_id,
    }
    claimed_id: int | None = None
    if push_decision.permission == "approval" or approval_id is not None:
        claimed = approvals.claim_atomic(
            db,
            approval_id,
            kind="branch_push",
            repository=full,
            pin=job.diff_hash,
            subject_id=job_id,
            branch=branch,
            commit_sha=None,
            parent_sha=job.base_sha,
            base_sha=job.base_sha,
            diff_hash=job.diff_hash,
            intent_operation_id=operation_id,
            intent_job_id=job_id,
            intent_policy_snapshot=policy_snap,
            intent_payload={"files": sorted(job.patch), "message": commit_msg},
        )
        if claimed is None:
            raise PolicyViolation(
                f"branch_push on {full} needs an unexpired, unused approval pinned to "
                f"diff {job.diff_hash[:12]} on branch {branch}"
            )
        claimed_id = int(claimed["id"])
        policy_snap["approval_id"] = claimed_id
    else:
        with db.session() as s:
            intent = OperationIntent(
                operation_id=operation_id,
                kind="branch_push",
                status="pending",
                repository=full.lower(),
                job_id=job_id,
                branch=branch,
                base_sha=job.base_sha,
                parent_sha=job.base_sha,
                diff_hash=job.diff_hash,
                policy_snapshot=policy_snap,
                payload={"files": sorted(job.patch), "message": commit_msg},
            )
            s.add(intent)
            s.flush()
            intent.status = "executing"
            row = s.get(RepairJob, job_id)
            if row is not None:
                row.last_operation_id = operation_id

    outcome = RepairOutcome(job_id, job.status, job.risk_tier, branch=branch,
                            operation_id=operation_id)
    try:
        policy.check_stop()
        await writer.create_feature_branch(
            full,
            branch,
            job.base_sha,
            live_base,
            pin=job.diff_hash,
            operation_id=operation_id,
            base_sha=job.base_sha,
            parent_sha=job.base_sha,
            diff_hash=job.diff_hash,
            claimed_approval_id=claimed_id,
        )
        policy.check_stop()
        commit = await writer.commit_files(
            full,
            branch,
            live_base,
            job.base_sha,
            dict(job.patch),
            commit_msg,
            pin=job.diff_hash,
            base_sha=job.base_sha,
            parent_sha=job.base_sha,
            diff_hash=job.diff_hash,
            claimed_approval_id=claimed_id,
        )
    except RateLimitExhausted as exc:
        remote_sha = await _safe_ref_sha(reader, full, branch)
        if remote_sha is not None:
            _record_uncertain_intent(
                db, operation_id, job_id=job_id, approval_id=claimed_id, full_name=full,
                error=f"rate_limited branch_push with remote branch present: {exc}",
                status="reconciliation_required",
            )
        elif claimed_id is not None:
            _record_rate_limited_intent(
                db,
                operation_id,
                approval_id=claimed_id,
                kind="branch_push",
                full_name=full,
                pin=job.diff_hash,
                job_id=job_id,
                branch=branch,
                commit_sha=None,
                parent_sha=job.base_sha,
                base_sha=job.base_sha,
                diff_hash=job.diff_hash,
                error=str(exc),
            )
            with db.session() as s:
                audit.append(s, ACTOR, "repair.rate_limited", full, {
                    "job_id": job_id, "operation_id": operation_id,
                    "approval_id": claimed_id, "remote_branch_present": False,
                    "error": str(exc)[:300],
                })
        else:
            with db.session() as s:
                intent_row = s.scalars(
                    select(OperationIntent).where(OperationIntent.operation_id == operation_id)
                ).first()
                if intent_row is not None:
                    intent_row.status = "failed"
                    intent_row.error = str(exc)[:2000]
                audit.append(s, ACTOR, "repair.rate_limited", full, {
                    "job_id": job_id, "operation_id": operation_id,
                    "remote_branch_present": False, "error": str(exc)[:300],
                })
        outcome.status = "uncertain" if remote_sha else "rate_limited"
        outcome.reasons = [str(exc)]
        return outcome
    except GitHubError as exc:
        if exc.status == 0 or await _safe_ref_sha(reader, full, branch) is not None:
            _record_uncertain_intent(
                db, operation_id, job_id=job_id, approval_id=claimed_id, full_name=full,
                error=f"uncertain branch_push after GitHubError({exc.status}): {exc}",
            )
            outcome.status, outcome.reasons = "uncertain", [str(exc)]
            return outcome
        _record_failed_intent(db, operation_id, approval_id=claimed_id, error=str(exc))
        raise
    except BaseException as exc:
        if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt)):
            _record_uncertain_intent(
                db, operation_id, job_id=job_id, approval_id=claimed_id, full_name=full,
                error=f"interrupted branch_push ({exc.__class__.__name__}): {exc}",
                status="uncertain",
            )
            raise
        remote_sha = await _safe_ref_sha(reader, full, branch)
        if remote_sha is not None or not isinstance(exc, PolicyViolation):
            _record_uncertain_intent(
                db, operation_id, job_id=job_id, approval_id=claimed_id, full_name=full,
                error=f"interrupted branch_push ({exc.__class__.__name__}): {exc}",
                status="reconciliation_required" if remote_sha else "uncertain",
            )
            outcome.status, outcome.reasons = "uncertain", [str(exc)]
            return outcome
        _record_failed_intent(db, operation_id, approval_id=claimed_id, error=str(exc))
        raise

    # Independently verify remote branch ref, parent SHA, and exact diff via read client.
    try:
        verification = await verify_remote_push(
            reader,
            full,
            branch,
            expected_base_sha=job.base_sha,
            expected_commit_sha=commit.sha,
            expected_patch=dict(job.patch),
            expected_diff=job.diff or "",
        )
    except Exception as exc:  # noqa: BLE001 - fail closed into uncertain reconciliation state
        _record_uncertain_intent(
            db,
            operation_id,
            job_id=job_id,
            approval_id=claimed_id,
            full_name=full,
            error=f"remote push verification failed after commit {commit.sha}: {exc}",
            status="reconciliation_required",
        )
        outcome.status = "uncertain"
        outcome.head_sha = commit.sha
        outcome.reasons = [f"remote push verification failed: {exc}"]
        return outcome

    now = datetime.now(UTC)
    with db.session() as s:
        audit_ev = audit.append(s, ACTOR, "contribution.pushed", full, {
            "job_id": job_id,
            "operation_id": operation_id,
            "approval_id": claimed_id,
            "branch": branch,
            "commit_sha": commit.sha,
            "parent_sha": job.base_sha,
            "base_sha": job.base_sha,
            "diff_hash": job.diff_hash,
            "tree_sha": commit.tree,
            "files": sorted(job.patch),
            "verification_schema": 2,
            "remote_verified": True,
            "remote_sha": verification["remote_sha"],
            "remote_diff_matched": verification["diff_matched"],
        })
        intent_row = s.scalars(
            select(OperationIntent).where(OperationIntent.operation_id == operation_id)
        ).first()
        if intent_row is not None:
            intent_row.status = "succeeded"
            intent_row.commit_sha = commit.sha
            intent_row.audit_event_id = audit_ev.id
            intent_row.result = {
                "branch": branch,
                "commit_sha": commit.sha,
                "tree": commit.tree,
                "remote_verification": verification,
            }
        job_row = s.get(RepairJob, job_id)
        if job_row is not None:
            job_row.status = "branch_pushed"
            job_row.branch = branch
            job_row.head_sha = commit.sha
            job_row.commit_parent_sha = job.base_sha
            job_row.pushed_at = now
            job_row.push_audit_id = audit_ev.id
            job_row.branch_push_policy_snapshot = {
                **policy_snap,
                "remote_verification": verification,
            }
            job_row.last_operation_id = operation_id
        s.flush()
        if claimed_id is not None:
            approvals.mark_executed_in_session(
                s,
                claimed_id,
                {"branch": branch, "commit_sha": commit.sha, "tree": commit.tree},
            )
    outcome.status = "branch_pushed"
    outcome.head_sha = commit.sha
    commit_url = f"https://github.com/{full}/commit/{commit.sha}"
    branch_url = f"https://github.com/{full}/tree/{branch}"
    outcome.reasons = [
        f"pushed and remotely verified branch {branch} at {commit.sha[:12]} "
        f"({commit_url}, {branch_url})"
    ]
    return outcome


async def _fetch_tree_blobs(
    reader: GitHubClient, full_name: str, tree_sha: str
) -> dict[str, str] | None:
    """Return ``{path: blob_sha}`` for a non-truncated tree, or ``None`` if unavailable."""
    data = await reader.get_json(
        f"/repos/{full_name}/git/trees/{quote(tree_sha)}",
        params={"recursive": "1"},
        allow=(404,),
    )
    if not isinstance(data, dict) or data.get("truncated"):
        return None
    entries = data.get("tree")
    if not isinstance(entries, list):
        return None
    return {
        str(e["path"]): str(e["sha"])
        for e in entries
        if isinstance(e, dict) and e.get("type") == "blob" and e.get("path") and e.get("sha")
    }


async def verify_remote_push(
    reader: GitHubClient,
    full_name: str,
    branch: str,
    *,
    expected_base_sha: str,
    expected_commit_sha: str,
    expected_patch: dict[str, str | None],
    expected_diff: str,
) -> dict[str, Any]:
    """Independently verify remote branch ref SHA, parent commit, changed paths, and diff."""
    remote_sha = await _safe_ref_sha(reader, full_name, branch)
    if not remote_sha:
        raise RepairError(f"remote branch {branch!r} not found after push")
    if remote_sha != expected_commit_sha:
        raise RepairError(
            f"remote ref SHA mismatch ({remote_sha} != {expected_commit_sha})"
        )
    commit_data = await reader.get_json(
        f"/repos/{full_name}/git/commits/{quote(expected_commit_sha)}"
    )
    if not isinstance(commit_data, dict):
        raise RepairError("remote commit metadata missing or invalid")
    parents = [
        str(p.get("sha") or "")
        for p in (commit_data.get("parents") or [])
        if isinstance(p, dict)
    ]
    if parents != [expected_base_sha]:
        raise RepairError(
            f"remote commit parent mismatch ({parents} != [{expected_base_sha}])"
        )

    base_data = await reader.get_json(
        f"/repos/{full_name}/git/commits/{quote(expected_base_sha)}"
    )
    base_tree_sha = str(((base_data.get("tree") or {}).get("sha")) or "") if isinstance(
        base_data, dict
    ) else ""
    commit_tree_sha = str(((commit_data.get("tree") or {}).get("sha")) or "")
    extra_changed: list[str] = []
    paths_verified_via = "tree"
    if base_tree_sha and commit_tree_sha:
        base_blobs = await _fetch_tree_blobs(reader, full_name, base_tree_sha)
        head_blobs = await _fetch_tree_blobs(reader, full_name, commit_tree_sha)
        if base_blobs is not None and head_blobs is not None:
            changed_remote = {
                p
                for p in (set(base_blobs) | set(head_blobs))
                if base_blobs.get(p) != head_blobs.get(p)
            }
            extra_changed = sorted(changed_remote - set(expected_patch))
        else:
            cmp_data = await reader.get_json(
                f"/repos/{full_name}/compare/{quote(expected_base_sha)}..."
                f"{quote(expected_commit_sha)}",
                allow=(404,),
            )
            cmp_files = cmp_data.get("files") if isinstance(cmp_data, dict) else None
            if not isinstance(cmp_files, list) or len(cmp_files) >= 300:
                raise RepairError(
                    "could not verify changed paths (tree truncated/unavailable and compare "
                    "incomplete)"
                )
            paths_verified_via = "compare"
            changed_remote = set()
            for entry in cmp_files:
                if not isinstance(entry, dict):
                    continue
                if entry.get("filename"):
                    changed_remote.add(str(entry["filename"]))
                if entry.get("previous_filename"):
                    changed_remote.add(str(entry["previous_filename"]))
            extra_changed = sorted(changed_remote - set(expected_patch))
        if extra_changed:
            raise RepairError(
                "remote commit modified unexpected path(s): "
                + ", ".join(extra_changed[:5])
            )
    else:
        raise RepairError("remote commit or base tree SHA missing; cannot verify changed paths")

    originals: dict[str, str] = {}
    remote_contents: dict[str, str] = {}
    for path, expected_val in expected_patch.items():
        originals[path] = await _base_text(reader, full_name, path, expected_base_sha)
        data = await reader.get_json(
            f"/repos/{full_name}/contents/{quote(path, safe='/')}",
            params={"ref": expected_commit_sha},
            allow=(404,),
        )
        if expected_val is None:
            if data is not None:
                raise RepairError(f"deleted path {path!r} still exists on remote commit")
            continue
        if not isinstance(data, dict) or data.get("encoding") != "base64":
            raise RepairError(f"cannot read remote file {path!r} at {expected_commit_sha}")
        actual = normalise(base64.b64decode(str(data.get("content", ""))).decode("utf-8"))
        if actual != normalise(expected_val):
            raise RepairError(f"remote content mismatch for {path!r}")
        remote_contents[path] = actual

    if expected_diff and render_diff(originals, remote_contents) != expected_diff:
        raise RepairError("remote commit diff does not match reviewed local diff")

    return {
        "remote_verified": True,
        "remote_sha": remote_sha,
        "parent_sha": expected_base_sha,
        "diff_matched": True,
        "paths_verified_via": paths_verified_via,
        "files_verified": sorted(expected_patch),
        "verified_at": datetime.now(UTC).isoformat(),
    }


async def _safe_ref_sha(reader: GitHubClient, full_name: str, branch: str) -> str | None:
    try:
        owner, name = full_name.split("/", 1)
        data = await reader.get_json(
            f"/repos/{quote(owner)}/{quote(name)}/git/ref/heads/{quote(branch, safe='/')}",
            allow=(404,),
        )
        if isinstance(data, dict):
            return str(((data.get("object") or {}).get("sha")) or "") or None
    except Exception:
        return None
    return None


async def reconcile_operation_intent(
    db: Database, reader: GitHubClient, operation_id: str
) -> dict[str, Any]:
    """Read-only reconciliation for uncertain/crashed external operations; never retries blindly."""
    with db.session() as s:
        intent = s.scalars(
            select(OperationIntent).where(OperationIntent.operation_id == operation_id)
        ).first()
        if intent is None:
            raise RepairError(f"operation intent {operation_id!r} not found")
        snapshot = {
            "id": intent.id,
            "operation_id": intent.operation_id,
            "kind": intent.kind,
            "status": intent.status,
            "repository": intent.repository,
            "job_id": intent.job_id,
            "approval_id": intent.approval_id,
            "branch": intent.branch,
            "base_sha": intent.base_sha,
            "parent_sha": intent.parent_sha,
            "commit_sha": intent.commit_sha,
            "diff_hash": intent.diff_hash,
            "payload": dict(intent.payload or {}),
            "result": dict(intent.result or {}),
            "error": intent.error,
        }
    full = str(snapshot["repository"])
    owner, name = full.split("/", 1)
    now = datetime.now(UTC)

    if snapshot["status"] in ("succeeded", "failed"):
        return _repair_finalized_intent_mismatch(db, snapshot, now)

    if snapshot["kind"] == "branch_push":
        branch = str(snapshot["branch"] or "")
        live_sha = await _safe_ref_sha(reader, full, branch)
        if live_sha is None:
            with db.session() as s:
                row = s.get(OperationIntent, snapshot["id"])
                if row is not None:
                    row.status = "failed"
                    row.reconciled_at = now
                    row.result = {"reconciled": "branch_absent"}
                if snapshot["job_id"] is not None:
                    jr_abs = s.get(RepairJob, snapshot["job_id"])
                    if jr_abs is not None and jr_abs.status == "uncertain":
                        jr_abs.status = "failed"
                audit.append(s, ACTOR, "contribution.reconciled", full, {
                    "operation_id": operation_id, "kind": "branch_push", "outcome": "absent",
                })
                s.flush()
                if snapshot["approval_id"] is not None:
                    approvals.mark_executed_in_session(
                        s,
                        int(snapshot["approval_id"]),
                        {"reconciled": "branch_absent"},
                        error="reconciled: feature branch absent on remote",
                        allow_uncertain=True,
                    )
            return {"operation_id": operation_id, "status": "failed", "outcome": "branch_absent"}
        commit_data = await reader.get_json(
            f"/repos/{quote(owner)}/{quote(name)}/git/commits/{quote(live_sha)}", allow=(404,)
        )
        parents = [str(p.get("sha") or "") for p in (commit_data or {}).get("parents") or []]
        commit_msg = str((commit_data or {}).get("message") or "")
        job_patch: dict[str, str | None] | None = None
        policy_snap_saved: dict[str, Any] | None = None
        if snapshot["job_id"] is not None:
            with db.session() as s:
                jr_pre = s.get(RepairJob, snapshot["job_id"])
                if jr_pre is not None and isinstance(jr_pre.patch, dict):
                    job_patch = dict(jr_pre.patch)
                ir_pre = s.get(OperationIntent, snapshot["id"])
                if ir_pre is not None and ir_pre.policy_snapshot:
                    policy_snap_saved = dict(ir_pre.policy_snapshot)
        if isinstance(commit_data, dict) and live_sha == snapshot["base_sha"]:
            # Branch exists only at base_sha without our commit -> needs human inspection.
            new_status = "reconciliation_required"
            outcome_label = "empty_branch_without_commit"
        elif (
            isinstance(commit_data, dict)
            and snapshot["parent_sha"] in parents
            and snapshot["job_id"] is not None
            and f"NEXUS-Job: {snapshot['job_id']}" in commit_msg
            and (not snapshot["diff_hash"] or "NEXUS-Diff:" not in commit_msg
                 or f"NEXUS-Diff: {snapshot['diff_hash']}" in commit_msg)
        ):
            content_matches = True
            if job_patch:
                for rel_path, expected_text in job_patch.items():
                    file_resp = await reader.get_json(
                        f"/repos/{quote(owner)}/{quote(name)}/contents/"
                        f"{quote(rel_path, safe='/')}",
                        params={"ref": live_sha},
                        allow=(404,),
                    )
                    if expected_text is None:
                        if file_resp is not None:
                            content_matches = False
                            break
                    elif not isinstance(file_resp, dict) or file_resp.get("encoding") != "base64":
                        content_matches = False
                        break
                    else:
                        remote_text = normalise(
                            base64.b64decode(str(file_resp.get("content", ""))).decode("utf-8")
                        )
                        if remote_text != normalise(str(expected_text)):
                            content_matches = False
                            break
            if content_matches:
                new_status = "succeeded"
                outcome_label = "matched_commit"
            else:
                new_status = "reconciliation_required"
                outcome_label = "foreign_commit_on_branch"
        else:
            new_status = "reconciliation_required"
            outcome_label = "foreign_commit_on_branch"
        with db.session() as s:
            row = s.get(OperationIntent, snapshot["id"])
            if row is not None:
                row.status = new_status
                row.commit_sha = live_sha
                row.reconciled_at = now
                row.result = {"reconciled": outcome_label, "live_sha": live_sha}
            if new_status == "succeeded" and snapshot["job_id"] is not None:
                job_row = s.get(RepairJob, snapshot["job_id"])
                audit_ev = audit.append(s, ACTOR, "contribution.pushed", full, {
                    "job_id": snapshot["job_id"], "operation_id": operation_id,
                    "branch": branch, "commit_sha": live_sha,
                    "parent_sha": snapshot["parent_sha"], "base_sha": snapshot["base_sha"],
                    "diff_hash": snapshot["diff_hash"], "reconciled": True,
                })
                if job_row is not None:
                    job_row.status = "branch_pushed"
                    job_row.branch = branch
                    job_row.head_sha = live_sha
                    job_row.commit_parent_sha = snapshot["parent_sha"]
                    job_row.pushed_at = now
                    job_row.push_audit_id = audit_ev.id
                    if policy_snap_saved and not job_row.branch_push_policy_snapshot:
                        job_row.branch_push_policy_snapshot = policy_snap_saved
                if row is not None:
                    row.audit_event_id = audit_ev.id
                s.flush()
                if snapshot["approval_id"] is not None:
                    approvals.mark_executed_in_session(
                        s,
                        int(snapshot["approval_id"]),
                        {"reconciled": outcome_label, "live_sha": live_sha},
                        allow_uncertain=True,
                    )
            audit.append(s, ACTOR, "contribution.reconciled", full, {
                "operation_id": operation_id, "kind": "branch_push",
                "outcome": outcome_label, "status": new_status, "live_sha": live_sha,
            })
        return {"operation_id": operation_id, "status": new_status,
                "outcome": outcome_label, "live_sha": live_sha}

    if snapshot["kind"] == "open_pr":
        return await _reconcile_open_pr(db, reader, snapshot, owner, name, now)

    if snapshot["kind"] == "create_repo":
        return await _reconcile_create_repo(db, reader, snapshot, owner, name, now)

    # merge reconciliation
    job_id = snapshot["job_id"]
    pr_number = None
    if job_id is not None:
        with db.session() as s:
            jr = s.get(RepairJob, job_id)
            pr_number = jr.pr_number if jr else None
    pr_data = (
        await reader.get_json(
            f"/repos/{quote(owner)}/{quote(name)}/pulls/{pr_number}", allow=(404,)
        )
        if pr_number is not None else None
    )
    if isinstance(pr_data, dict) and pr_data.get("merged"):
        merge_sha = str(pr_data.get("merge_commit_sha") or "")
        with db.session() as s:
            row = s.get(OperationIntent, snapshot["id"])
            if row is not None:
                row.status = "succeeded"
                row.reconciled_at = now
                row.result = {"merged": True, "merge_sha": merge_sha}
            if job_id is not None:
                jr = s.get(RepairJob, job_id)
                if jr is not None:
                    jr.status = "merged"
                    jr.merge_sha = merge_sha
                    if jr.finding_id:
                        f = s.get(ScanFinding, jr.finding_id)
                        if f is not None:
                            f.status = "fixed"
            audit.append(s, ACTOR, "contribution.reconciled", full, {
                "operation_id": operation_id, "kind": "merge",
                "outcome": "merged", "merge_sha": merge_sha,
            })
            s.flush()
            if snapshot["approval_id"] is not None:
                approvals.mark_executed_in_session(
                    s, int(snapshot["approval_id"]),
                    {"merged": True, "merge_sha": merge_sha},
                    allow_uncertain=True,
                )
        return {"operation_id": operation_id, "status": "succeeded", "merge_sha": merge_sha}
    pr_still_open = (
        isinstance(pr_data, dict)
        and str(pr_data.get("state") or "").lower() == "open"
    )
    with db.session() as s:
        row = s.get(OperationIntent, snapshot["id"])
        if row is not None:
            row.status = "failed"
            row.reconciled_at = now
            row.result = {"reconciled": "not_merged", "pr_open": pr_still_open}
        if job_id is not None:
            jr = s.get(RepairJob, job_id)
            if jr is not None and jr.status == "uncertain":
                if pr_still_open and jr.pr_number:
                    jr.status = "pr_opened"
                elif jr.branch and jr.head_sha:
                    jr.status = "branch_pushed"
                    jr.pr_number = None
        audit.append(s, ACTOR, "contribution.reconciled", full, {
            "operation_id": operation_id, "kind": "merge", "outcome": "not_merged",
        })
        s.flush()
        if snapshot["approval_id"] is not None:
            approvals.mark_executed_in_session(
                s, int(snapshot["approval_id"]),
                {"reconciled": "not_merged"},
                error="reconciled: pull request not merged",
                allow_uncertain=True,
            )
    return {"operation_id": operation_id, "status": "failed", "outcome": "not_merged"}


def _repair_finalized_intent_mismatch(
    db: Database, snapshot: dict[str, Any], now: datetime
) -> dict[str, Any]:
    """Repair a finalized intent if its Approval, RepairJob, or ProjectIdea stayed unfinished."""
    operation_id = str(snapshot["operation_id"])
    full = str(snapshot["repository"])
    kind = str(snapshot["kind"])
    st_val = str(snapshot["status"])
    res_data = dict(snapshot.get("result") or {})
    payload = dict(snapshot.get("payload") or {})
    with db.session() as s:
        ap = (
            s.get(Approval, int(snapshot["approval_id"]))
            if snapshot["approval_id"] is not None
            else None
        )
        jr = s.get(RepairJob, int(snapshot["job_id"])) if snapshot["job_id"] is not None else None
        idea_id: int | None = (
            int(payload["idea_id"])
            if kind == "create_repo" and payload.get("idea_id") is not None
            else int(ap.subject_id)
            if kind == "create_repo" and ap is not None and ap.subject_id is not None
            else None
        )
        idea = s.get(ProjectIdea, idea_id) if idea_id is not None else None
        needs_ap = ap is not None and ap.status in ("executing", "uncertain")
        needs_jr = False
        needs_idea = kind == "create_repo" and st_val == "succeeded" and (
            idea is not None and idea.status != "created"
        )
        if jr is not None:
            if st_val == "succeeded":
                if kind == "open_pr" and res_data.get("merged"):
                    needs_jr = jr.status != "merged"
                elif kind == "open_pr":
                    needs_jr = jr.status not in ("pr_opened", "merged")
                elif kind == "merge":
                    needs_jr = jr.status != "merged"
                elif kind == "branch_push":
                    needs_jr = jr.status not in ("branch_pushed", "pr_opened", "merged")
            elif st_val == "failed" and jr.status == "uncertain":
                needs_jr = True
        if not needs_ap and not needs_jr and not needs_idea:
            return {"operation_id": operation_id, "status": st_val, "changed": False}

        if st_val == "succeeded":
            if kind == "create_repo" and idea is not None and idea.status != "created":
                idea.status = "created"
                idea.repo_full_name = full
                idea.error = None
                audit.append(s, "creator", "project.created", full, {
                    "idea_id": idea_id,
                    "template": payload.get("template"),
                    "manifest_sha256": payload.get("manifest_sha256"),
                    "commit_sha": snapshot.get("commit_sha") or res_data.get("commit_sha"),
                    "operation_id": operation_id,
                    "reconciled": True,
                })
            if jr is not None:
                if kind == "open_pr" and res_data.get("merged"):
                    jr.status = "merged"
                    jr.pr_number = res_data.get("number") or jr.pr_number
                    jr.pr_url = res_data.get("html_url") or jr.pr_url
                    jr.merge_sha = res_data.get("merge_sha") or jr.merge_sha
                    if jr.finding_id:
                        f = s.get(ScanFinding, jr.finding_id)
                        if f is not None:
                            f.status = "fixed"
                elif kind == "open_pr" and jr.status not in ("pr_opened", "merged"):
                    jr.status = "pr_opened"
                    jr.pr_number = res_data.get("number") or jr.pr_number
                    jr.pr_url = res_data.get("html_url") or jr.pr_url
                elif kind == "merge" and jr.status != "merged":
                    jr.status = "merged"
                    jr.merge_sha = res_data.get("merge_sha") or jr.merge_sha
                    if jr.finding_id:
                        f = s.get(ScanFinding, jr.finding_id)
                        if f is not None:
                            f.status = "fixed"
                elif kind == "branch_push" and jr.status not in (
                    "branch_pushed",
                    "pr_opened",
                    "merged",
                ):
                    jr.status = "branch_pushed"
                    jr.branch = snapshot["branch"] or jr.branch
                    jr.head_sha = snapshot["commit_sha"] or jr.head_sha
            if ap is not None and ap.status in ("executing", "uncertain"):
                approvals.mark_executed_in_session(s, ap.id, res_data, allow_uncertain=True)
        else:
            if jr is not None and jr.status == "uncertain":
                if kind == "merge" and jr.pr_number:
                    jr.status = "pr_opened"
                elif jr.branch and jr.head_sha:
                    jr.status = "branch_pushed"
                    if kind == "open_pr":
                        jr.pr_number = None
            if ap is not None and ap.status in ("executing", "uncertain"):
                approvals.mark_executed_in_session(
                    s, ap.id, res_data,
                    error=str(snapshot.get("error") or f"reconciled: {kind} failed"),
                    allow_uncertain=True,
                )
        row = s.get(OperationIntent, snapshot["id"])
        if row is not None and row.reconciled_at is None:
            row.reconciled_at = now
        audit.append(s, ACTOR, "contribution.reconciled", full, {
            "operation_id": operation_id, "kind": kind,
            "outcome": "finalized_unfinished_approval", "status": st_val,
        })
    return {
        "operation_id": operation_id,
        "status": st_val,
        "changed": True,
        "outcome": "finalized_unfinished_approval",
    }


async def _reconcile_create_repo(
    db: Database,
    reader: GitHubClient,
    snapshot: dict[str, Any],
    owner: str,
    name: str,
    now: datetime,
) -> dict[str, Any]:
    """Read-only reconciliation for interrupted/uncertain `create_repo` operations."""
    operation_id = str(snapshot["operation_id"])
    full = str(snapshot["repository"])
    payload = dict(snapshot.get("payload") or {})
    result_prev = dict(snapshot.get("result") or {})

    idea_id: int | None = (
        int(payload["idea_id"]) if payload.get("idea_id") is not None else None
    )
    if idea_id is None and snapshot["approval_id"] is not None:
        with db.session() as s:
            ap_row = s.get(Approval, int(snapshot["approval_id"]))
            if ap_row is not None and ap_row.subject_id is not None:
                idea_id = int(ap_row.subject_id)

    def _finish_failed(
        outcome_label: str, error_msg: str, details: dict[str, Any]
    ) -> dict[str, Any]:
        with db.session() as s:
            row = s.get(OperationIntent, snapshot["id"])
            if row is not None:
                row.status = "failed"
                row.reconciled_at = now
                row.error = error_msg[:2000]
                row.result = {"reconciled": outcome_label, **details}
            s.flush()
            if snapshot["approval_id"] is not None:
                approvals.mark_executed_in_session(
                    s, int(snapshot["approval_id"]),
                    {"reconciled": outcome_label, **details},
                    error=error_msg,
                    allow_uncertain=True,
                )
            audit.append(s, ACTOR, "contribution.reconciled", full, {
                "operation_id": operation_id, "kind": "create_repo",
                "outcome": outcome_label, **details,
            })
        return {
            "operation_id": operation_id,
            "status": "failed",
            "outcome": outcome_label,
            **details,
        }

    def _record_manual(outcome_label: str, details: dict[str, Any]) -> dict[str, Any]:
        with db.session() as s:
            row = s.get(OperationIntent, snapshot["id"])
            if row is not None:
                row.status = "reconciliation_required"
                row.reconciled_at = now
                row.result = {**result_prev, "reconciled": outcome_label, **details}
            if snapshot["approval_id"] is not None:
                approvals.mark_uncertain_in_session(
                    s, int(snapshot["approval_id"]),
                    {"reconciled": outcome_label, **details},
                    error=f"reconciliation_required: {outcome_label}",
                )
            audit.append(s, ACTOR, "contribution.reconciled", full, {
                "operation_id": operation_id, "kind": "create_repo",
                "outcome": outcome_label, **details,
            })
        return {
            "operation_id": operation_id,
            "status": "reconciliation_required",
            "outcome": outcome_label,
            **details,
        }

    repo_data = await reader.get_json(f"/repos/{quote(owner)}/{quote(name)}", allow=(404,))
    if repo_data is None:
        return _finish_failed(
            "repo_absent",
            "reconciled: remote repository absent",
            {"repository": full},
        )
    if not isinstance(repo_data, dict):
        return _record_manual("repo_state_mismatch", {"reason": "unexpected repo payload"})

    actual_full = str(repo_data.get("full_name") or "").lower()
    raw_owner = repo_data.get("owner")
    actual_owner = str(raw_owner.get("login") or "").lower() if isinstance(raw_owner, dict) else ""
    if (
        actual_full != full.lower()
        or (actual_owner and actual_owner != owner.lower())
        or repo_data.get("private") is not True
        or repo_data.get("fork") is True
        or repo_data.get("archived") is True
    ):
        return _record_manual("repo_state_mismatch", {
            "actual_full_name": repo_data.get("full_name"),
            "actual_owner": actual_owner or None,
            "private": repo_data.get("private"),
            "fork": repo_data.get("fork"),
            "archived": repo_data.get("archived"),
        })

    live_default = str(
        repo_data.get("default_branch") or result_prev.get("default_branch") or "main"
    )
    if snapshot["branch"] and live_default != snapshot["branch"]:
        return _record_manual("default_branch_mismatch", {
            "expected_branch": snapshot["branch"], "actual_branch": live_default,
        })

    live_sha = await _safe_ref_sha(reader, full, live_default)
    if live_sha is None:
        return _record_manual("repo_created_no_default_branch", {"default_branch": live_default})

    commit_data = await reader.get_json(
        f"/repos/{quote(owner)}/{quote(name)}/git/commits/{quote(live_sha)}", allow=(404,)
    )
    file_hashes = payload.get("file_hashes")
    if not isinstance(file_hashes, dict) or not file_hashes:
        return _record_manual("missing_expected_manifest", {"live_sha": live_sha})

    mismatches: list[str] = []
    missing_files: list[str] = []
    for rel_path, expected_sha256 in sorted(file_hashes.items()):
        file_resp = await reader.get_json(
            f"/repos/{quote(owner)}/{quote(name)}/contents/{quote(str(rel_path), safe='/')}",
            params={"ref": live_sha},
            allow=(404,),
        )
        if file_resp is None:
            missing_files.append(str(rel_path))
            continue
        if not isinstance(file_resp, dict) or file_resp.get("encoding") != "base64":
            mismatches.append(str(rel_path))
            continue
        actual_sha256 = hashlib.sha256(
            base64.b64decode(str(file_resp.get("content", "")))
        ).hexdigest()
        if actual_sha256 != str(expected_sha256):
            mismatches.append(str(rel_path))

    commit_msg = str((commit_data or {}).get("message") or "")
    if missing_files or mismatches:
        only_auto_init_readme = set(mismatches) <= {"README.md"} and len(missing_files) >= max(
            1, len(file_hashes) - 1
        )
        outcome = (
            "repo_created_scaffold_incomplete"
            if only_auto_init_readme
            else "repo_state_mismatch"
        )
        return _record_manual(outcome, {
            "live_sha": live_sha,
            "missing_files": missing_files[:10],
            "mismatched_files": mismatches[:10],
        })

    if "starter project scaffolded by NEXUS AI" not in commit_msg and not (
        snapshot["commit_sha"] and live_sha == snapshot["commit_sha"]
    ):
        return _record_manual("foreign_commit_on_repo", {
            "live_sha": live_sha, "message": commit_msg[:200],
        })

    tree_sha = str(((commit_data or {}).get("tree") or {}).get("sha") or "")
    if not tree_sha:
        return _record_manual("missing_commit_tree", {"live_sha": live_sha})
    tree_data = await reader.get_json(
        f"/repos/{quote(owner)}/{quote(name)}/git/trees/{quote(tree_sha)}",
        params={"recursive": "1"},
        allow=(404,),
    )
    if (
        not isinstance(tree_data, dict)
        or tree_data.get("truncated") is not False
        or not isinstance(tree_data.get("tree"), list)
        or not tree_data["tree"]
    ):
        return _record_manual("missing_commit_tree", {"live_sha": live_sha, "tree_sha": tree_sha})
    if not isinstance(file_hashes, dict) or not file_hashes:
        return _record_manual("missing_commit_tree", {"live_sha": live_sha, "tree_sha": tree_sha})
    if "sha" in tree_data and str(tree_data.get("sha") or "") != tree_sha:
        return _record_manual("missing_commit_tree", {
            "live_sha": live_sha,
            "tree_sha": tree_sha,
            "returned_tree_sha": str(tree_data.get("sha") or ""),
        })

    expected_hashes = {str(p): str(sha) for p, sha in file_hashes.items()}
    expected_dirs: set[str] = set()
    for exp_path in expected_hashes:
        if (
            not exp_path
            or exp_path.startswith("/")
            or exp_path.endswith("/")
            or "\\" in exp_path
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in exp_path)
        ):
            return _record_manual("invalid_expected_manifest", {"path": exp_path})
        exp_parts = PurePosixPath(exp_path).parts
        if any(part in ("", ".", "..") for part in exp_parts) or "/".join(exp_parts) != exp_path:
            return _record_manual("invalid_expected_manifest", {"path": exp_path})
        if exp_parts[-1] == ".gitmodules":
            return _record_manual("unexpected_submodule_or_gitlink", {
                "live_sha": live_sha,
                "path": exp_path,
            })
        for idx in range(1, len(exp_parts)):
            expected_dirs.add("/".join(exp_parts[:idx]))

    seen_paths: set[str] = set()
    seen_blobs: set[str] = set()
    seen_dirs: set[str] = set()
    submodules: list[dict[str, Any]] = []
    unexpected_modes: list[dict[str, Any]] = []
    unexpected_types: list[dict[str, Any]] = []
    unexpected_files: list[str] = []
    unexpected_dirs: list[str] = []

    for entry in tree_data["tree"]:
        if not isinstance(entry, dict):
            return _record_manual(
                "invalid_tree_entry", {"live_sha": live_sha, "tree_sha": tree_sha}
            )
        raw_path = entry.get("path")
        raw_type = entry.get("type")
        raw_mode = entry.get("mode")
        raw_sha = entry.get("sha")
        if (
            not isinstance(raw_path, str)
            or not raw_path
            or not isinstance(raw_type, str)
            or not raw_type
            or not isinstance(raw_mode, str)
            or not raw_mode
            or not isinstance(raw_sha, str)
            or not raw_sha.strip()
        ):
            return _record_manual("invalid_tree_entry", {
                "live_sha": live_sha,
                "path": raw_path,
                "type": raw_type,
                "mode": raw_mode,
            })
        if (
            raw_path.startswith("/")
            or raw_path.endswith("/")
            or "\\" in raw_path
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_path)
        ):
            return _record_manual("invalid_tree_entry", {"live_sha": live_sha, "path": raw_path})
        posix_parts = PurePosixPath(raw_path).parts
        if (
            any(part in ("", ".", "..") for part in posix_parts)
            or "/".join(posix_parts) != raw_path
        ):
            return _record_manual("invalid_tree_entry", {"live_sha": live_sha, "path": raw_path})
        if raw_path in seen_paths:
            return _record_manual("duplicate_tree_entry", {"live_sha": live_sha, "path": raw_path})
        seen_paths.add(raw_path)

        if raw_type == "commit" or raw_mode == "160000" or posix_parts[-1] == ".gitmodules":
            submodules.append({"path": raw_path, "type": raw_type, "mode": raw_mode})
            continue

        if raw_type == "blob":
            if raw_mode != "100644":
                unexpected_modes.append({"path": raw_path, "type": raw_type, "mode": raw_mode})
            elif raw_path not in expected_hashes:
                unexpected_files.append(raw_path)
            else:
                seen_blobs.add(raw_path)
        elif raw_type == "tree":
            if raw_mode != "040000":
                unexpected_modes.append({"path": raw_path, "type": raw_type, "mode": raw_mode})
            elif raw_path not in expected_dirs:
                unexpected_dirs.append(raw_path)
            else:
                seen_dirs.add(raw_path)
        else:
            unexpected_types.append({"path": raw_path, "type": raw_type, "mode": raw_mode})

    if submodules:
        return _record_manual("unexpected_submodule_or_gitlink", {
            "live_sha": live_sha,
            **submodules[0],
        })
    if unexpected_types:
        return _record_manual("unexpected_tree_entry_type", {
            "live_sha": live_sha,
            **unexpected_types[0],
        })
    if unexpected_modes:
        return _record_manual("unexpected_tree_entry_mode", {
            "live_sha": live_sha,
            **unexpected_modes[0],
        })
    if unexpected_files:
        return _record_manual("unexpected_files_on_repo", {
            "live_sha": live_sha,
            "unexpected_files": sorted(unexpected_files)[:10],
        })
    if unexpected_dirs:
        return _record_manual("unexpected_remote_directory", {
            "live_sha": live_sha,
            "unexpected_directories": sorted(unexpected_dirs)[:10],
        })

    missing_files = sorted(set(expected_hashes) - seen_blobs)
    if missing_files:
        return _record_manual("missing_expected_files", {
            "live_sha": live_sha,
            "missing_files": missing_files[:10],
        })
    missing_dirs = sorted(expected_dirs - seen_dirs)
    if missing_dirs:
        return _record_manual("missing_expected_directories", {
            "live_sha": live_sha,
            "missing_directories": missing_dirs[:10],
        })

    with db.session() as s:
        if idea_id is not None:
            idea = s.get(ProjectIdea, idea_id)
            if idea is not None:
                idea.status = "created"
                idea.repo_full_name = full
                idea.error = None
        audit_ev = audit.append(s, "creator", "project.created", full, {
            "idea_id": idea_id,
            "template": payload.get("template"),
            "manifest_sha256": payload.get("manifest_sha256"),
            "files": len(file_hashes),
            "commit_sha": live_sha,
            "operation_id": operation_id,
            "reconciled": True,
        })
        row = s.get(OperationIntent, snapshot["id"])
        if row is not None:
            row.status = "succeeded"
            row.branch = live_default
            row.commit_sha = live_sha
            row.reconciled_at = now
            row.audit_event_id = audit_ev.id
            row.error = None
            row.result = {
                "repository": full,
                "branch": live_default,
                "commit_sha": live_sha,
                "manifest_sha256": payload.get("manifest_sha256"),
                "repo_created": True,
                "scaffolded": True,
                "reconciled": "matched_scaffold",
            }
        s.flush()
        if snapshot["approval_id"] is not None:
            approvals.mark_executed_in_session(
                s,
                int(snapshot["approval_id"]),
                {
                    "repository": full,
                    "branch": live_default,
                    "commit_sha": live_sha,
                    "operation_id": operation_id,
                    "reconciled": True,
                },
                allow_uncertain=True,
            )
        audit.append(s, ACTOR, "contribution.reconciled", full, {
            "operation_id": operation_id, "kind": "create_repo",
            "outcome": "matched_scaffold", "commit_sha": live_sha,
        })
    return {
        "operation_id": operation_id,
        "status": "succeeded",
        "outcome": "matched_scaffold",
        "repository": full,
        "commit_sha": live_sha,
    }


async def _resolve_expected_base(
    db: Database, reader: GitHubClient, full_name: str, snapshot: dict[str, Any]
) -> str:
    payload_base = str((snapshot.get("payload") or {}).get("base") or "").strip()
    if payload_base:
        return payload_base
    with db.session() as s:
        if snapshot["job_id"] is not None:
            jr = s.get(RepairJob, snapshot["job_id"])
            if jr is not None:
                repo = s.get(Repository, jr.repository_id)
                if repo is not None and repo.default_branch:
                    return str(repo.default_branch)
        repo_by_name = s.scalars(
            select(Repository).where(func.lower(Repository.full_name) == full_name.lower())
        ).first()
        if repo_by_name is not None and repo_by_name.default_branch:
            return str(repo_by_name.default_branch)
    owner, name = full_name.split("/", 1)
    live_repo = await reader.get_json(f"/repos/{quote(owner)}/{quote(name)}", allow=(404,))
    if isinstance(live_repo, dict) and live_repo.get("default_branch"):
        return str(live_repo["default_branch"])
    return "main"


async def _reconcile_open_pr(
    db: Database,
    reader: GitHubClient,
    snapshot: dict[str, Any],
    owner: str,
    name: str,
    now: datetime,
) -> dict[str, Any]:
    operation_id = str(snapshot["operation_id"])
    full = str(snapshot["repository"])
    branch = str(snapshot["branch"] or "")
    target_sha = str(snapshot["commit_sha"] or "")
    expected_base = await _resolve_expected_base(db, reader, full, snapshot)

    pulls = await reader.get_json(
        f"/repos/{quote(owner)}/{quote(name)}/pulls",
        params={"head": f"{owner}:{branch}", "state": "all"},
        allow=(404,),
    )
    pulls_list = [p for p in (pulls or []) if isinstance(p, dict)]
    sha_matches = [
        p for p in pulls_list
        if str((p.get("head") or {}).get("sha") or "") == target_sha
        and (
            not (p.get("head") or {}).get("ref")
            or str((p.get("head") or {}).get("ref") or "") == branch
        )
    ]

    def _record_ambiguous(outcome_label: str, details: dict[str, Any]) -> dict[str, Any]:
        with db.session() as s:
            row = s.get(OperationIntent, snapshot["id"])
            if row is not None:
                row.status = "reconciliation_required"
                row.reconciled_at = now
                row.result = {"reconciled": outcome_label, **details}
            if snapshot["job_id"] is not None:
                jr = s.get(RepairJob, snapshot["job_id"])
                if jr is not None:
                    jr.status = "uncertain"
                    jr.error = f"reconciliation_required: {outcome_label}"[:2000]
            if snapshot["approval_id"] is not None:
                approvals.mark_uncertain_in_session(
                    s, int(snapshot["approval_id"]),
                    {"reconciled": outcome_label, **details},
                    error=f"reconciliation_required: {outcome_label}",
                )
            audit.append(s, ACTOR, "contribution.reconciled", full, {
                "operation_id": operation_id, "kind": "open_pr",
                "outcome": outcome_label, **details,
            })
        return {
            "operation_id": operation_id,
            "status": "reconciliation_required",
            "outcome": outcome_label,
            **details,
        }

    if len(sha_matches) > 1:
        summaries = [
            {
                "number": p.get("number"),
                "state": str(p.get("state") or "").lower(),
                "base": str((p.get("base") or {}).get("ref") or ""),
            }
            for p in sha_matches
        ]
        return _record_ambiguous(
            "ambiguous_pull_requests",
            {"candidates": summaries, "expected_base": expected_base},
        )

    if not sha_matches:
        if pulls_list:
            mismatched = [
                {
                    "number": p.get("number"),
                    "state": str(p.get("state") or "").lower(),
                    "base": str((p.get("base") or {}).get("ref") or ""),
                    "head_sha": str((p.get("head") or {}).get("sha") or "")[:12],
                }
                for p in pulls_list
            ]
            return _record_ambiguous("head_sha_mismatch", {"pulls": mismatched})

        with db.session() as s:
            row = s.get(OperationIntent, snapshot["id"])
            if row is not None:
                row.status = "failed"
                row.reconciled_at = now
                row.result = {"reconciled": "pr_absent"}
            if snapshot["job_id"] is not None:
                job_row = s.get(RepairJob, snapshot["job_id"])
                if job_row is not None and job_row.status == "uncertain" \
                        and job_row.branch and job_row.head_sha:
                    job_row.status = "branch_pushed"
            audit.append(s, ACTOR, "contribution.reconciled", full, {
                "operation_id": operation_id, "kind": "open_pr", "outcome": "absent",
            })
            s.flush()
            if snapshot["approval_id"] is not None:
                approvals.mark_executed_in_session(
                    s, int(snapshot["approval_id"]),
                    {"reconciled": "pr_absent"},
                    error="reconciled: remote pull request absent",
                    allow_uncertain=True,
                )
        return {"operation_id": operation_id, "status": "failed", "outcome": "pr_absent"}

    matched = sha_matches[0]
    pr_num = int(matched["number"])
    pr_url = str(matched.get("html_url") or "")
    p_state = str(matched.get("state") or "").lower()
    p_base = str((matched.get("base") or {}).get("ref") or "")

    is_merged: bool | None = None
    merge_sha = str(matched.get("merge_commit_sha") or "")
    if "merged" in matched:
        is_merged = bool(matched.get("merged"))
    elif "merged_at" in matched:
        is_merged = bool(matched.get("merged_at"))
    elif p_state == "open":
        is_merged = False
    if (p_state == "closed" and is_merged is None) or (is_merged and not merge_sha):
        detail = await reader.get_json(
            f"/repos/{quote(owner)}/{quote(name)}/pulls/{pr_num}", allow=(404,)
        )
        if isinstance(detail, dict):
            if is_merged is None:
                is_merged = bool(detail.get("merged") or detail.get("merged_at"))
            merge_sha = str(detail.get("merge_commit_sha") or merge_sha)

    if not p_base or p_base != expected_base:
        return _record_ambiguous(
            "wrong_base_branch",
            {"pr": pr_num, "base": p_base, "expected_base": expected_base},
        )
    if is_merged is None or p_state not in ("open", "closed"):
        return _record_ambiguous(
            "ambiguous_pr_state",
            {"pr": pr_num, "state": p_state},
        )

    if is_merged:
        with db.session() as s:
            row = s.get(OperationIntent, snapshot["id"])
            if row is not None:
                row.status = "succeeded"
                row.reconciled_at = now
                row.result = {
                    "number": pr_num, "html_url": pr_url,
                    "state": "closed", "merged": True, "merge_sha": merge_sha,
                }
            if snapshot["job_id"] is not None:
                job_row = s.get(RepairJob, snapshot["job_id"])
                if job_row is not None:
                    job_row.status = "merged"
                    job_row.pr_number = pr_num
                    job_row.pr_url = pr_url
                    job_row.merge_sha = merge_sha or job_row.merge_sha
                    if job_row.finding_id:
                        f = s.get(ScanFinding, job_row.finding_id)
                        if f is not None:
                            f.status = "fixed"
            audit.append(s, ACTOR, "contribution.reconciled", full, {
                "operation_id": operation_id, "kind": "open_pr",
                "outcome": "closed_merged", "pr": pr_num, "merge_sha": merge_sha,
            })
            s.flush()
            if snapshot["approval_id"] is not None:
                approvals.mark_executed_in_session(
                    s, int(snapshot["approval_id"]),
                    {"number": pr_num, "html_url": pr_url, "merged": True, "merge_sha": merge_sha},
                    allow_uncertain=True,
                )
        return {
            "operation_id": operation_id, "status": "succeeded",
            "outcome": "closed_merged", "pr": pr_num, "merge_sha": merge_sha,
        }

    if p_state == "closed":
        with db.session() as s:
            row = s.get(OperationIntent, snapshot["id"])
            if row is not None:
                row.status = "failed"
                row.reconciled_at = now
                row.result = {
                    "reconciled": "pr_closed_unmerged", "number": pr_num, "html_url": pr_url,
                }
            if snapshot["job_id"] is not None:
                job_row = s.get(RepairJob, snapshot["job_id"])
                if job_row is not None and job_row.status == "uncertain" \
                        and job_row.branch and job_row.head_sha:
                    job_row.status = "branch_pushed"
                    job_row.pr_number = None
                    job_row.error = f"reconciled: remote PR #{pr_num} closed without merge"[:2000]
            audit.append(s, ACTOR, "contribution.reconciled", full, {
                "operation_id": operation_id, "kind": "open_pr",
                "outcome": "pr_closed_unmerged", "pr": pr_num,
            })
            s.flush()
            if snapshot["approval_id"] is not None:
                approvals.mark_executed_in_session(
                    s, int(snapshot["approval_id"]),
                    {"reconciled": "pr_closed_unmerged", "number": pr_num},
                    error=f"reconciled: remote pull request #{pr_num} closed without merge",
                    allow_uncertain=True,
                )
        return {
            "operation_id": operation_id, "status": "failed",
            "outcome": "pr_closed_unmerged", "pr": pr_num,
        }

    with db.session() as s:
        row = s.get(OperationIntent, snapshot["id"])
        if row is not None:
            row.status = "succeeded"
            row.reconciled_at = now
            row.result = {
                "number": pr_num, "html_url": pr_url,
                "state": "open", "base": p_base,
            }
        if snapshot["job_id"] is not None:
            job_row = s.get(RepairJob, snapshot["job_id"])
            if job_row is not None:
                job_row.status = "pr_opened"
                job_row.pr_number = pr_num
                job_row.pr_url = pr_url
        audit.append(s, ACTOR, "contribution.reconciled", full, {
            "operation_id": operation_id, "kind": "open_pr",
            "outcome": "open", "pr": pr_num,
        })
        s.flush()
        if snapshot["approval_id"] is not None:
            approvals.mark_executed_in_session(
                s, int(snapshot["approval_id"]),
                {"number": pr_num, "html_url": pr_url},
                allow_uncertain=True,
            )
    return {"operation_id": operation_id, "status": "succeeded", "outcome": "open", "pr": pr_num}


async def open_approved_pr(
    settings: Settings,
    db: Database,
    job_id: int,
    *,
    writer: GitHubWriter,
    reader: GitHubClient,
    approval_id: int | None = None,
) -> RepairOutcome:
    """Open a pull request from an already-pushed verified branch (never merges)."""
    policy = WritePolicy(settings, db)
    policy.check_stop()
    policy.require_audit_intact()

    job, repo, finding = _job_context(db, job_id)
    full, base = repo.full_name, repo.default_branch or "main"
    _ensure_no_uncertain(db, full)

    if job.status not in ("branch_pushed", "awaiting_approval") or not job.branch \
            or not job.head_sha or not job.diff_hash or not job.base_sha:
        raise RepairError(
            f"repair job {job_id} has no pushed branch ready for PR (status {job.status})"
        )
    valid, reasons = validate_verification_evidence(
        job.verification, expected_base_sha=job.base_sha, expected_diff_hash=job.diff_hash
    )
    if not valid:
        raise RepairError("verification evidence invalid: " + "; ".join(reasons[:5]))
    if not policy.has_audit_event(
        "contribution.pushed", full, job_id=job_id,
        branch=job.branch, commit_sha=job.head_sha,
    ):
        raise PolicyViolation(
            f"prerequisite audit record contribution.pushed missing for job {job_id}"
        )

    live_head = await writer.ref_sha(full, job.branch)
    if live_head != job.head_sha:
        raise RepairError(
            f"remote branch {job.branch} moved ({live_head} != {job.head_sha}); refusing PR"
        )

    stats = job.change_stats or {}
    gate_data = dict(job.gate or {})
    job_category = (
        finding.category
        if finding is not None
        else str(
            gate_data.get("category")
            or ("tests" if job.job_kind == "improvement" else "lint")
        )
    )
    decision = policy.autonomy.decide_publish(
        full,
        category=job_category,
        risk_tier=job.risk_tier or "critical",
        files=int(stats.get("files", 0)),
        lines=int(stats.get("lines", 0)),
    )
    if decision.permission == "deny":
        raise PolicyViolation(
            f"open_pr on {full} is not permitted: " + "; ".join(decision.reasons[-2:])
        )

    claimed_id: int | None = None
    claimed_pin = job.head_sha
    parent_sha = job.commit_parent_sha or job.base_sha
    operation_id = uuid.uuid4().hex
    if decision.permission == "approval" or approval_id is not None:
        claimed = approvals.claim_atomic(
            db,
            approval_id,
            kind="open_pr",
            repository=full,
            pin=job.head_sha,
            subject_id=job_id,
            branch=job.branch,
            commit_sha=job.head_sha,
            parent_sha=parent_sha,
            base_sha=job.base_sha,
            diff_hash=job.diff_hash,
            intent_operation_id=operation_id,
            intent_job_id=job_id,
            intent_payload={"base": base},
        )
        if claimed is None:
            raise PolicyViolation(
                f"open_pr on {full} needs an unexpired, unused approval pinned to "
                f"commit {job.head_sha[:12]}"
            )
        claimed_id = int(claimed["id"])
        claimed_pin = str(claimed["pin"])
    else:
        with db.session() as s:
            s.add(OperationIntent(
                operation_id=operation_id,
                kind="open_pr",
                status="executing",
                repository=full.lower(),
                job_id=job_id,
                approval_id=None,
                branch=job.branch,
                base_sha=job.base_sha,
                parent_sha=parent_sha,
                commit_sha=job.head_sha,
                diff_hash=job.diff_hash,
                payload={"base": base},
            ))
            jr = s.get(RepairJob, job_id)
            if jr is not None:
                jr.last_operation_id = operation_id

    is_imp = job.job_kind == "improvement"
    rule, tool, path, summary_msg = _job_metadata(job, finding)
    risk = RiskAssessment(job.risk_tier or "critical", list(job.risk_reasons or []))
    ctx_finding = FindingContext(
        tool, rule, finding.severity if finding else "info",
        summary_msg, path, finding.line if finding else None,
    )
    body = pr_body_from_job(ctx_finding, job, risk)
    outcome = RepairOutcome(
        job_id, job.status, job.risk_tier, branch=job.branch, head_sha=job.head_sha,
        operation_id=operation_id,
    )
    pr_prefix = f"improve({tool})" if is_imp else "fix"
    try:
        pr = await writer.open_pull_request(
            full,
            job.branch,
            base,
            f"{pr_prefix}: {rule} in {path or full} (NEXUS)"[:240],
            body,
            pin=claimed_pin,
            head_sha=job.head_sha,
            parent_sha=parent_sha,
            base_sha=job.base_sha,
            diff_hash=job.diff_hash,
            claimed_approval_id=claimed_id,
        )
        pr_num = int(pr["number"])
        pr_url = str(pr["html_url"])
        with db.session() as s:
            audit_ev = audit.append(s, ACTOR, "repair.pr_opened", full, {
                "job_id": job_id, "pr": pr_num, "branch": job.branch,
                "commit_sha": job.head_sha, "approval_id": claimed_id, "risk": risk.tier,
            })
            ir = s.scalars(
                select(OperationIntent).where(OperationIntent.operation_id == operation_id)
            ).first()
            if ir is not None:
                ir.status = "succeeded"
                ir.audit_event_id = audit_ev.id
                ir.result = {"number": pr_num, "html_url": pr_url, "state": "open", "base": base}
            jr = s.get(RepairJob, job_id)
            if jr is not None:
                jr.status = "pr_opened"
                jr.pr_number = pr_num
                jr.pr_url = pr_url
                jr.last_operation_id = operation_id
            s.flush()
            if claimed_id is not None:
                approvals.mark_executed_in_session(
                    s, claimed_id, {"number": pr_num, "html_url": pr_url}
                )
    except RateLimitExhausted as exc:
        _record_rate_limited_intent(
            db,
            operation_id,
            approval_id=claimed_id,
            kind="open_pr",
            full_name=full,
            pin=claimed_pin,
            job_id=job_id,
            branch=job.branch,
            commit_sha=job.head_sha,
            parent_sha=parent_sha,
            base_sha=job.base_sha,
            diff_hash=job.diff_hash,
            error=str(exc),
        )
        raise
    except GitHubError as exc:
        if exc.status == 0 or exc.status >= 500:
            _record_uncertain_intent(
                db, operation_id, job_id=job_id, approval_id=claimed_id, full_name=full,
                error=f"uncertain open_pr after HTTP {exc.status}: {exc}",
            )
            outcome.status, outcome.reasons = "uncertain", [str(exc)]
            return outcome
        _record_failed_intent(db, operation_id, approval_id=claimed_id, error=str(exc))
        raise
    except PolicyViolation as exc:
        _record_failed_intent(
            db, operation_id, approval_id=claimed_id, error=f"refused by policy: {exc}"
        )
        raise
    except BaseException as exc:
        _record_uncertain_intent(
            db, operation_id, job_id=job_id, approval_id=claimed_id, full_name=full,
            error=f"interrupted open_pr ({exc.__class__.__name__}): {exc}",
        )
        if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt)):
            raise
        outcome.status, outcome.reasons = "uncertain", [str(exc)]
        return outcome

    outcome.status = "pr_opened"
    outcome.pr_url = pr_url
    outcome.reasons = [f"opened pull request #{pr_num}"]
    announce(settings, db, job_id, "pr_opened")
    return outcome


async def _base_text(reader: GitHubClient, full: str, path: str, sha: str) -> str:
    data = await reader.get_json(f"/repos/{full}/contents/{quote(path, safe='/')}", {"ref": sha},
                                 allow=(404,))
    if data is None:
        return ""  # created by the patch
    if not isinstance(data, dict) or data.get("encoding") != "base64":
        raise RepairError(f"cannot read {path} at the verified base to check the patch")
    return normalise(base64.b64decode(str(data.get("content", ""))).decode("utf-8"))


async def check_patch_integrity(reader: GitHubClient, full: str, job: RepairJob) -> None:
    """What is committed must be exactly the diff that was verified and approved: the stored
    diff must match its hash, and the stored file contents must produce that same diff."""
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


def recover_interrupted_repairs(db: Database, *, older_than: timedelta = timedelta(hours=6),
                                now: datetime | None = None) -> int:
    """Repairs still `generating`/`verifying` long after their last update were cut off."""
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


async def recover_stale_executing_operations(
    db: Database,
    reader: GitHubClient | None = None,
    *,
    skip_repositories: set[str] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Reconcile or freeze stale `executing` OperationIntents and Approvals safely on restart."""
    skip = {r.strip().lower() for r in (skip_repositories or set()) if r}
    cur_now = now or datetime.now(UTC)
    reconciled: list[dict[str, Any]] = []
    frozen = 0

    with db.session() as s:
        executing_ops = [
            (it.operation_id, it.repository)
            for it in s.scalars(
                select(OperationIntent).where(OperationIntent.status == "executing")
                .order_by(OperationIntent.id)
            )
        ]

    for op_id, repo_name in executing_ops:
        if repo_name.lower() in skip:
            continue
        if reader is not None:
            try:
                res = await reconcile_operation_intent(db, reader, op_id)
                reconciled.append(res)
                continue
            except Exception as exc:  # noqa: BLE001 - freeze fail-closed when remote check fails
                err_msg = f"stale executing operation reconciliation deferred ({exc})"
        else:
            err_msg = "interrupted while executing; reconciliation required"

        with db.session() as s:
            ir = s.scalars(
                select(OperationIntent).where(OperationIntent.operation_id == op_id)
            ).first()
            if ir is not None and ir.status == "executing":
                ir.status = "uncertain"
                ir.error = err_msg[:2000]
                if ir.job_id is not None:
                    jr = s.get(RepairJob, ir.job_id)
                    if jr is not None:
                        jr.status = "uncertain"
                        jr.error = err_msg[:2000]
                if ir.approval_id is not None:
                    approvals.mark_uncertain_in_session(s, ir.approval_id, error=err_msg)
                audit.append(s, ACTOR, "contribution.uncertain", ir.repository, {
                    "operation_id": op_id, "approval_id": ir.approval_id,
                    "error": err_msg[:300],
                })
                frozen += 1

    with db.session() as s:
        stale_approvals = list(s.scalars(
            select(Approval).where(Approval.status == "executing").order_by(Approval.id)
        ))
        stale_info = [
            (ap.id, ap.repository, ap.kind)
            for ap in stale_approvals
            if ap.repository.lower() not in skip
        ]

    for ap_id, repo_name, _kind in stale_info:
        with db.session() as s:
            latest = s.scalars(
                select(OperationIntent)
                .where(OperationIntent.approval_id == ap_id)
                .order_by(OperationIntent.id.desc())
            ).first()
            latest_op_id = latest.operation_id if latest is not None else None
            latest_status = latest.status if latest is not None else None
        if latest_op_id is not None and latest_status in ("succeeded", "failed"):
            with db.session() as s:
                row = s.scalars(
                    select(OperationIntent).where(OperationIntent.operation_id == latest_op_id)
                ).first()
                if row is None:
                    continue
                snap = {
                    "id": row.id,
                    "operation_id": row.operation_id,
                    "kind": row.kind,
                    "status": row.status,
                    "repository": row.repository,
                    "job_id": row.job_id,
                    "approval_id": row.approval_id,
                    "branch": row.branch,
                    "base_sha": row.base_sha,
                    "parent_sha": row.parent_sha,
                    "commit_sha": row.commit_sha,
                    "diff_hash": row.diff_hash,
                    "payload": dict(row.payload or {}),
                    "result": dict(row.result or {}),
                    "error": row.error,
                }
            res = _repair_finalized_intent_mismatch(db, snap, cur_now)
            reconciled.append(res)
            continue

        with db.session() as s:
            ap = s.get(Approval, ap_id)
            if ap is not None and ap.status == "executing":
                approvals.mark_uncertain_in_session(
                    s, ap_id, error="stale executing approval frozen for reconciliation"
                )
                audit.append(s, ACTOR, "contribution.uncertain", repo_name, {
                    "approval_id": ap_id,
                    "error": "stale executing approval without finalized intent",
                })
                frozen += 1

    return {"reconciled": reconciled, "frozen": frozen}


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


async def merge_approved_pr(
    settings: Settings,
    db: Database,
    job_id: int,
    *,
    writer: GitHubWriter,
    reader: GitHubClient,
    approval_id: int | None = None,
) -> RepairOutcome:
    """Merge an open PR through the merge gate without deleting remote branches automatically."""
    policy = WritePolicy(settings, db)
    policy.check_stop()
    policy.require_audit_intact()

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
        parent_sha = job.commit_parent_sha or job.base_sha
        base_sha = job.base_sha
        diff_hash = job.diff_hash
        gi_parts = (repo.full_name, repo.default_branch, job.pr_number, job.branch,
                    job.head_sha, risk_tier,
                    validate_verification_evidence(
                        job.verification, expected_base_sha=job.base_sha,
                        expected_diff_hash=job.diff_hash,
                    )[0])
        finding_id, pr_url, prev_gate = job.finding_id, job.pr_url, dict(job.gate or {})

    _ensure_no_uncertain(db, full)
    decision = policy.autonomy.decide_merge(full, risk_tier)
    outcome = RepairOutcome(job_id, "pr_opened", risk_tier, pr_url=pr_url,
                            branch=gi_parts[3], head_sha=gi_parts[4])
    if decision.permission == "deny":
        outcome.reasons = ["left for people to review: " + "; ".join(decision.reasons[-2:])]
        return outcome
    head_sha = gi_parts[4]
    if decision.permission == "approval" and policy.autonomy.approved(
        "merge", full, head_sha, branch=gi_parts[3], commit_sha=head_sha,
        parent_sha=parent_sha, base_sha=base_sha, diff_hash=diff_hash,
    ) is None:
        latest = approvals.find(db, "merge", full, head_sha)
        if latest is not None and latest["status"] in ("rejected", "failed", "uncertain"):
            outcome.reasons = [f"merge {latest['status']} (approval #{latest['id']}); "
                               "the PR is left open for people"]
            return outcome
        req_id = _ask(db, settings, full, ApprovalRequest(
            kind="merge", repository=full, pin=head_sha, subject_id=job_id,
            branch=gi_parts[3], commit_sha=head_sha, parent_sha=parent_sha,
            base_sha=base_sha, diff_hash=diff_hash,
            risk_tier=risk_tier, title=f"Merge NEXUS PR #{gi_parts[2]} in {full}",
            details={"pr_url": pr_url, "why": decision.reasons, "files": len(files)}))
        outcome.reasons = [f"waiting for merge approval #{req_id}"]
        return outcome

    gi = GateInput(*gi_parts, files, await writer.login(),
                   parent_sha=parent_sha, base_sha=base_sha, diff_hash=diff_hash)
    gate = await evaluate(reader, policy, gi)
    _update(db, job_id, gate=gate.to_dict())
    outcome.reasons = gate.reasons
    if not gate.allowed:
        if not gate.pending and prev_gate.get("reasons") != gate.reasons:
            await writer.comment(gi.full_name, gi.pr_number,
                                 "NEXUS merge gate: not merging.\n\n" +
                                 "\n".join(f"- {r}" for r in gate.reasons))
        return outcome

    claimed_id: int | None = None
    operation_id = uuid.uuid4().hex
    outcome.operation_id = operation_id
    if decision.permission == "approval":
        claimed = approvals.claim_atomic(
            db, approval_id, kind="merge", repository=full, pin=head_sha,
            subject_id=job_id, branch=gi.branch, commit_sha=head_sha,
            parent_sha=parent_sha, base_sha=base_sha, diff_hash=diff_hash,
            intent_operation_id=operation_id,
            intent_job_id=job_id,
        )
        if claimed is None:
            outcome.reasons = ["merge approval was already claimed, expired, or mismatched"]
            return outcome
        claimed_id = int(claimed["id"])
    else:
        with db.session() as s:
            s.add(OperationIntent(
                operation_id=operation_id,
                kind="merge",
                status="executing",
                repository=full.lower(),
                job_id=job_id,
                approval_id=None,
                branch=gi.branch,
                base_sha=base_sha,
                parent_sha=parent_sha,
                commit_sha=head_sha,
                diff_hash=diff_hash,
            ))
            jr = s.get(RepairJob, job_id)
            if jr is not None:
                jr.last_operation_id = operation_id

    try:
        merge_sha = await writer.merge_pull_request(
            gi.full_name,
            gi.pr_number,
            gi.head_sha,
            f"fix: NEXUS repair job {job_id}",
            branch=gi.branch,
            parent_sha=parent_sha,
            base_sha=base_sha,
            diff_hash=diff_hash,
            claimed_approval_id=claimed_id,
        )
        with db.session() as s:
            audit_ev = audit.append(s, ACTOR, "repair.merged", gi.full_name, {
                "job_id": job_id, "pr": gi.pr_number, "merge_sha": merge_sha,
                "approved": decision.permission == "approval", "approval_id": claimed_id,
            })
            ir = s.scalars(
                select(OperationIntent).where(OperationIntent.operation_id == operation_id)
            ).first()
            if ir is not None:
                ir.status = "succeeded"
                ir.audit_event_id = audit_ev.id
                ir.result = {"merge_sha": merge_sha, "pr": gi.pr_number}
            jr = s.get(RepairJob, job_id)
            if jr is not None:
                jr.status = "merged"
                jr.merge_sha = merge_sha
                jr.last_operation_id = operation_id
            if finding_id:
                f_row = s.get(ScanFinding, finding_id)
                if f_row is not None:
                    f_row.status = "fixed"
            s.flush()
            if claimed_id is not None:
                approvals.mark_executed_in_session(
                    s, claimed_id, {"merged": True, "merge_sha": merge_sha}
                )
    except RateLimitExhausted as exc:
        _record_rate_limited_intent(
            db,
            operation_id,
            approval_id=claimed_id,
            kind="merge",
            full_name=full,
            pin=head_sha,
            job_id=job_id,
            branch=gi.branch,
            commit_sha=head_sha,
            parent_sha=parent_sha or "",
            base_sha=base_sha or "",
            diff_hash=diff_hash or "",
            error=str(exc),
        )
        raise
    except GitHubError as exc:
        if exc.status == 0 or exc.status >= 500:
            _record_uncertain_intent(
                db, operation_id, job_id=job_id, approval_id=claimed_id, full_name=full,
                error=f"uncertain merge after HTTP {exc.status}: {exc}",
            )
            outcome.status, outcome.reasons = "uncertain", [str(exc)]
            return outcome
        _record_failed_intent(db, operation_id, approval_id=claimed_id, error=str(exc))
        raise
    except PolicyViolation as exc:
        _record_failed_intent(
            db, operation_id, approval_id=claimed_id, error=f"refused by policy: {exc}"
        )
        raise
    except BaseException as exc:
        _record_uncertain_intent(
            db, operation_id, job_id=job_id, approval_id=claimed_id, full_name=full,
            error=f"interrupted merge ({exc.__class__.__name__}): {exc}",
        )
        if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt)):
            raise
        outcome.status, outcome.reasons = "uncertain", [str(exc)]
        return outcome

    outcome.status, outcome.merge_sha = "merged", merge_sha
    outcome.operation_id = operation_id
    announce(settings, db, job_id, "merged")
    return outcome


async def try_merge(settings: Settings, db: Database, job_id: int, *, writer: GitHubWriter,
                    reader: GitHubClient) -> RepairOutcome:
    """Compatibility wrapper forwarding to decoupled `merge_approved_pr`."""
    return await merge_approved_pr(settings, db, job_id, writer=writer, reader=reader)
