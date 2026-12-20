"""GET /api/integrations and POST /api/integrations/{target}/test: real status, no secrets."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select

from nexus.api.app import create_app
from nexus.config import Settings
from nexus.db.models import AuditLog, Notification, NotificationDelivery
from nexus.db.session import Database
from nexus.github.auth import AuthMode, GitHubCredential
from nexus.github.client import GitHubClient
from tests.unit.test_repair import FAKE_TOKEN, settings_for

TOKEN = {"X-Nexus-Token": "t0k"}


def make(tmp_path: Path, **env: str) -> tuple[Settings, Database]:
    settings = settings_for(tmp_path, NEXUS_API_TOKEN="t0k", **env)
    db = Database(settings.database_url)
    db.create_all()
    return settings, db


def github_factory(calls: list[str], *, fail: bool = False) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.path}")
        if fail:
            return httpx.Response(401, json={"message": "Bad credentials"})
        if request.url.path == "/rate_limit":
            return httpx.Response(200, json={"resources": {"core": {
                "limit": 5000, "remaining": 4990, "reset": 1}}})
        return httpx.Response(200, json={"login": "owner"})

    def factory(_settings: Settings) -> GitHubClient:
        return GitHubClient(
            GitHubCredential(AuthMode.ENV_TOKEN, FAKE_TOKEN, purpose="read"),
            transport=httpx.MockTransport(handler),
        )
    return factory


def test_overview_reports_status_without_any_secret(tmp_path: Path) -> None:
    settings, db = make(tmp_path, NEXUS_TELEGRAM_CHAT_ID="42")
    with db.session() as s:
        n = Notification(category="test", severity="WARNING", title="NEXUS TEST notification",
                         message="m", source="cli", dedupe_key="k")
        s.add(n)
        s.flush()
        s.add(NotificationDelivery(notification_id=n.id, channel="telegram", status="sent",
                                   attempts=1))
    with TestClient(create_app(settings, db, health_interval_s=0)) as http:
        body = http.get("/api/integrations").json()
    assert body["notifications"]["channels"]["telegram"] is True
    assert body["notifications"]["last_delivery"]["telegram"]["status"] == "sent"
    # configured chat id but no stored bot token: reported as a problem, by name only
    assert any("TELEGRAM" in p for p in body["notifications"]["problems"])
    assert {c["name"] for c in body["platform"]["checks"]} <= {
        "database", "backups", "scheduler", "queue", "docker", "disk"}
    # an unprobed check is never shown as working
    docker = next(c for c in body["platform"]["checks"] if c["name"] == "docker")
    assert docker["status"] == "not_checked"
    assert "nexus keys set" in body["ai"]["configure"]
    assert FAKE_TOKEN not in json.dumps(body)


def test_github_test_is_read_only_audited_and_never_leaks_the_token(tmp_path: Path) -> None:
    settings, db = make(tmp_path)
    calls: list[str] = []
    app = create_app(settings, db, client_factory=github_factory(calls), health_interval_s=0)
    with TestClient(app) as http:
        assert http.post("/api/integrations/github/test").status_code == 401
        body = http.post("/api/integrations/github/test", headers=TOKEN).json()
        history = http.get("/api/integrations").json()["history"]
    assert body["ok"] is True and body["remaining"] == 4990 and body["authenticated"] is True
    assert calls == ["GET /rate_limit", "GET /user"]  # no write request of any kind
    assert history[0]["action"] == "integration.test" and history[0]["target"] == "github"
    with db.session() as s:
        details = s.scalars(select(AuditLog.details).where(
            AuditLog.action == "integration.test")).one()
    assert details["ok"] is True and "login" not in details
    assert FAKE_TOKEN not in json.dumps(body) + json.dumps(details)


def test_failed_github_test_is_reported_not_claimed(tmp_path: Path) -> None:
    settings, db = make(tmp_path)
    app = create_app(settings, db, client_factory=github_factory([], fail=True),
                     health_interval_s=0)
    with TestClient(app) as http:
        body = http.post("/api/integrations/github/test", headers=TOKEN).json()
    assert body["ok"] is False and "error" in body
    with db.session() as s:
        details = s.scalars(select(AuditLog.details).where(
            AuditLog.action == "integration.test")).one()
    assert details["ok"] is False


def test_unknown_integration_is_404(tmp_path: Path) -> None:
    settings, db = make(tmp_path)
    with TestClient(create_app(settings, db, health_interval_s=0)) as http:
        assert http.post("/api/integrations/shell/test", headers=TOKEN).status_code == 404
