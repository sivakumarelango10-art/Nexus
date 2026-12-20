"""Regression tests for Python pytest AST structure and runtime collection validation."""

from __future__ import annotations

import subprocess
import sys
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from nexus.config import Settings
from nexus.db.session import Database
from nexus.execution.sandbox import StepResult
from nexus.intelligence import scan_service
from nexus.intelligence.scan_service import Analysis
from nexus.intelligence.scanners import PYTEST_COLLECT_START, python_steps, validate_step_output
from nexus.repair import improvements as imp_mod
from nexus.repair import service as repair_service
from nexus.repair.edits import Edit, EditError, PatchResult, apply_edits
from nexus.repair.generator import FindingContext
from nexus.repair.test_validation import (
    compare_collected_test_ids,
    inspect_python_test_ast,
    is_python_test_path,
    parse_pytest_collected_ids,
    validate_python_test_patch,
)
from nexus.repair.verification import build_verification_evidence, validate_verification_evidence

_STATS_PY = (
    "def average(nums: list[float]) -> float:\n"
    "    if not nums:\n"
    "        raise ValueError('empty')\n"
    "    return sum(nums) / len(nums)\n"
)

_ORIG_TEST_STATS = (
    "from stats import average\n\n\n"
    "def test_average() -> None:\n"
    "    assert average([2, 4, 6]) == 4.0\n"
)

# Exact structural failure from sandbox commit d08a71269e058e5f6fbf32b7782084d9316927ed
_MALFORMED_NESTED_TEST_STATS = (
    "import pytest\n"
    "from stats import average\n\n\n"
    "def test_average_negative() -> None:\n"
    "    assert average([-2, -4, -6]) == -4.0\n\n"
    "    def test_average() -> None:\n"
    "        assert average([2, 4, 6]) == 4.0\n\n"
    "    def test_average_empty() -> None:\n"
    "        with pytest.raises(ValueError):\n"
    "            average([])\n"
)

_VALID_TOP_LEVEL_TEST_STATS = (
    "import pytest\n"
    "from stats import average\n\n\n"
    "def test_average() -> None:\n"
    "    assert average([2, 4, 6]) == 4.0\n\n\n"
    "def test_average_negative() -> None:\n"
    "    assert average([-2, -4, -6]) == -4.0\n\n\n"
    "def test_average_empty() -> None:\n"
    "    with pytest.raises(ValueError):\n"
    "        average([])\n"
)


def _init_stats_repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)
    (root / "pyproject.toml").write_text(
        "[project]\nname = 'stats-fixture'\nversion = '0.1.0'\n",
        encoding="utf-8",
    )
    (root / "stats.py").write_text(_STATS_PY, encoding="utf-8")
    (root / "tests" / "__init__.py").write_text("", encoding="utf-8")
    (root / "tests" / "test_stats.py").write_text(_ORIG_TEST_STATS, encoding="utf-8")
    return root


def _candidate(
    *,
    category: str = "tests",
    target_path: str = "tests/test_stats.py",
    title: str = "Add average edge-case tests",
) -> imp_mod.ImprovementCandidate:
    return imp_mod.ImprovementCandidate(
        actionable=True,
        category=category,
        title=title,
        target_path=target_path,
        scope_paths=(target_path,),
        expected_benefit="Covers negative values and empty-list errors without hiding tests.",
        rationale="Negative values and ValueError branch need dedicated unit tests.",
        subject_key=imp_mod.make_subject_key(category, target_path, title),
    )


def _settings_for(tmp_path: Path) -> Settings:
    return Settings.load(
        env={
            "NEXUS_ROOT": str(tmp_path),
            "NEXUS_DATA_DIR": str(tmp_path / "data"),
            "NEXUS_DATABASE_URL": f"sqlite:///{(tmp_path / 'nexus.db').as_posix()}",
        },
        root=tmp_path,
    )


def _ok_steps(
    collected_tests: list[str] | None = None, *, include_pytest: bool = True
) -> list[dict[str, Any]]:
    now_iso = datetime.now(UTC).isoformat()
    steps: list[dict[str, Any]] = [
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
    ]
    if include_pytest:
        py_step: dict[str, Any] = {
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
        }
        if collected_tests is not None:
            py_step["collected_tests"] = collected_tests
            py_step["collected_count"] = len(collected_tests)
        steps.append(py_step)
    return steps


def _real_collect(repo_dir: Path) -> list[str]:
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            "-p",
            "no:cacheprovider",
            "--no-header",
        ],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        check=True,
    )
    ids, err = parse_pytest_collected_ids(proc.stdout)
    assert err is None
    return ids


# Case A — Reject nested test_* functions (sandbox commit d08a71269 regression)
def test_case_a_rejects_nested_test_functions_from_sandbox_bug(tmp_path: Path) -> None:
    root = _init_stats_repo(tmp_path)
    patch = apply_edits(
        root,
        [Edit("tests/test_stats.py", _ORIG_TEST_STATS, _MALFORMED_NESTED_TEST_STATS)],
    )

    ok_ast, ast_reasons = validate_python_test_patch(patch, require_new_tests=True)
    assert not ok_ast
    assert any(
        "nested test function 'test_average' inside 'test_average_negative'" in r
        for r in ast_reasons
    )
    assert any(
        "nested test function 'test_average_empty' inside 'test_average_negative'" in r
        for r in ast_reasons
    )
    assert any(
        "removed or renamed existing discoverable test(s): test_average" in r
        for r in ast_reasons
    )

    ok_imp, imp_reasons = imp_mod.validate_meaningful_improvement_diff(patch, _candidate())
    assert not ok_imp
    assert any("nested test function" in r for r in imp_reasons)

    # Also verify real pytest collection confirms only 1 test collects (bug mechanism).
    collected = _real_collect(root)
    assert collected == ["tests/test_stats.py::test_average_negative"]
    ok_col, col_reasons, _ = compare_collected_test_ids(
        ["tests/test_stats.py::test_average"],
        collected,
        require_new_tests=True,
    )
    assert not ok_col
    assert any("missing or renamed" in r for r in col_reasons)


def test_async_nested_test_function_is_rejected() -> None:
    orig = "async def test_outer() -> None:\n    assert await run_job() == 1\n"
    nested = (
        "async def test_outer() -> None:\n"
        "    assert await run_job() == 1\n"
        "    async def test_inner() -> None:\n"
        "        assert await run_job() == 2\n"
    )
    patch = PatchResult(
        [],
        {"tests/test_async.py": nested},
        "--- a/tests/test_async.py\n+++ b/tests/test_async.py\n",
        {"tests/test_async.py": orig},
    )
    ok, reasons = validate_python_test_patch(patch, require_new_tests=False)
    assert not ok
    assert any("nested test function 'test_inner' inside 'test_outer'" in r for r in reasons)


# Case B — Detect accidental renaming or removal of existing top-level tests
def test_case_b_rejects_renamed_or_removed_top_level_test(tmp_path: Path) -> None:
    root = _init_stats_repo(tmp_path)
    renamed = (
        "from stats import average\n\n\n"
        "def test_average_positive_renamed() -> None:\n"
        "    assert average([2, 4, 6]) == 4.0\n\n\n"
        "def test_average_empty() -> None:\n"
        "    assert average([1]) == 1.0\n"
    )
    patch = apply_edits(root, [Edit("tests/test_stats.py", _ORIG_TEST_STATS, renamed)])
    ok, reasons = validate_python_test_patch(patch, require_new_tests=True)
    assert not ok
    assert any(
        "removed or renamed existing discoverable test(s): test_average" in r for r in reasons
    )


# Case C — Accept valid top-level additions and preserve baseline
def test_case_c_accepts_independent_top_level_tests_and_real_pytest_collection(
    tmp_path: Path,
) -> None:
    baseline_dir = tmp_path / "baseline"
    (baseline_dir / "tests").mkdir(parents=True)
    (baseline_dir / "stats.py").write_text(_STATS_PY, encoding="utf-8")
    (baseline_dir / "tests" / "__init__.py").write_text("", encoding="utf-8")
    (baseline_dir / "tests" / "test_stats.py").write_text(_ORIG_TEST_STATS, encoding="utf-8")
    baseline_ids = _real_collect(baseline_dir)
    assert baseline_ids == ["tests/test_stats.py::test_average"]

    candidate_dir = _init_stats_repo(tmp_path / "cand")
    patch = apply_edits(
        candidate_dir,
        [Edit("tests/test_stats.py", _ORIG_TEST_STATS, _VALID_TOP_LEVEL_TEST_STATS)],
    )
    ok_imp, reasons_imp = imp_mod.validate_meaningful_improvement_diff(patch, _candidate())
    assert ok_imp, reasons_imp

    candidate_ids = _real_collect(candidate_dir)
    assert candidate_ids == [
        "tests/test_stats.py::test_average",
        "tests/test_stats.py::test_average_negative",
        "tests/test_stats.py::test_average_empty",
    ]
    ok_col, reasons_col, meta = compare_collected_test_ids(
        baseline_ids, candidate_ids, require_new_tests=True
    )
    assert ok_col, reasons_col
    assert meta["baseline_count"] == 1
    assert meta["candidate_count"] == 3
    assert meta["added"] == [
        "tests/test_stats.py::test_average_negative",
        "tests/test_stats.py::test_average_empty",
    ]


# Case D — Test* classes, TestCase subclasses, __init__/non-Test* rejection, parametrize
def test_case_d_test_classes_unittest_and_non_discoverable_classes(tmp_path: Path) -> None:
    orig = (
        "from stats import average\n\n\n"
        "class TestStats:\n"
        "    def test_average(self) -> None:\n"
        "        assert average([2, 4]) == 3.0\n"
    )
    valid_class = (
        "import unittest\n"
        "from stats import average\n\n\n"
        "class TestStats:\n"
        "    def test_average(self) -> None:\n"
        "        assert average([2, 4]) == 3.0\n\n"
        "    def test_average_negative(self) -> None:\n"
        "        assert average([-2, -4]) == -3.0\n\n\n"
        "class StatsTestCase(unittest.TestCase):\n"
        "    def test_unit(self) -> None:\n"
        "        self.assertEqual(average([10]), 10.0)\n"
    )
    report = inspect_python_test_ast("tests/test_cls.py", valid_class)
    assert set(report.discoverable) == {
        "TestStats::test_average",
        "TestStats::test_average_negative",
        "StatsTestCase::test_unit",
    }
    assert not report.nested_tests
    assert not report.non_discoverable_classes

    ok, reasons = validate_python_test_patch(
        PatchResult([], {"tests/test_cls.py": valid_class}, "diff", {"tests/test_cls.py": orig}),
        require_new_tests=True,
    )
    assert ok, reasons

    # Nested function inside a Test* class method is rejected.
    nested_in_class = (
        "from stats import average\n\n\n"
        "class TestStats:\n"
        "    def test_average(self) -> None:\n"
        "        assert average([2, 4]) == 3.0\n"
        "        def test_hidden() -> None:\n"
        "            assert average([0]) == 0.0\n"
    )
    ok_nested, reasons_nested = validate_python_test_patch(
        PatchResult(
            [], {"tests/test_cls.py": nested_in_class}, "diff", {"tests/test_cls.py": orig}
        ),
        require_new_tests=True,
    )
    assert not ok_nested
    assert any(
        "nested test function 'test_hidden' inside 'TestStats::test_average'" in r
        for r in reasons_nested
    )

    # Non-Test* class and Test* class with __init__ are rejected cleanly.
    bad_classes = (
        "from stats import average\n\n\n"
        "class HelperSuite:\n"
        "    def test_ignored(self) -> None:\n"
        "        assert average([1]) == 1.0\n\n\n"
        "class TestWithInit:\n"
        "    def __init__(self) -> None:\n"
        "        pass\n"
        "    def test_skipped_by_pytest(self) -> None:\n"
        "        assert average([1]) == 1.0\n"
    )
    ok_cls, reasons_cls = validate_python_test_patch(
        PatchResult(
            [],
            {"tests/test_bad_cls.py": bad_classes},
            "diff",
            {"tests/test_bad_cls.py": ""},
        ),
        require_new_tests=True,
    )
    assert not ok_cls
    assert any("HelperSuite.test_ignored" in r for r in reasons_cls)
    assert any("TestWithInit.test_skipped_by_pytest" in r for r in reasons_cls)

    # Verify real pytest collects valid TestStats class properly on disk.
    cls_dir = tmp_path / "cls_repo"
    (cls_dir / "tests").mkdir(parents=True)
    (cls_dir / "stats.py").write_text(_STATS_PY, encoding="utf-8")
    (cls_dir / "tests" / "test_cls.py").write_text(valid_class, encoding="utf-8")
    collected_cls = _real_collect(cls_dir)
    assert "tests/test_cls.py::TestStats::test_average" in collected_cls
    assert "tests/test_cls.py::TestStats::test_average_negative" in collected_cls
    assert "tests/test_cls.py::StatsTestCase::test_unit" in collected_cls


def test_parametrized_tests_tracked_for_expansion_and_shrinkage() -> None:
    p_orig = (
        "import pytest\n"
        "from stats import average\n\n"
        "@pytest.mark.parametrize('nums,expected', [([2, 4], 3.0), ([1], 1.0)])\n"
        "def test_avg_param(nums, expected):\n"
        "    assert average(nums) == expected\n"
    )
    p_shrunk = (
        "import pytest\n"
        "from stats import average\n\n"
        "@pytest.mark.parametrize('nums,expected', [([2, 4], 3.0)])\n"
        "def test_avg_param(nums, expected):\n"
        "    assert average(nums) == expected\n"
    )
    p_expanded = (
        "import pytest\n"
        "from stats import average\n\n"
        "@pytest.mark.parametrize('nums,expected', [([2, 4], 3.0), ([1], 1.0), ([-2, -4], -3.0)])\n"
        "def test_avg_param(nums, expected):\n"
        "    assert average(nums) == expected\n"
    )
    ok_down, reasons_down = validate_python_test_patch(
        PatchResult([], {"tests/test_p.py": p_shrunk}, "diff", {"tests/test_p.py": p_orig}),
        require_new_tests=True,
    )
    assert not ok_down and any("reduced discoverable test count" in r for r in reasons_down)

    ok_up, reasons_up = validate_python_test_patch(
        PatchResult([], {"tests/test_p.py": p_expanded}, "diff", {"tests/test_p.py": p_orig}),
        require_new_tests=True,
    )
    assert ok_up, reasons_up


# Case E — Runtime pytest collection in scan_service, scanners, _verify, and evidence
def test_case_e_scanners_and_scan_service_extract_and_validate_collected_tests(
    tmp_path: Path,
) -> None:
    proj = tmp_path / "proj"
    (proj / "tests").mkdir(parents=True)
    (proj / "pyproject.toml").write_text(
        "[project]\nname = 'stats-proj'\nversion = '0.1.0'\n",
        encoding="utf-8",
    )
    (proj / "stats.py").write_text(_STATS_PY, encoding="utf-8")
    (proj / "tests" / "test_stats.py").write_text(_VALID_TOP_LEVEL_TEST_STATS, encoding="utf-8")

    from nexus.intelligence.profile import PythonProject

    steps = python_steps(PythonProject(".", "pip", [], False, True), run_tests=True)
    pytest_step = next(st for st in steps if st.name == "pytest:.")
    assert "--collect-only" in pytest_step.script
    assert PYTEST_COLLECT_START in pytest_step.script

    # Missing collection block fails output validation when pytest script requested it.
    bad_out = StepResult("pytest:.", 0, "3 passed in 0.01s", "", False, 0.2, False)
    valid, err, _masked = validate_step_output(bad_out, pytest_step.script)
    assert valid is False and err is not None

    # Collection block with collection error fails closed.
    err_stdout = (
        f"3 passed in 0.01s\n{PYTEST_COLLECT_START}\n"
        "ERROR collecting tests/test_stats.py\n"
        "1 error in 0.02s\n"
    )
    valid_err, err_msg, _ = validate_step_output(
        StepResult("pytest:.", 0, err_stdout, "", False, 0.2, False),
        pytest_step.script,
    )
    assert valid_err is False and err_msg is not None

    # Real scan_service.analyze_tree populates collected_tests onto the step log.
    good_stdout = (
        f"3 passed in 0.01s\n{PYTEST_COLLECT_START}\n"
        "tests/test_stats.py::test_average\n"
        "tests/test_stats.py::test_average_negative\n"
        "tests/test_stats.py::test_average_empty\n"
        "3 tests collected in 0.01s\n"
    )

    class _Session:
        def step(self, name: str, *_a: object, **_k: object) -> StepResult:
            if name == "ruff:.":
                return StepResult(name, 0, "[]", "", False, 0.1, False)
            if name == "bandit:.":
                return StepResult(name, 0, '{"results": []}', "", False, 0.1, False)
            if name == "pytest:.":
                return StepResult(name, 0, good_stdout, "", False, 0.2, False)
            return StepResult(name, 0, "", "", False, 0.1, False)

    class _Box:
        def available(self) -> bool:
            return True

        def session(self, *_a: object) -> Any:
            return nullcontext(_Session())

    analysis = scan_service.analyze_tree(_settings_for(tmp_path), proj, True, sandbox=_Box())  # type: ignore[arg-type]
    py_entry = next(s for s in analysis.steps if s["name"] == "pytest:.")
    assert py_entry["output_valid"] is True
    assert py_entry["collected_tests"] == [
        "tests/test_stats.py::test_average",
        "tests/test_stats.py::test_average_negative",
        "tests/test_stats.py::test_average_empty",
    ]
    assert py_entry["collected_count"] == 3


def test_case_e_verify_fails_closed_on_missing_or_reduced_collection_and_passes_non_test_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    baseline_dir = _init_stats_repo(tmp_path / "base")
    cand_dir = _init_stats_repo(tmp_path / "cand")
    (cand_dir / "tests" / "test_stats.py").write_text(_VALID_TOP_LEVEL_TEST_STATS, encoding="utf-8")
    settings = _settings_for(tmp_path)

    ctx_tests = repair_service._Context(
        full_name="owner/stats",
        repo_id=1,
        default_branch="main",
        private=True,
        size_kb=5,
        finding=FindingContext(
            "improve", "Add tests", "info", "Add tests", "tests/test_stats.py", None
        ),
        fingerprint="imp-tests-1",
        scan_head="sha1",
        baseline=set(),
        baseline_coverage=1.0,
        related=[],
        category="tests",
        job_kind="improvement",
        baseline_collected_tests=("tests/test_stats.py::test_average",),
    )

    from nexus.intelligence.profile import build_profile

    # 1. Fail closed if pytest step omits collected_tests when Python test file changed.
    monkeypatch.setattr(
        repair_service,
        "analyze_tree",
        lambda _s, root, **_kw: Analysis(
            findings=[],
            steps=_ok_steps(collected_tests=None, include_pytest=True),
            profile=build_profile(root).to_dict(),
            secret_scan_meta=_ok_steps()[0],
        ),
    )
    passed_missing, ev_missing, prob_missing = repair_service._verify(
        settings,
        ctx_tests,
        cand_dir,
        None,
        diff_hash="h" * 64,
        changed_paths=["tests/test_stats.py"],
        baseline_root=baseline_dir,
    )
    assert not passed_missing
    assert "did not run" in prob_missing
    # Strict verification evidence validator also rejects missing/failed pytest_collection!
    ok_forged, forged_reasons = validate_verification_evidence(
        {**ev_missing, "passed": True},
        expected_base_sha="sha1",
        expected_diff_hash="h" * 64,
    )
    assert not ok_forged and any("pytest test collection" in r for r in forged_reasons)

    # 2. Fail closed if baseline collection count is reduced or baseline node ID lost.
    monkeypatch.setattr(
        repair_service,
        "analyze_tree",
        lambda _s, root, **_kw: Analysis(
            findings=[],
            steps=_ok_steps(collected_tests=["tests/test_stats.py::test_average_negative"]),
            profile=build_profile(root).to_dict(),
            secret_scan_meta=_ok_steps()[0],
        ),
    )
    passed_lost, _ev_lost, prob_lost = repair_service._verify(
        settings,
        ctx_tests,
        cand_dir,
        None,
        diff_hash="h" * 64,
        changed_paths=["tests/test_stats.py"],
        baseline_root=baseline_dir,
    )
    assert not passed_lost
    assert "missing or renamed" in prob_lost

    # 3. Succeed when all baseline IDs remain AND new discoverable IDs were collected.
    monkeypatch.setattr(
        repair_service,
        "analyze_tree",
        lambda _s, root, **_kw: Analysis(
            findings=[],
            steps=_ok_steps(
                collected_tests=[
                    "tests/test_stats.py::test_average",
                    "tests/test_stats.py::test_average_negative",
                    "tests/test_stats.py::test_average_empty",
                ]
            ),
            profile=build_profile(root).to_dict(),
            secret_scan_meta=_ok_steps()[0],
        ),
    )
    passed_ok, ev_ok, prob_ok = repair_service._verify(
        settings,
        ctx_tests,
        cand_dir,
        None,
        diff_hash="h" * 64,
        changed_paths=["tests/test_stats.py"],
        baseline_root=baseline_dir,
    )
    assert passed_ok, prob_ok
    assert ev_ok["pytest_collection"]["passed"] is True
    assert ev_ok["pytest_collection"]["baseline_count"] == 1
    assert ev_ok["pytest_collection"]["candidate_count"] == 3

    # 4. Non-test code change (editing stats.py without touching tests/) still passes without
    #    requiring new collected tests or failing on pytest_collection!
    ctx_code = repair_service._Context(
        full_name="owner/stats",
        repo_id=1,
        default_branch="main",
        private=True,
        size_kb=5,
        finding=FindingContext("improve", "Fix stats", "info", "Fix stats", "stats.py", None),
        fingerprint="imp-rel-1",
        scan_head="sha1",
        baseline=set(),
        baseline_coverage=1.0,
        related=[],
        category="reliability",
        job_kind="improvement",
    )
    monkeypatch.setattr(
        repair_service,
        "analyze_tree",
        lambda _s, root, **_kw: Analysis(
            findings=[],
            steps=_ok_steps(collected_tests=None, include_pytest=True),
            profile=build_profile(root).to_dict(),
            secret_scan_meta=_ok_steps()[0],
        ),
    )
    passed_code, ev_code, prob_code = repair_service._verify(
        settings,
        ctx_code,
        cand_dir,
        None,
        diff_hash="c" * 64,
        changed_paths=["stats.py"],
        baseline_root=baseline_dir,
    )
    assert passed_code, prob_code
    assert "pytest_collection" not in ev_code


def test_develop_patch_rejects_nested_test_on_defect_repair_path(tmp_path: Path) -> None:
    """Defect repair flow (`develop_patch`) must also reject malformed nested test functions."""
    import asyncio

    settings = _settings_for(tmp_path)
    db = Database(settings.database_url)
    db.create_all()
    clone = _init_stats_repo(tmp_path)
    from nexus.db.models import RepairJob, Repository

    with db.session() as s:
        repo = Repository(
            id=1,
            full_name="owner/stats",
            name="stats",
            owner="owner",
            html_url="https://github.com/owner/stats",
            visibility="private",
            is_private=True,
            is_fork=False,
            is_archived=False,
            default_branch="main",
        )
        s.add(repo)
        s.flush()
        job = RepairJob(repository_id=repo.id, base_sha="sha1", job_kind="defect")
        s.add(job)
        s.flush()
        job_id = job.id

    ctx = repair_service._Context(
        full_name="owner/stats",
        repo_id=1,
        default_branch="main",
        private=True,
        size_kb=5,
        finding=FindingContext(
            "pytest", "test-failure", "high", "test failed", "tests/test_stats.py", 4
        ),
        fingerprint="fp-1",
        scan_head="sha1",
        baseline={"fp-1"},
        baseline_coverage=1.0,
        related=[],
        category="test",
        job_kind="defect",
    )

    class _FakeRouter:
        async def generate(self, *_a: object, **_kw: object) -> Any:
            import json

            payload = json.dumps({
                "explanation": "Fix and nest helper test.",
                "edits": [{
                    "path": "tests/test_stats.py",
                    "search": _ORIG_TEST_STATS,
                    "replace": _MALFORMED_NESTED_TEST_STATS,
                }],
            })
            return SimpleNamespace(text=payload, provider="fake", model="qwen3:4b")

    job_dir = tmp_path / "job"
    with pytest.raises(EditError, match="nested test function"):
        asyncio.run(
            repair_service.develop_patch(
                settings,
                db,
                ctx,
                job_id,
                router=_FakeRouter(),  # type: ignore[arg-type]
                clone_path=clone,
                job_dir=job_dir,
                attempt=1,
                feedback=None,
            )
        )


def test_verification_evidence_and_path_classifier_edge_cases() -> None:
    assert is_python_test_path("tests/test_stats.py") is True
    assert is_python_test_path("pkg/stats_test.py") is True
    assert is_python_test_path("tests/__init__.py") is False
    assert is_python_test_path("stats.py") is False

    now_iso = datetime.now(UTC).isoformat()
    ok, ev, reasons = build_verification_evidence(
        profile={"python": [{"path": ".", "has_tests": True}]},
        steps=_ok_steps(["tests/test_stats.py::test_average"]),
        base_sha="sha1",
        diff_hash="h" * 64,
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
            "started_at": now_iso,
            "completed_at": now_iso,
            "image": "host-read-only",
        },
        changed_paths=["tests/test_stats.py"],
        pytest_collection={"passed": True, "baseline_count": 1, "candidate_count": 2},
    )
    assert ok, reasons
    assert ev["pytest_collection"]["passed"] is True


def test_ignore_job_ids_allows_clean_replacement_without_mutating_prior_job(
    tmp_path: Path,
) -> None:
    """Default blocks duplicates; ignore_job_ids allows generating a clean replacement."""
    from nexus.db.models import RepairJob, Repository
    from nexus.repair.improvements import has_prior_or_duplicate_work, make_subject_key

    settings = _settings_for(tmp_path)
    db = Database(settings.database_url)
    db.create_all()
    cand = _candidate()
    with db.session() as s:
        s.add(
            Repository(
                id=1,
                full_name="owner/stats",
                name="stats",
                owner="owner",
                html_url="https://github.com/owner/stats",
                visibility="private",
                is_private=True,
                is_fork=False,
                is_archived=False,
                default_branch="main",
            )
        )
        s.flush()
        rj = RepairJob(
            repository_id=1,
            base_sha="sha1",
            job_kind="improvement",
            status="awaiting_approval",
            subject_key=cand.subject_key,
            gate=cand.to_dict(),
        )
        s.add(rj)
        s.flush()
        bad_id = rj.id

    skey = make_subject_key(cand.category, cand.target_path, cand.title)
    dup_default, _ = has_prior_or_duplicate_work(
        db, 1, "owner/stats", "sha1", skey, target_path=cand.target_path, title=cand.title
    )
    assert dup_default is True

    dup_ignored, reason_ignored = has_prior_or_duplicate_work(
        db,
        1,
        "owner/stats",
        "sha1",
        skey,
        target_path=cand.target_path,
        title=cand.title,
        ignore_job_ids=(bad_id,),
    )
    assert dup_ignored is False and reason_ignored is None


def test_patch_prompt_marks_existing_vs_new_files_explicitly(tmp_path: Path) -> None:
    """Existing files are marked exists=\"true\" without misleading empty-search wording."""
    root = _init_stats_repo(tmp_path)
    p_existing = imp_mod.build_improvement_patch_prompt(root, _candidate(), None)
    assert '<file path="tests/test_stats.py" exists="true">' in p_existing
    assert "or empty ONLY when exists=false" not in p_existing

    p_new = imp_mod.build_improvement_patch_prompt(
        root, _candidate(target_path="tests/test_extra.py"), None
    )
    assert '<file path="tests/test_extra.py" exists="false">' in p_new
    assert "or empty ONLY when exists=false" in p_new

    p_retry = imp_mod.build_improvement_patch_prompt(
        root, _candidate(), "search text must match exactly once (matched 0)"
    )
    assert "1-2 consecutive non-blank lines" in p_retry


def test_nested_test_inside_helper_function_and_reviewer_gate(tmp_path: Path) -> None:
    """Nested test_* in helper is caught and Reviewer blocks nested tests."""
    import asyncio

    helper_nested = (
        "from stats import average\n\n\n"
        "def helper() -> None:\n"
        "    def test_hidden() -> None:\n"
        "        assert average([1, 2]) == 1.5\n"
    )
    ok_h, reasons_h = validate_python_test_patch(
        PatchResult(
            [],
            {"tests/test_stats.py": helper_nested},
            "diff",
            {"tests/test_stats.py": _ORIG_TEST_STATS},
        ),
        require_new_tests=True,
    )
    assert not ok_h
    assert any("nested test function 'test_hidden' inside 'helper'" in r for r in reasons_h)

    from nexus.agents.messages import (
        RepairStarted,
        ReviewVerdict,
        SecurityReport,
        VerificationReport,
    )
    from nexus.agents.roles import Reviewer
    from nexus.agents.runtime import AgentContext
    from nexus.agents.store import ClaimedTask
    from nexus.db.models import RepairJob, Repository

    settings = _settings_for(tmp_path)
    db = Database(settings.database_url)
    db.create_all()
    clone = _init_stats_repo(tmp_path / "base_clone")
    root = tmp_path / "cand_review"
    (root / "tests").mkdir(parents=True)
    (root / "pyproject.toml").write_text(
        "[project]\nname = 'stats-fixture'\nversion = '0.1.0'\n",
        encoding="utf-8",
    )
    (root / "stats.py").write_text(_STATS_PY, encoding="utf-8")
    (root / "tests" / "test_stats.py").write_text(_ORIG_TEST_STATS, encoding="utf-8")
    bad_patch = apply_edits(
        root,
        [Edit("tests/test_stats.py", _ORIG_TEST_STATS, _MALFORMED_NESTED_TEST_STATS)],
    )
    cand = _candidate()
    with db.session() as s:
        repo = Repository(
            id=1,
            full_name="owner/stats",
            name="stats",
            owner="owner",
            html_url="https://github.com/owner/stats",
            visibility="private",
            is_private=True,
            is_fork=False,
            is_archived=False,
            default_branch="main",
        )
        s.add(repo)
        s.flush()
        job = RepairJob(
            repository_id=repo.id,
            base_sha="sha1",
            job_kind="improvement",
            diff=bad_patch.diff,
            diff_hash=bad_patch.diff_hash,
            patch=dict(bad_patch.contents),
            model="qwen3:4b",
            change_stats={"files": 1, "lines": 10},
            explanation="Nested test regression",
            gate=cand.to_dict(),
        )
        s.add(job)
        s.flush()
        job_id = job.id

    ctx_dict = repair_service.context_to_dict(
        repair_service._Context(
            full_name="owner/stats",
            repo_id=1,
            default_branch="main",
            private=True,
            size_kb=5,
            finding=FindingContext(
                "improve", cand.title, "info", cand.expected_benefit, cand.target_path, None
            ),
            fingerprint=cand.subject_key,
            scan_head="sha1",
            baseline=set(),
            baseline_coverage=1.0,
            related=[],
            category="tests",
            job_kind="improvement",
            improvement=cand.to_dict(),
            allowed_paths=cand.scope_paths,
        )
    )
    started = RepairStarted(finding_id=None, repair_job_id=job_id, context=ctx_dict)
    verif = VerificationReport(
        repair_job_id=job_id,
        attempt=1,
        passed=True,
        diff_hash=bad_patch.diff_hash,
        target_fixed=True,
    )
    sec = SecurityReport(
        repository="owner/stats", subject="patch", verdict="pass", diff_hash=bad_patch.diff_hash
    )
    inbox_by_kind = {
        type(started).__name__: [started],
        type(verif).__name__: [verif],
        type(sec).__name__: [sec],
    }
    sent_messages: list[Any] = []

    class _StubStore:
        def inbox(self, _goal_id: int, _role: str, kind: str) -> list[Any]:
            return list(inbox_by_kind.get(kind, []))

        def send(self, _goal_id: int, _task_id: int, _role: str, msg: Any, **_kw: Any) -> int:
            sent_messages.append(msg)
            return len(sent_messages)

    agent_ctx = AgentContext(
        task=ClaimedTask(
            id=1,
            goal_id=1,
            role="reviewer",
            step="review_patch",
            input={},
            checkpoint={},
            attempts=1,
            max_attempts=2,
            timeout_s=300,
            resources=(),
            goal_kind="repair",
            goal_target="owner/stats",
            goal_params={},
        ),
        store=_StubStore(),  # type: ignore[arg-type]
        settings=settings,
        db=db,
        services=SimpleNamespace(router=None),
    )

    orig_checked = repair_service.checked_clone
    try:
        async def _fake_checked(*_a: object, **_kw: object) -> Path:
            return clone

        repair_service.checked_clone = _fake_checked  # type: ignore[assignment]
        res = asyncio.run(Reviewer().run(agent_ctx))
    finally:
        repair_service.checked_clone = orig_checked  # type: ignore[assignment]

    assert res["verdict"] == "request_changes"
    assert "tests_intact" in res["failed"]
    assert "meaningful" in res["failed"]
    verdict_msg = sent_messages[-1]
    assert isinstance(verdict_msg, ReviewVerdict) and verdict_msg.verdict == "request_changes"
