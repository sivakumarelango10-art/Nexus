"""Tests for defect-free autonomous improvement selection, gating, and execution."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from nexus.agents import workflows
from nexus.core.policy import AutonomyPolicy
from nexus.db.models import Approval, AuditLog, RepairJob, Repository, RepositoryScan
from nexus.db.session import Database
from nexus.intelligence.scan_service import Analysis
from nexus.repair import improvements as imp_mod
from nexus.repair import service as repair_service
from nexus.repair.edits import Edit, apply_edits
from nexus.workspace.clones import CloneResult
from tests.conftest import OWNER
from tests.fake_remote import FakeRemote
from tests.unit.test_agents import FakeServices
from tests.unit.test_repair import (
    BUGGY,
    GOOD,
    FakeRouter,
    patch_env,
    reader_for,
    seed_db,
    settings_for,
    writer_for,
)

pytestmark = pytest.mark.anyio
APP = f"{OWNER}/clean-app"


def _seed_clean_repo(db: Database, head: str, full_name: str = APP, repo_id: int = 1) -> int:
    owner, name = full_name.split("/", 1)
    with db.session() as s:
        repo = Repository(
            id=repo_id,
            full_name=full_name,
            name=name,
            owner=owner,
            html_url=f"https://github.com/{full_name}",
            description="clean app",
            visibility="private",
            is_private=True,
            is_fork=False,
            is_archived=False,
            can_push=True,
            default_branch="main",
            size_kb=10,
            open_issues=1,
        )
        s.add(repo)
        s.flush()
        scan = RepositoryScan(
            repository_id=repo.id,
            status="succeeded",
            head_sha=head,
            deep=True,
            health_score=95,
            summary={"coverage": 1.0, "confidence": "high", "result": "clean", "counts": {}},
        )
        s.add(scan)
        s.flush()
        return repo.id


def _clean_analyze_factory(tree_path: Path):
    def fake_analyze(_settings: object, root: Path, deep: bool, sandbox: object) -> Analysis:
        from nexus.repair.test_validation import inspect_python_test_ast, is_python_test_path

        _ = (tree_path, deep, sandbox)
        now_iso = datetime.now(UTC).isoformat()
        collected: list[str] = []
        for p in sorted(root.rglob("*.py")):
            rel = p.relative_to(root).as_posix()
            if is_python_test_path(rel):
                rep = inspect_python_test_ast(rel, p.read_text(encoding="utf-8"))
                collected.extend(f"{rel}::{q}" for q in rep.discoverable)
        has_tests = any((root / "tests").glob("test_*.py")) if (root / "tests").is_dir() else False
        profile: dict[str, object] = {
            "python": [{
                "path": ".",
                "manager": "pip",
                "requirement_files": [],
                "has_pyproject": False,
                "has_tests": has_tests,
                "has_typecheck": False,
            }]
        }
        steps: list[dict[str, object]] = [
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
                "name": "pytest:." if has_tests else "pytest:.",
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
        ]
        if not has_tests:
            steps.pop()  # simulate optional pytest step omitted when no tests exist yet
        return Analysis([], steps, profile, {
            "tool": "nexus-secrets",
            "tool_version": "builtin",
            "exit_code": 0,
            "timed_out": False,
            "output_valid": True,
            "started_at": now_iso,
            "completed_at": now_iso,
            "image": "host-read-only",
        })

    return fake_analyze


def _setup_clean_tree(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch, remote: FakeRemote
) -> tuple[str, Path]:
    files = {
        "calc.py": (
            "# TODO: handle negative discounts safely\n"
            "def price_with_tax(amount: float, rate: float) -> float:\n"
            "    return round(amount * (1.0 + rate), 2)\n"
        ),
    }
    head = remote.add_repo(APP, files)
    _seed_clean_repo(db, head)
    clone = tmp_path / "clone"
    clone.mkdir(exist_ok=True)
    (clone / "calc.py").write_text(files["calc.py"], encoding="utf-8")

    monkeypatch.setattr(
        repair_service,
        "ensure_clone",
        lambda *_a, **_k: CloneResult(APP, clone, head, "unchanged"),
    )
    monkeypatch.setattr(repair_service, "analyze_tree", _clean_analyze_factory(clone))
    return head, clone


async def test_defects_are_prioritized_strictly_over_improvements(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = FakeRemote()
    full = f"{OWNER}/nexus-sandbox-fixture"
    head = remote.add_repo(full, {"calc.py": BUGGY})
    patch_env(monkeypatch, tmp_path, head)
    fid = seed_db(db, head, full)
    settings = settings_for(tmp_path)
    AutonomyPolicy(settings, db).set_repository(full, "test", "allow patch", fields={"mode": 3})

    called_improve: list[bool] = []

    async def boom_improve(*_a: object, **_k: object) -> Any:
        called_improve.append(True)
        raise AssertionError("improvement selection must not run when an open defect exists")

    monkeypatch.setattr(imp_mod, "select_improvement", boom_improve)
    chosen_fid, out = await repair_service.repair_or_improve_repository(
        settings, db, full, router=FakeRouter([GOOD]),  # type: ignore[arg-type]
    )
    assert chosen_fid == fid
    assert out.status == "proposed"
    assert called_improve == []


def test_signal_inspection_finds_todos_untested_modules_and_docs(
    tmp_path: Path, db: Database
) -> None:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    (repo_dir / "service.py").write_text(
        "# TODO: validate empty payload\n"
        "def process_items(items):\n"
        "    out = []\n"
        "    for item in items:\n"
        "        try:\n"
        "            out.append(str(item).strip())\n"
        "        except Exception:\n"
        "            pass\n"
        "    return out\n"
        "    # extra lines\n"
        "    # to ensure source threshold\n"
        "    # is comfortably met\n",
        encoding="utf-8",
    )
    (repo_dir / "Button.tsx").write_text(
        'export const Icon = () => <img src="/a.png" />;\n',
        encoding="utf-8",
    )
    _seed_clean_repo(db, "a" * 40)
    signals = imp_mod.inspect_repository_signals(db, APP, repo_dir, head_sha="a" * 40)
    assert any("TODO: validate empty payload" in x for x in signals["todos"])
    assert "service.py" in signals["untested_sources"]
    assert any("missing README.md" in x for x in signals["documentation"])
    assert any("<img> without alt attribute" in x for x in signals["accessibility"])
    assert any("swallows Exception" in x for x in signals["reliability"])


def test_validate_meaningful_improvement_diff_rejects_cosmetic_and_speculative_changes(
    tmp_path: Path,
) -> None:
    (tmp_path / "app.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )
    cand = imp_mod.ImprovementCandidate(
        actionable=True,
        category="maintainability",
        title="Guard divide helper",
        target_path="app.py",
        expected_benefit="Prevent unexpected edge failures with explicit guard",
        scope_paths=("app.py",),
        rationale="Add clear validation",
        subject_key="k1",
    )

    # 1. Comment-only change
    ws1 = tmp_path / "ws1"
    ws1.mkdir()
    (ws1 / "app.py").write_text((tmp_path / "app.py").read_text(encoding="utf-8"), encoding="utf-8")
    p_comment = apply_edits(ws1, [Edit("app.py", "def add", "# helpful comment\ndef add")])
    ok, reasons = imp_mod.validate_meaningful_improvement_diff(p_comment, cand)
    assert not ok and any("comment-only" in r for r in reasons)

    # 2. Suppression pragma added
    ws2 = tmp_path / "ws2"
    ws2.mkdir()
    (ws2 / "app.py").write_text((tmp_path / "app.py").read_text(encoding="utf-8"), encoding="utf-8")
    p_sup = apply_edits(ws2, [Edit("app.py", "return a + b", "return a + b  # noqa")])
    ok2, reasons2 = imp_mod.validate_meaningful_improvement_diff(p_sup, cand)
    assert not ok2 and any("suppression" in r for r in reasons2)

    # 3. Tests improvement without assertions is rejected
    cand_test = imp_mod.ImprovementCandidate(
        actionable=True,
        category="tests",
        title="Add unit tests for add",
        target_path="tests/test_app.py",
        expected_benefit="Verify behavior with automated tests",
        scope_paths=("tests/test_app.py",),
        rationale="No tests exist",
        subject_key="k2",
    )
    ws3 = tmp_path / "ws3"
    ws3.mkdir()
    p_notest = apply_edits(
        ws3,
        [Edit("tests/test_app.py", "", "def test_add() -> None:\n    pass\n")],
    )
    ok3, reasons3 = imp_mod.validate_meaningful_improvement_diff(p_notest, cand_test)
    assert not ok3


async def test_honest_decline_when_no_worthwhile_improvement_exists(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = FakeRemote()
    _setup_clean_tree(tmp_path, db, monkeypatch, remote)
    settings = settings_for(
        tmp_path,
        NEXUS_SCAN_ALLOWLIST=APP,
        NEXUS_BRANCH_PUSH_ENABLED="true",
        NEXUS_BRANCH_PUSH_SCOPE="allowlist",
        NEXUS_BRANCH_PUSH_ALLOWLIST=APP,
    )
    AutonomyPolicy(settings, db).set_repository(
        APP, "owner", "clean repo check", fields={"mode": 3}
    )

    decline = {
        "actionable": False,
        "decline_reason": "Module already concise and well-structured; no change needed.",
    }
    fid, out = await repair_service.repair_or_improve_repository(
        settings, db, APP, router=FakeRouter([decline]),  # type: ignore[arg-type]
    )
    assert fid is None
    assert out.status == "no_worthwhile_improvement"
    assert remote.writes() == []
    with db.session() as s:
        assert list(s.scalars(select(RepairJob))) == []
        actions = [a.action for a in s.scalars(select(AuditLog).order_by(AuditLog.id))]
    assert "improvement.none" in actions


async def test_clean_repo_improvement_pushes_isolated_branch_and_requires_approval(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = FakeRemote()
    _head, clone = _setup_clean_tree(tmp_path, db, monkeypatch, remote)
    orig_calc = (clone / "calc.py").read_text(encoding="utf-8")
    settings = settings_for(
        tmp_path,
        NEXUS_SCAN_ALLOWLIST=APP,
        NEXUS_BRANCH_PUSH_ENABLED="true",
        NEXUS_BRANCH_PUSH_SCOPE="allowlist",
        NEXUS_BRANCH_PUSH_ALLOWLIST=APP,
        NEXUS_AUTO_OPEN_PR="false",
        NEXUS_AUTO_MERGE="false",
    )
    AutonomyPolicy(settings, db).set_repository(
        APP, "owner", "enable improve branch push", fields={"mode": 3}
    )

    select_reply = {
        "actionable": True,
        "category": "tests",
        "title": "Add unit tests for price_with_tax",
        "target_path": "tests/test_calc.py",
        "expected_benefit": "Verifies tax math accuracy and rounding behavior automatically.",
        "scope_paths": ["tests/test_calc.py"],
        "rationale": "calc.py currently has no test suite.",
    }
    cosmetic_reply = {
        "explanation": "added blank test",
        "edits": [{
            "path": "tests/test_calc.py",
            "search": "",
            "replace": "def test_placeholder():\n    pass\n",
        }],
    }
    real_patch_reply = {
        "explanation": "Add unit tests verifying price_with_tax positive and zero rates.",
        "edits": [{
            "path": "tests/test_calc.py",
            "search": "",
            "replace": (
                "from calc import price_with_tax\n\n\n"
                "def test_price_with_tax() -> None:\n"
                "    assert price_with_tax(100.0, 0.1) == 110.0\n"
                "    assert price_with_tax(0.0, 0.18) == 0.0\n"
            ),
        }],
    }
    router = FakeRouter([select_reply, cosmetic_reply, real_patch_reply])
    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        fid, out = await repair_service.repair_or_improve_repository(
            settings, db, APP, router=router, writer=w, reader=r,  # type: ignore[arg-type]
        )
    assert fid is None
    assert out.status == "awaiting_approval"
    assert out.branch is not None and out.branch.startswith("nexus/improve/")
    assert out.head_sha is not None
    # Canonical clone stays unmodified: all changes ran in isolated job_dir.
    assert (clone / "calc.py").read_text(encoding="utf-8") == orig_calc
    assert not (clone / "tests" / "test_calc.py").exists()
    # Remote default branch was untouched; no PR was opened automatically.
    assert remote.repos[APP].pulls == {}
    assert "tests/test_calc.py" in remote.files_at(APP, out.branch)

    with db.session() as s:
        job = s.get(RepairJob, out.job_id)
        assert job is not None
        assert job.job_kind == "improvement"
        assert job.finding_id is None
        assert job.benefit == select_reply["expected_benefit"]
        assert job.subject_key is not None
        actions = [a.action for a in s.scalars(select(AuditLog).order_by(AuditLog.id))]
        app_row = s.scalars(select(Approval)).one()
        assert app_row.kind == "open_pr" and app_row.status == "pending"
    assert "improvement.selected" in actions
    assert "contribution.verified" in actions
    assert "contribution.pushed" in actions

    # Duplicate check: re-running improvement selection on the same target must skip duplicate work!
    router2 = FakeRouter([select_reply])
    async with writer_for(remote, settings, db) as w2, reader_for(remote) as r2:
        _, second = await repair_service.repair_or_improve_repository(
            settings, db, APP, router=router2, writer=w2, reader=r2,  # type: ignore[arg-type]
        )
    assert second.status == "no_worthwhile_improvement"
    assert any("duplicate" in reason.lower() for reason in second.reasons)


async def test_multi_agent_repair_workflow_executes_clean_repo_improvement(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = FakeRemote()
    _head, _clone = _setup_clean_tree(tmp_path, db, monkeypatch, remote)
    settings = settings_for(
        tmp_path,
        NEXUS_SCAN_ALLOWLIST=APP,
        NEXUS_BRANCH_PUSH_ENABLED="true",
        NEXUS_BRANCH_PUSH_SCOPE="allowlist",
        NEXUS_BRANCH_PUSH_ALLOWLIST=APP,
        NEXUS_AUTO_OPEN_PR="false",
        NEXUS_AUTO_MERGE="false",
    )
    AutonomyPolicy(settings, db).set_repository(APP, "owner", "agents improve", fields={"mode": 3})

    select_reply = {
        "actionable": True,
        "category": "reliability",
        "title": "Reject negative rates in price_with_tax",
        "target_path": "calc.py",
        "expected_benefit": "Fails loudly on invalid negative tax rates instead of undercharging.",
        "scope_paths": ["calc.py"],
        "rationale": "rate < 0 silently produces bogus totals.",
    }
    patch_reply = {
        "explanation": "Raise ValueError when tax rate is negative.",
        "edits": [{
            "path": "calc.py",
            "search": (
                "def price_with_tax(amount: float, rate: float) -> float:\n"
                "    return round(amount * (1.0 + rate), 2)"
            ),
            "replace": (
                "def price_with_tax(amount: float, rate: float) -> float:\n"
                "    if rate < 0:\n"
                '        raise ValueError("rate must be non-negative")\n'
                "    return round(amount * (1.0 + rate), 2)"
            ),
        }],
    }
    approve_reply = {"verdict": "approve", "concerns": []}
    router = FakeRouter([select_reply, patch_reply, approve_reply])
    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        goal_id, created = workflows.start_goal(settings, db, "repair", APP, requested_by="test")
        assert created
        await workflows.build_runtime(
            settings,
            db,
            FakeServices(router, w, r),  # type: ignore[arg-type]
            retry_base_s=0,
            poll_s=0.02,
            heartbeat_s=0.05,
        ).run()
    detail = workflows.goal_detail(db, goal_id)
    assert detail is not None
    assert detail["status"] == "succeeded"
    assert detail["summary"]["result"] == "awaiting_approval"
    with db.session() as s:
        job = s.scalars(select(RepairJob)).one()
        assert job.job_kind == "improvement"
        assert job.branch and job.branch.startswith("nexus/improve/")


def test_semantic_duplicate_detection_catches_reworded_titles_and_history(
    db: Database,
) -> None:
    repo_id = _seed_clean_repo(db, "a" * 40)
    old_base = "b" * 40
    # Seed a completed historical improvement (modeled after E2E RepairJob #4)
    prior_key = imp_mod.make_subject_key(
        "tests", "tests/test_stats.py", "Add test for average with negative numbers"
    )
    with db.session() as s:
        s.add(
            RepairJob(
                repository_id=repo_id,
                finding_id=None,
                base_sha=old_base,
                status="merged",
                job_kind="improvement",
                subject_key=prior_key,
                branch="nexus/improve/add-test-for-average-with-nega-30488e16-4",
                benefit="Ensure robustness against negative inputs in statistical calculations",
                explanation="Add a test case for negative numbers in average",
                gate={
                    "category": "tests",
                    "title": "Add test for average with negative numbers",
                    "target_path": "tests/test_stats.py",
                    "scope_paths": ["tests/test_stats.py"],
                    "expected_benefit": (
                        "Ensure robustness against negative inputs in statistical calculations"
                    ),
                },
                diff=(
                    "--- a/tests/test_stats.py\n"
                    "+++ b/tests/test_stats.py\n"
                    "@@ -7,3 +7,7 @@\n"
                    " def test_average_empty() -> None:\n"
                    "     assert average([]) == 0.0\n"
                    "+\n"
                    "+def test_average_negative() -> None:\n"
                    "+    assert average([-1, 0, 1]) == 0.0\n"
                    "+    assert average([]) == 0.0\n"
                ),
            )
        )

    # 1. Reworded title with different word order on a newer base_sha (like RepairJob #5)
    for reworded in (
        "Add test for negative numbers in average",
        "Cover negative values for average()",
        "Add test for negative numbers",
    ):
        cand_key = imp_mod.make_subject_key("tests", "tests/test_stats.py", reworded)
        assert cand_key != prior_key
        dup, reason = imp_mod.has_prior_or_duplicate_work(
            db,
            repo_id,
            APP,
            "a" * 40,
            cand_key,
            category="tests",
            target_path="tests/test_stats.py",
            title=reworded,
            scope_paths=("tests/test_stats.py",),
        )
        assert dup is True, f"expected duplicate for {reworded!r}"
        assert reason and "semantic duplicate" in reason

    # 2. Truncated remote branch slug blocks reworded title even without a local DB row
    reword_key = imp_mod.make_subject_key(
        "tests", "tests/test_stats.py", "Add test for negative numbers in average"
    )
    dup_br, why_br = imp_mod.has_prior_or_duplicate_work(
        db,
        999,
        APP,
        "a" * 40,
        reword_key,
        category="tests",
        target_path="tests/test_stats.py",
        title="Add test for negative numbers in average",
        scope_paths=("tests/test_stats.py",),
        remote_open_branches=["nexus/improve/add-test-for-average-with-nega-30488e16-4"],
    )
    assert dup_br is True and why_br and "remote branch" in why_br

    # 3. Recently rejected open_pr approval blocks renamed title
    with db.session() as s:
        s.add(
            Approval(
                kind="open_pr",
                repository=APP.lower(),
                subject_id=9999,
                subject_key="rej-key-1",
                pin="pin-rej-1",
                title="Document retry timeout behavior",
                status="rejected",
                requested_by="repair",
                expires_at=datetime.now(UTC),
                decided_by="owner",
                decided_at=datetime.now(UTC),
                reason="not needed now",
            )
        )
    doc_key = imp_mod.make_subject_key(
        "documentation", "docs/ops.md", "Add documentation notes for timeout retries"
    )
    dup_rej, why_rej = imp_mod.has_prior_or_duplicate_work(
        db,
        repo_id,
        APP,
        "a" * 40,
        doc_key,
        category="documentation",
        target_path="docs/ops.md",
        title="Add documentation notes for timeout retries",
        scope_paths=("docs/ops.md",),
    )
    assert dup_rej is True and why_rej and "rejected" in why_rej


def test_semantic_duplicate_detection_avoids_false_positives(db: Database) -> None:
    repo_id = _seed_clean_repo(db, "a" * 40)
    prior_key = imp_mod.make_subject_key(
        "tests", "tests/test_stats.py", "Add test for average with negative numbers"
    )
    generic_key = imp_mod.make_subject_key(
        "tests", "tests/test_math.py", "Add test for sum"
    )
    with db.session() as s:
        s.add(
            RepairJob(
                repository_id=repo_id,
                finding_id=None,
                base_sha="a" * 40,
                status="awaiting_approval",
                job_kind="improvement",
                subject_key=prior_key,
                branch="nexus/improve/add-test-for-average-with-nega-30488e16-4",
                gate={
                    "category": "tests",
                    "title": "Add test for average with negative numbers",
                    "target_path": "tests/test_stats.py",
                    "scope_paths": ["tests/test_stats.py"],
                },
            )
        )
        s.add(
            RepairJob(
                repository_id=repo_id,
                finding_id=None,
                base_sha="a" * 40,
                status="merged",
                job_kind="improvement",
                subject_key=generic_key,
                gate={
                    "category": "tests",
                    "title": "Add test for sum",
                    "target_path": "tests/test_math.py",
                    "scope_paths": ["tests/test_math.py"],
                },
            )
        )

    for cat, target, distinct_title in (
        ("tests", "tests/test_stats.py", "Add test for average with empty list"),
        ("tests", "tests/test_stats.py", "Add test for float values in average"),
        ("tests", "tests/test_stats.py", "Add test for median with negative numbers"),
        ("tests", "tests/test_stats.py", "Add test for negative rounding in average"),
        ("tests", "tests/test_math.py", "Add test for sum with negative numbers"),
        ("documentation", "docs/api.md", "Document average API usage and return values"),
    ):
        cand_key = imp_mod.make_subject_key(cat, target, distinct_title)
        dup, reason = imp_mod.has_prior_or_duplicate_work(
            db,
            repo_id,
            APP,
            "a" * 40,
            cand_key,
            category=cat,
            target_path=target,
            title=distinct_title,
            scope_paths=(target,),
            remote_open_branches=["nexus/improve/add-test-for-average-with-nega-30488e16-4"],
        )
        assert dup is False, f"unexpected false positive for {distinct_title!r}: {reason}"


def test_has_duplicate_patch_catches_symbols_renamed_tests_and_repeated_hunks(
    tmp_path: Path, db: Database
) -> None:
    repo_id = _seed_clean_repo(db, "a" * 40)
    with db.session() as s:
        s.add(
            RepairJob(
                repository_id=repo_id,
                finding_id=None,
                base_sha="a" * 40,
                status="awaiting_approval",
                job_kind="improvement",
                subject_key="prior-k",
                diff=(
                    "--- a/tests/test_stats.py\n"
                    "+++ b/tests/test_stats.py\n"
                    "@@ -1,3 +1,6 @@\n"
                    " def test_average() -> None:\n"
                    "     assert average([1, 2, 3]) == 2\n"
                    "+\n"
                    "+def test_average_negative() -> None:\n"
                    "+    assert average([-1, -2, -3]) == -2.0\n"
                    "+    assert average([-5, 5]) == 0.0\n"
                ),
            )
        )

    base_text = "def test_average() -> None:\n    assert average([1, 2, 3]) == 2\n"

    # 1. Exact duplicate added symbol (even with different assertion values)
    ws1 = tmp_path / "ws1"
    (ws1 / "tests").mkdir(parents=True)
    (ws1 / "tests" / "test_stats.py").write_text(base_text, encoding="utf-8")
    p_exact = apply_edits(
        ws1,
        [
            Edit(
                "tests/test_stats.py",
                "    assert average([1, 2, 3]) == 2",
                "    assert average([1, 2, 3]) == 2\n\n\n"
                "def test_average_negative() -> None:\n"
                "    assert average([-2, -4]) == -3.0",
            )
        ],
    )
    dup1, why1 = imp_mod.has_duplicate_patch(db, repo_id, p_exact)
    assert dup1 is True and why1 and "test_average_negative" in why1

    # 2. Semantically equivalent renamed test function
    ws2 = tmp_path / "ws2"
    (ws2 / "tests").mkdir(parents=True)
    (ws2 / "tests" / "test_stats.py").write_text(base_text, encoding="utf-8")
    p_renamed = apply_edits(
        ws2,
        [
            Edit(
                "tests/test_stats.py",
                "    assert average([1, 2, 3]) == 2",
                "    assert average([1, 2, 3]) == 2\n\n\n"
                "def test_negative_average() -> None:\n"
                "    assert average([-2, -4]) == -3.0",
            )
        ],
    )
    dup2, why2 = imp_mod.has_duplicate_patch(db, repo_id, p_renamed)
    assert dup2 is True and why2 and "semantically matching" in why2

    # 3. Repeated substantive lines under an unrelated function name
    ws3 = tmp_path / "ws3"
    (ws3 / "tests").mkdir(parents=True)
    (ws3 / "tests" / "test_stats.py").write_text(base_text, encoding="utf-8")
    p_hunk = apply_edits(
        ws3,
        [
            Edit(
                "tests/test_stats.py",
                "    assert average([1, 2, 3]) == 2",
                "    assert average([1, 2, 3]) == 2\n\n\n"
                "def test_misc_case() -> None:\n"
                "    assert average([-1, -2, -3]) == -2.0\n"
                "    assert average([-5, 5]) == 0.0",
            )
        ],
    )
    dup3, why3 = imp_mod.has_duplicate_patch(db, repo_id, p_hunk)
    assert dup3 is True and why3 and "repeats substantive" in why3

    # 4. Genuinely different test function in the same file is allowed
    ws4 = tmp_path / "ws4"
    (ws4 / "tests").mkdir(parents=True)
    (ws4 / "tests" / "test_stats.py").write_text(base_text, encoding="utf-8")
    p_new = apply_edits(
        ws4,
        [
            Edit(
                "tests/test_stats.py",
                "    assert average([1, 2, 3]) == 2",
                "    assert average([1, 2, 3]) == 2\n\n\n"
                "def test_average_floats() -> None:\n"
                "    assert average([0.5, 1.5]) == 1.0",
            )
        ],
    )
    dup4, why4 = imp_mod.has_duplicate_patch(db, repo_id, p_new)
    assert dup4 is False and why4 is None


async def test_develop_improvement_patch_rejects_disguised_duplicate_symbol(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = FakeRemote()
    head, clone = _setup_clean_tree(tmp_path, db, monkeypatch, remote)
    (clone / "tests").mkdir(exist_ok=True)
    (clone / "tests" / "test_calc.py").write_text(
        "from calc import price_with_tax\n\n\n"
        "def test_basic() -> None:\n"
        "    assert price_with_tax(10, 0.1) == 11.0\n",
        encoding="utf-8",
    )
    settings = settings_for(
        tmp_path,
        NEXUS_SCAN_ALLOWLIST=APP,
        NEXUS_BRANCH_PUSH_ENABLED="true",
        NEXUS_BRANCH_PUSH_SCOPE="allowlist",
        NEXUS_BRANCH_PUSH_ALLOWLIST=APP,
    )
    AutonomyPolicy(settings, db).set_repository(APP, "owner", "dup patch", fields={"mode": 3})
    with db.session() as s:
        s.add(
            RepairJob(
                repository_id=1,
                finding_id=None,
                base_sha=head,
                status="awaiting_approval",
                job_kind="improvement",
                subject_key="old-dup",
                gate={
                    "category": "tests",
                    "title": "Cover zero tax rate",
                    "target_path": "tests/test_calc.py",
                },
                diff=(
                    "--- a/tests/test_calc.py\n"
                    "+++ b/tests/test_calc.py\n"
                    "@@ -1,4 +1,7 @@\n"
                    " def test_basic() -> None:\n"
                    "     assert price_with_tax(10, 0.1) == 11.0\n"
                    "+\n"
                    "+def test_zero_tax() -> None:\n"
                    "+    assert price_with_tax(50, 0.0) == 50.0\n"
                ),
            )
        )
    disguised_select = {
        "actionable": True,
        "category": "tests",
        "title": "Exercise exempt invoice calculation",
        "target_path": "tests/test_calc.py",
        "expected_benefit": "Confirms exempt invoices keep subtotal unchanged.",
        "scope_paths": ["tests/test_calc.py"],
        "rationale": "Missing exempt invoice scenario.",
    }
    duplicate_patch = {
        "explanation": "Add zero tax test.",
        "edits": [{
            "path": "tests/test_calc.py",
            "search": "    assert price_with_tax(10, 0.1) == 11.0",
            "replace": (
                "    assert price_with_tax(10, 0.1) == 11.0\n\n\n"
                "def test_zero_tax() -> None:\n"
                "    assert price_with_tax(100, 0.0) == 100.0"
            ),
        }],
    }
    router = FakeRouter([disguised_select, duplicate_patch, duplicate_patch])
    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        _fid, out = await repair_service.repair_or_improve_repository(
            settings, db, APP, router=router, writer=w, reader=r,  # type: ignore[arg-type]
        )
    assert out.status == "skipped"
    assert any("test_zero_tax" in msg for msg in out.reasons)
    assert remote.writes() == []


def test_signals_include_prior_symbols_and_remote_branches(tmp_path: Path, db: Database) -> None:
    repo_id = _seed_clean_repo(db, "a" * 40)
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    with db.session() as s:
        s.add(
            RepairJob(
                repository_id=repo_id,
                finding_id=None,
                base_sha="a" * 40,
                status="awaiting_approval",
                job_kind="improvement",
                subject_key="k1",
                gate={"category": "tests", "title": "Add test", "target_path": "tests/test_c.py"},
                diff=(
                    "--- a/tests/test_c.py\n"
                    "+++ b/tests/test_c.py\n"
                    "@@ -1,1 +1,2 @@\n"
                    "+def test_add_negative() -> None:\n"
                    "+    assert add(-1, -2) == -3\n"
                ),
            )
        )
    signals = imp_mod.inspect_repository_signals(
        db,
        APP,
        tmp_path,
        head_sha="a" * 40,
        remote_open_branches=["nexus/improve/add-test-for-neg-12345678-9"],
    )
    assert signals["prior_jobs"][0]["title"] == "Add test"
    assert "tests/test_c.py:test_add_negative" in signals["prior_jobs"][0]["added_symbols"]
    assert "nexus/improve/add-test-for-neg-12345678-9" in signals["remote_open_branches"]
