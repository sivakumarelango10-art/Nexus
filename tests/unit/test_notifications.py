from __future__ import annotations

import asyncio
import json
import os
import smtplib
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from nexus.api.app import create_app
from nexus.config import Settings
from nexus.db.models import CycleRun, Job, Notification, NotificationDelivery, SystemState
from nexus.db.session import Database
from nexus.notify import channels as channels_mod
from nexus.notify.service import (
    MAX_ATTEMPTS,
    SEND_LEASE,
    Category,
    DeliveryError,
    Event,
    Severity,
    acknowledge,
    cleanup,
    deliver_pending,
    notify,
    summary,
)
from nexus.orchestrator import cycle as cycle_mod
from nexus.orchestrator.queue import JobQueue
from nexus.orchestrator.worker import Services, run_worker
from nexus.timeutil import IST, now_ist
from tests.conftest import FAKE_TOKEN
from tests.unit.test_repair import settings_for

NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)


class FakeChannel:
    """Records sends; fails the first `failures` attempts (optionally permanently)."""

    def __init__(self, name: str = "desktop", failures: int = 0, permanent: bool = False,
                 error: BaseException | None = None) -> None:
        self.name, self.failures, self.permanent, self.error = name, failures, permanent, error
        self.sent: list[str] = []
        self.calls = 0

    def send(self, notification: Notification) -> None:
        self.calls += 1
        if self.error is not None:
            raise self.error
        if self.calls <= self.failures:
            raise DeliveryError("temporarily unavailable", permanent=self.permanent)
        self.sent.append(notification.title)


def make(tmp_path: Path, **env: str) -> tuple[Settings, Database]:
    settings = settings_for(tmp_path, **{"NEXUS_NOTIFY_DESKTOP": "true", **env})
    db = Database(settings.database_url)
    db.create_all()
    return settings, db


def ev(title: str = "Backup failed", severity: Severity = Severity.ERROR, **kw: Any) -> Event:
    return Event(Category.BACKUP_FAILED, severity, title, "details", source="test", **kw)


def deliveries(db: Database) -> list[NotificationDelivery]:
    with db.session() as s:
        return list(s.scalars(select(NotificationDelivery).order_by(NotificationDelivery.id)))


# ---------------------------------------------------------------- service
def test_notification_is_created_sanitised_and_delivered(tmp_path: Path) -> None:
    settings, db = make(tmp_path)
    channel = FakeChannel()
    nid = notify(db, settings, Event(Category.BACKUP_FAILED, Severity.ERROR,
                                     f"Disk\x07 full {FAKE_TOKEN}", "x" * 5000, source="test"),
                 channels={"desktop": channel}, now=NOW)
    assert nid is not None and len(channel.sent) == 1
    with db.session() as s:
        row = s.get(Notification, nid)
        assert row is not None
        assert FAKE_TOKEN not in row.title and "[REDACTED]" in row.title
        assert "\x07" not in row.title and len(row.message) <= 2000
    assert [d.status for d in deliveries(db)] == ["sent"]
    assert summary(db) == {"unread": 1, "by_severity": {"ERROR": 1}, "highest": "ERROR"}


def test_below_minimum_severity_stays_in_dashboard_only(tmp_path: Path) -> None:
    settings, db = make(tmp_path)  # desktop minimum is WARNING by default
    channel = FakeChannel()
    notify(db, settings, ev("Cycle started", Severity.INFO), channels={"desktop": channel})
    assert channel.calls == 0 and deliveries(db) == [] and summary(db)["unread"] == 1


def test_failed_delivery_is_retried_with_backoff_then_gives_up(tmp_path: Path) -> None:
    settings, db = make(tmp_path)
    channel = FakeChannel(failures=99)
    notify(db, settings, ev(), channels={"desktop": channel}, now=NOW)
    (d,) = deliveries(db)
    assert d.status == "pending" and d.attempts == 1 and d.last_error
    assert d.next_attempt_at == NOW + timedelta(minutes=1)
    assert deliver_pending(db, settings, channels={"desktop": channel}, now=NOW) == {
        "sent": 0, "retry": 0, "failed": 0}  # not due yet
    t = NOW
    for _ in range(MAX_ATTEMPTS - 1):
        t += timedelta(hours=7)
        deliver_pending(db, settings, channels={"desktop": channel}, now=t)
    (d,) = deliveries(db)
    assert d.status == "failed" and d.attempts == MAX_ATTEMPTS


def test_retry_succeeds_after_a_temporary_failure(tmp_path: Path) -> None:
    settings, db = make(tmp_path)
    channel = FakeChannel(failures=1)
    notify(db, settings, ev(), channels={"desktop": channel}, now=NOW)
    stats = deliver_pending(db, settings, channels={"desktop": channel},
                            now=NOW + timedelta(minutes=2))
    assert stats["sent"] == 1 and deliveries(db)[0].status == "sent"
    assert channel.sent == ["Backup failed"]


def test_permanent_failure_is_not_retried(tmp_path: Path) -> None:
    settings, db = make(tmp_path)
    channel = FakeChannel(failures=1, permanent=True)
    notify(db, settings, ev(), channels={"desktop": channel}, now=NOW)
    assert deliveries(db)[0].status == "failed" and channel.calls == 1


class SimulatedCrash(BaseException):
    """Stands for the process dying mid-send: not an Exception, so nothing records it."""


def test_two_delivery_passes_at_once_send_each_message_once(tmp_path: Path) -> None:
    # The API, the worker and the sign-in check all deliver; they can overlap.
    settings, db = make(tmp_path)
    notify(db, settings, ev(), channels={"desktop": FakeChannel(failures=1)}, now=NOW)
    later = NOW + timedelta(minutes=2)
    other = FakeChannel()
    inner: list[dict[str, int]] = []

    class Overlapping(FakeChannel):
        def send(self, notification: Notification) -> None:
            # a second process runs its pass while this one is still sending (checked after:
            # an assertion raised in here would be recorded as a delivery error)
            inner.append(deliver_pending(db, settings, channels={"desktop": other}, now=later))
            super().send(notification)

    first = Overlapping()
    assert deliver_pending(db, settings, channels={"desktop": first}, now=later)["sent"] == 1
    assert inner == [{"sent": 0, "retry": 0, "failed": 0}]
    assert first.sent == ["Backup failed"] and other.calls == 0
    (d,) = deliveries(db)
    assert d.status == "sent" and d.attempts == 2


def test_restart_during_delivery_retries_after_the_lease_and_counts_the_attempt(
        tmp_path: Path) -> None:
    settings, db = make(tmp_path)
    notify(db, settings, ev(), channels={"desktop": FakeChannel(failures=1)}, now=NOW)
    t = NOW + timedelta(minutes=2)
    with pytest.raises(SimulatedCrash):
        deliver_pending(db, settings, channels={"desktop": FakeChannel(
            error=SimulatedCrash())}, now=t)
    (d,) = deliveries(db)
    assert d.status == "sending" and d.attempts == 2  # the attempt was saved before sending
    channel = FakeChannel()
    assert deliver_pending(db, settings, channels={"desktop": channel},
                           now=t + timedelta(minutes=5))["sent"] == 0  # still leased
    assert deliver_pending(db, settings, channels={"desktop": channel},
                           now=t + SEND_LEASE)["sent"] == 1
    (d,) = deliveries(db)
    assert d.status == "sent" and d.attempts == 3 and channel.calls == 1


def test_delivery_that_keeps_being_interrupted_stops(tmp_path: Path) -> None:
    settings, db = make(tmp_path)
    crash = FakeChannel(error=SimulatedCrash())
    t = NOW
    with pytest.raises(SimulatedCrash):
        notify(db, settings, ev(), channels={"desktop": crash}, now=t)
    for _ in range(MAX_ATTEMPTS - 1):
        t += SEND_LEASE
        with pytest.raises(SimulatedCrash):
            deliver_pending(db, settings, channels={"desktop": crash}, now=t)
    t += SEND_LEASE
    assert deliver_pending(db, settings, channels={"desktop": crash}, now=t) == {
        "sent": 0, "retry": 0, "failed": 1}
    (d,) = deliveries(db)
    assert d.status == "failed" and d.attempts == MAX_ATTEMPTS
    assert crash.calls == MAX_ATTEMPTS and "interrupted" in (d.last_error or "")


def test_duplicates_are_suppressed_and_escalation_is_resent(tmp_path: Path) -> None:
    settings, db = make(tmp_path)
    channel = FakeChannel()
    first = notify(db, settings, ev(dedupe_key="k", severity=Severity.WARNING),
                   channels={"desktop": channel}, now=NOW)
    again = notify(db, settings, ev(dedupe_key="k", severity=Severity.WARNING),
                   channels={"desktop": channel}, now=NOW + timedelta(minutes=5))
    assert first == again and channel.calls == 1
    worse = notify(db, settings, ev(dedupe_key="k", severity=Severity.CRITICAL),
                   channels={"desktop": channel}, now=NOW + timedelta(minutes=6))
    assert worse == first and channel.calls == 2
    with db.session() as s:
        row = s.get(Notification, first)
        assert row is not None and row.occurrences == 3 and row.severity == "CRITICAL"
    later = notify(db, settings, ev(dedupe_key="k"), channels={"desktop": channel},
                   now=NOW + timedelta(days=2))
    assert later != first  # outside the window it is a new alert


def test_acknowledgement_cancels_pending_and_allows_quiet_repeat(tmp_path: Path) -> None:
    settings, db = make(tmp_path)
    channel = FakeChannel(failures=99)
    nid = notify(db, settings, ev(dedupe_key="sec", quiet_if_acknowledged=True,
                                  dedupe_minutes=60 * 24 * 30),
                 channels={"desktop": channel}, now=NOW)
    assert nid is not None
    assert acknowledge(db, [nid], "test", now=NOW) == 1
    assert deliveries(db)[0].status == "cancelled" and summary(db)["unread"] == 0
    assert acknowledge(db, [nid], "test") == 0  # already acknowledged
    assert notify(db, settings, ev(dedupe_key="sec", quiet_if_acknowledged=True,
                                   dedupe_minutes=60 * 24 * 30),
                  channels={"desktop": channel}, now=NOW + timedelta(days=1)) is None


def test_muted_category_is_recorded_but_not_sent(tmp_path: Path) -> None:
    settings, db = make(tmp_path, NEXUS_NOTIFY_MUTE="backup_failed")
    channel = FakeChannel()
    assert notify(db, settings, ev(), channels={"desktop": channel}) is not None
    assert channel.calls == 0 and deliveries(db) == []


def test_notify_never_raises_and_delivery_errors_are_contained(tmp_path: Path) -> None:
    settings, db = make(tmp_path)
    boom = FakeChannel(error=RuntimeError("driver exploded"))
    nid = notify(db, settings, ev(), channels={"desktop": boom})
    assert nid is not None and "driver exploded" in (deliveries(db)[0].last_error or "")
    db.dispose()
    broken = Database("sqlite:///" + (tmp_path / "missing" / "dir" / "x.db").as_posix())
    broken.engine.dispose()
    (tmp_path / "missing" / "dir").rmdir()
    assert notify(broken, settings, ev()) is None  # no table, no directory: still no raise


def test_retention_removes_only_old_acknowledged(tmp_path: Path) -> None:
    settings, db = make(tmp_path, NEXUS_NOTIFY_RETENTION_DAYS="30")
    old = notify(db, settings, ev("old"), channels={}, now=NOW - timedelta(days=40))
    unread_old = notify(db, settings, ev("unread old"), channels={},
                        now=NOW - timedelta(days=40))
    assert old is not None and unread_old is not None
    acknowledge(db, [old], "test", now=NOW - timedelta(days=39))
    assert cleanup(db, settings, now=NOW) == 1
    with db.session() as s:
        assert s.get(Notification, old) is None and s.get(Notification, unread_old) is not None


# ---------------------------------------------------------------- channels
def test_telegram_errors_never_contain_the_bot_token(tmp_path: Path,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    settings, db = make(tmp_path, NEXUS_TELEGRAM_CHAT_ID="42", NEXUS_NOTIFY_DESKTOP="false")
    token = "123456789:" + "A1b2C3d4E5" * 4  # fake, built so scanners skip it
    monkeypatch.setenv("NEXUS_TELEGRAM_BOT_TOKEN", token)
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        raise httpx.ConnectError("boom " + str(request.url))

    channel = channels_mod.TelegramChannel(settings, transport=httpx.MockTransport(handler))
    notify(db, settings, ev(), channels={"telegram": channel}, now=NOW)
    (d,) = deliveries(db)
    assert d.channel == "telegram" and d.status == "pending" and seen
    assert token not in (d.last_error or "") and "ConnectError" in (d.last_error or "")
    ok = channels_mod.TelegramChannel(settings, transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"ok": True, "result": {"message_id": 77}})))
    assert deliver_pending(db, settings, channels={"telegram": ok},
                           now=NOW + timedelta(minutes=2))["sent"] == 1
    (d,) = deliveries(db)
    assert d.status == "sent" and d.receipt == "telegram message_id 77"


@pytest.mark.parametrize(("status", "body", "permanent"), [
    (401, {"ok": False, "description": "Unauthorized"}, True),      # revoked / wrong token
    (400, {"ok": False, "description": "chat not found"}, True),
    (429, {"ok": False, "parameters": {"retry_after": 5}}, False),  # rate limited: later
    (502, None, False),
    (200, {"ok": True}, False),                                     # no message id: unproven
])
def test_telegram_failures_are_classified(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                          status: int, body: Any, permanent: bool) -> None:
    settings, _db = make(tmp_path, NEXUS_TELEGRAM_CHAT_ID="42")
    monkeypatch.setenv("NEXUS_TELEGRAM_BOT_TOKEN", "123456789:" + "Z9y8X7w6V5" * 4)
    channel = channels_mod.TelegramChannel(settings, transport=httpx.MockTransport(
        lambda r: httpx.Response(status, json=body) if body is not None
        else httpx.Response(status, text="Bad Gateway")))
    with pytest.raises(channels_mod.DeliveryError) as err:
        channel.send(Notification(id=1, category="test", severity="INFO", title="t",
                                  message="m", source="test", dedupe_key="k",
                                  created_at=NOW, last_seen_at=NOW))
    assert err.value.permanent is permanent
    assert "Z9y8X7w6V5" not in str(err.value)


def test_email_channel_sends_through_smtp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings, _db = make(tmp_path, NEXUS_SMTP_HOST="smtp.test", NEXUS_SMTP_USER="me@test",
                         NEXUS_NOTIFY_EMAIL_TO="me@test")
    monkeypatch.setenv("NEXUS_SMTP_PASSWORD", "app-password")
    sent: list[Any] = []

    class FakeSMTP:
        def __init__(self, host: str, port: int) -> None:
            assert (host, port) == ("smtp.test", 587)

        def __enter__(self) -> FakeSMTP:
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def login(self, user: str, password: str) -> None:
            assert (user, password) == ("me@test", "app-password")

        def send_message(self, msg: Any) -> None:
            sent.append(msg)

    channel = channels_mod.EmailChannel(settings, smtp_factory=FakeSMTP)
    row = Notification(id=7, category="backup_failed", severity="ERROR", title="Backup failed",
                       message="disk full", source="test", repository="o/r", job_id=3,
                       dedupe_key="k", created_at=NOW, last_seen_at=NOW)
    receipt = channel.send(row)
    assert sent[0]["Subject"] == "NEXUS ERROR: Backup failed"
    assert sent[0]["Message-ID"] and sent[0]["Message-ID"].startswith("<")
    assert "app-password" not in sent[0].as_string() and "o/r" in sent[0].get_content()
    # an SMTP 250 proves the hand-over to the server, not that the mail reached the inbox
    assert receipt is not None and "accepted" in receipt and "not confirmed" in receipt
    assert sent[0]["Message-ID"] in receipt


def test_telegram_network_timeout_is_temporary(tmp_path: Path,
                                               monkeypatch: pytest.MonkeyPatch) -> None:
    settings, _db = make(tmp_path, NEXUS_TELEGRAM_CHAT_ID="42")
    monkeypatch.setenv("NEXUS_TELEGRAM_BOT_TOKEN", "123456789:" + "Z9y8X7w6V5" * 4)

    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timed out", request=request)

    channel = channels_mod.TelegramChannel(settings, transport=httpx.MockTransport(timeout))
    with pytest.raises(channels_mod.DeliveryError) as err:
        channel.send(Notification(id=1, category="test", severity="INFO", title="t",
                                  message="m", source="test", dedupe_key="k",
                                  created_at=NOW, last_seen_at=NOW))
    assert err.value.permanent is False
    assert "Z9y8X7w6V5" not in str(err.value)


@pytest.mark.parametrize(("error", "permanent"), [
    (smtplib.SMTPRecipientsRefused({"me@test": (550, b"no such user")}), True),
    (smtplib.SMTPRecipientsRefused({"me@test": (451, b"greylisted")}), False),
    (smtplib.SMTPSenderRefused(553, b"sender not allowed", "me@test"), True),
    (smtplib.SMTPDataError(552, b"message too large"), True),
    (smtplib.SMTPDataError(421, b"service not available"), False),
    (smtplib.SMTPServerDisconnected("gone"), False),
    (TimeoutError("timed out"), False),
    (smtplib.SMTPAuthenticationError(535, b"bad credentials"), True),
])
def test_smtp_failures_are_classified(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                      error: Exception, permanent: bool) -> None:
    settings, _db = make(tmp_path, NEXUS_SMTP_HOST="smtp.test", NEXUS_SMTP_USER="me@test",
                         NEXUS_NOTIFY_EMAIL_TO="me@test")
    monkeypatch.setenv("NEXUS_SMTP_PASSWORD", "app-password")

    class FailingSMTP:
        def __init__(self, host: str, port: int) -> None:
            pass

        def __enter__(self) -> FailingSMTP:
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def login(self, user: str, password: str) -> None:
            if isinstance(error, smtplib.SMTPAuthenticationError):
                raise error

        def send_message(self, msg: Any) -> None:
            raise error

    channel = channels_mod.EmailChannel(settings, smtp_factory=FailingSMTP)
    with pytest.raises(channels_mod.DeliveryError) as err:
        channel.send(Notification(id=1, category="test", severity="INFO", title="t",
                                  message="m", source="test", dedupe_key="k",
                                  created_at=NOW, last_seen_at=NOW))
    assert err.value.permanent is permanent
    assert "app-password" not in str(err.value) and "me@test" not in str(err.value)


def test_only_enabled_channels_are_built_and_disabled_ones_never_send(tmp_path: Path) -> None:
    settings, db = make(tmp_path, NEXUS_NOTIFY_DESKTOP="false")
    assert channels_mod.build_channels(settings) == {}
    on, _ = make(tmp_path / "on", NEXUS_TELEGRAM_CHAT_ID="42")
    assert set(channels_mod.build_channels(on)) == {"desktop", "telegram"}
    # A delivery queued while desktop was on, then desktop switched off: fails, never sent.
    nid = notify(db, settings, Event(Category.TEST, Severity.ERROR, "x"), deliver=False, now=NOW)
    assert nid is not None
    with db.session() as s:
        s.add(NotificationDelivery(notification_id=nid, channel="desktop", next_attempt_at=NOW))
    assert deliver_pending(db, settings, now=NOW) == {"sent": 0, "retry": 0, "failed": 1}
    with db.session() as s:
        row = s.scalars(select(NotificationDelivery)).one()
        assert row.status == "failed" and "not configured" in (row.last_error or "")


def test_channel_configuration_is_validated_without_revealing_values(tmp_path: Path) -> None:
    def problems(lookup: dict[str, str] | None = None, /, **env: str) -> list[str]:
        settings, _ = make(tmp_path / str(len(env)), **env)
        return channels_mod.validate_channels(settings, (lookup or {}).get)

    assert problems() == []  # nothing configured: nothing to complain about
    assert problems(NEXUS_SMTP_HOST="smtp.example.org") == [
        "email is half-configured: NEXUS_NOTIFY_EMAIL_TO not set, so email is off"]
    complete = {"NEXUS_SMTP_HOST": "smtp.example.org", "NEXUS_NOTIFY_EMAIL_TO": "me@example.org",
                "NEXUS_SMTP_USER": "me@example.org"}
    missing_pw = problems(**complete)
    assert len(missing_pw) == 1 and "NEXUS_SMTP_PASSWORD is not stored" in missing_pw[0]
    assert problems({"NEXUS_SMTP_PASSWORD": "app-pass-123"}, **complete) == []
    bad = problems({"NEXUS_SMTP_PASSWORD": "app-pass-123"}, **{
        **complete, "NEXUS_NOTIFY_EMAIL_TO": "me@example.org, not-an-address",
        "NEXUS_NOTIFY_EMAIL_MIN": "LOUD"})
    assert any("not an email address" in p for p in bad)
    assert any("NEXUS_NOTIFY_EMAIL_MIN" in p for p in bad)
    assert all("app-pass-123" not in p and "not-an-address" not in p for p in bad)

    token = {"NEXUS_TELEGRAM_BOT_TOKEN": "123456:SECRET-token"}
    assert any("NEXUS_TELEGRAM_BOT_TOKEN is not stored" in p
               for p in problems(NEXUS_TELEGRAM_CHAT_ID="42"))
    assert any("NEXUS_TELEGRAM_CHAT_ID is not set" in p for p in problems(token))
    assert any("numeric chat id" in p for p in problems(token, NEXUS_TELEGRAM_CHAT_ID="my chat"))
    assert problems(token, NEXUS_TELEGRAM_CHAT_ID="-1001234567890") == []
    assert problems(token, NEXUS_TELEGRAM_CHAT_ID="@nexus_alerts") == []
    everything = problems(token, NEXUS_TELEGRAM_CHAT_ID="bad id", NEXUS_SMTP_HOST="h")
    assert all("SECRET-token" not in p for p in everything)


def test_doctor_warns_about_a_half_configured_channel(tmp_path: Path) -> None:
    from nexus.ops.diagnostics import check_notifications

    settings, db = make(tmp_path, NEXUS_TELEGRAM_CHAT_ID="42")  # no token stored
    check = check_notifications(settings, db, NOW)
    assert check.status == "warn" and "NEXUS_TELEGRAM_BOT_TOKEN" in check.summary
    assert check.data["config_problems"]


def test_desktop_channel_passes_text_by_environment_not_command_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[list[str], dict[str, str]]] = []

    class Result:
        returncode, timed_out, stdout, stderr = 0, False, "", ""

    def runner(args: list[str], env: dict[str, str], timeout_s: float) -> Result:
        calls.append((args, env))
        return Result()

    monkeypatch.setenv("NEXUS_GITHUB_CLONE_TOKEN", "ghp_ToastMustNotSeeClone1234567890")
    monkeypatch.setenv("NEXUS_GITHUB_READ_TOKEN", "ghp_ToastMustNotSeeRead12345678901")
    monkeypatch.setenv("NEXUS_GITHUB_TOKEN", "ghp_ToastMustNotSeeWrite1234567890")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_ToastMustNotSeeGh123456789012")
    monkeypatch.setenv("GH_TOKEN", "ghp_ToastMustNotSeeGhCli123456789")
    monkeypatch.setenv("_NEXUS_GIT_CLONE_TOKEN", "ghp_ToastMustNotSeeAskpass1234567")
    monkeypatch.setenv("GIT_ASKPASS", "/tmp/askpass")
    monkeypatch.setenv("SSH_ASKPASS", "/tmp/ssh-askpass")
    monkeypatch.setenv("NEXUS_TEST_KEEP_ENV", "preserved")

    row = Notification(id=1, category="test", severity="WARNING", title="'; rm -rf / #",
                       message="<b>x</b>", source="t", dedupe_key="k", created_at=NOW,
                       last_seen_at=NOW)
    if os.name != "nt":
        pytest.skip("desktop toasts are Windows-only")
    channels_mod.DesktopChannel(runner=runner).send(row)
    args, env = calls[0]
    assert all("rm -rf" not in a for a in args)
    assert env["NEXUS_TOAST_TITLE"].endswith("'; rm -rf / #")
    assert env["NEXUS_TOAST_BODY"] == "<b>x</b>"
    assert env["NEXUS_TEST_KEEP_ENV"] == "preserved"
    for forbidden in (
        "NEXUS_GITHUB_CLONE_TOKEN", "NEXUS_GITHUB_READ_TOKEN",
        "NEXUS_GITHUB_TOKEN", "GITHUB_TOKEN", "GH_TOKEN",
        "_NEXUS_GIT_CLONE_TOKEN", "GIT_ASKPASS", "SSH_ASKPASS",
    ):
        assert forbidden not in env


# ---------------------------------------------------------------- scheduler reliability
def _run(db: Database, **kw: Any) -> int:
    with db.session() as s:
        run = CycleRun(**kw)
        s.add(run)
        s.flush()
        return run.id


def _categories(db: Database) -> list[str]:
    with db.session() as s:
        return [n.category for n in s.scalars(select(Notification).order_by(Notification.id))]


def test_missed_scheduled_run_is_detected_once(tmp_path: Path) -> None:
    settings, db = make(tmp_path, NEXUS_CYCLE_TIME="02:00", NEXUS_CYCLE_GRACE_HOURS="6")
    tz = IST
    slot = datetime(2026, 12, 6, 2, 0, tzinfo=tz).astimezone(UTC)
    with db.session() as s:
        s.add(SystemState(key=cycle_mod.MONITOR_KEY,
                          value=(slot - timedelta(days=1, hours=1)).isoformat()))
    _run(db, status="succeeded", started_at=slot - timedelta(days=1) + timedelta(minutes=1),
         heartbeat_at=slot - timedelta(days=1))
    early = cycle_mod.check_cycle_health(db, settings, now=slot + timedelta(hours=3))
    assert early["missed"] == 0  # still inside the grace period
    found = cycle_mod.check_cycle_health(db, settings, now=slot + timedelta(hours=7))
    assert found["missed"] == 1 and _categories(db) == ["cycle_missed"]
    again = cycle_mod.check_cycle_health(db, settings, now=slot + timedelta(hours=8))
    assert again["missed"] == 0 and _categories(db) == ["cycle_missed"]  # reported once
    with db.session() as s:
        assert s.scalars(select(Notification)).one().occurrences == 1  # not re-counted


def test_monitoring_starts_without_judging_the_past(tmp_path: Path) -> None:
    settings, db = make(tmp_path)
    assert cycle_mod.check_cycle_health(db, settings, now=NOW)["missed"] == 0
    with db.session() as s:
        assert s.get(SystemState, cycle_mod.MONITOR_KEY) is not None


def test_interrupted_run_is_never_marked_successful(tmp_path: Path) -> None:
    settings, db = make(tmp_path)
    run_id = _run(db, status="running", pid=999_999, started_at=NOW - timedelta(hours=1),
                  heartbeat_at=NOW - timedelta(minutes=50))
    with db.session() as s:
        s.add(SystemState(key=cycle_mod.LOCK_KEY, value=str(run_id)))
    found = cycle_mod.check_cycle_health(db, settings, now=NOW, alive=lambda pid: False)
    assert found["interrupted"] == 1
    with db.session() as s:
        run = s.get(CycleRun, run_id)
        assert run is not None and run.status == "interrupted" and run.finished_at is not None
        assert s.get(SystemState, cycle_mod.LOCK_KEY) is None  # lock released
    assert "cycle_interrupted" in _categories(db)


def test_alive_but_silent_run_is_unresponsive_not_interrupted(tmp_path: Path) -> None:
    settings, db = make(tmp_path)
    run_id = _run(db, status="running", pid=4242, started_at=NOW - timedelta(hours=2),
                  heartbeat_at=NOW - timedelta(hours=1))
    found = cycle_mod.check_cycle_health(db, settings, now=NOW, alive=lambda pid: True)
    assert found == {"interrupted": 0, "unresponsive": 1, "missed": 0, "stalled_jobs": 0}
    with db.session() as s:
        run = s.get(CycleRun, run_id)
        assert run is not None and run.status == "running"


def test_pid_alive_detects_this_process_and_a_dead_one() -> None:
    assert cycle_mod.pid_alive(os.getpid()) is True
    assert cycle_mod.pid_alive(0) is False


def test_recovery_switched_off_only_reports_the_missed_cycle(
        tmp_path: Path, _no_real_alerts: list[dict[str, str]]) -> None:
    settings, db = make(tmp_path, NEXUS_CYCLE_TIME="02:00", NEXUS_CYCLE_GRACE_HOURS="6",
                       NEXUS_CYCLE_CATCHUP_HOURS="18", NEXUS_CYCLE_AUTO_RECOVER="false")
    assert settings.cycle_auto_recover is False
    tz = IST
    local_slot = datetime(2026, 12, 6, 2, 0, tzinfo=tz)
    slot = local_slot.astimezone(UTC)
    with db.session() as s:
        s.add(SystemState(key=cycle_mod.MONITOR_KEY, value=(slot - timedelta(hours=1)).isoformat()))
    called: list[str] = []

    async def boom(*_a: object, **_k: object) -> int:
        called.append("ran")
        return 0

    res = asyncio.run(cycle_mod.recover_missed_cycles(
        db, settings, now=slot + timedelta(hours=8), runner=boom))
    assert res["action"] == "disabled" and res["recovered_slot"] is None
    assert called == []
    assert res["health"]["missed"] == 1
    assert res["plan"]["recommended_slot"] == f"{local_slot:%Y-%m-%d}"
    assert _categories(db) == ["cycle_missed"]
    if sys.platform == "win32":
        assert any("Scheduled cycle did not run" in t["NEXUS_TOAST_TITLE"] for t in _no_real_alerts)


def test_recovery_respects_catchup_window_stop_and_prevents_duplicates(tmp_path: Path) -> None:
    settings, db = make(
        tmp_path, NEXUS_CYCLE_TIME="02:00", NEXUS_CYCLE_GRACE_HOURS="6",
        NEXUS_CYCLE_CATCHUP_HOURS="12", NEXUS_CYCLE_AUTO_RECOVER="true",
    )
    tz = IST
    local_slot = datetime(2026, 12, 6, 2, 0, tzinfo=tz)
    slot = local_slot.astimezone(UTC)
    slot_date = f"{local_slot:%Y-%m-%d}"
    with db.session() as s:
        s.add(SystemState(key=cycle_mod.MONITOR_KEY, value=(slot - timedelta(hours=1)).isoformat()))
    calls: list[tuple[str, str | None]] = []

    async def spy(_s: Settings, _db: Database, *, trigger: str = "manual",
                  scheduled_slot: str | None = None, **_k: object) -> int:
        calls.append((trigger, scheduled_slot))
        return 1  # the recovery run fails: retried later, never in a tight loop

    too_late = asyncio.run(cycle_mod.recover_missed_cycles(
        db, settings, now=slot + timedelta(hours=13), runner=spy))
    assert too_late["action"] == "none" and calls == []
    assert too_late["plan"]["missed_slots"][0]["blocked_reason"] == "outside_catchup_window"

    closed_cfg, _ = make(tmp_path / "closed", NEXUS_CYCLE_TIME="02:00",
                         NEXUS_CYCLE_GRACE_HOURS="6",
                         NEXUS_CYCLE_CATCHUP_HOURS="6", NEXUS_CYCLE_AUTO_RECOVER="true")
    with _.session() as s:
        s.add(SystemState(key=cycle_mod.MONITOR_KEY, value=(slot - timedelta(hours=1)).isoformat()))
    closed = asyncio.run(cycle_mod.recover_missed_cycles(
        _, closed_cfg, now=slot + timedelta(hours=7), runner=spy))
    assert closed["action"] == "none"
    assert closed["plan"]["missed_slots"][0]["blocked_reason"] == "catchup_window_disabled"

    settings.stop_file.parent.mkdir(parents=True, exist_ok=True)
    settings.stop_file.write_text("stop", encoding="utf-8")
    stopped = asyncio.run(cycle_mod.recover_missed_cycles(
        db, settings, now=slot + timedelta(hours=8), runner=spy))
    assert stopped["action"] == "none"
    assert stopped["plan"]["missed_slots"][0]["blocked_reason"] == "emergency_stop"
    settings.stop_file.unlink()

    # Fresh DB with STOP already active before the missed cycle is first reported:
    stop_cfg, stop_db = make(
        tmp_path / "stopped_first", NEXUS_CYCLE_TIME="02:00", NEXUS_CYCLE_GRACE_HOURS="6",
        NEXUS_CYCLE_CATCHUP_HOURS="12", NEXUS_CYCLE_AUTO_RECOVER="true",
    )
    with stop_db.session() as s:
        s.add(SystemState(key=cycle_mod.MONITOR_KEY, value=(slot - timedelta(hours=1)).isoformat()))
    stop_cfg.stop_file.parent.mkdir(parents=True, exist_ok=True)
    stop_cfg.stop_file.write_text("stop", encoding="utf-8")
    stopped_first = asyncio.run(cycle_mod.recover_missed_cycles(
        stop_db, stop_cfg, now=slot + timedelta(hours=8), runner=spy))
    assert stopped_first["action"] == "none"
    with stop_db.session() as s:
        missed_note = s.scalars(select(Notification).where(
            Notification.category == "cycle_missed")).one()
        assert missed_note.severity == "WARNING"
        assert "Emergency STOP is active" in (missed_note.message or "")
        assert "runs a catch-up automatically" not in (missed_note.message or "")

    ran = asyncio.run(cycle_mod.recover_missed_cycles(
        db, settings, now=slot + timedelta(hours=8), runner=spy))
    assert ran["action"] == "ran" and ran["recovered_slot"] == slot_date
    assert ran["attempt"] == 1 and calls == [("recovery", slot_date)]

    # The same moment again (a second checker racing the first): the claim blocks it.
    assert not cycle_mod._claim_recovery_slot(db, slot_date, slot, 1)


def test_recovery_never_reruns_completed_or_running_cycle(tmp_path: Path) -> None:
    settings, db = make(
        tmp_path, NEXUS_CYCLE_TIME="02:00", NEXUS_CYCLE_GRACE_HOURS="6",
        NEXUS_CYCLE_CATCHUP_HOURS="18", NEXUS_CYCLE_AUTO_RECOVER="true",
    )
    tz = IST
    local_slot = datetime(2026, 12, 6, 2, 0, tzinfo=tz)
    slot = local_slot.astimezone(UTC)
    with db.session() as s:
        s.add(SystemState(key=cycle_mod.MONITOR_KEY, value=(slot - timedelta(hours=1)).isoformat()))
    calls: list[str] = []

    async def spy(*_a: object, **_k: object) -> int:
        calls.append("ran")
        return 0

    running_id = _run(db, status="running", pid=os.getpid(), started_at=slot + timedelta(hours=7),
                      heartbeat_at=slot + timedelta(hours=7))
    assert cycle_mod.acquire_lock(db, running_id)
    while_running = asyncio.run(cycle_mod.recover_missed_cycles(
        db, settings, now=slot + timedelta(hours=8), runner=spy))
    assert while_running["action"] == "none" and calls == []
    assert while_running["plan"]["missed_slots"] == []  # the day's run is in progress
    assert while_running["plan"]["cycle_running"] is True

    with db.session() as s:
        row = s.get(CycleRun, running_id)
        assert row is not None
        row.status = "succeeded"
        row.finished_at = slot + timedelta(hours=7, minutes=20)
    cycle_mod.release_lock(db, running_id)
    after_done = asyncio.run(cycle_mod.recover_missed_cycles(
        db, settings, now=slot + timedelta(hours=9), runner=spy))
    assert after_done["action"] == "none" and calls == []
    assert after_done["plan"]["missed_slots"] == []  # completed: nothing to recover


def test_interrupted_and_missed_cycles_are_distinguishable_and_notify(
        tmp_path: Path, _no_real_alerts: list[dict[str, str]]) -> None:
    settings, db = make(tmp_path, NEXUS_CYCLE_TIME="02:00", NEXUS_CYCLE_GRACE_HOURS="6",
                       NEXUS_CYCLE_CATCHUP_HOURS="18")
    tz = IST
    day1 = datetime(2026, 12, 5, 2, 0, tzinfo=tz)
    day2 = datetime(2026, 12, 6, 2, 0, tzinfo=tz)
    slot1 = day1.astimezone(UTC)
    slot2 = day2.astimezone(UTC)
    with db.session() as s:
        s.add(SystemState(key=cycle_mod.MONITOR_KEY,
                          value=(slot1 - timedelta(hours=1)).isoformat()))
    interrupted_id = _run(
        db, status="running", trigger="scheduled", pid=999_999,
        started_at=slot2 + timedelta(minutes=2), heartbeat_at=slot2 + timedelta(minutes=12),
    )
    now = slot2 + timedelta(hours=7)
    health = cycle_mod.check_cycle_health(db, settings, now=now, alive=lambda _pid: False)
    assert health == {"interrupted": 1, "unresponsive": 0, "missed": 1, "stalled_jobs": 0}
    plan = cycle_mod.assess_recovery(db, settings, now=now, alive=lambda _pid: False)
    assert [r["run_id"] for r in plan["interrupted_runs"]] == [interrupted_id]
    assert [(m["slot_date"], m["kind"]) for m in plan["missed_slots"]] == [
        (f"{day1:%Y-%m-%d}", "missed"), (f"{day2:%Y-%m-%d}", "interrupted")]
    assert _categories(db) == ["cycle_interrupted", "cycle_missed"]
    if sys.platform == "win32":
        titles = [t["NEXUS_TOAST_TITLE"] for t in _no_real_alerts]
        assert "NEXUS ERROR: Nightly cycle was interrupted" in titles
        assert "NEXUS ERROR: Scheduled cycle did not run" in titles


def test_cli_health_check_reports_recovery_without_rerunning(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    from nexus import cli

    data_dir = tmp_path / "data"
    local_now = now_ist()
    slot_local = (local_now - timedelta(hours=2)).replace(second=0, microsecond=0)
    monkeypatch.setenv("NEXUS_DATA_DIR", str(data_dir))
    monkeypatch.setenv("NEXUS_CYCLE_TIME", slot_local.strftime("%H:%M"))
    monkeypatch.setenv("NEXUS_CYCLE_GRACE_HOURS", "1")
    monkeypatch.setenv("NEXUS_CYCLE_CATCHUP_HOURS", "6")
    monkeypatch.setenv("NEXUS_CYCLE_AUTO_RECOVER", "false")
    monkeypatch.setenv("NEXUS_NOTIFY_DESKTOP", "false")
    assert cli.main(["health-check"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["health"] == {"interrupted": 0, "unresponsive": 0, "missed": 0, "stalled_jobs": 0}
    assert out["recovery"]["action"] == "disabled"
    assert out["recovery"]["plan"]["auto_recover_enabled"] is False

    # Seed an interrupted run + missed slot inside the isolated DB and verify CLI alerts.
    db = Database(f"sqlite:///{(data_dir / 'database' / 'nexus.db').as_posix()}")
    slot_utc = slot_local.astimezone(UTC)
    with db.session() as s:
        marker = s.get(SystemState, cycle_mod.MONITOR_KEY)
        assert marker is not None
        marker.value = (slot_utc - timedelta(minutes=30)).isoformat()
        s.add(CycleRun(status="running", trigger="scheduled", pid=999_999,
                       started_at=slot_utc - timedelta(hours=3),
                       heartbeat_at=slot_utc - timedelta(hours=2)))
    db.dispose()
    assert cli.main(["health-check"]) == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["health"]["interrupted"] == 1
    assert out2["health"]["missed"] == 1
    assert out2["recovery"]["action"] == "disabled"
    assert len(out2["recovery"]["plan"]["interrupted_runs"]) == 1
    assert len(out2["recovery"]["plan"]["missed_slots"]) == 1
    assert out2["recovery"]["plan"]["missed_slots"][0]["eligible"] is True


def _patch_cycle(monkeypatch: pytest.MonkeyPatch, *, plan: Any = None,
                 stats: dict[str, int] | None = None) -> None:
    async def fake_worker(*_a: object, **_k: object) -> dict[str, int]:
        return stats or {"succeeded": 2, "failed": 0, "retried": 0, "stopped": 0}

    monkeypatch.setattr("nexus.orchestrator.worker.plan_daily_cycle", plan or (lambda *_a: [1]))
    monkeypatch.setattr("nexus.orchestrator.worker.run_worker", fake_worker)


def test_cycle_records_success_and_notifications(tmp_path: Path,
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    settings, db = make(tmp_path)
    _patch_cycle(monkeypatch)
    assert asyncio.run(cycle_mod.run_cycle(settings, db, trigger="scheduled")) == 0
    with db.session() as s:
        (run,) = s.scalars(select(CycleRun))
        assert run.status == "succeeded" and run.trigger == "scheduled" and run.finished_at
        assert run.summary["jobs"]["succeeded"] == 2 and "backup" in run.summary
        assert s.get(SystemState, cycle_mod.LOCK_KEY) is None
    assert _categories(db) == ["cycle_started", "cycle_completed"]


def test_cycle_failure_and_interruption_are_recorded(tmp_path: Path,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    settings, db = make(tmp_path)

    def broken_plan(*_a: object) -> list[int]:
        raise RuntimeError("planner crashed")

    _patch_cycle(monkeypatch, plan=broken_plan)
    assert asyncio.run(cycle_mod.run_cycle(settings, db)) == 1

    def interrupted(*_a: object) -> list[int]:
        raise KeyboardInterrupt

    _patch_cycle(monkeypatch, plan=interrupted)
    with pytest.raises(KeyboardInterrupt):
        asyncio.run(cycle_mod.run_cycle(settings, db))
    with db.session() as s:
        statuses = [r.status for r in s.scalars(select(CycleRun).order_by(CycleRun.id))]
    assert statuses == ["failed", "interrupted"]
    assert _categories(db).count("cycle_failed") == 1
    assert _categories(db).count("cycle_interrupted") == 1


def test_second_cycle_is_skipped_while_one_runs(tmp_path: Path,
                                                monkeypatch: pytest.MonkeyPatch) -> None:
    settings, db = make(tmp_path)
    _patch_cycle(monkeypatch)
    holder = _run(db, status="running", pid=os.getpid(), started_at=datetime.now(UTC),
                  heartbeat_at=datetime.now(UTC))
    assert cycle_mod.acquire_lock(db, holder)
    assert asyncio.run(cycle_mod.run_cycle(settings, db)) == 3
    with db.session() as s:
        statuses = [r.status for r in s.scalars(select(CycleRun).order_by(CycleRun.id))]
    assert statuses == ["running", "skipped"] and "cycle_skipped" in _categories(db)


def test_delivery_failure_never_crashes_the_cycle(tmp_path: Path,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    settings, db = make(tmp_path, NEXUS_NOTIFY_DESKTOP_MIN="INFO")
    _patch_cycle(monkeypatch)
    boom = FakeChannel(error=OSError("toast service down"))
    monkeypatch.setattr("nexus.notify.channels.build_channels", lambda _s: {"desktop": boom})
    assert asyncio.run(cycle_mod.run_cycle(settings, db)) == 0
    assert boom.calls >= 2
    assert all(d.status == "pending" and "toast service down" in (d.last_error or "")
               for d in deliveries(db))


def test_backup_failure_alerts_and_integrity_failure_stops_the_cycle(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        _no_real_alerts: list[dict[str, str]]) -> None:
    settings, db = make(tmp_path)
    _patch_cycle(monkeypatch)

    def broken_backup(*_a: object, **_k: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("nexus.db.backup.backup_database", broken_backup)
    assert asyncio.run(cycle_mod.run_cycle(settings, db)) == 0
    assert "backup_failed" in _categories(db)
    monkeypatch.setattr(cycle_mod, "integrity_problem", lambda _db: "quick_check: page 7 bad")
    assert asyncio.run(cycle_mod.run_cycle(settings, db)) == 1
    assert "db_integrity" in _categories(db)
    titles = [t["NEXUS_TOAST_TITLE"] for t in _no_real_alerts]
    if sys.platform == "win32":
        # The real desktop channel ran end to end, but against the test guard, not Windows.
        assert "NEXUS CRITICAL: Database integrity check failed" in titles
    else:  # elsewhere the channel refuses permanently, without trying
        assert titles == []
        with db.session() as s:
            errors = {d.last_error for d in s.scalars(select(NotificationDelivery))}
        assert errors == {"DeliveryError: desktop notifications need Windows"}


# ---------------------------------------------------------------- worker
async def test_worker_crash_recovery_is_reported(tmp_path: Path) -> None:
    settings, db = make(tmp_path)
    queue = JobQueue(db, lease_s=60)
    jid = queue.enqueue("scan", "o/a")
    assert jid is not None and queue.claim("dead-worker") is not None
    with db.session() as s:
        job = s.get(Job, jid)
        assert job is not None
        job.lease_expires_at = datetime.now(UTC) - timedelta(seconds=5)
    assert cycle_mod.check_cycle_health(db, settings)["stalled_jobs"] == 1

    async def ok(_sv: Services, _job: Any) -> dict[str, Any]:
        return {"ok": True}

    stats = await run_worker(settings, db, handlers={"scan": ok}, services=Services(settings, db))
    assert stats["succeeded"] == 1
    assert {"worker_crash"} == set(_categories(db))


@pytest.mark.parametrize(("exc", "category"), [
    ("github", "github_auth"), ("ai", "ai_provider"), ("other", "cycle_failed")])
async def test_job_failures_map_to_the_right_alert(tmp_path: Path, exc: str,
                                                   category: str) -> None:
    from nexus.ai.models import RouteAttempt, RoutingFailure
    from nexus.github.client import GitHubError

    settings, db = make(tmp_path)
    JobQueue(db).enqueue("repair", "o/a", max_attempts=1)
    errors = {"github": GitHubError(401, "Bad credentials", "/user"),
              "ai": RoutingFailure("repair", [RouteAttempt("ollama", "m", "local", False,
                                                           "connection refused")]),
              "other": RuntimeError("unexpected")}

    async def fail(_sv: Services, _job: Any) -> dict[str, Any]:
        raise errors[exc]

    await run_worker(settings, db, handlers={"repair": fail}, services=Services(settings, db))
    assert _categories(db) == [category]


pytestmark = pytest.mark.anyio


# ---------------------------------------------------------------- API
def test_notification_api_requires_token_and_validates(tmp_path: Path) -> None:
    settings, db = make(tmp_path, NEXUS_API_TOKEN="t0k")
    nid = notify(db, settings, ev(), channels={})
    with TestClient(create_app(settings, db, health_interval_s=0)) as http:
        listed = http.get("/api/notifications").json()
        assert listed[0]["id"] == nid and listed[0]["severity"] == "ERROR"
        assert http.get("/api/notifications/summary").json()["unread"] == 1
        assert http.get("/api/state").json()["notifications"]["unread"] == 1
        for path in (f"/api/notifications/{nid}/ack", "/api/notifications/ack-all",
                     "/api/notifications/test"):
            assert http.post(path).status_code == 401
            assert http.post(path, headers={"X-Nexus-Token": "nope"}).status_code == 401
        good = {"X-Nexus-Token": "t0k"}
        assert http.post("/api/notifications/999/ack", headers=good).status_code == 404
        assert http.post("/api/notifications/abc/ack", headers=good).status_code == 422
        assert http.post("/api/notifications/test?severity=LOUD", headers=good).status_code == 422
        assert http.post(f"/api/notifications/{nid}/ack", headers=good).json() == {
            "acknowledged": 1}
        test = http.post("/api/notifications/test?severity=INFO", headers=good).json()
        assert test["category"] == "test" and test["severity"] == "INFO"
        assert http.get("/api/notifications?status=unread").json()[0]["id"] == test["id"]
        assert http.post("/api/notifications/ack-all", headers=good).json() == {"acknowledged": 1}
        assert http.get("/api/notifications/summary").json()["unread"] == 0
        assert http.get("/api/cycles").status_code == 200


def test_notification_api_fails_closed_without_configured_token(tmp_path: Path) -> None:
    settings, db = make(tmp_path, NEXUS_API_TOKEN="")
    with TestClient(create_app(settings, db, health_interval_s=0)) as http:
        assert http.post("/api/notifications/ack-all",
                         headers={"X-Nexus-Token": "x"}).status_code == 503


# ---------------------------------------------------------------- workflow C: finding -> alert
def test_critical_findings_alert_once_per_set_and_stay_quiet_once_acknowledged(
        tmp_path: Path) -> None:
    from nexus.db.models import ScanFinding
    from nexus.orchestrator.queue import ClaimedJob
    from nexus.orchestrator.worker import _alert_critical_findings
    from tests.unit.test_repair import seed_db

    settings, db = make(tmp_path)
    sv = Services(settings, db)
    job = ClaimedJob(1, "scan", "o/app", {}, 1, {})
    finding_id = seed_db(db, "a" * 40)
    with db.session() as s:
        row = s.get(ScanFinding, finding_id)
        assert row is not None
        scan_id = row.scan_id
    _alert_critical_findings(sv, job, scan_id)
    assert _categories(db) == []  # high, not critical: the dashboard shows it, no alert
    with db.session() as s:
        s.get(ScanFinding, finding_id).severity = "critical"  # type: ignore[union-attr]
    _alert_critical_findings(sv, job, scan_id)
    _alert_critical_findings(sv, job, scan_id)  # the next scan finds the same set
    assert _categories(db) == ["security_issue"]
    with db.session() as s:
        n = s.scalars(select(Notification)).one()
        assert n.severity == "CRITICAL" and "test-failure" in n.message and n.repository == "o/app"
    acknowledge(db, None, "owner")
    _alert_critical_findings(sv, job, scan_id)
    assert _categories(db) == ["security_issue"]  # acknowledged: quiet
    with db.session() as s:
        extra = ScanFinding(scan_id=scan_id, repository_id=1, tool="bandit", rule="B602",
                            severity="critical", confidence="confirmed", category="security",
                            message="shell=True", path="run.py", line=3, fingerprint="f" * 16)
        s.add(extra)
    _alert_critical_findings(sv, job, scan_id)  # a new critical finding is a new alert
    assert _categories(db) == ["security_issue", "security_issue"]
