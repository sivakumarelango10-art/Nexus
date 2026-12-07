"""`nexus doctor` / GET /api/diagnostics: read-only platform health."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from nexus.api.app import create_app
from nexus.config import Settings
from nexus.db.models import CycleRun, Job
from nexus.db.session import Database
from nexus.ops.diagnostics import FAIL, OK, WARN, check_queue, check_scheduler, collect, render
from tests.unit.test_repair import settings_for

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)


def make(tmp_path: Path) -> tuple[Settings, Database]:
    settings = settings_for(tmp_path)
    db = Database(settings.database_url)
    db.create_all()
    return settings, db


def by_name(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {c["name"]: c for c in report["checks"]}


def test_fresh_install_reports_missing_backup_and_no_cycle(tmp_path: Path) -> None:
    settings, db = make(tmp_path)
    report = collect(settings, db, probe=False, now=NOW)
    checks = by_name(report)
    assert set(checks) == {"database", "backups", "scheduler", "queue", "docker", "ai",
                           "fleet", "agents", "memory", "notifications", "safety", "disk"}
    assert checks["database"]["status"] == OK
    assert checks["backups"]["status"] == FAIL
    assert checks["scheduler"]["status"] == WARN
    assert report["status"] == FAIL
    text = render(report)
    assert "[FAIL] backups" in text and "nexus backup --verify-restore" in text


def test_scheduler_flags_postponed_work_task_result_and_battery(tmp_path: Path) -> None:
    settings, db = make(tmp_path)
    with db.session() as s:
        s.add(CycleRun(trigger="scheduled", status="succeeded", started_at=NOW,
                       finished_at=NOW, summary={"jobs": {"succeeded": 3, "deferred": 26}}))
    check = check_scheduler(settings, db, NOW, lambda: {
        "registered": True, "last_result": 2, "power_online": False})
    assert check.status == WARN
    assert "26 job(s) postponed" in check.summary
    assert "Windows task last result 2 (work postponed" in check.summary
    assert "on battery now" in check.summary
    healthy = check_scheduler(settings, db, NOW, lambda: {
        "registered": True, "last_result": 267011, "power_online": True})
    assert "last result" not in healthy.summary  # 267011 = never ran yet: not an error


def test_failed_cycle_is_a_failure(tmp_path: Path) -> None:
    settings, db = make(tmp_path)
    with db.session() as s:
        s.add(CycleRun(trigger="scheduled", status="interrupted", started_at=NOW,
                       error="stopped by KeyboardInterrupt"))
    check = check_scheduler(settings, db, NOW, lambda: None)
    assert check.status == FAIL and "interrupted" in check.summary


def test_queue_reports_postponed_and_expired_leases(tmp_path: Path) -> None:
    _settings, db = make(tmp_path)
    with db.session() as s:
        s.add(Job(kind="scan", target="o/a", status="queued", error="deferred: Docker down"))
        s.add(Job(kind="scan", target="o/b", status="queued"))
    check = check_queue(db, NOW)
    assert check.status == WARN and "1 postponed" in check.summary
    with db.session() as s:
        s.add(Job(kind="scan", target="o/c", status="running",
                  lease_expires_at=NOW - timedelta(minutes=5)))
    assert "expired lease" in check_queue(db, NOW).summary


def test_emergency_stop_is_reported(tmp_path: Path) -> None:
    settings, db = make(tmp_path)
    settings.stop_file.parent.mkdir(parents=True, exist_ok=True)
    settings.stop_file.write_text("stop", encoding="utf-8")
    assert by_name(collect(settings, db, probe=False, now=NOW))["safety"]["status"] == WARN


def test_a_broken_section_does_not_hide_the_others(tmp_path: Path, monkeypatch: Any) -> None:
    settings, db = make(tmp_path)

    def boom(*_a: Any) -> None:
        raise RuntimeError("disk probe exploded")

    monkeypatch.setattr("nexus.ops.diagnostics.check_disk", boom)
    checks = by_name(collect(settings, db, probe=False, now=NOW))
    assert checks["disk"]["status"] == FAIL and "exploded" in checks["disk"]["summary"]
    assert checks["database"]["status"] == OK


def test_api_serves_the_report_without_probing_by_default(tmp_path: Path) -> None:
    settings, db = make(tmp_path)
    with TestClient(create_app(settings, db, health_interval_s=0)) as http:
        resp = http.get("/api/diagnostics")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] in (OK, WARN, FAIL)
    assert by_name(body)["docker"]["summary"].startswith("not probed")
