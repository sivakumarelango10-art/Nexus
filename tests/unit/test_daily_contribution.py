"""The 12:10 AM IST contribution check: a record per day, never an artificial commit."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from nexus.db.models import AuditLog, Notification
from nexus.db.session import Database
from nexus.github.auth import AuthMode, GitHubCredential
from nexus.ops import daily_contribution as dc
from nexus.timeutil import IST
from tests.conftest import FAKE_TOKEN, OWNER
from tests.unit.test_repair import settings_for

# bound before conftest replaces it: these tests use a fake transport, never the network
REAL_FETCH = dc.fetch_counts
pytestmark = pytest.mark.anyio
TEN_PAST = datetime(2026, 12, 23, 0, 10, tzinfo=IST)


class GitHub:
    """Contributions per IST day; `online = False` means no connection."""

    def __init__(self, **days: int) -> None:
        self.days = {k.replace("d", "2026-12-"): v for k, v in days.items()}
        self.online, self.asked = True, 0

    async def __call__(self, start: datetime, _end: datetime) -> dc.Counts:
        self.asked += 1
        if not self.online:
            raise dc.Offline("GitHub is not reachable")
        return dc.Counts(OWNER, self.days.get(f"{start.astimezone(IST):%Y-%m-%d}", 0), 0)


async def test_nothing_is_asked_before_ten_past_midnight(tmp_path: Path, db: Database) -> None:
    gh = GitHub(d23=1)
    res = await dc.check(db, settings_for(tmp_path), now=TEN_PAST - timedelta(minutes=1), fetch=gh)
    assert res["state"] == "not_yet" and gh.asked == 0


async def test_a_found_contribution_is_recorded_and_never_asked_again(tmp_path: Path,
                                                                       db: Database) -> None:
    gh, settings = GitHub(d23=2), settings_for(tmp_path)
    res = await dc.check(db, settings, now=TEN_PAST, fetch=gh)
    assert res["state"] == "fulfilled" and res["commits"] == 2 and res["by_nexus"] is False
    again = await dc.check(db, settings, now=TEN_PAST + timedelta(hours=5), fetch=gh, force=True)
    assert again["state"] == "fulfilled" and gh.asked == 1


async def test_pending_says_why_and_rechecks_only_after_the_cooldown(tmp_path: Path,
                                                                     db: Database) -> None:
    gh, settings = GitHub(), settings_for(tmp_path)
    settings.stop_file.parent.mkdir(parents=True, exist_ok=True)
    settings.stop_file.write_text("stop", encoding="utf-8")
    first = await dc.check(db, settings, now=TEN_PAST, fetch=gh)
    assert first["state"] == "pending" and "emergency stop" in first["reason"]
    await dc.check(db, settings, now=TEN_PAST + timedelta(minutes=10), fetch=gh)
    assert gh.asked == 1
    gh.days["2026-12-23"] = 1
    later = await dc.check(db, settings, now=TEN_PAST + timedelta(minutes=40), fetch=gh)
    assert later["state"] == "fulfilled" and gh.asked == 2


async def test_offline_all_day_is_settled_when_the_pc_is_back(tmp_path: Path,
                                                              db: Database) -> None:
    gh, settings = GitHub(d23=1), settings_for(tmp_path)
    gh.online = False
    assert (await dc.check(db, settings, now=TEN_PAST, fetch=gh))["state"] == "waiting"
    gh.online = True
    today = await dc.check(db, settings, now=TEN_PAST + timedelta(days=2), fetch=gh)
    assert today["day"] == "2026-12-25" and today["state"] == "pending"
    states = {r["day"]: r["state"] for r in dc.history(db)}
    assert states == {"2026-12-23": "fulfilled", "2026-12-24": "missed",
                      "2026-12-25": "pending"}


async def test_a_missed_day_is_reported_once_and_nothing_is_committed(tmp_path: Path,
                                                                      db: Database) -> None:
    gh, settings = GitHub(), settings_for(tmp_path)
    await dc.check(db, settings, now=TEN_PAST, fetch=gh)
    for hours in (24, 30, 40):
        await dc.check(db, settings, now=TEN_PAST + timedelta(hours=hours), fetch=gh)
    with db.session() as s:
        notes = [n.title for n in s.scalars(select(Notification))]
        actions = [a.action for a in s.scalars(select(AuditLog))]
    assert notes == ["No GitHub contribution on 23 Dec"]
    assert actions.count("contribution.missed") == 1
    assert not [a for a in actions if a.startswith("github.")]


async def test_an_error_is_returned_not_raised_and_disabled_does_nothing(tmp_path: Path,
                                                                         db: Database) -> None:
    async def broken(_a: datetime, _b: datetime) -> dc.Counts:
        raise RuntimeError(f"bad token {FAKE_TOKEN}")

    res = await dc.check(db, settings_for(tmp_path), now=TEN_PAST, fetch=broken)
    assert res["state"] == "error" and FAKE_TOKEN not in res["reason"]
    off = settings_for(tmp_path, NEXUS_DAILY_CHECK="false")
    assert await dc.check(db, off, now=TEN_PAST, fetch=broken) == {"state": "disabled"}


async def test_the_query_is_read_only_and_checks_the_account(tmp_path: Path) -> None:
    cred = GitHubCredential(AuthMode.ENV_TOKEN, FAKE_TOKEN, purpose="write")
    login = OWNER

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/graphql"
        assert "mutation" not in json.loads(request.content)["query"]
        return httpx.Response(200, json={"data": {"viewer": {
            "login": login, "contributionsCollection": {
                "totalCommitContributions": 3, "totalPullRequestContributions": 1}}}})

    start, end = dc.day_bounds(TEN_PAST.date())
    settings = settings_for(tmp_path)
    counts = await REAL_FETCH(settings, start, end, credential=cred,
                              transport=httpx.MockTransport(handler))
    assert counts.total == 4
    login = "someone-else"
    with pytest.raises(RuntimeError, match="belongs to someone-else"):
        await REAL_FETCH(settings, start, end, credential=cred,
                         transport=httpx.MockTransport(handler))

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    with pytest.raises(dc.Offline):
        await REAL_FETCH(settings, start, end, credential=cred,
                         transport=httpx.MockTransport(down))


async def test_the_api_lists_the_record(tmp_path: Path, db: Database) -> None:
    from fastapi.testclient import TestClient

    from nexus.api.app import create_app

    settings = settings_for(tmp_path)
    await dc.check(db, settings, now=TEN_PAST, fetch=GitHub(d23=1))
    data = TestClient(create_app(settings, db, health_interval_s=0)).get(
        "/api/contributions").json()
    assert data["time"] == "00:10" and data["days"][0]["state"] == "fulfilled"
