"""Integration status and connection tests for the dashboard's Integrations view.

Rules (SECURITY_MODEL.md): nothing here returns, logs or audits a secret value. Secrets are
reported only as "stored" / "not stored" and where they are kept. A connection is reported as
working only after a real test call succeeded; every test leaves an audit receipt
(``integration.test``) so the view can show its history. Secret entry stays in the terminal
(`nexus keys set`, `nexus notify setup`, hidden prompts): the dashboard never takes one.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import or_, select

from nexus import audit
from nexus.config import Settings
from nexus.db.models import AuditLog, DiscoveryRun, Notification, NotificationDelivery
from nexus.db.session import Database
from nexus.redaction import redact

CHANNELS = ("desktop", "email", "telegram")
PLATFORM_CHECKS = ("database", "backups", "scheduler", "queue", "docker", "disk")

# How the owner configures each integration: commands only, never a value.
CONFIGURE = {
    "ai": "uv run nexus keys set GEMINI_API_KEY_1 (hidden prompt; slots 1-10, Groq 1-5)",
    "github": "uv run nexus keys set NEXUS_GITHUB_READ_TOKEN (discovery/reads), "
              "NEXUS_GITHUB_CLONE_TOKEN (private clones), and NEXUS_GITHUB_TOKEN (branch pushes/"
              "writes)",
    "notifications": "uv run nexus notify setup (guided, hidden prompts)",
    "platform": "uv run nexus doctor; scripts/windows/install_task.ps1 for the scheduler",
}


def _iso(dt: datetime | str | None) -> str | None:
    if dt is None or isinstance(dt, str):  # audit rows keep their ISO text as written
        return dt
    return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).isoformat(timespec="seconds")


def _history(db: Database, limit: int = 25) -> list[dict[str, Any]]:
    with db.session() as s:
        rows = s.scalars(select(AuditLog).where(or_(
            AuditLog.action == "integration.test", AuditLog.action.like("notify.test%")))
            .order_by(AuditLog.id.desc()).limit(limit))
        return [{"id": a.id, "at": _iso(a.created_at), "action": a.action, "target": a.target,
                 "details": a.details} for a in rows]


def _notifications(settings: Settings, db: Database) -> dict[str, Any]:
    from nexus.notify.channels import validate_channels

    configured = {"desktop": bool(settings.notify_desktop),
                  "email": bool(settings.notify_email_to and settings.smtp_host),
                  "telegram": bool(settings.telegram_chat_id)}
    last: dict[str, Any] = {}
    with db.session() as s:
        for channel in CHANNELS:
            row = s.execute(
                select(NotificationDelivery, Notification.title)
                .join(Notification, Notification.id == NotificationDelivery.notification_id)
                .where(NotificationDelivery.channel == channel)
                .order_by(NotificationDelivery.id.desc()).limit(1)).first()
            if row is None:
                last[channel] = None
                continue
            d, title = row
            last[channel] = {"status": d.status, "attempts": d.attempts,
                             "delivered_at": _iso(d.delivered_at), "title": title,
                             "error": redact(d.last_error) if d.last_error else None}
        arrivals: dict[str, str | None] = {c: None for c in CHANNELS}
        for a in s.scalars(select(AuditLog).where(AuditLog.action == "notify.test_arrival")
                           .order_by(AuditLog.id.desc()).limit(20)):
            details = a.details or {}
            channel = details.get("channel") or a.target
            if details.get("arrived") and channel in arrivals and arrivals[channel] is None:
                arrivals[channel] = _iso(a.created_at)
    return {"channels": configured, "problems": validate_channels(settings),
            "last_delivery": last, "confirmed_arrival": arrivals,
            "telegram_min_severity": settings.notify_telegram_min,
            "configure": CONFIGURE["notifications"]}


def _github(settings: Settings, db: Database) -> dict[str, Any]:
    with db.session() as s:
        run = s.scalars(select(DiscoveryRun).order_by(DiscoveryRun.id.desc()).limit(1)).first()
        last = None if run is None else {
            "id": run.id, "status": run.status, "auth_mode": run.auth_mode,
            "started_at": _iso(run.started_at), "finished_at": _iso(run.finished_at),
            "repos_seen": run.repos_seen}
    return {"auth_mode_setting": settings.github_auth_mode, "last_discovery": last,
            "write_access": "read-only client; writes only through approved pull requests",
            "configure": CONFIGURE["github"]}


def overview(settings: Settings, db: Database,
             collect: Callable[..., dict[str, Any]] | None = None) -> dict[str, Any]:
    """Everything the Integrations view shows, from the database and files only (no probes)."""
    if collect is None:
        from nexus.ops.diagnostics import collect
    report = collect(settings, db, probe=False)
    # without probes the doctor reports these as "ok"; here nothing counts as working untested
    platform = [{**c, "status": "not_checked"} if str(c.get("summary", "")).startswith("not probed")
                else c for c in report["checks"] if c["name"] in PLATFORM_CHECKS]
    return {"generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "github": _github(settings, db), "notifications": _notifications(settings, db),
            "platform": {"checks": platform, "configure": CONFIGURE["platform"]},
            "ai": {"configure": CONFIGURE["ai"]},
            "history": _history(db)}


def record_test(db: Database, target: str, ok: bool, details: dict[str, Any]) -> None:
    """Audit receipt for a connection test (details must hold no secret)."""
    with db.session() as s:
        audit.append(s, "dashboard", "integration.test", target, {"ok": ok, **details})


async def test_github(client: Any) -> dict[str, Any]:
    """Real call: ``/rate_limit`` (free) and, when authenticated, ``/user``. Read-only."""
    mode = client.credential.mode.value
    try:
        limit = await client.rate_limit()
        login = await client.authenticated_login()
    except Exception as exc:  # noqa: BLE001 - reported to the owner, redacted
        error = redact(f"{exc.__class__.__name__}: {exc}")[:200]
        return {"ok": False, "mode": mode, "error": error}
    finally:
        await client.aclose()
    ok = bool(limit)
    return {"ok": ok, "mode": mode, "authenticated": login is not None, "login": login,
            "remaining": limit.get("remaining"), "limit": limit.get("limit"),
            "reset": limit.get("reset")}


def summarize_ai(providers: list[dict[str, Any]]) -> dict[str, Any]:
    configured = [p for p in providers if p.get("configured")]
    healthy = sorted({str(p.get("provider")) for p in configured if p.get("healthy")})
    return {"ok": bool(healthy), "configured": len(configured), "healthy": healthy}


def summarize_platform(report: dict[str, Any]) -> dict[str, Any]:
    checks = [c for c in report["checks"] if c["name"] in PLATFORM_CHECKS]
    bad = [c["name"] for c in checks if c["status"] == "fail"]
    warn = [c["name"] for c in checks if c["status"] == "warn"]
    return {"ok": not bad, "failed": bad, "warnings": warn, "checks": checks}
