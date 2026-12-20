"""Explicit scan coverage: an incomplete scan is never clean and never scores 100."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from nexus.db.models import Job, Repository, RepositoryScan
from nexus.db.session import Database
from nexus.intelligence import scan_service
from nexus.intelligence.coverage import capped_health, coverage_of, coverage_report
from nexus.intelligence.findings import Finding
from nexus.orchestrator.queue import JobQueue
from nexus.orchestrator.worker import _with_heartbeat
from tests.unit.test_phase2_scanning import _empty_repo_db


def ran(name: str, exit_code: int = 0, analysis: bool = True) -> dict[str, Any]:
    return {"name": name, "exit_code": exit_code, "timed_out": False, "analysis": analysis}


def skipped(name: str) -> dict[str, Any]:
    return {"name": name, "skipped": "prerequisite failed", "analysis": True}


FULL = [ran("node-install:.", analysis=False), ran("tsc:."), ran("eslint:."),
        ran("node-test:.", exit_code=1), ran("npm-audit:.")]
BROKEN_INSTALL = [ran("node-install:.", exit_code=1, analysis=False), skipped("tsc:."),
                  skipped("eslint:."), skipped("node-test:."), skipped("npm-audit:.")]


def test_complete_scan_without_actionable_findings_is_clean() -> None:
    smell = SimpleNamespace(confidence="smell")
    report = coverage_report(FULL, "succeeded", [smell])
    assert report["result"] == "clean" and report["confidence"] == "high"
    assert report["coverage"] == 1.0
    assert report["checks"] == {"applicable": 5, "completed": 5, "skipped": 0, "timed_out": 0,
                                "failed_prerequisites": []}
    # a test run that reported failures still completed; it is a finding, not lost coverage
    assert report["categories"]["test"] == "failed"
    assert report["categories"]["install"] == "passed"
    assert report["categories"]["build"] == "not_applicable"


def test_complete_scan_with_probable_findings_reports_findings() -> None:
    report = coverage_report(FULL, "succeeded", [SimpleNamespace(confidence="probable")])
    assert report["result"] == "findings"


def test_failed_install_makes_a_partial_low_confidence_scan_without_a_score() -> None:
    report = coverage_report(BROKEN_INSTALL, "partial")
    assert report["result"] == "partial" and report["coverage"] == 0.0
    assert report["confidence"] == "low"
    assert report["checks"]["failed_prerequisites"] == ["node-install:."]
    assert report["checks"]["completed"] == 1  # only the in-process secret scan ran
    assert report["categories"]["typecheck"] == "skipped"
    assert capped_health(98, "partial", 0.0) is None  # too little ran to judge


@pytest.mark.parametrize("coverage", [0.5, 0.75, 0.99])
def test_partial_scan_health_is_capped_below_100(coverage: float) -> None:
    capped = capped_health(100, "partial", coverage)
    assert capped is not None and capped <= int(coverage * 100) and capped < 100
    assert capped_health(40, "partial", coverage) == 40  # the cap never raises a score


def test_timed_out_check_lowers_coverage_and_confidence() -> None:
    steps = [ran("ruff:."), {"name": "bandit:.", "timed_out": True, "exit_code": None,
                             "analysis": True}]
    assert coverage_of(steps) == 0.5
    report = coverage_report(steps, "partial")
    assert report["confidence"] == "medium" and report["checks"]["timed_out"] == 1
    assert report["categories"]["security"] == "timed_out"


def test_secrets_only_scan_never_claims_high_confidence() -> None:
    report = coverage_report([], "succeeded")
    assert report["result"] == "clean" and report["confidence"] == "medium"


def test_failed_and_empty_scans_have_no_confidence() -> None:
    assert coverage_report([], "failed")["confidence"] == "none"
    assert coverage_report([], "empty")["result"] == "empty"


def _fake_analysis(steps: list[dict[str, Any]], findings: list[Finding]) -> Any:
    def analyze(*_a: object, **_k: object) -> scan_service.Analysis:
        return scan_service.Analysis(findings, steps, {})
    return analyze


def test_partial_scan_is_stored_with_its_coverage_and_a_capped_score(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings, db = _empty_repo_db(tmp_path, size_kb=512)
    monkeypatch.setattr(scan_service, "ensure_clone",
                        lambda *_a, **_k: SimpleNamespace(head_sha="abc", path=tmp_path))
    steps = [ran("node-install:.", analysis=False), ran("tsc:."), skipped("node-test:.")]
    monkeypatch.setattr(scan_service, "analyze_tree", _fake_analysis(steps, []))
    report = scan_service.scan_repository(settings, db, "o/blank")
    assert report.status == "partial" and report.result == "partial"
    assert report.health_score == 50 and report.confidence == "medium"
    with db.session() as s:
        scan = s.get(RepositoryScan, report.scan_id)
        repo = s.get(Repository, 7)
        assert scan is not None and repo is not None
        assert scan.summary is not None and scan.summary["raw_health"] == 100
        assert scan.summary["checks"]["skipped"] == 1 and "phase" not in scan.summary
        assert repo.health_score == 50


def test_scan_records_live_phases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings, db = _empty_repo_db(tmp_path, size_kb=512)
    phases: list[str] = []
    real = scan_service.set_phase

    def spy(database: Database, scan_id: int, phase: str) -> None:
        phases.append(phase)
        real(database, scan_id, phase)
        with database.session() as s:
            row = s.get(RepositoryScan, scan_id)
            assert row is not None and row.summary == {"phase": phase}

    monkeypatch.setattr(scan_service, "set_phase", spy)
    monkeypatch.setattr(scan_service, "ensure_clone",
                        lambda *_a, **_k: SimpleNamespace(head_sha="abc", path=tmp_path))
    monkeypatch.setattr(scan_service, "analyze_tree", _fake_analysis([ran("ruff:.")], []))
    assert scan_service.scan_repository(settings, db, "o/blank").result == "clean"
    assert phases == ["cloning", "scanning"]


def test_interrupted_scans_are_marked_failed_unless_their_job_still_runs(
        tmp_path: Path) -> None:
    _settings, db = _empty_repo_db(tmp_path, size_kb=512)
    with db.session() as s:
        s.add(RepositoryScan(id=1, repository_id=7, status="running"))
    assert scan_service.recover_interrupted_scans(db, {"o/blank"}) == 0  # still being worked
    assert scan_service.recover_interrupted_scans(db, set()) == 1
    with db.session() as s:
        scan = s.get(RepositoryScan, 1)
        assert scan is not None and scan.status == "failed"
        assert scan.summary is not None and scan.summary["result"] == "failed"
        assert "interrupted" in (scan.error or "")


def test_failed_scan_reports_zero_coverage_consistently(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """ScanReport.coverage, DB summary, and audit entry must all report 0.0 on failed scans."""
    from sqlalchemy import select

    from nexus.db.models import AuditLog
    from nexus.workspace.clones import CloneError

    settings, db = _empty_repo_db(tmp_path, size_kb=512)

    def boom(*_a: object, **_k: object) -> object:
        raise CloneError("simulated clone failure")

    monkeypatch.setattr(scan_service, "ensure_clone", boom)
    report = scan_service.scan_repository(settings, db, "o/blank")
    assert report.status == "failed"
    assert report.result == "failed"
    assert report.coverage == 0.0
    assert report.confidence == "none"
    with db.session() as s:
        scan = s.get(RepositoryScan, report.scan_id)
        assert scan is not None and scan.summary is not None
        assert scan.summary["coverage"] == 0.0
        finished = s.scalars(
            select(AuditLog).where(AuditLog.action == "scan.finished").order_by(AuditLog.id.desc())
        ).first()
        assert finished is not None
        assert finished.details["coverage"] == 0.0


def _queue(tmp_path: Path, lease_s: int = 60) -> tuple[JobQueue, Database]:
    db = Database(f"sqlite:///{(tmp_path / 'q.db').as_posix()}")
    db.create_all()
    return JobQueue(db, lease_s=lease_s), db


def test_heartbeat_extends_only_running_jobs_and_cancel_only_queued(tmp_path: Path) -> None:
    queue, db = _queue(tmp_path)
    first = queue.enqueue("scan", "o/a")
    second = queue.enqueue("scan", "o/b")
    assert first is not None and second is not None
    claimed = queue.claim("w")
    assert claimed is not None and claimed.id == first
    with db.session() as s:
        job = s.get(Job, first)
        assert job is not None
        job.lease_expires_at = datetime.now(UTC) + timedelta(seconds=1)
    assert queue.heartbeat(first) is True
    with db.session() as s:
        job = s.get(Job, first)
        assert job is not None and job.lease_expires_at is not None
        assert job.lease_expires_at.replace(tzinfo=UTC) > datetime.now(UTC) + timedelta(seconds=30)
    assert queue.running_targets() == {"o/a"}
    assert queue.cancel(first) is False  # a running job is never killed mid-step
    assert queue.cancel(second) is True and queue.heartbeat(second) is False


def test_worker_keeps_the_lease_alive_during_a_long_job(tmp_path: Path) -> None:
    queue, _db = _queue(tmp_path, lease_s=20)  # beat every 5 s
    job_id = queue.enqueue("scan", "o/a")
    assert job_id is not None and queue.claim("w") is not None
    beats: list[int] = []
    queue.heartbeat = lambda jid: beats.append(jid) or True  # type: ignore[method-assign]

    async def slow() -> dict[str, Any]:
        await asyncio.sleep(5.3)
        return {"ok": True}

    assert asyncio.run(_with_heartbeat(queue, job_id, slow())) == {"ok": True}
    assert beats == [job_id]


def test_legacy_partial_scans_are_reassessed_once_keeping_the_raw_score(tmp_path: Path) -> None:
    _settings, db = _empty_repo_db(tmp_path, size_kb=512)
    legacy_steps = [ran("node-install:.", exit_code=1, analysis=False), skipped("tsc:."),
                    skipped("eslint:.")]
    with db.session() as s:
        s.add(RepositoryScan(id=1, repository_id=7, status="partial", health_score=98,
                             summary={"coverage": 0.0, "total": 1}, steps=legacy_steps))
        repo = s.get(Repository, 7)
        assert repo is not None
        repo.health_score = 98
    changed = scan_service.reassess_partial_scans(db)
    assert changed == [{"scan_id": 1, "repository": "o/blank", "coverage": 0.0,
                        "health_before": 98, "health_after": None}]
    assert scan_service.reassess_partial_scans(db) == []  # idempotent
    with db.session() as s:
        scan = s.get(RepositoryScan, 1)
        repo = s.get(Repository, 7)
        assert scan is not None and repo is not None and repo.health_score is None
        assert scan.summary is not None and scan.summary["raw_health"] == 98
        assert scan.summary["result"] == "partial" and scan.summary["confidence"] == "low"


def test_running_scan_stops_between_steps_when_cancelled(tmp_path: Path,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    from nexus.intelligence.scanners import ScanStep

    settings, db = _empty_repo_db(tmp_path, size_kb=512)
    monkeypatch.setattr(scan_service, "ensure_clone",
                        lambda *_a, **_k: SimpleNamespace(head_sha="abc", path=tmp_path))
    steps = [ScanStep("ruff:.", "img", "true", network=False),
             ScanStep("bandit:.", "img", "true", network=False)]
    monkeypatch.setattr(scan_service, "plan_steps", lambda *_a, **_k: steps)
    ran_steps: list[str] = []

    class Session:
        def step(self, name: str, *_a: object, **_k: object) -> Any:
            ran_steps.append(name)
            return SimpleNamespace(ok=True, summary=lambda: {"name": name, "exit_code": 0,
                                                             "timed_out": False})

    class Box:
        def available(self) -> bool:
            return True

        def session(self, *_a: object) -> Any:
            from contextlib import nullcontext
            return nullcontext(Session())

    report = scan_service.scan_repository(settings, db, "o/blank", sandbox=Box(),  # type: ignore[arg-type]
                                          should_cancel=lambda: bool(ran_steps))
    assert ran_steps == ["ruff:."]  # the first step finished; the second never started
    assert report.status == "cancelled" and report.result == "cancelled"
    assert report.health_score is None
    with db.session() as s:
        repo = s.get(Repository, 7)
        assert repo is not None and repo.last_scanned_at is None  # a cancelled scan is no result


def test_request_cancel_queued_running_and_finished(tmp_path: Path) -> None:
    queue, db = _queue(tmp_path)
    a = queue.enqueue("scan", "o/a")
    b = queue.enqueue("scan", "o/b")
    assert a is not None and b is not None
    assert queue.claim("w") is not None  # a is running
    assert queue.cancel_requested(a) is False
    assert queue.request_cancel(a) == "requested" and queue.cancel_requested(a) is True
    assert queue.request_cancel(b) == "cancelled"
    queue.mark_cancelled(a, {"status": "cancelled"})
    assert queue.request_cancel(a) == "cancelled"  # already finished as cancelled
    assert queue.request_cancel(999) == "missing"
    with db.session() as s:
        job = s.get(Job, a)
        assert job is not None and job.status == "cancelled" and job.lease_owner is None


def test_worker_records_a_cancelled_scan_as_cancelled(tmp_path: Path) -> None:
    from nexus.orchestrator.worker import JobCancelled, run_worker
    from tests.unit.test_repair import settings_for

    settings = settings_for(tmp_path)
    db = Database(settings.database_url)
    db.create_all()
    queue = JobQueue(db)
    job_id = queue.enqueue("scan", "o/a")

    async def cancelled(_sv: Any, _job: Any) -> dict[str, Any]:
        raise JobCancelled({"status": "cancelled", "scan_id": 1})

    stats = asyncio.run(run_worker(settings, db, handlers={"scan": cancelled},
                                   services=SimpleNamespace(aclose=None)))  # type: ignore[arg-type]
    assert stats["cancelled"] == 1 and stats["failed"] == 0
    with db.session() as s:
        job = s.get(Job, job_id)
        assert job is not None and job.status == "cancelled"
        assert job.result == {"status": "cancelled", "scan_id": 1}


def test_cancel_endpoint_needs_the_token(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from nexus.api.app import create_app
    from tests.unit.test_repair import settings_for

    settings = settings_for(tmp_path, NEXUS_API_TOKEN="tok-cancel")
    db = Database(settings.database_url)
    db.create_all()
    job_id = JobQueue(db).enqueue("scan", "o/a")
    auth = {"X-Nexus-Token": "tok-cancel"}
    with TestClient(create_app(settings, db, health_interval_s=0)) as http:
        assert http.post(f"/api/jobs/{job_id}/cancel").status_code == 401
        done = http.post(f"/api/jobs/{job_id}/cancel", headers=auth)
        assert done.status_code == 200 and done.json()["state"] == "cancelled"
        again = http.post(f"/api/jobs/{job_id}/cancel", headers=auth)
        assert again.status_code == 200  # idempotent
        finished = JobQueue(db).enqueue("scan", "o/b")
        assert finished is not None
        JobQueue(db).complete(finished, {})
        assert http.post(f"/api/jobs/{finished}/cancel", headers=auth).status_code == 409
        assert http.post("/api/jobs/999/cancel", headers=auth).status_code == 404


def _python_project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    (root / "tests").mkdir(parents=True, exist_ok=True)
    (root / "requirements.txt").write_text("requests\n", encoding="utf-8")
    (root / "app.py").write_text("x = 1\n", encoding="utf-8")
    (root / "tests" / "test_app.py").write_text("def test_x():\n    assert True\n",
                                                encoding="utf-8")
    return root


def _scripted_box(outcomes: dict[str, tuple[int, str, bool]], ran: list[str]) -> Any:
    from contextlib import nullcontext

    from nexus.execution.sandbox import StepResult

    class Session:
        def step(self, name: str, *_a: object, **_k: object) -> StepResult:
            ran.append(name)
            code, out, timed_out = outcomes.get(name.split(":", 1)[0], (0, "", False))
            return StepResult(name, code, out, "", timed_out, 1.0, False)

    class Box:
        def available(self) -> bool:
            return True

        def session(self, *_a: object) -> Any:
            return nullcontext(Session())

    return Box()


def test_failed_tool_install_skips_the_test_run_instead_of_blaming_the_repository(
        tmp_path: Path) -> None:
    # NEXUS self-scan #131: python-tools timed out, so pytest was never installed; the test step
    # still ran, said "No module named pytest", and became a high test-failure finding.
    from tests.unit.test_repair import settings_for

    ran: list[str] = []
    box = _scripted_box({"python-tools": (-1, "", True)}, ran)
    out = scan_service.analyze_tree(settings_for(tmp_path), _python_project(tmp_path), True,
                                    sandbox=box)
    states = {str(s["name"]).split(":")[0]: s.get("skipped") for s in out.steps}
    assert states["pytest"] == "prerequisite failed" and "pytest:." not in ran
    assert states["ruff"] == states["bandit"] == "prerequisite failed"
    assert not [f for f in out.findings if f.tool == "pytest"]
    assert coverage_report(out.steps, "partial")["categories"]["test"] == "skipped"


def test_missing_test_runner_is_recorded_as_not_run_not_as_a_failing_suite(
        tmp_path: Path) -> None:
    from tests.unit.test_repair import settings_for

    ran: list[str] = []
    box = _scripted_box({"pytest": (1, "/work/.nexus/venv/bin/python: No module named pytest",
                                    False)}, ran)
    out = scan_service.analyze_tree(settings_for(tmp_path), _python_project(tmp_path), True,
                                    sandbox=box)
    (pytest_step,) = [s for s in out.steps if str(s["name"]).startswith("pytest:")]
    assert pytest_step["skipped"] == "scanner tool unavailable"
    assert not [f for f in out.findings if f.tool == "pytest"]
    assert coverage_of(out.steps) < 1.0  # an unrun suite never counts as covered

    # a real failing suite is still reported
    ran.clear()
    box = _scripted_box({"pytest": (1, "FAILED tests/test_app.py::test_x - assert False",
                                    False)}, ran)
    out = scan_service.analyze_tree(settings_for(tmp_path), _python_project(tmp_path), True,
                                    sandbox=box)
    assert [f.rule for f in out.findings if f.tool == "pytest"] == ["test-failure"]


def test_scan_of_a_newer_head_than_the_inventory_is_fresh_not_outdated(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # NEXUS scan #132 cloned the newest push, but the inventory still held the commit from the
    # last discovery, so the fleet showed the brand-new scan as "outdated".
    from nexus.intelligence.fleet import fleet_status

    settings, db = _empty_repo_db(tmp_path, size_kb=512)
    with db.session() as s:
        repo = s.get(Repository, 7)
        assert repo is not None
        repo.last_commit_sha = "old0000"
    monkeypatch.setattr(scan_service, "ensure_clone",
                        lambda *_a, **_k: SimpleNamespace(head_sha="new1111", path=tmp_path))
    monkeypatch.setattr(scan_service, "analyze_tree", _fake_analysis(FULL, []))
    report = scan_service.scan_repository(settings, db, "o/blank")
    assert report.status == "succeeded"
    (row,) = fleet_status(db)["repositories"]
    assert row["state"] == "fresh" and row["behind_head"] is False
    with db.session() as s:
        repo = s.get(Repository, 7)
        assert repo is not None and repo.last_commit_sha == "new1111"
    # discovery later reporting a newer commit makes it outdated again
    with db.session() as s:
        repo = s.get(Repository, 7)
        assert repo is not None
        repo.last_commit_sha = "newer22"
    (row,) = fleet_status(db)["repositories"]
    assert row["state"] == "outdated"
