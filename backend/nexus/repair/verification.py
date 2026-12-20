"""Structured verification evidence and repository check profiles (Phase 1C)."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from nexus.intelligence.coverage import CATEGORY_OF
from nexus.intelligence.scanners import has_masked_exit_command

VALID_CHECK_STATUSES = frozenset({"passed", "failed", "timed_out", "error", "not_applicable"})
DB_SIGNALS = frozenset({"prisma", "postgres", "postgresql", "mysql", "mongodb", "redis", "sqlite"})


@dataclass(frozen=True)
class CheckSpec:
    name: str
    category: str
    required: bool = True
    not_applicable_reason: str | None = None


@dataclass(frozen=True)
class CheckProfile:
    profile_kind: str
    specs: tuple[CheckSpec, ...] = ()
    database_dependent: bool = False
    unsupported_reason: str | None = None

    @property
    def required_names(self) -> tuple[str, ...]:
        return tuple(s.name for s in self.specs if s.required)

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile_kind": self.profile_kind,
            "database_dependent": self.database_dependent,
            "unsupported_reason": self.unsupported_reason,
            "specs": [asdict(s) for s in self.specs],
        }


def build_check_profile(
    profile: dict[str, Any] | None,
    *,
    waivers: dict[str, dict[str, Any]] | None = None,
) -> CheckProfile:
    """Derive repository-appropriate required verification checks from a TechProfile dict."""
    waivers = waivers or {}
    if not isinstance(profile, dict):
        return CheckProfile("empty", (), unsupported_reason="missing technology profile")

    py_list = [p for p in (profile.get("python") or []) if isinstance(p, dict)]
    node_list = [n for n in (profile.get("node") or []) if isinstance(n, dict)]
    has_java = bool(profile.get("java"))
    signals = {str(s).lower() for s in (profile.get("signals") or []) if isinstance(s, str)}
    db_dep = bool(signals & DB_SIGNALS) or any(bool(n.get("prisma_schema")) for n in node_list)

    specs: list[CheckSpec] = []
    if py_list and node_list:
        kind = "fullstack"
    elif py_list:
        kind = "python"
    elif node_list:
        kind = "javascript"
    elif has_java:
        kind = "java"
    elif (
        bool(profile.get("docs_only"))
        and not profile.get("languages")
        and not profile.get("dockerfile")
        and not profile.get("has_non_doc_files")
        and not profile.get("python")
        and not profile.get("node")
        and not profile.get("java")
    ):
        kind = "documentation"
        specs.append(CheckSpec("doc-check:.", "documentation", required=True))
    else:
        return CheckProfile("empty", (), database_dependent=db_dep,
                            unsupported_reason="no recognised language/project stack")

    for py in py_list:
        label = str(py.get("path") or ".")
        specs.append(CheckSpec(f"ruff:{label}", "lint", required=True))
        specs.append(CheckSpec(f"bandit:{label}", "security", required=True))
        for req in py.get("requirement_files") or []:
            specs.append(CheckSpec(f"pip-audit:{req}", "security", required=True))
        if py.get("has_typecheck"):
            specs.append(CheckSpec(f"python-typecheck:{label}", "typecheck", required=True))
        else:
            specs.append(CheckSpec(
                f"python-typecheck:{label}", "typecheck", required=False,
                not_applicable_reason="no Python typecheck configuration in repository profile",
            ))
        if py.get("has_tests"):
            specs.append(CheckSpec(f"pytest:{label}", "test", required=True))
        else:
            specs.append(CheckSpec(
                f"pytest:{label}", "test", required=False,
                not_applicable_reason="no Python test files in repository profile",
            ))

    for node in node_list:
        label = str(node.get("path") or ".")
        scripts: dict[str, Any] = (
            node_scripts if isinstance((node_scripts := node.get("scripts")), dict) else {}
        )
        if node.get("package_manager") == "npm" and node.get("has_lockfile") and not node.get(
            "workspace_member"
        ):
            specs.append(CheckSpec(f"npm-audit:{label}", "security", required=True))
        if node.get("has_eslint"):
            specs.append(CheckSpec(f"eslint:{label}", "lint", required=True))
        else:
            specs.append(CheckSpec(
                f"eslint:{label}", "lint", required=False,
                not_applicable_reason="eslint is not configured in project",
            ))
        if node.get("has_typescript") and node.get("has_tsconfig"):
            specs.append(CheckSpec(f"tsc:{label}", "typecheck", required=True))
        if node.get("test_runner"):
            specs.append(CheckSpec(f"node-test:{label}", "test", required=True))
        else:
            specs.append(CheckSpec(
                f"node-test:{label}", "test", required=False,
                not_applicable_reason="no JS/TS test script configured",
            ))
        if "build" in scripts:
            specs.append(CheckSpec(f"node-build:{label}", "build", required=True))

    java_list = [j for j in (profile.get("java_projects") or []) if isinstance(j, dict)]
    if java_list:
        for jp in java_list:
            jlabel = str(jp.get("path") or ".")
            specs.append(CheckSpec(f"java-compile:{jlabel}", "build", required=True))
            if jp.get("has_tests"):
                specs.append(CheckSpec(f"java-test:{jlabel}", "test", required=True))
            else:
                specs.append(CheckSpec(
                    f"java-test:{jlabel}", "test", required=False,
                    not_applicable_reason="no Java/Kotlin test files under src/test",
                ))
            specs.append(CheckSpec(f"java-static:{jlabel}", "security", required=True))
    elif has_java:
        specs.extend((
            CheckSpec("java-compile:.", "build", required=True),
            CheckSpec("java-test:.", "test", required=True),
            CheckSpec("java-static:.", "security", required=True),
        ))

    if specs:
        specs.append(CheckSpec("secrets:.", "security", required=True))

    # Apply explicit owner waivers cleanly without silently omitting checks.
    final: list[CheckSpec] = []
    for sp in specs:
        w = waivers.get(sp.name)
        if w and w.get("approved") and w.get("audit_event_id") is not None:
            final.append(CheckSpec(
                sp.name, sp.category, required=False,
                not_applicable_reason=str(w.get("reason") or "owner-approved waiver"),
            ))
        else:
            final.append(sp)

    return CheckProfile(kind, tuple(final), database_dependent=db_dep)


@dataclass
class VerificationCheckRecord:
    name: str
    category: str
    required: bool
    status: str
    exit_code: int | None
    started_at: str | None
    completed_at: str | None
    duration_s: float
    tool: str
    tool_version: str
    output_summary: str
    output_valid: bool
    image: str
    base_sha: str
    diff_hash: str
    waiver: dict[str, Any] | None = None
    command_flags_masked: bool = False
    error: str | None = None
    timed_out: bool = False
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "category": self.category,
            "required": self.required,
            "status": self.status,
            "exit_code": self.exit_code,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "duration_s": self.duration_s,
            "tool": self.tool,
            "tool_version": self.tool_version,
            "output_summary": self.output_summary,
            "output_valid": self.output_valid,
            "image": self.image,
            "base_sha": self.base_sha,
            "diff_hash": self.diff_hash,
            "waiver": self.waiver,
            "command_flags_masked": self.command_flags_masked,
            "error": self.error,
            "timed_out": self.timed_out,
        }


def _category_of(name: str) -> str:
    prefix = name.split(":", 1)[0]
    if prefix in CATEGORY_OF:
        return CATEGORY_OF[prefix]
    if prefix == "secrets":
        return "security"
    if prefix == "doc-check":
        return "documentation"
    if prefix in ("python-typecheck",):
        return "typecheck"
    if prefix in ("java-compile",):
        return "build"
    if prefix in ("java-test",):
        return "test"
    if prefix in ("java-static",):
        return "security"
    return "other"


def _step_to_check_record(
    step: dict[str, Any],
    *,
    required: bool,
    base_sha: str,
    diff_hash: str,
) -> VerificationCheckRecord:
    name = str(step.get("name") or "")
    tool = str(step.get("tool") or name.split(":", 1)[0])
    cat = str(step.get("category") or _category_of(name))
    exit_code = step.get("exit_code")
    timed_out = bool(step.get("timed_out"))
    cancelled = bool(step.get("cancelled"))
    skipped_reason = step.get("skipped")
    output_valid = step.get("output_valid", True)
    parse_error = step.get("parse_error")
    masked = bool(step.get("command_flags_masked"))
    started_at = step.get("started_at")
    completed_at = step.get("completed_at")
    image = str(step.get("image") or "unknown")
    tool_version = str(step.get("tool_version") or image)

    if skipped_reason:
        status = "error"
        err = f"step skipped: {skipped_reason}"
    elif timed_out:
        status = "timed_out"
        err = "step timed out"
    elif cancelled:
        status = "error"
        err = "step cancelled"
    elif exit_code is None:
        status = "error"
        err = "missing exit code"
    elif masked or parse_error or not output_valid:
        status = "error"
        err = str(parse_error or "invalid or masked verification output")
    elif exit_code != 0:
        status = "failed"
        err = f"non-zero exit code {exit_code}"
    elif not started_at or not completed_at:
        status = "error"
        err = "missing execution timestamps"
    else:
        status = "passed"
        err = None

    return VerificationCheckRecord(
        name=name,
        category=cat,
        required=required,
        status=status,
        exit_code=int(exit_code) if isinstance(exit_code, int) else None,
        started_at=str(started_at) if started_at else None,
        completed_at=str(completed_at) if completed_at else None,
        duration_s=float(step.get("duration_s") or 0.0),
        tool=tool,
        tool_version=tool_version,
        output_summary=str(step.get("output_summary") or err or "ok")[:400],
        output_valid=bool(output_valid and not masked and not parse_error),
        image=image,
        base_sha=base_sha,
        diff_hash=diff_hash,
        waiver=None,
        command_flags_masked=masked,
        error=err,
        timed_out=timed_out,
    )


def _is_doc_only_path(raw: str) -> bool:
    norm = raw.strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    if not norm:
        return False
    p = Path(norm)
    ext = p.suffix.lower()
    return ext in {".md", ".rst", ".txt", ".adoc"} or (
        ext == "" and p.name.lower().startswith("readme")
    )


def build_verification_evidence(
    *,
    profile: dict[str, Any],
    steps: Iterable[dict[str, Any]],
    base_sha: str,
    diff_hash: str,
    target_fixed: bool,
    introduced: list[str],
    also_fixed: list[str],
    coverage: float,
    baseline_coverage: float,
    waivers: dict[str, dict[str, Any]] | None = None,
    secret_scan_meta: dict[str, Any] | None = None,
    changed_paths: Iterable[str] | None = None,
    pytest_collection: dict[str, Any] | None = None,
) -> tuple[bool, dict[str, Any], list[str]]:
    """Build strict schema v2 VerificationEvidence and evaluate pass/fail."""
    waivers = waivers or {}
    step_list = list(steps)
    check_profile = build_check_profile(profile, waivers=waivers)
    now_iso = datetime.now(UTC).isoformat()

    step_by_name: dict[str, dict[str, Any]] = {
        str(s.get("name")): dict(s) for s in step_list if s.get("name")
    }
    if "secrets:." not in step_by_name and isinstance(secret_scan_meta, dict) \
            and "exit_code" in secret_scan_meta:
        meta = dict(secret_scan_meta)
        step_by_name["secrets:."] = {
            "name": "secrets:.",
            "tool": str(meta.get("tool") or "nexus-secrets"),
            "tool_version": str(meta.get("tool_version") or "builtin"),
            "exit_code": meta["exit_code"],
            "timed_out": bool(meta.get("timed_out", False)),
            "output_valid": bool(meta.get("output_valid", False)),
            "started_at": meta.get("started_at"),
            "completed_at": meta.get("completed_at"),
            "duration_s": float(meta.get("duration_s") or 0.0),
            "image": str(meta.get("image") or "host-read-only"),
            "output_summary": str(meta.get("output_summary") or "secret scan completed"),
            "analysis": True,
        }

    # Check package.json scripts declared in profile for exit-masking constructs.
    masked_script_checks: set[str] = set()
    for node in (profile.get("node") or []) if isinstance(profile, dict) else ():
        if not isinstance(node, dict):
            continue
        label = str(node.get("path") or ".")
        scripts_raw = node.get("scripts")
        scripts: dict[str, Any] = scripts_raw if isinstance(scripts_raw, dict) else {}
        for step_prefix, script_key in (("node-test", "test"), ("node-build", "build")):
            raw_cmd = str(scripts.get(script_key) or "")
            if raw_cmd and has_masked_exit_command(raw_cmd, allow_standalone=False):
                masked_script_checks.add(f"{step_prefix}:{label}")

    req_names = set(check_profile.required_names)
    records: list[VerificationCheckRecord] = []
    seen: set[str] = set()
    for spec in check_profile.specs:
        seen.add(spec.name)
        st = step_by_name.get(spec.name)
        if not spec.required and spec.not_applicable_reason:
            waiver_info = waivers.get(spec.name)
            if st is None:
                records.append(VerificationCheckRecord(
                    name=spec.name,
                    category=spec.category,
                    required=False,
                    status="not_applicable",
                    exit_code=None,
                    started_at=now_iso,
                    completed_at=now_iso,
                    duration_s=0.0,
                    tool=spec.name.split(":", 1)[0],
                    tool_version="profile",
                    output_summary=spec.not_applicable_reason,
                    output_valid=True,
                    image="profile",
                    base_sha=base_sha,
                    diff_hash=diff_hash,
                    waiver=waiver_info or {"profile_justification": spec.not_applicable_reason},
                ))
                continue
        if st is None:
            records.append(VerificationCheckRecord(
                name=spec.name,
                category=spec.category,
                required=spec.required,
                status="error",
                exit_code=None,
                started_at=None,
                completed_at=None,
                duration_s=0.0,
                tool=spec.name.split(":", 1)[0],
                tool_version="missing",
                output_summary="required check did not run",
                output_valid=False,
                image="missing",
                base_sha=base_sha,
                diff_hash=diff_hash,
                error="missing required check",
            ))
            continue
        if st.get("name") in masked_script_checks:
            st = {
                **st,
                "command_flags_masked": True,
                "output_valid": False,
                "parse_error": "package.json script uses masked exit status",
            }
        records.append(_step_to_check_record(
            st, required=spec.required, base_sha=base_sha, diff_hash=diff_hash,
        ))

    # Include any extra executed steps (e.g., installs or extra tools) so errors fail closed too.
    for st in step_list:
        name = str(st.get("name") or "")
        if not name or name in seen:
            continue
        seen.add(name)
        records.append(_step_to_check_record(
            st, required=name in req_names, base_sha=base_sha, diff_hash=diff_hash,
        ))

    evidence: dict[str, Any] = {
        "schema_version": 2,
        "passed": False,
        "base_sha": base_sha,
        "diff_hash": diff_hash,
        "verified_at": now_iso,
        "profile_kind": check_profile.profile_kind,
        "profile": check_profile.to_dict(),
        "required_checks": list(check_profile.required_names),
        "checks": [r.to_dict() for r in records],
        "target_fixed": target_fixed,
        "introduced": list(introduced),
        "also_fixed": list(also_fixed),
        "coverage": coverage,
        "baseline_coverage": baseline_coverage,
        "steps": step_list,
    }
    if changed_paths is not None:
        evidence["changed_paths"] = [str(p) for p in changed_paths]
    if pytest_collection is not None:
        evidence["pytest_collection"] = dict(pytest_collection)
    valid, reasons = validate_verification_evidence(
        evidence,
        expected_base_sha=base_sha,
        expected_diff_hash=diff_hash,
        require_passed_flag=False,
    )
    evidence["passed"] = valid
    evidence["failure_reasons"] = reasons
    return valid, evidence, reasons


def validate_verification_evidence(
    evidence: dict[str, Any] | None,
    *,
    expected_base_sha: str | None = None,
    expected_diff_hash: str | None = None,
    require_passed_flag: bool = True,
) -> tuple[bool, list[str]]:
    """Verify every structural and outcome invariant on persisted VerificationEvidence."""
    reasons: list[str] = []
    if not isinstance(evidence, dict):
        return False, ["verification evidence is missing"]
    if evidence.get("schema_version") != 2:
        reasons.append("verification evidence schema_version must be 2")
    if require_passed_flag and not evidence.get("passed"):
        reasons.append("verification did not pass")
    base_sha = str(evidence.get("base_sha") or "")
    diff_hash = str(evidence.get("diff_hash") or "")
    if not base_sha:
        reasons.append("verification base_sha is missing")
    elif expected_base_sha and base_sha != expected_base_sha:
        reasons.append("verification base_sha does not match repair base_sha")
    if not diff_hash:
        reasons.append("verification diff_hash is missing")
    elif expected_diff_hash and diff_hash != expected_diff_hash:
        reasons.append("verification diff_hash does not match patch diff_hash")

    if not evidence.get("target_fixed"):
        reasons.append("the original problem is still reported")
    introduced = evidence.get("introduced") or []
    if introduced:
        reasons.append(f"new problems introduced ({len(introduced)})")

    profile_kind = str(evidence.get("profile_kind") or "")
    if profile_kind == "empty":
        reasons.append("zero-check / empty verification profile cannot pass")
    cpaths = evidence.get("changed_paths")
    if isinstance(cpaths, list):
        from nexus.repair.test_validation import is_python_test_path

        if any(is_python_test_path(str(p)) for p in cpaths):
            pc = evidence.get("pytest_collection")
            if not isinstance(pc, dict):
                reasons.append(
                    "pytest test collection verification did not run for Python test changes"
                )
            elif not pc.get("passed"):
                pc_reasons = [str(x) for x in (pc.get("reasons") or []) if x]
                reasons.append(
                    "pytest test collection verification failed: "
                    + ("; ".join(pc_reasons[:3]) or "collection check failed")
                )
    elif "pytest_collection" in evidence:
        pc = evidence.get("pytest_collection")
        if not isinstance(pc, dict) or not pc.get("passed"):
            reasons.append("pytest test collection verification failed")

    if profile_kind == "documentation":
        cpaths = evidence.get("changed_paths")
        if isinstance(cpaths, list):
            bad_docs = [str(p) for p in cpaths if not _is_doc_only_path(str(p))]
            if bad_docs:
                reasons.append(
                    "documentation verification cannot approve non-documentation files: "
                    + ", ".join(bad_docs[:3])
                )

    required = [str(x) for x in (evidence.get("required_checks") or [])]
    checks = evidence.get("checks") or []
    if not required:
        reasons.append("zero required checks defined in verification profile")
    if not isinstance(checks, list) or not checks:
        reasons.append("no verification check records present")
        return False, reasons

    by_name: dict[str, dict[str, Any]] = {}
    executed_tool_passes = 0
    for chk in checks:
        if not isinstance(chk, dict):
            reasons.append("malformed check entry in verification evidence")
            continue
        name = str(chk.get("name") or "")
        by_name[name] = chk
        status = str(chk.get("status") or "")
        if status not in VALID_CHECK_STATUSES:
            reasons.append(f"{name}: invalid check status {status!r}")
            continue
        if chk.get("base_sha") != base_sha or chk.get("diff_hash") != diff_hash:
            reasons.append(f"{name}: check SHA/diff binding mismatch")
        if status == "not_applicable":
            waiver = chk.get("waiver") or {}
            has_profile_just = bool(waiver.get("profile_justification"))
            has_audit_waiver = bool(waiver.get("approved") and waiver.get("audit_event_id"))
            if chk.get("required") or not (has_profile_just or has_audit_waiver):
                reasons.append(f"{name}: unjustified or un-audited not_applicable check")
            continue
        if status in ("failed", "timed_out", "error"):
            detail = chk.get("error") or status
            reasons.append(f"{name}: {detail}")
            continue
        # status == "passed": strictly verify exit_code, timestamps, output_valid, and non-masked
        if chk.get("timed_out"):
            reasons.append(f"{name}: timed_out check cannot pass")
        if chk.get("command_flags_masked"):
            reasons.append(f"{name}: masked command flags (--exit-zero / || true) are invalid")
        if chk.get("exit_code") != 0:
            reasons.append(f"{name}: expected exit_code 0, got {chk.get('exit_code')!r}")
        if not chk.get("output_valid"):
            reasons.append(f"{name}: tool output validation failed")
        if not chk.get("started_at") or not chk.get("completed_at"):
            reasons.append(f"{name}: missing check execution timestamps")
        if chk.get("category") != "install" and name != "secrets:.":
            executed_tool_passes += 1

    for req_name in required:
        chk = by_name.get(req_name)
        if chk is None:
            reasons.append(f"missing required check {req_name!r}")
        elif chk.get("status") != "passed":
            reasons.append(
                f"required check {req_name!r} did not pass (status={chk.get('status')!r})"
            )

    if executed_tool_passes == 0:
        reasons.append("at least one non-waived project verification check must pass")

    return len(reasons) == 0, reasons
