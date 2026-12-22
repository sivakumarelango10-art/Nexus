"""Public status page (Cloudflare Pages): privacy allowlist, export and publish."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import select

from nexus.config import Settings
from nexus.db.models import (
    AuditLog,
    CycleRun,
    Job,
    Notification,
    Repository,
    RepositoryScan,
    ScanFinding,
    SystemState,
)
from nexus.db.session import Database
from nexus.ops import snapshot
from nexus.timeutil import IST
from tests.conftest import OWNER
from tests.unit.test_repair import settings_for

SECRET_REPO = "secret-payroll-engine"  # a private repository's name must never be published
NOW = datetime(2026, 12, 12, 19, 30, tzinfo=IST)


def seeded(tmp_path: Path, **env: str) -> tuple[Settings, Database]:
    settings = settings_for(tmp_path, **env)
    db = Database(settings.database_url)
    db.create_all()
    with db.session() as s:
        for rid, name, private in ((1, "open-tool", False), (2, SECRET_REPO, True)):
            s.add(Repository(id=rid, full_name=f"{OWNER}/{name}", name=name, owner=OWNER,
                             html_url=f"https://github.com/{OWNER}/{name}",
                             visibility="private" if private else "public", is_private=private,
                             is_fork=False, is_archived=False, default_branch="main",
                             access_status="accessible", health_score=60.0 + rid,
                             category="backend_system"))
        s.flush()
        scan = RepositoryScan(repository_id=2, status="succeeded", head_sha="a" * 40,
                              finished_at=NOW - timedelta(hours=2))
        s.add(scan)
        s.flush()
        s.add(ScanFinding(scan_id=scan.id, repository_id=2, tool="bandit", rule="B602",
                          severity="critical", confidence="confirmed", category="security",
                          message=f"hard-coded key in {SECRET_REPO}/config.py", path="config.py",
                          line=3, fingerprint="f" * 16))
        s.add(Job(kind="scan", target=f"{OWNER}/{SECRET_REPO}", status="failed",
                  error=f"clone of {SECRET_REPO} failed"))
        s.add(Job(kind="scan", target=f"{OWNER}/open-tool", status="succeeded"))
        s.add(Notification(category="security_issue", severity="CRITICAL",
                           title=f"1 critical issue(s) in {SECRET_REPO}",
                           message=f"{SECRET_REPO}: secret", source="scanner",
                           repository=f"{OWNER}/{SECRET_REPO}", dedupe_key="k"))
        s.add(CycleRun(trigger="scheduled", status="succeeded", pid=1, scheduled_slot="2026-12-12",
                       started_at=NOW - timedelta(hours=17), finished_at=NOW - timedelta(hours=16),
                       summary={"jobs": {"succeeded": 8, "failed": 0}}))
    return settings, db


def test_summary_publishes_no_private_name_anywhere(tmp_path: Path) -> None:
    settings, db = seeded(tmp_path)
    data = snapshot.build_snapshot(settings, db, detail="summary", now=NOW)
    text = json.dumps(data)
    assert SECRET_REPO not in text
    assert [r["full_name"] for r in data["repositories"]] == [f"{OWNER}/open-tool"]
    assert data["fleet"] == {**data["fleet"], "repositories": 2, "public": 1, "private": 1}
    assert data["findings"]["open_by_severity"] == {"critical": 1}  # a count, no details
    assert "recent" not in data["alerts"] and data["alerts"]["unread"] == 1
    assert {j["target"] for j in data["jobs"]["recent"]} == {None, f"{OWNER}/open-tool"}
    assert all(set(c) == {"name", "status"} for c in data["platform"])  # no free text
    assert data["status"]["tone"] == "bad"  # the critical alert, counted
    assert data["cycle"]["time"] == "12:10 AM"
    assert data["cycle"]["recent"][0]["jobs_succeeded"] == 8


def test_no_secret_or_setting_is_published(tmp_path: Path) -> None:
    settings, db = seeded(tmp_path, NEXUS_API_TOKEN="tok-should-never-appear",
                          NEXUS_NOTIFY_EMAIL_TO="owner@example.com")
    text = json.dumps(snapshot.build_snapshot(settings, db, now=NOW))
    for leak in ("tok-should-never-appear", "owner@example.com", str(tmp_path)):
        assert leak not in text


def test_full_detail_can_be_switched_on_later(tmp_path: Path) -> None:
    settings, db = seeded(tmp_path, NEXUS_SNAPSHOT_DETAIL="full")
    assert settings.snapshot_detail == "full"
    data = snapshot.build_snapshot(settings, db, detail="full", now=NOW)
    names = {r["full_name"] for r in data["repositories"]}
    assert f"{OWNER}/{SECRET_REPO}" in names
    assert data["alerts"]["recent"][0]["title"].endswith(SECRET_REPO)
    # an unknown value falls back to the private-safe summary
    assert settings_for(tmp_path, NEXUS_SNAPSHOT_DETAIL="everything").snapshot_detail == "summary"


def test_export_writes_the_static_site(tmp_path: Path) -> None:
    settings, db = seeded(tmp_path)
    src = snapshot.site_source(settings)
    src.mkdir(parents=True)
    for name in snapshot.SITE_FILES:
        (src / name).write_text(name, encoding="utf-8")
    out = snapshot.export_site(settings, db, now=NOW)
    assert sorted(p.name for p in out.iterdir()) == sorted([*snapshot.SITE_FILES, "snapshot.json"])
    assert json.loads((out / "snapshot.json").read_text(encoding="utf-8"))["schema"] == 1


class Runner:
    def __init__(self, code: int = 0, output: str = "Uploaded nexus-status-test\n"
                 "  https://nexus-status-test.owner.workers.dev\nCurrent Version ID: 1") -> None:
        self.code, self.output = code, output
        self.calls: list[dict[str, Any]] = []

    def __call__(self, cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append({"cmd": cmd, **kw})
        return subprocess.CompletedProcess(cmd, self.code, self.output, "")


def ready(tmp_path: Path, **env: str) -> tuple[Settings, Database]:
    settings, db = seeded(tmp_path, NEXUS_SNAPSHOT_PUBLISH="true",
                          NEXUS_SNAPSHOT_PROJECT="nexus-status-test", **env)
    src = snapshot.site_source(settings)
    (src / "node_modules" / "wrangler" / "bin").mkdir(parents=True)
    (src / "node_modules" / "wrangler" / "bin" / "wrangler.js").write_text("", encoding="utf-8")
    for name in snapshot.SITE_FILES:
        (src / name).write_text(name, encoding="utf-8")
    return settings, db


def test_publish_is_off_until_configured(tmp_path: Path) -> None:
    settings, db = seeded(tmp_path)
    runner = Runner()
    assert snapshot.publish(settings, db, runner=runner).action == "disabled"
    assert runner.calls == []


def test_publish_deploys_then_waits_an_hour(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("NEXUS_API_TOKEN", "tok-not-for-wrangler")
    settings, db = ready(tmp_path)
    runner = Runner()
    res = snapshot.publish(settings, db, now=NOW, runner=runner)
    assert res.to_dict() == {"action": "published", "detail": "summary",
                             "url": "https://nexus-status-test.owner.workers.dev"}
    cmd = runner.calls[0]["cmd"]
    assert cmd[2:] == ["deploy", "--assets", str(snapshot.site_output(settings)), "--name",
                       "nexus-status-test", "--compatibility-date", snapshot.COMPATIBILITY_DATE]
    assert not any(k.startswith("NEXUS_") for k in runner.calls[0]["env"])  # no NEXUS secrets
    assert snapshot.publish(settings, db, now=NOW + timedelta(minutes=30),
                            runner=runner).action == "recently_published"
    # the hourly task drifts by seconds: 59 minutes later still publishes
    assert snapshot.publish(settings, db, now=NOW + timedelta(minutes=59),
                            runner=runner).action == "published"
    with db.session() as s:
        assert s.get(SystemState, snapshot.LAST_PUBLISH_KEY) is not None
        actions = [a.action for a in s.scalars(select(AuditLog))]
    assert actions.count("snapshot.published") == 2


def test_a_failed_deploy_says_why_and_retries_next_time(tmp_path: Path) -> None:
    settings, db = ready(tmp_path)
    failing = Runner(1, "\x1b[31mX [ERROR]\x1b[0m Not logged in. Run `wrangler login`.\nmore")
    res = snapshot.publish(settings, db, now=NOW, runner=failing)
    assert res.action == "failed" and "Not logged in" in (res.detail or "")
    assert "\x1b" not in (res.detail or "")  # no terminal colour codes in the record
    ok = Runner()
    assert snapshot.publish(settings, db, now=NOW + timedelta(minutes=5),
                            runner=ok).action == "published"


def test_tests_can_never_deploy_for_real(tmp_path: Path) -> None:
    settings, db = ready(tmp_path)
    res = snapshot.publish(settings, db, now=datetime.now(UTC))  # default runner: blocked
    assert res.action == "failed" and "disabled in tests" in (res.detail or "")
