"""Central notification service: typed events, deduplication, delivery tracking and retries.

Every public function here is safe to call from the worker, the scheduler and the API: failures
are logged and swallowed, never raised, so an alert problem can never stop NEXUS itself.
Messages are redacted and length-limited before they are stored or sent.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, Protocol

from sqlalchemy import delete, func, select, update

from nexus.config import Settings
from nexus.db.models import CycleRun, Notification, NotificationDelivery
from nexus.db.session import Database
from nexus.redaction import redact

log = logging.getLogger(__name__)


class Severity(StrEnum):
    INFO = "INFO"
    SUCCESS = "SUCCESS"
    WARNING = "WARNING"
    ERROR = "ERROR"
    CRITICAL = "CRITICAL"


RANK = {Severity.INFO: 0, Severity.SUCCESS: 1, Severity.WARNING: 2, Severity.ERROR: 3,
        Severity.CRITICAL: 4}


class Category(StrEnum):
    CYCLE_STARTED = "cycle_started"
    CYCLE_COMPLETED = "cycle_completed"
    CYCLE_FAILED = "cycle_failed"
    CYCLE_MISSED = "cycle_missed"
    CYCLE_INTERRUPTED = "cycle_interrupted"
    CYCLE_UNRESPONSIVE = "cycle_unresponsive"
    CYCLE_SKIPPED = "cycle_skipped"
    CYCLE_RECOVERY = "cycle_recovery"
    GITHUB_AUTH = "github_auth"
    AI_PROVIDER = "ai_provider"
    SCAN_FAILED = "scan_failed"
    SANDBOX_UNAVAILABLE = "sandbox_unavailable"
    BACKUP_FAILED = "backup_failed"
    DB_INTEGRITY = "db_integrity"
    WORKER_CRASH = "worker_crash"
    SECURITY_ISSUE = "security_issue"
    APPROVAL_REQUIRED = "approval_required"
    REPAIR_FAILED = "repair_failed"
    PR_OPENED = "pr_opened"
    PR_MERGED = "pr_merged"
    DELIVERY_FAILED = "delivery_failed"
    DAILY_COMMIT = "daily_commit"
    SELF_UPDATE = "self_update"
    SELF_PROBLEM = "self_problem"
    TEST = "test"


MAX_ATTEMPTS = 5
# How long a claimed delivery ("sending") belongs to the process that claimed it. Longer than
# any channel's own timeout; after it, a row whose sender died is due again.
SEND_LEASE = timedelta(minutes=10)
TITLE_MAX = 160
MESSAGE_MAX = 2000
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


class DeliveryError(RuntimeError):
    """A channel could not deliver. `permanent` failures are not retried."""

    def __init__(self, message: str, permanent: bool = False) -> None:
        super().__init__(message)
        self.permanent = permanent


class Channel(Protocol):
    name: str

    def send(self, notification: Notification) -> str | None: ...


@dataclass
class Event:
    category: Category
    severity: Severity
    title: str
    message: str = ""
    source: str = "nexus"
    repository: str | None = None
    job_id: int | None = None
    dedupe_key: str | None = None
    # Minutes during which a repeat of the same unacknowledged event only bumps a counter.
    dedupe_minutes: int | None = None
    # If an acknowledged event with the same key exists inside the window, stay silent.
    quiet_if_acknowledged: bool = False
    # Configured channels that receive this event whatever their minimum severity (a report
    # the owner asked to get by email and Telegram).
    always_to: tuple[str, ...] = ()
    extra: dict[str, Any] = field(default_factory=dict)


def clean(text: str, limit: int) -> str:
    """Redact credentials, drop control characters and cap the length."""
    text = _CONTROL.sub("", redact(str(text))).strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def severity_of(value: str) -> Severity:
    try:
        return Severity(value.upper())
    except ValueError:
        return Severity.ERROR


def channel_minimums(settings: Settings) -> dict[str, Severity]:
    """External channels that are configured, with their minimum severity."""
    out: dict[str, Severity] = {}
    if settings.notify_desktop:
        out["desktop"] = severity_of(settings.notify_desktop_min)
    if settings.notify_email_to and settings.smtp_host:
        out["email"] = severity_of(settings.notify_email_min)
    if settings.telegram_chat_id:
        out["telegram"] = severity_of(settings.notify_telegram_min)
    return out


def notify(db: Database, settings: Settings, event: Event, *,
           channels: Mapping[str, Channel] | None = None, deliver: bool = True,
           now: datetime | None = None) -> int | None:
    """Record (or deduplicate) an event and deliver it. Never raises; returns the row id."""
    now = now or datetime.now(UTC)
    try:
        notification_id, fresh = _record(db, settings, event, now)
    except Exception:  # noqa: BLE001 - alerting must never break the caller
        log.exception("could not record notification %s", event.category)
        return None
    if fresh and deliver and notification_id is not None:
        deliver_pending(db, settings, channels=channels, notification_ids=[notification_id],
                        now=now)
    return notification_id


def _record(db: Database, settings: Settings, event: Event,
            now: datetime) -> tuple[int | None, bool]:
    severity = Severity(event.severity)
    title = clean(event.title, TITLE_MAX) or str(event.category)
    message = clean(event.message, MESSAGE_MAX)
    key = clean(event.dedupe_key or f"{event.category}:{event.repository or ''}:{title}", 200)
    window = timedelta(minutes=event.dedupe_minutes if event.dedupe_minutes is not None
                       else settings.notify_dedupe_minutes)
    with db.session() as s:
        if event.quiet_if_acknowledged and s.scalars(select(Notification.id).where(
                Notification.dedupe_key == key, Notification.acknowledged_at.is_not(None),
                Notification.last_seen_at >= now - window)).first() is not None:
            return None, False
        existing = s.scalars(select(Notification).where(
            Notification.dedupe_key == key, Notification.acknowledged_at.is_(None),
            Notification.last_seen_at >= now - window,
        ).order_by(Notification.id.desc())).first()
        if existing is not None:
            existing.occurrences += 1
            existing.last_seen_at = now
            if message:
                existing.message = message
            if RANK[severity] <= RANK[severity_of(existing.severity)]:
                return existing.id, False  # same event again: counted, not re-sent
            existing.severity = severity.value  # escalation is delivered again
            _add_deliveries(s, settings, existing, event, severity, now)
            return existing.id, True
        row = Notification(category=str(event.category), severity=severity.value, title=title,
                           message=message, source=clean(event.source, 48),
                           repository=event.repository, job_id=event.job_id, dedupe_key=key,
                           created_at=now, last_seen_at=now)
        s.add(row)
        s.flush()
        _add_deliveries(s, settings, row, event, severity, now)
        log.info("notification %s %s: %s", severity.value, event.category, title)
        return row.id, True


def _add_deliveries(s: Any, settings: Settings, row: Notification, event: Event,
                    severity: Severity, now: datetime) -> None:
    if str(event.category) in settings.notify_muted:
        return  # muted categories stay in the notification centre only
    for name, minimum in channel_minimums(settings).items():
        if RANK[severity] >= RANK[minimum] or name in event.always_to:
            s.add(NotificationDelivery(notification_id=row.id, channel=name,
                                       next_attempt_at=now))


def backoff(attempts: int) -> timedelta:
    """1, 2, 4, 8 ... minutes, capped at 6 hours."""
    return timedelta(minutes=min(360, 2 ** max(0, attempts - 1)))


def deliver_pending(db: Database, settings: Settings, *,
                    channels: Mapping[str, Channel] | None = None,
                    notification_ids: Sequence[int] | None = None,
                    now: datetime | None = None) -> dict[str, int]:
    """Send due deliveries; failures are recorded and retried with backoff. Never raises."""
    stats = {"sent": 0, "retry": 0, "failed": 0}
    try:
        if channels is None:
            from nexus.notify.channels import build_channels

            channels = build_channels(settings)
        now = now or datetime.now(UTC)
        with db.session() as s:
            query = select(NotificationDelivery.id).where(
                NotificationDelivery.status.in_(("pending", "sending")),
                NotificationDelivery.next_attempt_at <= now)
            if notification_ids is not None:
                query = query.where(NotificationDelivery.notification_id.in_(notification_ids))
            due = list(s.scalars(query.order_by(NotificationDelivery.id).limit(50)))
        for delivery_id in due:
            outcome = _deliver_one(db, delivery_id, channels, now)
            if outcome is not None:
                stats[outcome] += 1
    except Exception:  # noqa: BLE001
        log.exception("notification delivery pass failed")
    return stats


def _deliver_one(db: Database, delivery_id: int, channels: Mapping[str, Channel],
                 now: datetime) -> str | None:
    """Claim one delivery, send it, record the result: three steps, each committed.

    The claim is a compare-and-set on the row, so when the API, the worker and the sign-in
    check deliver at the same moment only one of them sends. The attempt count is saved before
    sending: a process that dies mid-send (restart, sign-out) still uses up an attempt, and its
    row comes back as due once SEND_LEASE has passed. That retry can repeat a message the
    provider had already accepted (at least once, never silently lost), and it stops after
    MAX_ATTEMPTS like any other failure. Returns None when another process took the row.
    """
    with db.session() as s:
        row = s.get(NotificationDelivery, delivery_id)
        if row is None or row.status not in ("pending", "sending") or row.next_attempt_at > now:
            return None
        previous, attempts = row.status, row.attempts
        result = s.execute(update(NotificationDelivery).where(
            NotificationDelivery.id == delivery_id,
            NotificationDelivery.status == previous,
            NotificationDelivery.attempts == attempts).values(
                status="sending", attempts=attempts + 1,
                next_attempt_at=now + SEND_LEASE))
        if getattr(result, "rowcount", 0) != 1:
            return None
        attempts += 1
        channel_name = row.channel
        notification = s.get(Notification, row.notification_id)
        if previous == "sending":
            log.warning("delivery %s via %s: the previous attempt was interrupted before its "
                        "result was recorded; trying again", delivery_id, channel_name)
            if attempts > MAX_ATTEMPTS:
                s.execute(update(NotificationDelivery).where(
                    NotificationDelivery.id == delivery_id).values(
                        status="failed", attempts=attempts - 1,
                        last_error=f"gave up: {MAX_ATTEMPTS} attempts were interrupted"))
                return "failed"
        if notification is not None:
            s.expunge(notification)  # read by the channel after this session is closed

    receipt: str | None = None
    error: Exception | None = None
    try:
        channel = channels.get(channel_name)
        if channel is None:
            raise DeliveryError(f"channel {channel_name} is not configured", permanent=True)
        if notification is None:
            raise DeliveryError("notification no longer exists", permanent=True)
        receipt = channel.send(notification)
    except Exception as exc:  # noqa: BLE001 - recorded on the delivery row
        error = exc

    with db.session() as s:
        row = s.get(NotificationDelivery, delivery_id)
        if row is None:
            return None
        return _record_outcome(row, attempts, receipt, error, now)


def _record_outcome(delivery: NotificationDelivery, attempts: int, receipt: str | None,
            error: Exception | None, now: datetime) -> str:
    delivery.attempts = attempts
    if error is not None:
        permanent = isinstance(error, DeliveryError) and error.permanent
        delivery.last_error = clean(f"{error.__class__.__name__}: {error}", 300)
        if permanent or attempts >= MAX_ATTEMPTS:
            delivery.status = "failed"
            log.warning("delivery %s via %s failed permanently: %s", delivery.id,
                        delivery.channel, delivery.last_error)
            return "failed"
        delivery.status = "pending"
        delivery.next_attempt_at = now + backoff(attempts)
        return "retry"
    delivery.status = "sent"
    delivery.delivered_at = now
    delivery.last_error = None
    delivery.receipt = clean(receipt, 200) if receipt else None
    return "sent"


def acknowledge(db: Database, ids: Sequence[int] | None, by: str,
                now: datetime | None = None) -> int:
    """Acknowledge given notifications (None = all unacknowledged). Pending sends are cancelled."""
    now = now or datetime.now(UTC)
    with db.session() as s:
        query = select(Notification.id).where(Notification.acknowledged_at.is_(None))
        if ids is not None:
            query = query.where(Notification.id.in_(list(ids)))
        targets = list(s.scalars(query))
        if not targets:
            return 0
        s.execute(update(Notification).where(Notification.id.in_(targets)).values(
            acknowledged_at=now, acknowledged_by=by[:32]))
        s.execute(update(NotificationDelivery).where(
            NotificationDelivery.status == "pending",
            NotificationDelivery.notification_id.in_(targets)).values(status="cancelled"))
    return len(targets)


def cleanup(db: Database, settings: Settings, now: datetime | None = None) -> int:
    """Delete acknowledged notifications past retention (unacknowledged ones are kept)."""
    now = now or datetime.now(UTC)
    cutoff = now - timedelta(days=settings.notify_retention_days)
    with db.session() as s:
        old = list(s.scalars(select(Notification).where(
            Notification.acknowledged_at.is_not(None), Notification.last_seen_at < cutoff)))
        for row in old:
            s.delete(row)
        s.execute(delete(CycleRun).where(CycleRun.started_at < now - timedelta(days=180),
                                         CycleRun.status != "running"))
    return len(old)


def summary(db: Database) -> dict[str, Any]:
    with db.session() as s:
        rows = s.execute(select(Notification.severity, func.count()).where(
            Notification.acknowledged_at.is_(None)).group_by(Notification.severity)).all()
    by = {str(sev): int(n) for sev, n in rows}
    highest = max(by, key=lambda v: RANK[severity_of(v)], default=None)
    return {"unread": sum(by.values()), "by_severity": by, "highest": highest}


def to_dict(row: Notification) -> dict[str, Any]:
    return {
        "id": row.id, "category": row.category, "severity": row.severity, "title": row.title,
        "message": row.message, "source": row.source, "repository": row.repository,
        "job_id": row.job_id, "occurrences": row.occurrences,
        "created_at": row.created_at.isoformat(), "last_seen_at": row.last_seen_at.isoformat(),
        "acknowledged_at": row.acknowledged_at.isoformat() if row.acknowledged_at else None,
        "deliveries": [{"channel": d.channel, "status": d.status, "attempts": d.attempts,
                        "last_error": d.last_error, "receipt": d.receipt}
                       for d in row.deliveries],
    }
