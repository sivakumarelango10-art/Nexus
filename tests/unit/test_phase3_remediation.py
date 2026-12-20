"""Focused regression and offline integration tests for Phase 3 audit remediation."""

from __future__ import annotations

import argparse
import asyncio
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from nexus import audit, cli
from nexus.agents import workflows
from nexus.core.policy import PolicyViolation, WritePolicy
from nexus.core.policy.autonomy import AutonomyPolicy
from nexus.db.models import (
    AgentGoal,
    Approval,
    AuditLog,
    Job,
    RepairJob,
    Repository,
    RepositoryScan,
)
from nexus.db.session import Database
from nexus.github.auth import resolve_credential
from nexus.github.client import GitHubClient, ReadOnlyViolation
from nexus.github.writer import GitHubWriter
from nexus.intelligence.profile import build_profile
from nexus.intelligence.scan_service import Analysis, analyze_tree
from nexus.notify.service import deliver_pending
from nexus.orchestrator import cycle as cycle_mod
from nexus.orchestrator import worker as worker_mod
from nexus.repair import improvements as imp_mod
from nexus.repair import service as repair_service
from nexus.repair.edits import Edit, apply_edits
from nexus.repair.verification import (
    build_check_profile,
    build_verification_evidence,
    validate_verification_evidence,
)
from nexus.workspace import clones
from nexus.workspace.clones import CloneResult
from tests.conftest import FAKE_TOKEN, OWNER
from tests.fake_remote import FakeRemote, _sha
from tests.unit.test_agents import FakeServices
from tests.unit.test_repair import FakeRouter, reader_for, settings_for, writer_for

APP = f"{OWNER}/phase3-remed"
DOC_APP = f"{OWNER}/phase3-docs"


def _init_git_repo(dst: Path, files: dict[str, str]) -> str:
    dst.mkdir(parents=True, exist_ok=True)
    for rel, text in files.items():
        target = dst / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    git_exe = shutil.which("git") or "git"
    subprocess.run(  # noqa: S603
        [git_exe, "init", "-b", "main", str(dst)], check=True, capture_output=True
    )
    subprocess.run(  # noqa: S603
        [git_exe, "-C", str(dst), "config", "user.email", "t@nexus.invalid"],
        check=True,
        capture_output=True,
    )
    subprocess.run(  # noqa: S603
        [git_exe, "-C", str(dst), "config", "user.name", "Nexus Test"],
        check=True,
        capture_output=True,
    )
    subprocess.run(  # noqa: S603
        [git_exe, "-C", str(dst), "add", "-A"], check=True, capture_output=True
    )
    subprocess.run(  # noqa: S603
        [git_exe, "-C", str(dst), "commit", "-m", "init"], check=True, capture_output=True
    )
    return subprocess.check_output(  # noqa: S603
        [git_exe, "-C", str(dst), "rev-parse", "HEAD"], text=True
    ).strip()


def _seed_repo_row(
    db: Database,
    full_name: str,
    *,
    repo_id: int = 1,
    last_sha: str | None = None,
    with_scan: bool = False,
    scan_status: str = "succeeded",
) -> int:
    with db.session() as s:
        repo = Repository(
            id=repo_id,
            full_name=full_name,
            name=full_name.split("/")[-1],
            owner=OWNER,
            html_url=f"https://github.com/{full_name}",
            visibility="private",
            is_private=True,
            is_fork=False,
            is_archived=False,
            default_branch="main",
            size_kb=5,
            last_commit_sha=last_sha,
        )
        s.add(repo)
        s.flush()
        if with_scan:
            s.add(
                RepositoryScan(
                    repository_id=repo.id,
                    status=scan_status,
                    head_sha=last_sha,
                    profile={},
                    steps=[],
                    summary={"coverage": 1.0},
                    health_score=100,
                )
            )
        return repo.id


# ------------------------------------------------------------------ H-02: Unscanned Baseline
@pytest.mark.anyio
async def test_h02_unscanned_or_failed_scan_rejects_improvement_with_zero_ai_and_zero_jobs(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unscanned repositories (or failed-only scans) never clone, call AI, or create RepairJobs."""
    settings = settings_for(tmp_path)
    AutonomyPolicy(settings, db).set_repository(
        APP, "owner", "enable mode 3 for h02 test", fields={"mode": 3}
    )
    repo_id = _seed_repo_row(db, APP, last_sha=None, with_scan=False)

    # Also seed a failed scan only -> must still reject baseline requirement
    with db.session() as s:
        s.add(
            RepositoryScan(
                repository_id=repo_id,
                status="failed",
                head_sha=None,
                profile={},
                steps=[],
                summary={"coverage": 0.0},
            )
        )

    def no_clone(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("ensure_clone must not run without a completed baseline scan")

    monkeypatch.setattr(repair_service, "ensure_clone", no_clone)
    router: Any = FakeRouter([])
    ctx, job_id, reason = await repair_service.start_improvement_job(
        settings, db, APP, router=router
    )
    assert ctx is None and job_id is None
    assert reason is not None and "baseline scan" in reason
    assert router.requests == []
    with db.session() as s:
        assert s.scalars(select(RepairJob)).all() == []


# ------------------------------------------------------------------ H-03: STOP & Mode 2 Boundaries
@pytest.mark.anyio
async def test_h03_stop_and_mode2_block_before_clone_ai_audit_or_jobs(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """STOP and Mode 2 deny block repair/improvement before cloning, AI, audit, or DB mutations."""
    src = tmp_path / "src"
    head = _init_git_repo(src, {"app.py": "def f(x: int) -> int:\n    return x + 1\n"})
    _seed_repo_row(db, APP, last_sha=head, with_scan=True)

    # Mode 2 default: propose_patch is denied
    settings_mode2 = settings_for(tmp_path)
    monkeypatch.setattr(
        repair_service,
        "ensure_clone",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("must not clone")),
    )
    router: Any = FakeRouter([])

    with pytest.raises(PolicyViolation, match="propose_patch"):
        await repair_service.start_improvement_job(settings_mode2, db, APP, router=router)
    with pytest.raises(PolicyViolation, match="propose_patch"):
        await repair_service.improve_repository(settings_mode2, db, APP, router=router)
    with pytest.raises(PolicyViolation, match="propose_patch"):
        await repair_service.repair_or_improve_repository(settings_mode2, db, APP, router=router)

    # worker.h_repair also refuses before running when propose_patch denied
    async def no_op_close() -> None:
        return None

    class DummySv:
        def __init__(self, st: Any) -> None:
            self.settings = st
            self.db = db

        def router(self) -> Any:
            return router

        async def writer(self) -> Any:
            return None

        async def reader(self) -> Any:
            return None

        async def aclose(self) -> None:
            await no_op_close()

    with pytest.raises(PolicyViolation, match="propose_patch"):
        await worker_mod.h_repair(
            DummySv(settings_mode2),  # type: ignore[arg-type]
            worker_mod.ClaimedJob(1, "repair", APP, {}, 1, {}),
        )

    # STOP active even with Mode 3 enabled blocks service, Manager, and CLI before cloning/AI
    AutonomyPolicy(settings_mode2, db).set_repository(
        APP, "owner", "enable mode 3", fields={"mode": 3}
    )
    settings_mode2.stop_file.parent.mkdir(parents=True, exist_ok=True)
    settings_mode2.stop_file.write_text("STOP", encoding="utf-8")
    with pytest.raises(PolicyViolation, match="emergency stop is active"):
        await repair_service.start_improvement_job(settings_mode2, db, APP, router=router)

    monkeypatch.setenv("NEXUS_DATA_DIR", str(settings_mode2.data_dir))
    monkeypatch.setenv("NEXUS_DATABASE_URL", settings_mode2.database_url)
    repair_args = argparse.Namespace(
        command="repair", repo="phase3-remed", finding=None, dry_run=False
    )
    assert await cli._repair_cmd(settings_mode2, db, repair_args) == 2  # noqa: SLF001

    # Also test sync CLI entry point for both `repair` and `agents repair` under STOP
    def check_cli_sync() -> tuple[int, int]:
        return (
            cli.main(["repair", "phase3-remed"]),
            cli.main(["agents", "repair", "phase3-remed"]),
        )

    c1, c2 = await asyncio.to_thread(check_cli_sync)
    assert c1 == 2 and c2 == 2

    # Mode 2 without STOP also denies `nexus repair`, `nexus agents repair`, `workflows.start_goal`,
    # and `POST /api/agents/goals` BEFORE credential resolution or creating any AgentGoal/Job/Audit
    settings_mode2.stop_file.unlink()
    AutonomyPolicy(settings_mode2, db).set_repository(
        APP, "owner", "restore mode 2", fields={"mode": 2}
    )
    for var in (
        "NEXUS_GITHUB_READ_TOKEN",
        "NEXUS_GITHUB_TOKEN",
        "NEXUS_GITHUB_CLONE_TOKEN",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("NEXUS_SCAN_ALLOWLIST", "phase3-remed")
    assert await cli._repair_cmd(settings_mode2, db, repair_args) == 2  # noqa: SLF001

    from fastapi.testclient import TestClient

    from nexus.api.app import create_app

    api_settings = settings_for(
        tmp_path,
        NEXUS_SCAN_ALLOWLIST="phase3-remed",
        NEXUS_API_TOKEN="tok-h03",
    )

    def check_mode2_denied_sync() -> tuple[int, int]:
        return (
            cli.main(["repair", "phase3-remed"]),
            cli.main(["agents", "repair", "phase3-remed"]),
        )

    m2_c1, m2_c2 = await asyncio.to_thread(check_mode2_denied_sync)
    assert m2_c1 == 2 and m2_c2 == 2

    with pytest.raises(PolicyViolation, match="propose_patch"):
        workflows.start_goal(api_settings, db, "repair", APP, requested_by="cli")

    with TestClient(create_app(api_settings, db, health_interval_s=0)) as http:
        res_m2 = http.post(
            "/api/agents/goals",
            json={"kind": "repair", "repository": APP, "reason": "try in mode 2"},
            headers={"X-Nexus-Token": "tok-h03"},
        )
        assert res_m2.status_code == 409

        # Same denial when STOP is active even in Mode 3
        AutonomyPolicy(api_settings, db).set_repository(
            APP, "owner", "mode 3 for stop check", fields={"mode": 3}
        )
        api_settings.stop_file.parent.mkdir(parents=True, exist_ok=True)
        api_settings.stop_file.write_text("STOP", encoding="utf-8")
        with pytest.raises(PolicyViolation, match="emergency stop"):
            workflows.start_goal(api_settings, db, "repair", APP, requested_by="cli")
        res_stop = http.post(
            "/api/agents/goals",
            json={"kind": "repair", "repository": APP, "reason": "try under stop"},
            headers={"X-Nexus-Token": "tok-h03"},
        )
        assert res_stop.status_code == 409

    assert router.requests == []
    with db.session() as s:
        assert s.scalars(select(AgentGoal)).all() == []
        assert s.scalars(select(Job)).all() == []
        assert s.scalars(select(RepairJob)).all() == []
        bad_audits = s.scalars(
            select(AuditLog).where(
                AuditLog.action.in_(("agent.goal_created", "improvement.selected"))
            )
        ).all()
        assert bad_audits == []


# ------------------------------------------------------------------ M-01: Diff Validation
def test_m01_strict_diff_validation_rejects_dummy_tests_docstrings_short_stems_and_trivial_docs(
    tmp_path: Path,
) -> None:
    """AST dummy-assert checks, short-stem matching, docstring stripping, and trivial docs fail."""
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)
    (root / "pkg").mkdir()
    (root / "pkg" / "io.py").write_text("def read_val() -> int:\n    return 1\n", encoding="utf-8")
    (root / "pkg" / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8"
    )
    (root / "tests" / "test_calc.py").write_text(
        "def test_old() -> None:\n    assert True\n", encoding="utf-8"
    )
    (root / "tests" / "test_unrelated.py").write_text("", encoding="utf-8")
    (root / "tests" / "app.test.js").write_text("", encoding="utf-8")
    (root / "README.md").write_text("# App\n\nExisting description.\n", encoding="utf-8")

    # 1. Dummy constant assertions (`assert 1 == 1`) in Python test
    cand_tests = imp_mod.ImprovementCandidate(
        actionable=True,
        category="tests",
        title="Add calc tests",
        target_path="tests/test_calc.py",
        scope_paths=("tests/test_calc.py",),
        expected_benefit="Cover calc.add edge cases.",
        rationale="Add test",
        subject_key=imp_mod.make_subject_key("tests", "tests/test_calc.py", "Add calc tests"),
    )
    p_dummy = apply_edits(
        root,
        [
            Edit(
                "tests/test_calc.py",
                "def test_old() -> None:\n    assert True\n",
                "def test_old() -> None:\n    assert True\n\n\n"
                "def test_dummy_eq() -> None:\n    assert 1 == 1\n",
            )
        ],
    )
    ok, reasons = imp_mod.validate_meaningful_improvement_diff(p_dummy, cand_tests)
    assert not ok and any("tautological constant comparison" in r for r in reasons)

    p_true = apply_edits(
        root,
        [
            Edit(
                "tests/test_calc.py",
                "def test_dummy_eq() -> None:\n    assert 1 == 1\n",
                "def test_dummy_true() -> None:\n    assert True\n",
            )
        ],
    )
    ok_true, reasons_true = imp_mod.validate_meaningful_improvement_diff(p_true, cand_tests)
    assert not ok_true and any("dummy constant assertion" in r for r in reasons_true)

    # 2. Test body that asserts without calling any subject under test
    p_nocall = apply_edits(
        root,
        [
            Edit(
                "tests/test_calc.py",
                "def test_old() -> None:\n    assert True\n",
                "def test_old() -> None:\n    assert True\n\n\n"
                "def test_no_call() -> None:\n    x = 1 + 1\n    assert x == 2\n",
            )
        ],
    )
    ok, reasons = imp_mod.validate_meaningful_improvement_diff(p_nocall, cand_tests)
    assert not ok and any("does not exercise" in r for r in reasons)

    # 3. JS dummy constant assertion
    p_js = apply_edits(
        root,
        [Edit("tests/app.test.js", "", "it('dummy', () => { expect(true).toBe(true); });\n")],
    )
    cand_js = imp_mod.ImprovementCandidate(
        actionable=True,
        category="tests",
        title="Add js test",
        target_path="tests/app.test.js",
        scope_paths=("tests/app.test.js",),
        expected_benefit="Cover JS app behavior.",
        rationale="Add test",
        subject_key=imp_mod.make_subject_key("tests", "tests/app.test.js", "Add js test"),
    )
    ok, reasons = imp_mod.validate_meaningful_improvement_diff(p_js, cand_js)
    assert not ok and any("dummy constant JS equality assertion" in r for r in reasons)

    # 4. Short 2-char stem (`io.py`) must not unlock arbitrary paired test files (`validation`)
    (root / "tests" / "test_validation.py").write_text("", encoding="utf-8")
    p_short = apply_edits(
        root,
        [
            Edit("pkg/io.py", "return 1", "return 2"),
            Edit(
                "tests/test_validation.py",
                "",
                "def test_x() -> None:\n    assert int('1') == 1\n",
            ),
        ],
    )
    cand_rel = imp_mod.ImprovementCandidate(
        actionable=True,
        category="reliability",
        title="Harden io",
        target_path="pkg/io.py",
        scope_paths=("pkg/io.py",),
        expected_benefit="Fix return code.",
        rationale="Fix io",
        subject_key=imp_mod.make_subject_key("reliability", "pkg/io.py", "Harden io"),
    )
    ok, reasons = imp_mod.validate_meaningful_improvement_diff(p_short, cand_rel)
    assert not ok and any(
        "out-of-scope file edited: tests/test_validation.py" in r for r in reasons
    )

    # 5. Docstring-only change in non-documentation category
    p_docstr = apply_edits(
        root,
        [
            Edit(
                "pkg/calc.py",
                "def add(a: int, b: int) -> int:",
                'def add(a: int, b: int) -> int:\n    """Add two integers."""',
            )
        ],
    )
    cand_maint = imp_mod.ImprovementCandidate(
        actionable=True,
        category="maintainability",
        title="Clarify calc",
        target_path="pkg/calc.py",
        scope_paths=("pkg/calc.py",),
        expected_benefit="Improve calc behavior.",
        rationale="Refactor",
        subject_key=imp_mod.make_subject_key("maintainability", "pkg/calc.py", "Clarify calc"),
    )
    ok, reasons = imp_mod.validate_meaningful_improvement_diff(p_docstr, cand_maint)
    assert not ok and any("docstring-only" in r for r in reasons)

    # 6. Trivial 1-line documentation tweak
    p_triv_doc = apply_edits(
        root, [Edit("README.md", "Existing description.", "Existing description!")]
    )
    cand_doc = imp_mod.ImprovementCandidate(
        actionable=True,
        category="documentation",
        title="Polish README",
        target_path="README.md",
        scope_paths=("README.md",),
        expected_benefit="Make README clearer for operators.",
        rationale="Docs update",
        subject_key=imp_mod.make_subject_key("documentation", "README.md", "Polish README"),
    )
    ok, reasons = imp_mod.validate_meaningful_improvement_diff(p_triv_doc, cand_doc)
    assert not ok and any("too trivial" in r for r in reasons)

    # 7. Python pure self-comparison & unittest tautology rejected; legitimate calls preserved
    p_self_cmp = apply_edits(
        root,
        [
            Edit(
                "tests/test_calc.py",
                "def test_dummy_true() -> None:\n    assert True\n",
                "def test_self_cmp() -> None:\n    x = add(1, 2)\n    assert x == x\n",
            )
        ],
    )
    ok, reasons = imp_mod.validate_meaningful_improvement_diff(p_self_cmp, cand_tests)
    assert not ok and any("self-comparison" in r for r in reasons)

    p_ut_dummy = apply_edits(
        root,
        [
            Edit(
                "tests/test_calc.py",
                "def test_self_cmp() -> None:\n    x = add(1, 2)\n    assert x == x\n",
                "def test_ut_dummy(self) -> None:\n"
                "    self.assertTrue(True)\n",
            )
        ],
    )
    ok, reasons = imp_mod.validate_meaningful_improvement_diff(p_ut_dummy, cand_tests)
    assert not ok and any("dummy constant unittest" in r for r in reasons)

    # Restore clean file content before testing legitimate Python test case
    (root / "tests" / "test_calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n\n"
        "def test_old() -> None:\n    assert add(0, 1) == 1\n",
        encoding="utf-8",
    )
    p_py_valid = apply_edits(
        root,
        [
            Edit(
                "tests/test_calc.py",
                "def test_old() -> None:\n    assert add(0, 1) == 1\n",
                "def test_old() -> None:\n    assert add(0, 1) == 1\n\n\n"
                "def test_add_equality() -> None:\n"
                "    res = add(2, 3)\n"
                "    assert res == 5\n"
                "    assert add(1, 2) == add(2, 1)\n",
            )
        ],
    )
    ok_py_valid, reasons_py_valid = imp_mod.validate_meaningful_improvement_diff(
        p_py_valid, cand_tests
    )
    assert ok_py_valid, reasons_py_valid

    # 8. JS expect(true).toBeTruthy() / expect(x).toBe(x) rejected; real expect() preserved
    for bad_js in (
        "it('t1', () => { expect(true).toBeTruthy(); });\n",
        "it('t2', () => { expect(1 === 1).toBeTruthy(); });\n",
        "it('t3', () => { const v = f(); expect(v).toBe(v); });\n",
    ):
        (root / "tests" / "app.test.js").write_text("", encoding="utf-8")
        p_js_bad = apply_edits(root, [Edit("tests/app.test.js", "", bad_js)])
        ok_b, r_b = imp_mod.validate_meaningful_improvement_diff(p_js_bad, cand_js)
        assert not ok_b, (bad_js, r_b)

    (root / "tests" / "app.test.js").write_text("", encoding="utf-8")
    p_js_good = apply_edits(
        root,
        [
            Edit(
                "tests/app.test.js",
                "",
                "it('adds', () => {\n"
                "  const res = sumValues(2, 3);\n"
                "  expect(res).toBeTruthy();\n"
                "  expect(res).toBe(5);\n"
                "});\n",
            )
        ],
    )
    ok_js_good, reasons_js_good = imp_mod.validate_meaningful_improvement_diff(
        p_js_good, cand_js
    )
    assert ok_js_good, reasons_js_good


# ------------------------------------------------------------------ M-04: Category-Aware PR Authz
@pytest.mark.anyio
async def test_m04_open_pr_evaluates_job_gate_category_not_hardcoded_lint(
    tmp_path: Path, db: Database
) -> None:
    """When finding_id is None, open_approved_pr must authorize using job.gate['category']."""
    fix_full = f"{OWNER}/nexus-sandbox-fixture"
    remote = FakeRemote()
    base_sha = remote.add_repo(fix_full, {"README.md": "# Title\n"})
    branch = "nexus/improve/docs-guide-1"
    tree_sha = _sha("tree", "docs-guide")
    head_sha = _sha("commit", tree_sha, base_sha)
    remote.repos[fix_full].trees[tree_sha] = {
        "README.md": "# Title\n\nDetailed runbook documentation.\n"
    }
    remote.repos[fix_full].commits[head_sha] = {
        "tree": tree_sha,
        "parents": [base_sha],
        "message": "improve(nexus-improvement): add docs guide",
    }
    remote.repos[fix_full].refs[branch] = head_sha
    settings = settings_for(
        tmp_path,
        NEXUS_FIXTURE_MODE_ENABLED="true",
        NEXUS_WRITE_ALLOWLIST=fix_full,
        NEXUS_BRANCH_PUSH_ENABLED="true",
        NEXUS_BRANCH_PUSH_SCOPE="allowlist",
        NEXUS_BRANCH_PUSH_ALLOWLIST=fix_full,
        NEXUS_AUTO_OPEN_PR="true",
    )
    # First restrict repair_categories to ['lint'] only: documentation job must NOT auto-open
    # (proves open_approved_pr does not coerce finding_id=None to 'lint').
    AutonomyPolicy(settings, db).set_repository(
        fix_full,
        "owner",
        "restrict auto PR to lint first",
        fields={"mode": 4, "repair_categories": ["lint"]},
    )
    with db.session() as s:
        repo = Repository(
            id=20,
            full_name=fix_full,
            name="nexus-sandbox-fixture",
            owner=OWNER,
            html_url=f"https://github.com/{fix_full}",
            visibility="private",
            is_private=True,
            is_fork=False,
            is_archived=False,
            default_branch="main",
            size_kb=4,
        )
        s.add(repo)
        s.flush()
        diff_hash = "d" * 64
        ok_ev, ev, ev_err = build_verification_evidence(
            profile={
                "docs_only": True,
                "has_non_doc_files": False,
                "dockerfile": False,
                "languages": {},
                "python": [],
                "node": [],
                "java": False,
            },
            steps=[
                {
                    "name": "doc-check:.",
                    "tool": "doc-check",
                    "tool_version": "builtin",
                    "category": "documentation",
                    "exit_code": 0,
                    "timed_out": False,
                    "output_valid": True,
                    "started_at": "2026-12-18T00:00:00+00:00",
                    "completed_at": "2026-12-18T00:00:01+00:00",
                    "analysis": True,
                }
            ],
            base_sha=base_sha,
            diff_hash=diff_hash,
            target_fixed=True,
            introduced=[],
            also_fixed=[],
            coverage=1.0,
            baseline_coverage=1.0,
            secret_scan_meta={
                "tool": "nexus-secrets",
                "tool_version": "builtin",
                "exit_code": 0,
                "timed_out": False,
                "output_valid": True,
                "started_at": "2026-12-18T00:00:00+00:00",
                "completed_at": "2026-12-18T00:00:01+00:00",
            },
        )
        assert ok_ev, ev_err
        job = RepairJob(
            repository_id=repo.id,
            finding_id=None,
            status="branch_pushed",
            job_kind="improvement",
            subject_key="documentation:readme.md:guide",
            benefit="Document recovery setup clearly.",
            explanation="Document recovery setup clearly.",
            base_sha=base_sha,
            branch=branch,
            head_sha=head_sha,
            diff_hash=diff_hash,
            change_stats={"files": 1, "lines": 3},
            risk_tier="low",
            gate={"category": "documentation", "title": "Add docs guide"},
            verification=ev,
        )
        s.add(job)
        s.flush()
        job_id = job.id
        audit.append(
            s,
            "repair",
            "contribution.pushed",
            fix_full,
            {"job_id": job_id, "branch": job.branch, "commit_sha": head_sha},
        )

    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        with pytest.raises(PolicyViolation, match="needs an unexpired, unused approval"):
            await repair_service.open_approved_pr(settings, db, job_id, writer=w, reader=r)

    # Switch repair_categories to ['documentation']: auto-PR uses job.gate['category'].
    AutonomyPolicy(settings, db).set_repository(
        fix_full,
        "owner",
        "allow docs category auto PR",
        fields={"mode": 4, "repair_categories": ["documentation"]},
    )
    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        out = await repair_service.open_approved_pr(settings, db, job_id, writer=w, reader=r)
    assert out.status == "pr_opened" and out.pr_url and "/pull/1" in out.pr_url


# ------------------------------------------------------------------ M-05: Stale Orphan Recovery
def test_m05_stale_generating_orphan_recovers_while_active_generating_blocks(
    tmp_path: Path, db: Database
) -> None:
    """Stale attempts=0 generating improvement jobs recover; active running ones stay blocked."""
    del tmp_path
    repo_id = _seed_repo_row(db, APP, last_sha="a" * 40, with_scan=True)
    with db.session() as s:
        stale = RepairJob(
            repository_id=repo_id,
            finding_id=None,
            status="generating",
            job_kind="improvement",
            subject_key="tests:calc.py:edge-cases",
            attempts=0,
            updated_at=datetime.now(UTC) - timedelta(hours=2),
        )
        s.add(stale)
        s.flush()
        stale_id = stale.id

    # Before recovery, active-status check treats generating as occupied
    dup_before, reason_before = imp_mod.has_prior_or_duplicate_work(
        db, repo_id, APP, "a" * 40, "tests:calc.py:edge-cases"
    )
    assert dup_before and reason_before and "(generating)" in reason_before

    # Simulate an active AgentGoal running: orphan recovery must not touch live work
    with db.session() as s:
        s.add(AgentGoal(kind="repair", target=APP, status="running"))
    assert imp_mod.release_stale_improvement_orphans(db, repo_id, APP, stale_minutes=20) == 0

    # Once no live job/goal exists, stale attempts==0 orphan is released and no longer blocks retry
    with db.session() as s:
        goal = s.scalars(select(AgentGoal)).one()
        goal.status = "failed"
    assert imp_mod.release_stale_improvement_orphans(db, repo_id, APP, stale_minutes=20) == 1
    with db.session() as s:
        row = s.get(RepairJob, stale_id)
        assert row is not None and row.status == "failed"
    assert imp_mod.has_prior_or_duplicate_work(
        db, repo_id, APP, "a" * 40, "tests:calc.py:edge-cases"
    ) == (
        False,
        None,
    )

    # Active in-flight generating job with running worker job is NOT released
    with db.session() as s:
        active = RepairJob(
            repository_id=repo_id,
            finding_id=None,
            status="generating",
            job_kind="improvement",
            subject_key="tests:calc.py:other",
            attempts=1,
            updated_at=datetime.now(UTC),
        )
        s.add(active)
        s.add(Job(kind="repair", target=APP, status="running"))
    assert imp_mod.release_stale_improvement_orphans(db, repo_id, APP, stale_minutes=20) == 0
    assert imp_mod.has_prior_or_duplicate_work(
        db, repo_id, APP, "a" * 40, "tests:calc.py:other"
    )[0] is True


# ------------------------------------------------------------ M-06: Commit, Reviewer, Docs-Only
def test_m06_commit_prefix_and_documentation_only_verification(
    tmp_path: Path, db: Database
) -> None:
    """Improvement commits start with improve(...); docs-only repos run doc-check cleanly."""
    doc_root = tmp_path / "docs_repo"
    doc_root.mkdir()
    (doc_root / "README.md").write_text("# Docs\n\nSee [Guide](docs/guide.md).\n", encoding="utf-8")
    (doc_root / "docs").mkdir()
    (doc_root / "docs" / "guide.md").write_text("# Guide\n\nSetup steps.\n", encoding="utf-8")

    prof = build_profile(doc_root).to_dict()
    assert prof["docs_only"] is True and prof["languages"] == {}
    check_prof = build_check_profile(prof)
    assert check_prof.profile_kind == "documentation"
    assert list(check_prof.required_names) == ["doc-check:.", "secrets:."]

    settings = settings_for(tmp_path)
    analysis = analyze_tree(settings, doc_root, deep=False)
    assert [f.rule for f in analysis.findings] == []
    ok, ev, reasons = build_verification_evidence(
        profile=analysis.profile,
        steps=analysis.steps,
        base_sha="a" * 40,
        diff_hash="b" * 64,
        target_fixed=True,
        introduced=[],
        also_fixed=[],
        coverage=analysis.coverage,
        baseline_coverage=1.0,
        secret_scan_meta=analysis.secret_scan_meta,
        changed_paths=["README.md"],
    )
    assert ok and ev["passed"] and not reasons

    # Introducing a broken local markdown link fails doc-check verification!
    (doc_root / "README.md").write_text("# Docs\n\nSee [Broken](docs/nope.md).\n", encoding="utf-8")
    broken_analysis = analyze_tree(settings, doc_root, deep=False)
    assert any(f.rule == "broken-doc-link" for f in broken_analysis.findings)
    ok_bad, _, bad_reasons = build_verification_evidence(
        profile=broken_analysis.profile,
        steps=broken_analysis.steps,
        base_sha="a" * 40,
        diff_hash="b" * 64,
        target_fixed=True,
        introduced=[],
        also_fixed=[],
        coverage=broken_analysis.coverage,
        baseline_coverage=1.0,
        secret_scan_meta=broken_analysis.secret_scan_meta,
    )
    assert not ok_bad and any("doc-check:." in r for r in bad_reasons)

    # Non-doc unrecognized or infra/SQL/shell repositories MUST NEVER qualify as docs_only
    unsupported_cases: list[tuple[str, dict[str, str]]] = [
        ("rust_repo", {"README.md": "# Rust\n", "main.rs": "fn main() {}\n"}),
        ("docker_repo", {"README.md": "# App\n", "Dockerfile": "FROM python:3.12-slim\n"}),
        ("shell_repo", {"README.md": "# Ops\n", "deploy.sh": "#!/bin/sh\necho ok\n"}),
        ("ps1_repo", {"README.md": "# Win\n", "setup.ps1": "Write-Output 'ok'\n"}),
        ("sql_repo", {"README.md": "# DB\n", "schema.sql": "CREATE TABLE t (id INT);\n"}),
        ("tf_repo", {"README.md": "# Infra\n", "main.tf": "terraform {}\n"}),
        ("c_repo", {"README.md": "# C\n", "main.c": "int main(void) { return 0; }\n"}),
        ("rb_repo", {"README.md": "# Rb\n", "app.rb": "puts 'hi'\n"}),
        ("cs_repo", {"README.md": "# C#\n", "Program.cs": "class P {}\n"}),
    ]
    for folder, file_map in unsupported_cases:
        sub = tmp_path / folder
        sub.mkdir()
        for rel, body in file_map.items():
            (sub / rel).write_text(body, encoding="utf-8")
        sub_prof = build_profile(sub).to_dict()
        assert sub_prof["docs_only"] is False, (folder, sub_prof)
        sub_cp = build_check_profile(sub_prof)
        assert sub_cp.profile_kind == "empty" and sub_cp.unsupported_reason
        sub_analysis = analyze_tree(settings, sub, deep=False)
        ok_u, _, _ = build_verification_evidence(
            profile=sub_analysis.profile,
            steps=sub_analysis.steps,
            base_sha="a" * 40,
            diff_hash="b" * 64,
            target_fixed=True,
            introduced=[],
            also_fixed=[],
            coverage=sub_analysis.coverage,
            baseline_coverage=1.0,
            secret_scan_meta=sub_analysis.secret_scan_meta,
            changed_paths=[k for k in file_map if k != "README.md"],
        )
        assert not ok_u, f"{folder} unexpectedly passed verification"

    # Even if forced onto a documentation profile, SQL modifications must fail closed
    ok_sql_forced, _, sql_reasons = build_verification_evidence(
        profile={
            "docs_only": True,
            "has_non_doc_files": False,
            "dockerfile": False,
            "languages": {},
            "python": [],
            "node": [],
            "java": False,
        },
        steps=[
            {
                "name": "doc-check:.",
                "tool": "doc-check",
                "tool_version": "builtin",
                "category": "documentation",
                "exit_code": 0,
                "timed_out": False,
                "output_valid": True,
                "started_at": "2026-12-18T00:00:00+00:00",
                "completed_at": "2026-12-18T00:00:01+00:00",
                "analysis": True,
            }
        ],
        base_sha="a" * 40,
        diff_hash="b" * 64,
        target_fixed=True,
        introduced=[],
        also_fixed=[],
        coverage=1.0,
        baseline_coverage=1.0,
        secret_scan_meta=analysis.secret_scan_meta,
        changed_paths=["schema.sql"],
    )
    assert not ok_sql_forced and any("schema.sql" in r for r in sql_reasons)

    # Commit message formatting
    imp_job = RepairJob(
        id=9,
        repository_id=1,
        finding_id=None,
        status="verified",
        job_kind="improvement",
        base_sha="a" * 40,
        explanation="Add input validation tests",
        benefit="Prevent silent regressions in parser",
    )
    msg = repair_service._commit_message(  # noqa: SLF001
        "nexus-improvement", "add-tests", "tests/test_a.py", imp_job
    )
    assert msg.startswith("improve(nexus-improvement): add-tests in tests/test_a.py")
    assert "Benefit: Prevent silent regressions in parser" in msg

    fix_job = RepairJob(
        id=10,
        repository_id=1,
        finding_id=3,
        status="verified",
        job_kind="defect",
        base_sha="a" * 40,
        explanation="Fix zero division",
    )
    assert repair_service._commit_message(  # noqa: SLF001
        "bandit", "B101", "a.py", fix_job
    ).startswith("fix(bandit):")


# ------------------------------------------------------------------ L-01: Untagged Rejections
def test_l01_untagged_legacy_credentials_fail_closed_at_every_boundary(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Untagged GitHubCredential / resolve_credential() fail at Client, Writer, and Clone."""
    from types import SimpleNamespace

    legacy = resolve_credential("auto", {"GH_TOKEN": FAKE_TOKEN})
    assert legacy.purpose is None and legacy.authenticated is True

    with pytest.raises(ReadOnlyViolation, match="explicit 'read'-scoped"):
        GitHubClient(legacy)

    policy = WritePolicy(settings_for(tmp_path), db)
    with pytest.raises(PolicyViolation, match="untagged"):
        GitHubWriter(legacy, policy, db)

    monkeypatch.setattr(
        clones.shutil,
        "disk_usage",
        lambda _path: SimpleNamespace(total=10 * 1024**3, used=9 * 1024**3, free=1 * 1024**3),
    )
    with pytest.raises(clones.CloneError, match="untagged"):
        clones.ensure_clone(tmp_path / "ws", APP, "main", 5, 100, credential=legacy)


# ------------------------------------------------------------------ L-02: End-to-End Offline Cycle
@pytest.mark.anyio
async def test_l02_end_to_end_offline_improvement_report_notifications_and_recovery(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Offline integration: improvement workflow + branch push + report + delivery + recovery."""
    src = tmp_path / "clean_src"
    files = {
        "calc.py": (
            "def price_with_tax(amount: float, rate: float) -> float:\n"
            "    if amount < 0:\n"
            "        raise ValueError('negative amount')\n"
            "    return round(amount * (1.0 + rate), 2)\n"
        ),
        "tests/__init__.py": "",
        "tests/test_calc.py": (
            "from calc import price_with_tax\n\n"
            "def test_basic() -> None:\n"
            "    assert price_with_tax(100.0, 0.1) == 110.0\n"
        ),
        "pyproject.toml": "[project]\nname = 'clean-calc'\nversion = '0.1.0'\n",
    }
    base_sha = _init_git_repo(src, files)
    remote = FakeRemote()
    head = remote.add_repo(APP, files)
    remote.repos[APP].private = False

    settings = settings_for(
        tmp_path,
        NEXUS_SCAN_ALLOWLIST="phase3-remed",
        NEXUS_BRANCH_PUSH_ENABLED="true",
        NEXUS_BRANCH_PUSH_SCOPE="allowlist",
        NEXUS_BRANCH_PUSH_ALLOWLIST=APP,
        NEXUS_DAILY_COMMIT="false",
        NEXUS_NOTIFY_EMAIL_TO="owner@example.com",
        NEXUS_SMTP_HOST="smtp.example.com",
        NEXUS_TELEGRAM_CHAT_ID="99999",
        NEXUS_NOTIFY_EMAIL_MIN="INFO",
        NEXUS_NOTIFY_TELEGRAM_MIN="INFO",
    )
    AutonomyPolicy(settings, db).set_repository(
        APP,
        "owner",
        "enable branch_push in isolated test",
        fields={"mode": 3},
    )
    _seed_repo_row(db, APP, last_sha=head, with_scan=True)

    monkeypatch.setattr(
        repair_service,
        "ensure_clone",
        lambda _ws, _full, _br, _sz, _mx, **_kw: CloneResult(APP, src, head, "cloned"),
    )

    def clean_analyze(
        _settings: Any, root: Path, deep: bool = True, *_a: Any, **_k: Any
    ) -> Analysis:
        from nexus.repair.test_validation import inspect_python_test_ast, is_python_test_path

        del deep
        assert (root / "calc.py").exists()
        now_iso = datetime.now(UTC).isoformat()
        collected: list[str] = []
        for p in sorted(root.rglob("*.py")):
            rel = p.relative_to(root).as_posix()
            if is_python_test_path(rel):
                rep = inspect_python_test_ast(rel, p.read_text(encoding="utf-8"))
                collected.extend(f"{rel}::{q}" for q in rep.discoverable)
        return Analysis(
            findings=[],
            steps=[
                {
                    "name": "ruff:.",
                    "tool": "ruff",
                    "tool_version": "ruff@test",
                    "exit_code": 0,
                    "timed_out": False,
                    "output_valid": True,
                    "started_at": now_iso,
                    "completed_at": now_iso,
                    "duration_s": 0.1,
                    "image": "python:3.12-slim-bookworm",
                    "analysis": True,
                },
                {
                    "name": "bandit:.",
                    "tool": "bandit",
                    "tool_version": "bandit@test",
                    "exit_code": 0,
                    "timed_out": False,
                    "output_valid": True,
                    "started_at": now_iso,
                    "completed_at": now_iso,
                    "duration_s": 0.1,
                    "image": "python:3.12-slim-bookworm",
                    "analysis": True,
                },
                {
                    "name": "pytest:.",
                    "tool": "pytest",
                    "tool_version": "pytest@test",
                    "exit_code": 0,
                    "timed_out": False,
                    "output_valid": True,
                    "started_at": now_iso,
                    "completed_at": now_iso,
                    "duration_s": 0.1,
                    "image": "python:3.12-slim-bookworm",
                    "analysis": True,
                    "collected_tests": collected,
                    "collected_count": len(collected),
                },
            ],
            profile=build_profile(root).to_dict(),
            secret_scan_meta={
                "tool": "nexus-secrets",
                "tool_version": "builtin",
                "exit_code": 0,
                "timed_out": False,
                "output_valid": True,
                "started_at": now_iso,
                "completed_at": now_iso,
                "image": "host-read-only",
            },
        )

    monkeypatch.setattr(repair_service, "analyze_tree", clean_analyze)

    router = FakeRouter(
        [
            # 1. Select improvement
            {
                "actionable": True,
                "category": "tests",
                "title": "Test negative price validation",
                "target_path": "tests/test_calc.py",
                "scope_paths": ["tests/test_calc.py"],
                "expected_benefit": "Verifies ValueError is raised on negative amounts.",
                "rationale": "Edge-case exception path lacks unit test coverage.",
                "confidence": "high",
            },
            # 2. Generate test addition
            {
                "explanation": "Add negative-amount ValueError test for price_with_tax.",
                "edits": [{
                    "path": "tests/test_calc.py",
                    "search": "    assert price_with_tax(100.0, 0.1) == 110.0\n",
                    "replace": (
                        "    assert price_with_tax(100.0, 0.1) == 110.0\n\n\n"
                        "def test_negative_amount_raises() -> None:\n"
                        "    import pytest\n\n"
                        "    with pytest.raises(ValueError, match='negative amount'):\n"
                        "        price_with_tax(-1.0, 0.1)\n"
                    ),
                }],
            },
            # 3. Reviewer approves improvement + expected_benefit
            {
                "verdict": "approve",
                "concerns": [],
            },
        ]
    )

    from nexus.agents import roles as roles_mod

    monkeypatch.setattr(
        roles_mod,
        "_job_dir",
        lambda _ctx, jid, tag: tmp_path / "work" / f"{tag}_{jid}",
    )

    goal_id, created = workflows.start_goal(
        settings, db, "repair", APP, requested_by="test"
    )
    assert created
    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        await workflows.build_runtime(
            settings,
            db,
            FakeServices(router, w, r),  # type: ignore[arg-type]
            retry_base_s=0,
            poll_s=0.02,
            heartbeat_s=0.05,
        ).run()

    detail = workflows.goal_detail(db, goal_id)
    assert detail is not None and detail["status"] == "succeeded"
    assert detail["summary"]["result"] == "awaiting_approval"

    with db.session() as s:
        job = s.scalars(select(RepairJob)).one()
        assert job.job_kind == "improvement"
        assert job.branch and job.branch.startswith("nexus/improve/")
        assert job.head_sha and len(job.head_sha) == 40
        assert job.diff_hash and job.verification and validate_verification_evidence(
            job.verification, expected_base_sha=head, expected_diff_hash=job.diff_hash
        )[0]
        assert s.scalars(select(Approval)).all() != []
        # Reviewer prompt must evaluate expected_benefit for improvement jobs
        assert any(
            "Expected benefit" in req.prompt
            for req in router.requests
            if req.task == "review"
        )
        pushed_branch = job.branch
        pushed_sha = job.head_sha

    # Run offline scheduled cycle (no live scans / Docker) + verify report + email/telegram delivery
    monkeypatch.setattr(
        cycle_mod,
        "_docker_preflight",
        lambda *_a, **_k: {"available": False, "started": False, "detail": "mocked offline"},
    )

    delivered: dict[str, list[str]] = {"email": [], "telegram": []}

    class StubChannel:
        def __init__(self, name: str) -> None:
            self.name = name

        def send(self, notification: Any) -> str:
            delivered[self.name].append(notification.message)
            return "ok"

    monkeypatch.setattr(
        "nexus.notify.channels.build_channels",
        lambda _s: {"email": StubChannel("email"), "telegram": StubChannel("telegram")},
    )
    monkeypatch.setattr("nexus.orchestrator.worker.plan_daily_cycle", lambda *_a: [])

    async def fake_worker(*_a: object, **_k: object) -> dict[str, int]:
        return {"succeeded": 0, "failed": 0, "retried": 0, "stopped": 0}

    monkeypatch.setattr("nexus.orchestrator.worker.run_worker", fake_worker)

    assert (
        await cycle_mod.run_cycle(
            settings, db, trigger="recovery", scheduled_slot="2026-12-18"
        )
        == 0
    )
    # Duplicate recovery/scheduled check must detect slot already succeeded (returns skipped)
    assert (
        await cycle_mod.run_cycle(
            settings, db, trigger="scheduled", scheduled_slot="2026-12-18"
        )
        == 0
    )
    slot_plan = cycle_mod.assess_recovery(
        db, settings, now=datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
    )
    assert slot_plan["recommended_slot"] != "2026-12-18"

    deliver_pending(
        db,
        settings,
        channels={"email": StubChannel("email"), "telegram": StubChannel("telegram")},
    )
    assert any(pushed_branch in m and pushed_sha in m for m in delivered["email"])
    assert any(pushed_branch in m and pushed_sha in m for m in delivered["telegram"])
    assert base_sha  # git repo initialized cleanly
