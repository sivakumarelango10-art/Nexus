"""Daily GitHub commit guard (owner request 2026-12-12), against a fake GitHub."""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from nexus.config import Settings
from nexus.core.policy import PolicyViolation, WritePolicy
from nexus.db.models import AuditLog, Notification, NotificationDelivery, SystemState
from nexus.db.session import Database
from nexus.github.auth import AuthMode, GitHubCredential
from nexus.github.writer import GitHubWriter
from nexus.notify.service import Category, Event, Severity, notify
from nexus.ops import daily_commit
from nexus.timeutil import IST
from tests.conftest import FAKE_TOKEN, OWNER
from tests.unit.test_repair import settings_for

CRED = GitHubCredential(AuthMode.ENV_TOKEN, FAKE_TOKEN, purpose="write")
API = "https://api.github.com"
EVENING = datetime(2026, 12, 12, 21, 30, tzinfo=IST)
REPO = f"{OWNER}/nexus-daily-log"


@dataclass
class FakeGitHub:
    """Just enough of GitHub: GraphQL contributions, repo creation and Git Data commits."""

    contributions: dict[str, int] = field(default_factory=dict)  # "YYYY-MM-DD" (IST) -> count
    repo_exists: bool = False
    fail_create: bool = False
    files: dict[str, str] = field(default_factory=dict)
    head: str = "c0"
    queries: list[dict[str, Any]] = field(default_factory=list)
    writes: list[str] = field(default_factory=list)

    def handler(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        body = json.loads(request.content) if request.content else {}
        if path == "/graphql":
            assert "mutation" not in body["query"]  # the guard only ever reads here
            self.queries.append(body["variables"])
            day = datetime.fromisoformat(body["variables"]["from"]).astimezone(IST).date()
            n = self.contributions.get(day.isoformat(), 0)
            return httpx.Response(200, json={"data": {"viewer": {
                "login": OWNER, "contributionsCollection": {"totalCommitContributions": n}}}})
        if method != "GET":
            self.writes.append(f"{method} {path}")
        if path == f"/repos/{REPO}" and method == "GET":
            if not self.repo_exists:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json={
                "full_name": REPO, "default_branch": "main", "private": True,
                "owner": {"login": OWNER},
            })
        if path == "/user/repos":
            if self.fail_create:
                return httpx.Response(500, json={"message": "boom"})
            self.repo_exists = True
            return httpx.Response(201, json={"full_name": REPO, "default_branch": "main",
                                             "owner": {"login": OWNER}, "private": body["private"]})
        if path == f"/repos/{REPO}/git/ref/heads/main":
            return httpx.Response(200, json={"object": {"sha": self.head}})
        if path.startswith(f"/repos/{REPO}/contents/"):
            name = path.removeprefix(f"/repos/{REPO}/contents/")
            if name in self.files:
                return httpx.Response(200, json={"path": name})
            return httpx.Response(404, json={"message": "Not Found"})
        if path.startswith(f"/repos/{REPO}/git/commits/") and method == "GET":
            return httpx.Response(200, json={"tree": {"sha": "t0"}})
        if path == f"/repos/{REPO}/git/blobs":
            self.pending = base64.b64decode(body["content"]).decode()
            return httpx.Response(201, json={"sha": "b1"})
        if path == f"/repos/{REPO}/git/trees":
            self.pending_path = body["tree"][0]["path"]
            return httpx.Response(201, json={"sha": "t1"})
        if path == f"/repos/{REPO}/git/commits":
            return httpx.Response(201, json={"sha": "c1abcdef1234"})
        if path == f"/repos/{REPO}/git/refs/heads/main" and method == "PATCH":
            assert body["force"] is False
            self.files[self.pending_path] = self.pending
            self.head = body["sha"]
            return httpx.Response(200, json={})
        return httpx.Response(404, json={"message": f"unexpected {method} {path}"})


def setup(tmp_path: Path, gh: FakeGitHub, **env: str
          ) -> tuple[Settings, Database, dict[str, Any]]:
    settings = settings_for(tmp_path, NEXUS_NOTIFY_EMAIL_TO="owner@example.com",
                            NEXUS_SMTP_HOST="smtp.example.com",
                            NEXUS_TELEGRAM_CHAT_ID="12345", **env)
    db = Database(settings.database_url)
    db.create_all()
    transport = httpx.MockTransport(gh.handler)

    def writer(cred: GitHubCredential) -> GitHubWriter:
        return GitHubWriter(cred, WritePolicy(settings, db), db, API, transport=transport)

    return settings, db, {"credential": CRED, "transport": transport, "writer_factory": writer}


def monitored_since(db: Database, when: datetime) -> None:
    with db.session() as s:
        s.add(SystemState(key=daily_commit.MONITOR_KEY, value=when.isoformat()))


async def run(db: Database, settings: Settings, kw: dict[str, Any], now: datetime,
              force: bool = True) -> dict[str, Any]:
    return await daily_commit.check_daily_commit(db, settings, now=now, force=force, **kw)


def audit_actions(db: Database) -> list[str]:
    with db.session() as s:
        return [a.action for a in s.scalars(select(AuditLog).order_by(AuditLog.id))]


@pytest.mark.anyio
async def test_before_nine_pm_it_only_waits(tmp_path: Path) -> None:
    gh = FakeGitHub()
    settings, db, kw = setup(tmp_path, gh)
    out = await run(db, settings, kw, EVENING.replace(hour=20, minute=59))
    assert out["action"] == "not_yet"
    assert gh.queries == [] and gh.writes == []


@pytest.mark.anyio
async def test_a_day_with_a_commit_is_left_alone(tmp_path: Path) -> None:
    gh = FakeGitHub(contributions={"2026-12-12": 2})
    settings, db, kw = setup(tmp_path, gh)
    out = await run(db, settings, kw, EVENING)
    assert out["action"] == "has_commits" and out["commits"] == 2
    assert gh.writes == []
    # the day is settled: later checks do not ask GitHub again
    assert (await run(db, settings, kw, EVENING + timedelta(hours=1)))["action"] == "has_commits"
    assert len(gh.queries) == 1


@pytest.mark.anyio
async def test_no_commit_creates_the_private_log_repo_commits_and_reports(tmp_path: Path) -> None:
    gh = FakeGitHub()
    settings, db, kw = setup(tmp_path, gh)
    out = await run(db, settings, kw, EVENING)
    assert out["action"] == "committed", out
    assert out["created"] is True and out["path"] == "logs/2026-12-12.md"
    assert out["url"] == f"https://github.com/{REPO}/blob/main/logs/2026-12-12.md"
    assert "POST /user/repos" in gh.writes
    report = gh.files["logs/2026-12-12.md"]
    assert report.startswith("# NEXUS daily log, Sat 12 Dec 2026")
    for section in ("## Nightly cycle", "## Jobs", "## Scans", "## New findings", "## Alerts"):
        assert section in report
    actions = audit_actions(db)
    assert "github.daily_log_created" in actions and "github.repo_created" not in actions
    assert "github.commit" in actions and "daily_commit.made" in actions
    with db.session() as s:
        row = s.scalars(select(Notification).where(
            Notification.category == Category.DAILY_COMMIT)).one()
        assert row.severity == "SUCCESS"
        assert "Committed logs/2026-12-12.md" in row.message and "c1abcdef12" in row.message
        channels = {d.channel for d in s.scalars(select(NotificationDelivery).where(
            NotificationDelivery.notification_id == row.id))}
    assert {"email", "telegram"} <= channels  # sent although their minimum is ERROR
    # one commit per day at most
    again = await run(db, settings, kw, EVENING + timedelta(hours=1))
    assert again["action"] == "already_committed"
    assert gh.writes.count(f"POST /repos/{REPO}/git/commits") == 1


@pytest.mark.anyio
async def test_an_existing_log_repo_is_reused(tmp_path: Path) -> None:
    gh = FakeGitHub(repo_exists=True)
    settings, db, kw = setup(tmp_path, gh)
    out = await run(db, settings, kw, EVENING)
    assert out["action"] == "committed" and out["created"] is False
    assert "POST /user/repos" not in gh.writes


@pytest.mark.anyio
async def test_a_failure_is_reported_and_retried_later(tmp_path: Path) -> None:
    gh = FakeGitHub(fail_create=True)
    settings, db, kw = setup(tmp_path, gh)
    out = await run(db, settings, kw, EVENING)
    assert out["action"] == "failed" and "boom" in out["error"]
    with db.session() as s:
        row = s.scalars(select(Notification).where(
            Notification.category == Category.DAILY_COMMIT)).one()
        assert row.severity == "ERROR" and "could not make one" in row.message
        assert s.get(SystemState, "daily_commit:2026-12-12") is None  # claim released
    gh.fail_create = False
    assert (await run(db, settings, kw, EVENING + timedelta(hours=1)))["action"] == "committed"


@pytest.mark.anyio
async def test_a_day_that_ended_without_a_commit_is_reported_not_faked(tmp_path: Path) -> None:
    gh = FakeGitHub(contributions={"2026-12-13": 0})
    settings, db, kw = setup(tmp_path, gh)
    monitored_since(db, EVENING - timedelta(days=3))
    morning = datetime(2026, 12, 13, 9, 15, tzinfo=IST)
    out = await run(db, settings, kw, morning)
    assert out["action"] == "not_yet"
    assert out["yesterday"] == {"day": "2026-12-12", "commits": 0, "reported": True}
    assert gh.writes == []  # nothing backdated
    with db.session() as s:
        row = s.scalars(select(Notification).where(
            Notification.category == Category.DAILY_COMMIT)).one()
        assert row.severity == "WARNING" and "does not backdate" in row.message
    again = await run(db, settings, kw, morning + timedelta(hours=1))
    assert "yesterday" not in again  # reported once


@pytest.mark.anyio
async def test_the_emergency_stop_blocks_it(tmp_path: Path) -> None:
    gh = FakeGitHub()
    settings, db, kw = setup(tmp_path, gh)
    settings.stop_file.parent.mkdir(parents=True, exist_ok=True)
    settings.stop_file.write_text("stop", encoding="utf-8")
    assert (await run(db, settings, kw, EVENING))["action"] == "stopped"
    assert gh.queries == [] and gh.writes == []


@pytest.mark.anyio
async def test_disabled_does_nothing(tmp_path: Path) -> None:
    gh = FakeGitHub()
    settings, db, kw = setup(tmp_path, gh, NEXUS_DAILY_COMMIT="false")
    assert (await run(db, settings, kw, EVENING))["action"] == "disabled"


@pytest.mark.anyio
async def test_the_writer_only_adds_new_day_logs_to_the_log_repo(tmp_path: Path) -> None:
    gh = FakeGitHub(repo_exists=True, files={"logs/2026-12-11.md": "old"})
    settings, db, kw = setup(tmp_path, gh)
    async with kw["writer_factory"](CRED) as writer:
        for files in ({"README.md": "x"}, {"logs/2026-12-12.md": None},
                      {"logs/../secrets.md": "x"}, {"logs/2026-12-11.md": "rewritten"}):
            with pytest.raises(PolicyViolation):
                await writer.commit_files(REPO, "main", "main", "c0", files, "m")
        # every other repository's default branch stays closed
        with pytest.raises(PolicyViolation):
            await writer.commit_files(f"{OWNER}/other", "main", "main", "c0",
                                      {"logs/2026-12-12.md": "x"}, "m")
    assert not any(w.startswith("POST") for w in gh.writes)


def test_always_to_reaches_channels_below_their_minimum(tmp_path: Path) -> None:
    settings, db, _kw = setup(tmp_path, FakeGitHub())
    plain = notify(db, settings, Event(Category.TEST, Severity.SUCCESS, "plain"), deliver=False)
    forced = notify(db, settings, Event(Category.TEST, Severity.SUCCESS, "forced",
                                        always_to=("email", "telegram")), deliver=False)
    with db.session() as s:
        def channels(nid: int | None) -> set[str]:
            return {d.channel for d in s.scalars(select(NotificationDelivery).where(
                NotificationDelivery.notification_id == nid))}
        assert "email" not in channels(plain) and "telegram" not in channels(plain)
        assert {"email", "telegram"} <= channels(forced)


@pytest.mark.anyio
async def test_test_mode_commits_despite_commits_and_says_it_was_a_test(tmp_path: Path) -> None:
    gh = FakeGitHub(contributions={"2026-12-12": 5})
    settings, db, kw = setup(tmp_path, gh)
    afternoon = EVENING.replace(hour=15)  # before the 9 PM window too
    out = await daily_commit.check_daily_commit(db, settings, now=afternoon, test=True, **kw)
    assert out["action"] == "committed" and out["created"] is True
    with db.session() as s:
        row = s.scalars(select(Notification).where(
            Notification.category == Category.DAILY_COMMIT)).one()
    assert row.title.startswith("Daily commit test succeeded")
    assert "TEST run you asked for" in row.message and "already had 5 commit(s)" in row.message
    assert "showed no commit" not in row.message  # never claims there were none
    # still one commit per day, test or not
    again = await daily_commit.check_daily_commit(db, settings, now=afternoon, test=True, **kw)
    assert again["action"] == "already_committed"
