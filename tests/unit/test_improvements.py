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
