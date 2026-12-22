"""The daily contribution check (owner request, 2026-12-23).

Once a day at ``NEXUS_CYCLE_TIME`` (12:10 AM IST by default) NEXUS asks GitHub whether the owner
has a contribution that IST day. The nightly cycle asks before it starts and again after its
work, and the record is kept per day in the database.

NEXUS never makes a commit only to fill the day. When there is no contribution yet, the cycle
does what it always does: find real problems or useful improvements, fix, test and push them
under the autonomy policy. If nothing worth changing exists, the day is recorded as missed.

GitHub counts a pushed ``nexus/*`` branch only once a pull request is opened from it or it
reaches the default branch, so a pushed branch alone never marks the day as done.

This module only reads: one fixed GraphQL query, no mutation. It keeps working during an
emergency stop, so the record stays complete.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import httpx
from sqlalchemy import select

from nexus import audit
from nexus.config import Settings
from nexus.db.models import RepairJob, SystemState
from nexus.db.session import Database
from nexus.github.auth import GitHubCredential, resolve_write_credential
from nexus.notify.service import Category, Event, Severity, notify
from nexus.redaction import redact
from nexus.timeutil import IST, now_ist, parse_clock

log = logging.getLogger(__name__)
ACTOR = "daily-check"
KEY = "contribution:"
SINCE_KEY = "contribution_since"  # days before the first check are not judged
CHECK_COOLDOWN = timedelta(minutes=30)
QUERY = (
    "query($from: DateTime!, $to: DateTime!) { viewer { login "
    "contributionsCollection(from: $from, to: $to) { totalCommitContributions "
    "totalPullRequestContributions } } }")


@dataclass(frozen=True)
class Counts:
    login: str
    commits: int
    pull_requests: int

    @property
    def total(self) -> int:
        return self.commits + self.pull_requests


class Offline(RuntimeError):
    """GitHub could not be reached; the check stays pending."""


Fetch = Callable[[datetime, datetime], Awaitable[Counts]]


# ---------------------------------------------------------------------------- GitHub (read only)
async def fetch_counts(settings: Settings, start: datetime, end: datetime, *,
                       credential: GitHubCredential | None = None,
                       transport: httpx.AsyncBaseTransport | None = None) -> Counts:
    credential = credential or resolve_write_credential(settings.github_auth_mode, os.environ)
    if not credential.authenticated:
        raise RuntimeError("GitHub is not authenticated")
    body = {"query": QUERY, "variables": {"from": start.astimezone(UTC).isoformat(),
                                          "to": end.astimezone(UTC).isoformat()}}
    try:
        async with httpx.AsyncClient(timeout=30.0, transport=transport, headers={
                "Accept": "application/json", **credential.headers()}) as http:
            resp = await http.post(settings.github_api_url.rstrip("/") + "/graphql", json=body)
    except httpx.TransportError as exc:
        raise Offline(f"GitHub is not reachable ({exc.__class__.__name__})") from exc
    if resp.status_code >= 500:
        raise Offline(f"GitHub answered HTTP {resp.status_code}")
    if resp.status_code != 200:
        raise RuntimeError(f"GitHub GraphQL answered HTTP {resp.status_code}")
    data = resp.json()
    if data.get("errors"):
        raise RuntimeError(f"GitHub GraphQL error: {str(data['errors'][0].get('message'))[:200]}")
    viewer = data["data"]["viewer"]
    if str(viewer["login"]).lower() != settings.github_owner.lower():
        raise RuntimeError(f"the GitHub token belongs to {viewer['login']}, "
                           f"not {settings.github_owner}")
    found = viewer["contributionsCollection"]
    return Counts(str(viewer["login"]), int(found["totalCommitContributions"]),
                  int(found["totalPullRequestContributions"]))


# ---------------------------------------------------------------------------- the record
def _read(db: Database, day: date) -> dict[str, Any] | None:
    with db.session() as s:
        row = s.get(SystemState, KEY + day.isoformat())
        return json.loads(row.value) if row is not None else None


def _write(db: Database, day: date, record: dict[str, Any], *, action: str | None) -> None:
    value = json.dumps(record, sort_keys=True)
    with db.session() as s:
        row = s.get(SystemState, KEY + day.isoformat())
        if row is None:
            s.add(SystemState(key=KEY + day.isoformat(), value=value))
        else:
            row.value = value
        if action is not None:
            audit.append(s, ACTOR, action, None, {k: record.get(k) for k in (
                "day", "state", "commits", "pull_requests", "by_nexus", "reason")})


def history(db: Database, limit: int = 30) -> list[dict[str, Any]]:
    """The newest days first."""
    with db.session() as s:
        rows = s.scalars(select(SystemState.value).where(SystemState.key.like(f"{KEY}%"))
                         .order_by(SystemState.key.desc()).limit(limit)).all()
    return [json.loads(v) for v in rows]


def day_bounds(day: date) -> tuple[datetime, datetime]:
    start = datetime.combine(day, time(0, 0), tzinfo=IST)
    return start, start + timedelta(days=1)


def _nexus_delivered(db: Database, start: datetime, end: datetime) -> bool:
    """Did NEXUS open or merge a pull request in this period?"""
    with db.session() as s:
        return s.scalars(select(RepairJob.id).where(
            RepairJob.pr_url.is_not(None), RepairJob.status.in_(("pr_opened", "merged")),
            RepairJob.updated_at >= start.astimezone(UTC),
            RepairJob.updated_at < end.astimezone(UTC))).first() is not None


def what_holds_it_back(settings: Settings, db: Database) -> str | None:
    """Why NEXUS cannot make today's contribution itself, in the owner's words; None if it can."""
    from nexus.core.policy import AutonomyPolicy

    if settings.stop_file.exists():
        return "the emergency stop is on, so NEXUS makes no changes"
    policies = AutonomyPolicy(settings, db).effective_all()
    if any(p.permission("open_pr") == "allow" for p in policies):
        return None
    if any(p.permission("open_pr") == "approval" or p.permission("branch_push") == "allow"
           for p in policies):
        return ("NEXUS may push branches but not open pull requests on its own; GitHub counts "
                "the work once you open or approve the pull request")
    return "no repository allows NEXUS to make changes (Autonomy & approvals)"


# ---------------------------------------------------------------------------- the check
async def check(db: Database, settings: Settings, *, now: datetime | None = None,
                fetch: Fetch | None = None, force: bool = False) -> dict[str, Any]:
    """Check today once its time has come and close earlier open days. Never raises."""
    if not settings.daily_check:
        return {"state": "disabled"}
    now = (now or now_ist()).astimezone(IST)
    ask: Fetch = fetch or (lambda start, end: fetch_counts(settings, start, end))
    try:
        with db.session() as s:
            since = s.get(SystemState, SINCE_KEY)
            if since is None:
                s.add(SystemState(key=SINCE_KEY, value=now.date().isoformat()))
        await _close_open_days(db, settings, now, ask)
        due = datetime.combine(now.date(), parse_clock(settings.cycle_time), tzinfo=IST)
        if now < due and not force:
            return {"state": "not_yet", "day": now.date().isoformat()}
        return await _check_day(db, settings, now.date(), now, ask, force=force)
    except Exception as exc:  # noqa: BLE001 - a health check must never fail because of this
        log.exception("daily contribution check failed")
        return {"state": "error", "reason": redact(str(exc))[:300]}


async def _check_day(db: Database, settings: Settings, day: date, now: datetime, ask: Fetch, *,
                     force: bool = False, closing: bool = False) -> dict[str, Any]:
    old = _read(db, day) or {"day": day.isoformat(), "state": "new", "checks": 0}
    if old["state"] in ("fulfilled", "missed"):
        return old
    last = old.get("checked_at")
    if last and not force and not closing and now - datetime.fromisoformat(last) < CHECK_COOLDOWN:
        return old
    start, end = day_bounds(day)
    record = {**old, "checked_at": now.isoformat(), "checks": int(old["checks"]) + 1}
    try:
        counts = await ask(start, end if closing else now)
    except Offline as exc:
        record.update(state="waiting", reason=f"{exc}; checked again once online")
        _write(db, day, record, action="contribution.waiting"
               if old["state"] != "waiting" else None)
        return record
    record.update(commits=counts.commits, pull_requests=counts.pull_requests)
    if counts.total > 0:
        record.update(state="fulfilled", reason=None, found_at=now.isoformat(),
                      by_nexus=_nexus_delivered(db, start, end))
    elif closing:
        record.update(state="missed", reason=old.get("reason") or
                      "no real work was finished that day")
    else:
        record.update(state="pending", reason=what_holds_it_back(settings, db))
    changed = record["state"] != old["state"]
    _write(db, day, record, action=f"contribution.{record['state']}" if changed else None)
    if changed and record["state"] == "missed":
        notify(db, settings, Event(
            Category.DAILY_CHECK, Severity.WARNING, f"No GitHub contribution on {day:%d %b}",
            f"{day:%a %d %b %Y} ended without a commit or pull request on GitHub: "
            f"{record['reason']}. NEXUS does not backdate commits or make empty ones.",
            source=ACTOR, dedupe_key=f"contribution-missed:{day.isoformat()}",
            dedupe_minutes=60 * 24 * 30))
    return record


async def _close_open_days(db: Database, settings: Settings, now: datetime, ask: Fetch) -> None:
    """Give every finished day of the last week its final answer (the PC may have been off)."""
    with db.session() as s:
        since = s.get(SystemState, SINCE_KEY)
        first = date.fromisoformat(since.value) if since is not None else now.date()
    day = max(first, now.date() - timedelta(days=7))
    while day < now.date():
        record = _read(db, day)
        if record is None or record["state"] not in ("fulfilled", "missed"):
            last = (record or {}).get("checked_at")
            waiting = (record or {}).get("state") == "waiting" and last is not None \
                and now - datetime.fromisoformat(str(last)) < CHECK_COOLDOWN
            if not waiting:
                await _check_day(db, settings, day, now, ask, closing=True)
        day += timedelta(days=1)


def check_sync(db: Database, settings: Settings, *, force: bool = False) -> dict[str, Any]:
    """For the API's health loop thread and the CLI."""
    return asyncio.run(check(db, settings, force=force))
