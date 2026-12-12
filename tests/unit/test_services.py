"""The health check restarts a stopped API or dashboard (2026-12-12)."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import select

from nexus.db.models import AuditLog
from nexus.db.session import Database
from nexus.ops.services import API_URL, DASHBOARD_URL
from nexus.ops.services import ensure_services as real_ensure  # the original, before conftest
from nexus.timeutil import IST
from tests.unit.test_repair import settings_for

NOW = datetime(2026, 12, 12, 21, 0, tzinfo=IST)


def setup(tmp_path: Path):  # type: ignore[no-untyped-def]
    settings = settings_for(tmp_path)
    db = Database(settings.database_url)
    db.create_all()
    return settings, db


def test_nothing_happens_when_both_are_up(tmp_path: Path) -> None:
    settings, db = setup(tmp_path)
    launched: list[int] = []
    out = real_ensure(settings, db, now=NOW, probe=lambda _u: True,
                      launcher=lambda _s: launched.append(1) or 1)
    assert out == {"api": True, "dashboard": True, "action": "none"} and launched == []


def test_a_stopped_dashboard_is_started_once_then_waits(tmp_path: Path) -> None:
    settings, db = setup(tmp_path)
    launched: list[int] = []
    up = {API_URL: True, DASHBOARD_URL: False}
    out = real_ensure(settings, db, now=NOW, probe=lambda u: up[u],
                      launcher=lambda _s: launched.append(1) or 4242)
    assert out["action"] == "started" and out["down"] == ["dashboard"] and out["pid"] == 4242
    again = real_ensure(settings, db, now=NOW + timedelta(minutes=5), probe=lambda u: up[u],
                        launcher=lambda _s: launched.append(1) or 1)
    assert again["action"] == "recently_requested" and launched == [1]
    later = real_ensure(settings, db, now=NOW + timedelta(minutes=11), probe=lambda u: up[u],
                        launcher=lambda _s: launched.append(1) or 1)
    assert later["action"] == "started" and len(launched) == 2
    with db.session() as s:
        actions = [a.action for a in s.scalars(select(AuditLog))]
    assert actions.count("services.restart_requested") == 2


def test_a_launch_failure_never_breaks_the_health_check(tmp_path: Path) -> None:
    settings, db = setup(tmp_path)

    def broken(_s: object) -> int:
        raise OSError("powershell missing")

    out = real_ensure(settings, db, now=NOW, probe=lambda _u: False, launcher=broken)
    assert out["action"] == "error" and "powershell missing" in out["error"]
