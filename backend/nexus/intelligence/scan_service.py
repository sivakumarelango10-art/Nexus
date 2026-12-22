"""Repository scan orchestration (Phase 2): clone → profile → secrets → sandboxed scanners."""

from __future__ import annotations

import contextlib
import inspect
import logging
import os
import re
import threading
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from nexus import audit
from nexus.config import Settings
from nexus.core.policy import WritePolicy
from nexus.db.models import Repository, RepositoryScan, ScanFinding
from nexus.db.session import Database
from nexus.execution.depcache import DependencyCache, ineligible, is_integrity_error
from nexus.execution.sandbox import (
    DockerSandbox,
    SandboxError,
    SandboxLimits,
    SandboxSession,
    SandboxUnavailable,
    StepResult,
)
from nexus.intelligence.coverage import capped_health, coverage_of, coverage_report
from nexus.intelligence.findings import SEVERITIES, Finding, health_score
from nexus.intelligence.profile import JavaProject, NodeProject, PythonProject, build_profile
from nexus.intelligence.scanners import (
    PYTEST_COLLECT_START,
    ScanStep,
    java_steps,
    node_steps,
    python_steps,
    static_java_findings,
    static_node_findings,
    validate_step_output,
)
from nexus.intelligence.secrets_scan import load_fingerprint_key, scan_secrets
from nexus.orchestrator import conditions
from nexus.workspace.clones import CloneError, ensure_clone

log = logging.getLogger(__name__)
ACTOR = "scanner"


class ScanError(RuntimeError):
    pass


class ScanCancelled(RuntimeError):
    """A person asked to stop this scan; stops between or during cancel-aware sandbox steps."""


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
    result: str = ""  # clean | findings | partial | empty | failed
    confidence: str = ""  # high | medium | low | none

    def to_dict(self) -> dict[str, object]:
        return self.__dict__.copy()


@dataclass
class Analysis:
    findings: list[Finding]
    steps: list[dict[str, object]]
    profile: dict[str, object]
    secret_scan_meta: dict[str, object] = field(default_factory=dict)

    @property
    def coverage(self) -> float:
        return coverage_of(self.steps)


def dedupe(findings: list[Finding]) -> list[Finding]:
    unique: dict[tuple[str, int | None], Finding] = {}
    for f in findings:
        unique.setdefault((f.fingerprint, f.line), f)
    return list(unique.values())


DOCKER_DOWN = "Docker is not available; untrusted code is never run on host"
PhaseHook = Callable[[str], None]
CancelCheck = Callable[[], bool]


def _accepts_kw(fn: object, name: str) -> bool:
    with contextlib.suppress(TypeError, ValueError):
        sig = inspect.signature(fn)  # type: ignore[arg-type]
        return any(
            p.kind == inspect.Parameter.VAR_KEYWORD or p.name == name
            for p in sig.parameters.values()
        )
    return False


def _cancelled(cancel_event: threading.Event | None,
               should_cancel: CancelCheck | None) -> bool:
    return bool((cancel_event is not None and cancel_event.is_set())
                or (should_cancel is not None and should_cancel()))


_MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)")
_DOC_FILE_EXTS = frozenset({".md", ".rst", ".txt", ".adoc"})
_SKIP_DOC_DIRS = frozenset({".git", "node_modules", ".nexus", ".venv", "venv", "__pycache__"})


def _check_documentation_tree(root: Path) -> tuple[dict[str, object], list[Finding]]:
    """Read-only verification of documentation-only trees (UTF-8, non-empty, local links)."""
    started_at = datetime.now(UTC).isoformat()
    root_res = root.resolve()
    doc_files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root_res):
        dirnames[:] = sorted(
            d for d in dirnames if d not in _SKIP_DOC_DIRS and not d.startswith(".")
        )
        for name in sorted(filenames):
            p = Path(dirpath) / name
            if p.is_symlink():
                continue
            if p.suffix.lower() in _DOC_FILE_EXTS or (
                name.upper().startswith("README") and p.suffix == ""
            ):
                doc_files.append(p)

    doc_findings: list[Finding] = []
    non_empty = 0
    for df in doc_files:
        rel = df.resolve().relative_to(root_res).as_posix()
        try:
            raw = df.read_bytes()
            text = raw.decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            doc_findings.append(Finding(
                "doc-check", "invalid-encoding", "medium", "confirmed", "lint",
                f"documentation file is not valid UTF-8: {exc}", rel, 1,
            ))
            continue
        if text.strip():
            non_empty += 1
        if df.suffix.lower() == ".md":
            for lineno, line in enumerate(text.splitlines(), 1):
                for m in _MD_LINK_RE.finditer(line):
                    target = m.group(1).strip().strip("<>")
                    if (
                        not target
                        or target.startswith("#")
                        or "://" in target
                        or target.startswith(("mailto:", "tel:"))
                    ):
                        continue
                    rel_part = target.split("#", 1)[0].split("?", 1)[0].strip()
                    if not rel_part:
                        continue
                    resolved = (root_res / rel_part[1:] if rel_part.startswith("/")
                                else (df.parent / rel_part)).resolve()
                    if not resolved.is_relative_to(root_res) or not resolved.exists():
                        doc_findings.append(Finding(
                            "doc-check", "broken-doc-link", "medium", "confirmed", "lint",
                            f"broken local documentation link target {target!r}", rel, lineno,
                        ))
    if not doc_files or non_empty == 0:
        doc_findings.append(Finding(
            "doc-check", "empty-docs", "low", "confirmed", "lint",
            "documentation repository has no non-empty documentation files", None, None,
        ))
    completed_at = datetime.now(UTC).isoformat()
    passed = len(doc_findings) == 0
    step: dict[str, object] = {
        "name": "doc-check:.",
        "tool": "doc-check",
        "tool_version": "builtin",
        "category": "documentation",
        "exit_code": 0 if passed else 1,
        "timed_out": False,
        "output_valid": True,
        "started_at": started_at,
        "completed_at": completed_at,
        "duration_s": 0.01,
        "image": "host-read-only",
        "output_summary": (
            f"verified {len(doc_files)} documentation file(s)"
            if passed
            else f"{len(doc_findings)} documentation issue(s)"
        ),
        "analysis": True,
    }
    return step, doc_findings


def analyze_tree(settings: Settings, root: Path, deep: bool,
                 sandbox: DockerSandbox | None = None,
                 on_phase: PhaseHook | None = None,
                 should_cancel: CancelCheck | None = None,
                 cache: DependencyCache | None = None,
                 repository: str | None = None,
                 cancel_event: threading.Event | None = None) -> Analysis:
    """Profile + secret scan + sandboxed scanners for a working tree. Raises SandboxError."""
    if _cancelled(cancel_event, should_cancel):
        raise ScanCancelled("cancelled before profiling")
    profile = build_profile(root)
    sec_started = datetime.now(UTC).isoformat()
    findings = list(scan_secrets(root, key=load_fingerprint_key(settings.data_dir)))
    sec_completed = datetime.now(UTC).isoformat()
    sec_meta: dict[str, object] = {
        "tool": "nexus-secrets",
        "tool_version": "builtin",
        "exit_code": 0,
        "timed_out": False,
        "output_valid": True,
        "started_at": sec_started,
        "completed_at": sec_completed,
        "image": "host-read-only",
        "output_summary": f"secret scan findings={len(findings)}",
    }
    for node in profile.node:
        findings += static_node_findings(node)
    step_log: list[dict[str, object]] = []
    if profile.docs_only:
        doc_step, doc_findings = _check_documentation_tree(root)
        step_log.append(doc_step)
        findings += doc_findings
    java_plan: list[ScanStep] = []
    java_image = getattr(settings, "java_image", "") or ""
    java_box: DockerSandbox | None = None
    if profile.java_projects or profile.java:
        j_projects = list(profile.java_projects) or [JavaProject(path="", build_tool="maven")]
        for jp in j_projects:
            findings += static_java_findings(root, jp)
        candidate_box = sandbox or DockerSandbox(SandboxLimits(
            cpus=settings.sandbox_cpus, memory=settings.sandbox_memory,
            timeout_s=settings.sandbox_timeout_s))
        docker_ok = bool(java_image) and candidate_box.available()
        java_img_ok = docker_ok and candidate_box.image_present(java_image)
        if java_img_ok:
            java_box = candidate_box
        for jp in j_projects:
            jlabel = jp.path or "."
            built = java_steps(jp, image=java_image) if java_img_ok else []
            if built:
                java_plan.extend(built)
                if not jp.has_static_plugin:
                    now_j = datetime.now(UTC).isoformat()
                    java_plan_static = {
                        "name": f"java-static:{jlabel}",
                        "tool": "java-static",
                        "tool_version": "builtin-pattern-scan",
                        "category": "security",
                        "exit_code": 0,
                        "timed_out": False,
                        "output_valid": True,
                        "started_at": now_j,
                        "completed_at": now_j,
                        "duration_s": 0.01,
                        "image": "host-read-only",
                        "output_summary": (
                            "host pattern scan only (no SpotBugs/Checkstyle/PMD plugin declared)"
                        ),
                        "analysis": True,
                    }
                    step_log.append(java_plan_static)
            else:
                reason = (
                    "Gradle sandbox image is not configured on this host"
                    if jp.build_tool == "gradle"
                    else f"Java/Spring Boot sandbox image {java_image or '(unset)'} "
                         "is not available locally on this host"
                )
                skip_names = [f"java-compile:{jlabel}"]
                if jp.has_tests or not profile.java_projects:
                    skip_names.append(f"java-test:{jlabel}")
                skip_names.append(f"java-static:{jlabel}")
                for java_check in skip_names:
                    step_log.append({
                        "name": java_check,
                        "tool": java_check.split(":", 1)[0],
                        "skipped": reason,
                        "analysis": True,
                    })
    steps = plan_steps(profile.python, profile.node, deep) + java_plan
    if steps:
        box = java_box or sandbox or DockerSandbox(SandboxLimits(
            cpus=settings.sandbox_cpus, memory=settings.sandbox_memory,
            timeout_s=settings.sandbox_timeout_s))
        if not box.available():
            raise SandboxUnavailable(DOCKER_DOWN)
        images = sorted({st.image for st in steps})
        session_kw: dict[str, Any] = {}
        if cancel_event is not None and _accepts_kw(box.session, "cancel_event"):
            session_kw["cancel_event"] = cancel_event
        if should_cancel is not None and _accepts_kw(box.session, "should_cancel"):
            session_kw["should_cancel"] = should_cancel
        with box.session(root, images[0], **session_kw) as session:
            failed_groups: set[str] = set()
            for st in steps:
                if (st.group and st.group in failed_groups) or failed_groups & set(st.needs):
                    step_log.append({"name": st.name, "skipped": "prerequisite failed",
                                     "analysis": st.analysis})
                    continue
                if _cancelled(cancel_event, should_cancel):
                    raise ScanCancelled(f"cancelled before {st.name}")
                if on_phase:
                    on_phase("installing" if not st.analysis else "scanning")
                started_at = datetime.now(UTC).isoformat()
                result, cache_note = _run_step(
                    session, st, root, cache, repository,
                    cancel_event=cancel_event, should_cancel=should_cancel)
                completed_at = datetime.now(UTC).isoformat()
                if (getattr(result, "cancelled", False)
                        or getattr(result, "exit_code", None) == 130
                        or _cancelled(cancel_event, should_cancel)):
                    raise ScanCancelled(f"cancelled during {st.name}")
                if st.unavailable and re.search(st.unavailable,
                                                f"{result.stdout}\n{result.stderr}",
                                                re.MULTILINE):
                    step_log.append({"name": st.name, "skipped": "scanner tool unavailable",
                                     "analysis": st.analysis})
                    continue
                valid_out, parse_err, masked = validate_step_output(
                    result,
                    st.script,
                    underlying_script=st.underlying_script,
                    analysis=st.analysis,
                )
                entry: dict[str, object] = {
                    **result.summary(),
                    "analysis": st.analysis,
                    "image": st.image,
                    "tool": st.name.split(":", 1)[0],
                    "tool_version": f"{st.name.split(':', 1)[0]}@{st.image}",
                    "output_valid": valid_out,
                    "started_at": started_at,
                    "completed_at": completed_at,
                }
                if parse_err:
                    entry["parse_error"] = parse_err
                if masked:
                    entry["command_flags_masked"] = True
                project = st.name.split(":", 1)[-1]
                project = "" if project == "." else project
                if st.name.startswith("pytest:") and valid_out:
                    if result.exit_code == 5:
                        entry["collected_tests"] = []
                        entry["collected_count"] = 0
                    elif result.exit_code == 0 and PYTEST_COLLECT_START in (result.stdout or ""):
                        from nexus.repair.test_validation import parse_pytest_collected_ids

                        collect_part = (result.stdout or "").split(PYTEST_COLLECT_START, 1)[1]
                        collected, collect_err = parse_pytest_collected_ids(collect_part, project)
                        if collect_err:
                            entry["output_valid"] = False
                            entry["parse_error"] = collect_err
                        else:
                            entry["collected_tests"] = collected
                            entry["collected_count"] = len(collected)
                if cache_note:
                    entry["cache"] = cache_note
                step_log.append(entry)
                if st.parser:
                    findings += st.parser(result, project)
                if st.required and not result.ok:
                    failed_groups.add(st.group)
    return Analysis(dedupe(findings), step_log, profile.to_dict(), sec_meta)


def _run_step(session: SandboxSession, st: ScanStep, root: Path,
              cache: DependencyCache | None, repository: str | None, *,
              cancel_event: threading.Event | None = None,
              should_cancel: CancelCheck | None = None,
              ) -> tuple[StepResult, dict[str, object] | None]:
    """Run one step, with the shared dependency cache when the step and project allow it."""
    use = None
    note: dict[str, object] | None = None
    if st.cache and cache is not None and cache.enabled:
        reason = ineligible(st.cache, root / st.cache_dir, root)
        if reason:
            note = {"ecosystem": st.cache, "result": "skipped", "reason": reason}
        else:
            try:
                use = cache.acquire(st.cache, root / st.cache_dir, st.script, repository)
                note = dict(use.log_entry())
            except (SandboxError, OSError) as exc:
                note = {"ecosystem": st.cache, "result": "unavailable",
                        "reason": str(exc)[:200]}
    step_kw: dict[str, Any] = {}
    if cancel_event is not None and _accepts_kw(session.step, "cancel_event"):
        step_kw["cancel_event"] = cancel_event
    if should_cancel is not None and _accepts_kw(session.step, "should_cancel"):
        step_kw["should_cancel"] = should_cancel
    result = session.step(st.name, st.image, st.script, network=st.network,
                          timeout_s=st.timeout_s, env=use.env if use else None,
                          mounts=use.mounts if use else (), **step_kw)
    if (not getattr(result, "cancelled", False) and getattr(result, "exit_code", None) != 130
            and not _cancelled(cancel_event, should_cancel)
            and use and cache is not None and not result.ok
            and is_integrity_error(result.stdout + result.stderr)):
        cache.corrupted(use.ecosystem, result.stderr or result.stdout)
        note = {**(note or {}), "result": "corrupt, wiped, retried without cache"}
        result = session.step(st.name, st.image, st.script, network=st.network,
                              timeout_s=st.timeout_s, **step_kw)
    return result, note


def plan_steps(
    profile_python: list[PythonProject], profile_node: list[NodeProject], deep: bool
) -> list[ScanStep]:
    steps: list[ScanStep] = []
    for py in profile_python:
        steps += python_steps(py, run_tests=True)
    for node in profile_node:
        steps += node_steps(node, deep=deep)
    # Every setup step (installs, Prisma client generation) before any check: in a workspace
    # apps/* may import a client that packages/database generates, and checks run in path order.
    # The sort is stable, so each project's own setup order is kept.
    return sorted(steps, key=lambda st: st.analysis)


def _is_empty_repository(exc: Exception, size_kb: int | None) -> bool:
    """GitHub lists a default branch even for a repository with no commits; cloning it then
    fails with "Remote branch ... not found". Only that case, on a 0 KB repository, is empty."""
    return (isinstance(exc, CloneError) and not size_kb
            and "not found in upstream" in str(exc))


def scan_repository(settings: Settings, db: Database, full_name: str, *, deep: bool = False,
                    sandbox: DockerSandbox | None = None,
                    should_cancel: CancelCheck | None = None,
                    cancel_event: threading.Event | None = None,
                    allow_one_time: bool = False) -> ScanReport:
    policy = WritePolicy(settings, db)
    if allow_one_time:
        policy.check_stop()
    else:
        policy.check_scan_repo(full_name)
    with db.session() as s:
        repo = s.scalars(select(Repository).where(Repository.full_name == full_name)).first()
        if repo is None:
            raise ScanError(f"{full_name} is not in the inventory; run `nexus discover` first")
        if repo.access_status != "accessible" or not repo.default_branch:
            raise ScanError(f"{full_name} is not accessible or is empty")
        repo_id, branch, size_kb = repo.id, repo.default_branch, repo.size_kb
        suppressed = suppressed_fingerprints(s, repo_id)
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

    def phase(name: str) -> None:
        set_phase(db, scan_id, name)

    try:
        phase("cloning")
        clone = ensure_clone(settings.workspace_dir, full_name, branch, size_kb,
                             settings.max_repo_size_mb, auth_mode=settings.github_auth_mode,
                             online=lambda: conditions.internet_available(settings))
        head_sha = clone.head_sha
        phase("scanning")
        # the shared cache only on the real Docker path (tests inject fake sandboxes)
        cache = DependencyCache(settings, db) if sandbox is None else None
        analyze_kw: dict[str, object] = {"cache": cache, "repository": full_name}
        if cancel_event is not None and _accepts_kw(analyze_tree, "cancel_event"):
            analyze_kw["cancel_event"] = cancel_event
        analysis = analyze_tree(settings, clone.path, deep, sandbox, phase, should_cancel,
                                **analyze_kw)  # type: ignore[arg-type]
        findings, step_log, profile_dict = analysis.findings, analysis.steps, analysis.profile
    except ScanCancelled as exc:
        status, error = "cancelled", str(exc)
        log.info("scan of %s cancelled: %s", full_name, exc)
    except (CloneError, SandboxError) as exc:
        if _is_empty_repository(exc, size_kb):
            status, error = "empty", "the repository has no commits yet; nothing to scan"
            log.info("scan of %s skipped: repository is empty", full_name)
        else:
            status, error = "failed", str(exc)
            log.error("scan of %s failed: %s", full_name, exc)
    except BaseException as exc:
        with db.session() as s:
            scan_row = s.get(RepositoryScan, scan_id)
            if scan_row is not None and scan_row.status == "running":
                scan_row.finished_at = datetime.now(UTC)
                scan_row.status = "cancelled" if isinstance(exc, KeyboardInterrupt) else "failed"
                scan_row.error = f"interrupted: {exc.__class__.__name__}"
                scan_row.summary = {**(scan_row.summary or {}), "result": scan_row.status,
                                    "confidence": "none"}
                audit.append(s, ACTOR, "scan.interrupted", full_name,
                             {"scan_id": scan_id, "reason": exc.__class__.__name__})
        raise

    findings = dedupe(findings)
    coverage = coverage_of(step_log)
    if status == "succeeded" and coverage < 1.0:
        status = "partial"  # some analysis did not run: never report a clean bill of health
    # findings a person marked false positive / accepted risk stay recorded but never score
    scored = [f for f in findings if f.fingerprint not in suppressed]
    raw_score = health_score(scored) if status in ("succeeded", "partial") else None
    score = capped_health(raw_score, status, coverage)
    report = coverage_report(step_log, status, scored)
    coverage = float(report["coverage"])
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
        scan_row.summary = {"counts": counts, "total": len(findings), "coverage": coverage,
                            "raw_health": raw_score, **report}
        scan_row.health_score = score
        scan_row.error = error
        previous = {
            f.fingerprint: f for f in s.scalars(
                select(ScanFinding).where(ScanFinding.repository_id == repo_id,
                                          ScanFinding.status.in_(("open", "fixing"))))
        }
        seen: set[str] = set()
        for f in findings:
            legacy = f.legacy_fingerprint
            evidence = f.evidence or None
            if f.fingerprint in previous:
                first_seen = previous[f.fingerprint].first_seen_at
                status_value = suppressed.get(f.fingerprint) or previous[f.fingerprint].status
            else:
                # D-14 migration: a row stored before per-value fingerprints keeps its history
                # (first seen), but never its triage: an old dismissal covered every value
                # under this rule in this file, so each value is reviewed again on its own.
                old = previous.get(legacy) if legacy != f.fingerprint else None
                first_seen = old.first_seen_at if old is not None else datetime.now(UTC)
                status_value = suppressed.get(f.fingerprint) or "open"
                if legacy != f.fingerprint and legacy in suppressed:
                    note = (f"an earlier {suppressed[legacy].replace('_', ' ')} triage covered "
                            "this rule in this file as a whole; triage this value on its own")
                    evidence = f"{evidence}; {note}" if evidence else note
            s.add(ScanFinding(scan_id=scan_id, repository_id=repo_id, tool=f.tool, rule=f.rule,
                              severity=f.severity, confidence=f.confidence, category=f.category,
                              message=f.message, path=f.path, line=f.line,
                              evidence=evidence,
                              fingerprint=f.fingerprint, first_seen_at=first_seen,
                              status=status_value))
            seen.add(f.fingerprint)
            seen.add(legacy)  # older rows of the same issue are not "fixed" while it persists
        if status == "succeeded":  # only a complete scan may close old findings
            for fp, old in previous.items():
                if fp not in seen:
                    old.status = "fixed"  # no longer reproduced on the current head
        if status in ("succeeded", "partial"):
            repo_row.health_score = score
            repo_row.last_scanned_at = datetime.now(UTC)
            if head_sha:
                # the clone just fetched the default branch: a newer observation than the last
                # discovery, so the fleet must not call this scan "outdated" against an older
                # inventory value (seen on NEXUS: scan of the newest push shown as outdated)
                repo_row.last_commit_sha = head_sha
        elif status == "empty":  # checked: the daily planner moves on to other repositories
            repo_row.health_score = None
            repo_row.last_scanned_at = datetime.now(UTC)
        audit.append(s, ACTOR, "scan.finished", full_name,
                     {"scan_id": scan_id, "status": status, "health": score, "counts": counts,
                      "coverage": coverage, "result": report["result"],
                      "confidence": report["confidence"],
                      "head_sha": head_sha, "error": error})
    return ScanReport(scan_id, full_name, status, head_sha, score, counts, step_log,
                      coverage, error, report["result"], report["confidence"])


SUPPRESSED = ("false_positive", "accepted_risk")


def suppressed_fingerprints(s: Session, repo_id: int) -> dict[str, str]:
    """fingerprint -> status for findings whose latest triage is a dismissal."""
    latest: dict[str, str] = {}
    for fp, status in s.execute(select(ScanFinding.fingerprint, ScanFinding.status).where(
            ScanFinding.repository_id == repo_id).order_by(ScanFinding.id)):
        latest[fp] = status
    return {fp: st for fp, st in latest.items() if st in SUPPRESSED}


def set_phase(db: Database, scan_id: int, phase: str) -> None:
    """Live progress for a running scan (cloning, installing, scanning); best effort."""
    try:
        with db.session() as s:
            row = s.get(RepositoryScan, scan_id)
            if row is not None and row.status == "running":
                row.summary = {**(row.summary or {}), "phase": phase}
    except Exception:  # noqa: BLE001 - progress display must never break a scan
        log.debug("could not record scan phase", exc_info=True)


def recover_interrupted_scans(db: Database, running_targets: set[str]) -> int:
    """Scans still marked running whose repository has no running job were cut off (worker
    closed, crash, reboot). Mark them failed; they never count as a result."""
    fixed = 0
    with db.session() as s:
        rows = s.execute(select(RepositoryScan, Repository.full_name).join(
            Repository, Repository.id == RepositoryScan.repository_id).where(
            RepositoryScan.status == "running")).all()
        for scan, name in rows:
            if name in running_targets:
                continue
            scan.status = "failed"
            scan.finished_at = datetime.now(UTC)
            scan.error = "interrupted: the worker stopped before this scan finished"
            scan.summary = {**(scan.summary or {}), "result": "failed", "confidence": "none"}
            audit.append(s, ACTOR, "scan.interrupted", name, {"scan_id": scan.id})
            fixed += 1
    return fixed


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


def reassess_partial_scans(db: Database) -> list[dict[str, object]]:
    """Apply the coverage cap to each repository's latest partial scan recorded before the
    explicit coverage model existed. The original score is kept as summary["raw_health"];
    nothing else is changed and each correction is audit-logged."""
    changed: list[dict[str, object]] = []
    with db.session() as s:
        latest_ids = [i for (i,) in s.execute(select(func.max(RepositoryScan.id)).group_by(
            RepositoryScan.repository_id))]
        for scan in s.scalars(select(RepositoryScan).where(
                RepositoryScan.id.in_(latest_ids), RepositoryScan.status == "partial")):
            summary = dict(scan.summary or {})
            if "result" in summary:
                continue  # already produced by the coverage model
            coverage = float(summary.get("coverage", 0.0))
            raw = summary.get("raw_health", scan.health_score)
            capped = capped_health(raw if isinstance(raw, int) else None, "partial", coverage)
            summary.update(raw_health=raw, **coverage_report(scan.steps or [], "partial"))
            scan.summary = summary
            scan.health_score = capped
            repo = s.get(Repository, scan.repository_id)
            if repo is not None:
                repo.health_score = capped
            entry = {"scan_id": scan.id, "repository": repo.full_name if repo else None,
                     "coverage": coverage, "health_before": raw, "health_after": capped}
            audit.append(s, ACTOR, "scan.reassessed", entry["repository"], entry)  # type: ignore[arg-type]
            changed.append(entry)
    return changed
