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
