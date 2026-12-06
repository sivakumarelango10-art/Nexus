"""Repository scan orchestration (Phase 2): clone → profile → secrets → sandboxed scanners."""

from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select

from nexus import audit
from nexus.config import Settings
from nexus.db.models import Repository, RepositoryScan, ScanFinding
from nexus.db.session import Database
from nexus.execution.sandbox import DockerSandbox, SandboxError, SandboxLimits
from nexus.intelligence.findings import SEVERITIES, Finding, health_score
from nexus.intelligence.profile import NodeProject, PythonProject, build_profile
from nexus.intelligence.scanners import ScanStep, node_steps, python_steps
from nexus.intelligence.secrets_scan import scan_secrets
from nexus.workspace.clones import CloneError, ensure_clone

log = logging.getLogger(__name__)
ACTOR = "scanner"


class ScanError(RuntimeError):
    pass


@dataclass
class ScanReport:
    scan_id: int
    full_name: str
    status: str
    head_sha: str | None
    health_score: int | None
    counts: dict[str, int]
    steps: list[dict[str, object]]
    coverage: float = 1.0
    error: str | None = None

    def to_dict(self) -> dict[str, object]:
        return self.__dict__.copy()


@dataclass
class Analysis:
    findings: list[Finding]
    steps: list[dict[str, object]]
    profile: dict[str, object]

    @property
    def coverage(self) -> float:
        return coverage_of(self.steps)


def dedupe(findings: list[Finding]) -> list[Finding]:
    unique: dict[tuple[str, int | None], Finding] = {}
    for f in findings:
        unique.setdefault((f.fingerprint, f.line), f)
    return list(unique.values())


def coverage_of(step_log: list[dict[str, object]]) -> float:
    analysis_steps = [x for x in step_log if x.get("analysis", True)]
    executed = [x for x in analysis_steps if "skipped" not in x and not x.get("timed_out")]
    return round(len(executed) / len(analysis_steps), 2) if analysis_steps else 1.0


def analyze_tree(settings: Settings, root: Path, deep: bool,
                 sandbox: DockerSandbox | None = None) -> Analysis:
    """Profile + secret scan + sandboxed scanners for a working tree. Raises SandboxError."""
    profile = build_profile(root)
    findings = list(scan_secrets(root))
    step_log: list[dict[str, object]] = []
    steps = plan_steps(profile.python, profile.node, deep)
    if steps:
        box = sandbox or DockerSandbox(SandboxLimits(
            cpus=settings.sandbox_cpus, memory=settings.sandbox_memory,
            timeout_s=settings.sandbox_timeout_s))
        if not box.available():
            raise SandboxError("Docker is not available; untrusted code is never run on host")
        images = sorted({st.image for st in steps})
        with box.session(root, images[0]) as session:
            failed_groups: set[str] = set()
            for st in steps:
                if st.group and st.group in failed_groups:
                    step_log.append({"name": st.name, "skipped": "prerequisite failed",
                                     "analysis": st.analysis})
                    continue
                result = session.step(st.name, st.image, st.script, network=st.network,
                                      timeout_s=st.timeout_s)
                step_log.append({**result.summary(), "analysis": st.analysis})
                project = st.name.split(":", 1)[-1]
                project = "" if project == "." else project
                if st.parser:
                    findings += st.parser(result, project)
                if st.required and not result.ok:
                    failed_groups.add(st.group)
    return Analysis(dedupe(findings), step_log, profile.to_dict())


def plan_steps(
    profile_python: list[PythonProject], profile_node: list[NodeProject], deep: bool
) -> list[ScanStep]:
    steps: list[ScanStep] = []
    for py in profile_python:
        steps += python_steps(py, run_tests=True)
    for node in profile_node:
        steps += node_steps(node, deep=deep)
    return steps


def _is_empty_repository(exc: Exception, size_kb: int | None) -> bool:
    """GitHub lists a default branch even for a repository with no commits; cloning it then
    fails with "Remote branch ... not found". Only that case, on a 0 KB repository, is empty."""
    return (isinstance(exc, CloneError) and not size_kb
            and "not found in upstream" in str(exc))


def scan_repository(settings: Settings, db: Database, full_name: str, *, deep: bool = False,
                    sandbox: DockerSandbox | None = None) -> ScanReport:
    with db.session() as s:
        repo = s.scalars(select(Repository).where(Repository.full_name == full_name)).first()
        if repo is None:
            raise ScanError(f"{full_name} is not in the inventory; run `nexus discover` first")
        if repo.access_status != "accessible" or not repo.default_branch:
            raise ScanError(f"{full_name} is not accessible or is empty")
        repo_id, branch, size_kb = repo.id, repo.default_branch, repo.size_kb
        scan = RepositoryScan(repository_id=repo_id, deep=deep)
        s.add(scan)
        s.flush()
        scan_id = scan.id
        audit.append(s, ACTOR, "scan.started", full_name, {"scan_id": scan_id, "deep": deep})

    findings: list[Finding] = []
    step_log: list[dict[str, object]] = []
    head_sha: str | None = None
    error: str | None = None
    status = "succeeded"
    profile_dict: dict[str, object] = {}
    try:
        clone = ensure_clone(settings.workspace_dir, full_name, branch, size_kb,
                             settings.max_repo_size_mb)
        head_sha = clone.head_sha
        analysis = analyze_tree(settings, clone.path, deep, sandbox)
        findings, step_log, profile_dict = analysis.findings, analysis.steps, analysis.profile
    except (CloneError, SandboxError) as exc:
        if _is_empty_repository(exc, size_kb):
            status, error = "empty", "the repository has no commits yet; nothing to scan"
            log.info("scan of %s skipped: repository is empty", full_name)
        else:
            status, error = "failed", str(exc)
            log.error("scan of %s failed: %s", full_name, exc)

    findings = dedupe(findings)
    coverage = coverage_of(step_log)
    if status == "succeeded" and coverage < 1.0:
        status = "partial"  # some analysis did not run: never report a clean bill of health
    score = health_score(findings) if status in ("succeeded", "partial") else None
    counts = dict(Counter(f"{f.confidence}:{f.severity}" for f in findings))

    with db.session() as s:
        scan_row = s.get(RepositoryScan, scan_id)
        repo_row = s.get(Repository, repo_id)
        if scan_row is None or repo_row is None:
            raise ScanError("scan or repository row disappeared")
        scan_row.finished_at = datetime.now(UTC)
        scan_row.status = status
        scan_row.head_sha = head_sha
        scan_row.profile = profile_dict
        scan_row.steps = step_log
        scan_row.summary = {"counts": counts, "total": len(findings), "coverage": coverage}
        scan_row.health_score = score
        scan_row.error = error
        previous = {
            f.fingerprint: f for f in s.scalars(
                select(ScanFinding).where(ScanFinding.repository_id == repo_id,
                                          ScanFinding.status.in_(("open", "fixing"))))
        }
        seen: set[str] = set()
        for f in findings:
            first_seen = previous[f.fingerprint].first_seen_at if f.fingerprint in previous \
                else datetime.now(UTC)
            status_value = previous[f.fingerprint].status if f.fingerprint in previous else "open"
            s.add(ScanFinding(scan_id=scan_id, repository_id=repo_id, tool=f.tool, rule=f.rule,
                              severity=f.severity, confidence=f.confidence, category=f.category,
                              message=f.message, path=f.path, line=f.line,
                              fingerprint=f.fingerprint, first_seen_at=first_seen,
                              status=status_value))
            seen.add(f.fingerprint)
        if status == "succeeded":  # only a complete scan may close old findings
            for fp, old in previous.items():
                if fp not in seen:
                    old.status = "fixed"  # no longer reproduced on the current head
        if status in ("succeeded", "partial"):
            repo_row.health_score = score
            repo_row.last_scanned_at = datetime.now(UTC)
        elif status == "empty":  # checked: the daily planner moves on to other repositories
            repo_row.health_score = None
            repo_row.last_scanned_at = datetime.now(UTC)
        audit.append(s, ACTOR, "scan.finished", full_name,
                     {"scan_id": scan_id, "status": status, "health": score, "counts": counts,
                      "coverage": coverage,
                      "head_sha": head_sha, "error": error})
    return ScanReport(scan_id, full_name, status, head_sha, score, counts, step_log,
                      coverage, error)


def open_findings(
    db: Database, full_name: str, min_confidence: str = "probable"
) -> list[ScanFinding]:
    order = ["confirmed", "probable", "smell", "info"]
    allowed = order[: order.index(min_confidence) + 1]
    with db.session() as s:
        repo = s.scalars(select(Repository).where(Repository.full_name == full_name)).first()
        if repo is None:
            return []
        latest = s.scalars(select(RepositoryScan.id).where(
            RepositoryScan.repository_id == repo.id,
            RepositoryScan.status.in_(("succeeded", "partial"))
        ).order_by(RepositoryScan.id.desc()).limit(1)).first()
        if latest is None:
            return []
        rows = list(s.scalars(select(ScanFinding).where(
            ScanFinding.scan_id == latest, ScanFinding.confidence.in_(allowed),
            ScanFinding.status.in_(("open", "fixing")),
        )))
    rank = {sev: i for i, sev in enumerate(SEVERITIES)}
    return sorted(rows, key=lambda f: (order.index(f.confidence), rank.get(f.severity, 9), f.id))
