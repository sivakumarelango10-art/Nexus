"""Tests for structured contribution reports and Email/Telegram notification delivery."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from nexus import audit
from nexus.db.models import (
    AuditLog,
    CycleRun,
    Job,
    Notification,
    NotificationDelivery,
    RepairJob,
    Repository,
    RepositoryScan,
    ScanFinding,
)
from nexus.db.session import Database
from nexus.notify.channels import EmailChannel, TelegramChannel
from nexus.notify.service import Severity, deliver_pending
from nexus.ops.contribution_report import (
    ContributionReport,
    build_contribution_report,
    render_markdown,
    render_notification_summary,
    send_contribution_report,
    write_contribution_report,
)
from tests.conftest import OWNER
from tests.unit.test_repair import settings_for

REPO_ONE = f"{OWNER}/clean-app"
REPO_TWO = f"{OWNER}/blocked-app"


def _seed_activity(db: Database, *, secret_leak: str = "") -> int:
    now = datetime.now(UTC)
    head_sha = "b" * 40
    commit_sha = "c" * 40
    with db.session() as s:
        cycle = CycleRun(
            trigger="scheduled",
            scheduled_slot="2026-12-20",
            status="succeeded",
            started_at=now - timedelta(minutes=15),
            heartbeat_at=now,
            finished_at=now,
        )
        s.add(cycle)
        s.flush()

        r1 = Repository(
            id=1,
            full_name=REPO_ONE,
            name="clean-app",
            owner=OWNER,
            html_url=f"https://github.com/{REPO_ONE}",
            visibility="private",
            is_private=True,
            default_branch="main",
            is_fork=False,
            is_archived=False,
            can_push=True,
        )
        r2 = Repository(
            id=2,
            full_name=REPO_TWO,
            name="blocked-app",
            owner=OWNER,
            html_url=f"https://github.com/{REPO_TWO}",
            visibility="private",
            is_private=True,
            default_branch="main",
            is_fork=False,
            is_archived=False,
            can_push=True,
        )
        s.add_all([r1, r2])
        s.flush()

        scan1 = RepositoryScan(
            repository_id=1,
            status="succeeded",
            head_sha=head_sha,
            health_score=94,
            summary={"coverage": 1.0, "result": "clean", "counts": {}},
            finished_at=now - timedelta(minutes=5),
        )
        s.add(scan1)
        s.flush()

        s.add(ScanFinding(
            scan_id=scan1.id,
            repository_id=1,
            tool="pytest",
            rule="test-failure",
            severity="high",
            confidence="confirmed",
            category="test",
            message="average failed",
            path="calc.py",
            line=10,
            fingerprint="fp-1",
            status="open",
        ))

        s.add(RepairJob(
            repository_id=1,
            finding_id=None,
            status="awaiting_approval",
            job_kind="improvement",
            subject_key="imp-key-1",
            benefit="Covers boundary inputs cleanly",
            base_sha=head_sha,
            branch="nexus/improve/add-tests-1",
            head_sha=commit_sha,
            explanation="Added unit tests for edge inputs",
            diff="diff --git a/tests/test_calc.py b/tests/test_calc.py\n+assert True\n",
            diff_hash="d" * 64,
            patch={"tests/test_calc.py": "def test_x():\n    assert True\n"},
            change_stats={"files": 1, "lines": 12},
            verification={
                "schema_version": 2,
                "passed": True,
                "target_fixed": True,
                "introduced": [],
                "checks": [
                    {"name": "ruff:.", "status": "passed", "exit_code": 0},
                    {"name": "pytest:.", "status": "passed", "exit_code": 0},
                ],
            },
            gate={"category": "tests", "title": "Add unit tests for calc"},
        ))

        s.add(RepairJob(
            repository_id=2,
            finding_id=None,
            status="blocked",
            job_kind="defect",
            explanation="Attempted high-risk change",
            error=f"critical path edit blocked {secret_leak}".strip(),
        ))

        s.add(Job(
            kind="repair",
            target=REPO_TWO,
            status="failed",
            error=f"blocked by policy {secret_leak}".strip(),
            finished_at=now,
        ))
        audit.append(s, "repair", "improvement.none", REPO_TWO, {
            "reason": f"already well tested {secret_leak}".strip(),
        })
        return cycle.id


def test_contribution_report_includes_all_required_sections_and_redacts_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_pat = "github_pat_SecretShouldNeverAppearInReport_0123456789"
    fake_tg = "12345678:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijk"
    fake_env_secret = "custom-super-secret-password-value-999"
    monkeypatch.setenv("NEXUS_SMTP_PASSWORD", fake_env_secret)

    settings = settings_for(tmp_path)
    db = Database(settings.database_url)
    db.create_all()
    leak = (
        f"{fake_pat} Bearer abcdefghijklmnopqrstuvwxyz "
        f"https://x-access-token:{fake_env_secret}@github.com/o/r.git bot{fake_tg}"
    )
    run_id = _seed_activity(db, secret_leak=leak)

    report = build_contribution_report(db, settings, run_id=run_id)
    md = render_markdown(report)
    summary = render_notification_summary(report)
    written = write_contribution_report(settings, report, run_id=run_id)

    for text in (md, summary, written.read_text(encoding="utf-8")):
        assert REPO_ONE in text
        assert "Add unit tests for calc" in text or "add-tests-1" in text
        assert "pytest" in text and ("PASSED" in text or "PASS" in text)
        assert "c" * 12 in text
        assert f"https://github.com/{REPO_ONE}/tree/nexus/improve/add-tests-1" in text
        assert REPO_TWO in text and ("blocked" in text.lower() or "well tested" in text.lower())
        assert fake_pat not in text
        assert fake_tg not in text
        assert fake_env_secret not in text
        assert "[REDACTED]" in text


def test_contribution_report_delivers_via_email_and_telegram_without_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_secret = "ghp_WriteTokenMustNeverLeakToNotify_1234567890"
    smtp_secret = "smtp-secret-password-0123456789"
    tg_secret = "987654321:BotTokenMustNeverAppearInMessages_abcd"
    monkeypatch.setenv("NEXUS_GITHUB_TOKEN", write_secret)
    monkeypatch.setenv("NEXUS_SMTP_PASSWORD", smtp_secret)
    monkeypatch.setenv("NEXUS_TELEGRAM_BOT_TOKEN", tg_secret)

    settings = settings_for(
        tmp_path,
        NEXUS_NOTIFY_EMAIL_TO="owner@example.com",
        NEXUS_NOTIFY_EMAIL_FROM="nexus@example.com",
        NEXUS_SMTP_HOST="smtp.example.com",
        NEXUS_SMTP_USER="nexus@example.com",
        NEXUS_TELEGRAM_CHAT_ID="123456789",
    )
    db = Database(settings.database_url)
    db.create_all()
    run_id = _seed_activity(db, secret_leak=f"{write_secret} {smtp_secret}")
    report = build_contribution_report(db, settings, run_id=run_id)

    sent_emails: list[EmailMessage] = []
    sent_tg: list[dict[str, Any]] = []

    class FakeSMTP:
        def __init__(self, host: str, port: int) -> None:
            self.host, self.port = host, port

        def __enter__(self) -> FakeSMTP:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def login(self, _user: str, _pw: str) -> None:
            return None

        def send_message(self, msg: EmailMessage) -> dict[str, Any]:
            sent_emails.append(msg)
            return {}

    def tg_handler(request: httpx.Request) -> httpx.Response:
        sent_tg.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 77}})

    channels = {
        "email": EmailChannel(settings, smtp_factory=FakeSMTP),
        "telegram": TelegramChannel(settings, transport=httpx.MockTransport(tg_handler)),
    }
    nid = send_contribution_report(
        db, settings, report, channels=channels, severity=Severity.SUCCESS
    )
    assert nid is not None
    assert len(sent_emails) == 1
    assert len(sent_tg) == 1

    email_body = sent_emails[0].get_content()
    tg_text = sent_tg[0]["text"]
    for payload in (email_body, tg_text):
        assert REPO_ONE in payload
        assert "c" * 40 in payload
        assert f"https://github.com/{REPO_ONE}/tree/nexus/improve/add-tests-1" in payload
        assert write_secret not in payload
        assert smtp_secret not in payload
        assert tg_secret not in payload

    with db.session() as s:
        row = s.get(Notification, nid)
        assert row is not None
        deliveries = list(
            s.scalars(
                select(NotificationDelivery)
                .where(NotificationDelivery.notification_id == nid)
                .order_by(NotificationDelivery.channel)
            )
        )
    assert [(d.channel, d.status) for d in deliveries] == [("email", "sent"), ("telegram", "sent")]


def test_run_cycle_writes_report_and_delivers_summary_notifications(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nexus.orchestrator import cycle as cycle_mod

    settings = settings_for(
        tmp_path,
        NEXUS_NOTIFY_EMAIL_TO="owner@example.com",
        NEXUS_SMTP_HOST="smtp.example.com",
        NEXUS_TELEGRAM_CHAT_ID="123456789",
    )
    db = Database(settings.database_url)
    db.create_all()

    monkeypatch.setattr("nexus.orchestrator.worker.plan_daily_cycle", lambda *_a: [1])

    async def fake_worker(*_a: object, **_k: object) -> dict[str, int]:
        _seed_activity(db)
        return {"succeeded": 1, "failed": 0, "retried": 0, "stopped": 0}

    monkeypatch.setattr("nexus.orchestrator.worker.run_worker", fake_worker)

    delivered: dict[str, list[str]] = {"email": [], "telegram": []}

    class StubChannel:
        def __init__(self, name: str) -> None:
            self.name = name

        def send(self, notification: Notification) -> str:
            delivered[self.name].append(notification.message)
            return "ok"

    monkeypatch.setattr(
        "nexus.notify.channels.build_channels",
        lambda _s: {"email": StubChannel("email"), "telegram": StubChannel("telegram")},
    )

    code = asyncio.run(cycle_mod.run_cycle(settings, db, trigger="scheduled"))
    assert code == 0
    deliver_pending(
        db,
        settings,
        channels={"email": StubChannel("email"), "telegram": StubChannel("telegram")},
    )
    report_files = list((settings.data_dir / "reports" / "cycles").glob("cycle-*.md"))
    assert len(report_files) == 1
    expected_url = f"https://github.com/{REPO_ONE}/tree/nexus/improve/add-tests-1"
    assert expected_url in report_files[0].read_text(encoding="utf-8")
    assert any("Repos analysed:" in msg for msg in delivered["email"])
    assert any("Repos analysed:" in msg for msg in delivered["telegram"])


def test_notification_summary_truncation_preserves_pushed_urls_shas_and_skip_reasons(
    tmp_path: Path, db: Database
) -> None:
    """M-02: Under strict budget limits, Pushed (URLs + SHAs) and Skipped/blocked stay intact."""
    del tmp_path, db
    now = datetime(2026, 12, 18, 20, 0, tzinfo=UTC)
    full_sha = "abcdef0123456789abcdef0123456789abcdef01"
    branch_url = f"https://github.com/{REPO_ONE}/tree/nexus/improve/keep-critical-data-1"
    skip_reason = "skipped: verification coverage dropped below baseline"
    report = ContributionReport(
        run_id=1,
        window_start=(now - timedelta(hours=1)).isoformat(),
        window_end=now.isoformat(),
        repositories_analyzed=[
            {"repository": f"{OWNER}/repo-{i}-very-long-name-padding", "status": "succeeded"}
            for i in range(6)
        ],
        opportunities_identified=[
            {"repository": f"{OWNER}/repo-{i}", "rule": f"rule-with-long-name-{i}-padding"}
            for i in range(4)
        ],
        changes_made=[
            {
                "job_id": i + 1,
                "repository": f"{OWNER}/repo-{i}",
                "file_count": 3,
                "line_count": 40,
                "explanation": f"Very verbose explanation text segment {i} for budget test",
            }
            for i in range(3)
        ],
        tests_executed=[
            {
                "job_id": i + 1,
                "passed": True,
                "checks": [
                    {"name": "pytest:.", "status": "passed"},
                    {"name": "ruff:.", "status": "passed"},
                    {"name": "secrets:.", "status": "passed"},
                ],
            }
            for i in range(3)
        ],
        pushed_branches=[
            {
                "repository": REPO_ONE,
                "branch": "nexus/improve/keep-critical-data-1",
                "branch_url": branch_url,
                "commit_sha": full_sha,
            }
        ],
        skipped_or_blocked=[{"repository": REPO_TWO, "source": "repair", "reason": skip_reason}],
    )
    summary = render_notification_summary(report, limit=550)
    assert len(summary) <= 550
    assert branch_url in summary
    assert full_sha in summary
    assert skip_reason in summary
    assert "Repos analysed:" in summary
    assert "Pushed:" in summary
    assert "Skipped/blocked:" in summary


def test_audit_log_window_respects_upper_bound_and_non_utc_offsets(
    tmp_path: Path, db: Database
) -> None:
    """M-03: AuditLog queries normalize non-UTC bounds to UTC and enforce both start & end."""
    from datetime import timezone

    ist = timezone(timedelta(hours=5, minutes=30))
    win_start_utc = datetime(2026, 12, 18, 19, 30, tzinfo=UTC)
    win_end_utc = datetime(2026, 12, 18, 20, 30, tzinfo=UTC)
    settings = settings_for(tmp_path)

    with db.session() as s:
        s.add(
            AuditLog(
                actor="cycle",
                action="cycle.skipped",
                target=REPO_ONE,
                details={"reason": "before_window_should_exclude"},
                created_at=(win_start_utc - timedelta(minutes=10)).isoformat(),
                prev_hash="0" * 64,
                hash="a" * 64,
            )
        )
        s.add(
            AuditLog(
                actor="cycle",
                action="contribution.push_blocked",
                target=REPO_ONE,
                details={"reason": "inside_window_should_include"},
                created_at=(win_start_utc + timedelta(minutes=15)).astimezone(ist).isoformat(),
                prev_hash="a" * 64,
                hash="b" * 64,
            )
        )
        s.add(
            AuditLog(
                actor="cycle",
                action="cycle.recovery.skipped",
                target=REPO_TWO,
                details={"reason": "after_window_should_exclude"},
                created_at=(win_end_utc + timedelta(minutes=10)).isoformat(),
                prev_hash="b" * 64,
                hash="c" * 64,
            )
        )

    report = build_contribution_report(
        db,
        settings,
        since=win_start_utc.astimezone(ist),
        until=win_end_utc.astimezone(ist),
    )
    reasons = [sb["reason"] for sb in report.skipped_or_blocked]
    assert reasons == ["inside_window_should_include"]
    assert datetime.fromisoformat(report.window_start).utcoffset() == timedelta(0)
    assert datetime.fromisoformat(report.window_end).utcoffset() == timedelta(0)


def test_failed_scan_inside_succeeded_job_is_reported_in_skipped_or_blocked(
    tmp_path: Path, db: Database
) -> None:
    """Failed scans must appear in skipped_or_blocked even when the queue Job succeeded."""
    from nexus.db.models import Repository, RepositoryScan

    settings = settings_for(tmp_path)
    now = datetime.now(UTC)
    with db.session() as s:
        s.add(
            Repository(
                id=42,
                full_name=REPO_ONE,
                name="app",
                owner=OWNER,
                html_url=f"https://github.com/{REPO_ONE}",
                visibility="private",
                is_private=True,
                is_fork=False,
                is_archived=False,
                default_branch="main",
            )
        )
        s.flush()
        s.add(
            RepositoryScan(
                repository_id=42,
                status="failed",
                started_at=now - timedelta(minutes=2),
                finished_at=now - timedelta(minutes=1),
                error="sandbox image pull failed",
                summary={"coverage": 0.0, "result": "failed"},
            )
        )
    report = build_contribution_report(db, settings, since=now - timedelta(minutes=10), until=now)
    assert report.repositories_analyzed[0]["status"] == "failed"
    assert "sandbox image pull failed" in (report.repositories_analyzed[0]["error"] or "")
    assert any(
        sb["source"] == "scan_failed" and "sandbox image pull failed" in sb["reason"]
        for sb in report.skipped_or_blocked
    )
    summary = render_notification_summary(report)
    assert "Skipped/blocked:" in summary and "sandbox image pull failed" in summary
