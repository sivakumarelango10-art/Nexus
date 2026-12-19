"""Daily GitHub commit guard (owner request, 2026-12-12).

From ``NEXUS_DAILY_COMMIT_AFTER`` (IST, default 9:00 PM) until midnight, each health check asks
GitHub whether the owner has a commit contribution that IST day. If not, NEXUS commits that
day's NEXUS report as ``logs/YYYY-MM-DD.md`` to its own private repository
(``NEXUS_DAILY_COMMIT_REPO``, created on first use), then sends a detailed report by email and
Telegram. Nothing is backdated: a day that ends with the PC off is reported as missed.

Safety:
- The contribution check is one fixed, read-only GraphQL query (no mutation is ever sent);
  the read-only REST client stays untouched.
- All writes go through ``GitHubWriter``, whose policy only lets this repository take new
  ``logs/YYYY-MM-DD.md`` files on its default branch, and which honours the emergency stop.
- One commit per day at most: an atomic ``system_state`` claim, made before the commit.
- The token never leaves the HTTP headers; logs and reports go through redaction.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections import Counter
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from nexus import audit
from nexus.config import Settings
from nexus.db.models import (
    CycleRun,
    Job,
    Notification,
    RepairJob,
    Repository,
    RepositoryScan,
    ScanFinding,
    SystemState,
)
from nexus.db.session import Database
from nexus.github.auth import GitHubCredential, resolve_write_credential
from nexus.notify.service import Category, Event, Severity, notify
from nexus.timeutil import IST, fmt_clock, fmt_ist, now_ist, parse_clock

log = logging.getLogger(__name__)
ACTOR = "daily-commit"
REPORT_CHANNELS = ("email", "telegram")
CHECK_COOLDOWN = timedelta(minutes=15)
MONITOR_KEY = "daily_commit:monitor_since"
LAST_CHECK_KEY = "daily_commit:last_check"
CONTRIBUTIONS_QUERY = (
    "query($from: DateTime!, $to: DateTime!) { viewer { login "
    "contributionsCollection(from: $from, to: $to) { totalCommitContributions } } }")

WriterFactory = Callable[[GitHubCredential], Any]


# ---------------------------------------------------------------------------- GitHub reads
async def commit_contributions(credential: GitHubCredential, settings: Settings,
                               start: datetime, end: datetime, *,
                               transport: httpx.AsyncBaseTransport | None = None
                               ) -> tuple[str, int]:
    """(login, commit contributions) between two instants, from the GraphQL API."""
    if not credential.authenticated:
        raise RuntimeError("GitHub is not authenticated (run `gh auth login`)")
    url = settings.github_api_url.rstrip("/") + "/graphql"
    body = {"query": CONTRIBUTIONS_QUERY, "variables": {
        "from": start.astimezone(UTC).isoformat(), "to": end.astimezone(UTC).isoformat()}}
    async with httpx.AsyncClient(timeout=30.0, transport=transport,
                                 headers={"Accept": "application/json",
                                          **credential.headers()}) as http:
        resp = await http.post(url, json=body)
    if resp.status_code != 200:
        raise RuntimeError(f"GitHub GraphQL answered HTTP {resp.status_code}")
    data = resp.json()
    if data.get("errors"):
        raise RuntimeError(f"GitHub GraphQL error: {str(data['errors'][0].get('message'))[:200]}")
    viewer = data["data"]["viewer"]
    return str(viewer["login"]), int(viewer["contributionsCollection"]
                                     ["totalCommitContributions"])


def day_bounds(day: date) -> tuple[datetime, datetime]:
    start = datetime.combine(day, time(0, 0), tzinfo=IST)
    return start, start + timedelta(days=1)


# ---------------------------------------------------------------------------- the report
def _in_day(value: datetime | None, start: datetime, end: datetime) -> bool:
    if value is None:
        return False
    value = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return start <= value < end


def build_report(db: Database, settings: Settings, day: date, now: datetime) -> str:
    """That IST day's NEXUS activity as Markdown (the log repository is private)."""
    start, end = day_bounds(day)
    since = start - timedelta(days=1)
    lines = [f"# NEXUS daily log, {day.strftime('%a %d %b %Y')}", "",
             f"Written by NEXUS at {fmt_ist(now)}. All times IST.", ""]
    with db.session() as s:
        cycles = [c for c in s.scalars(select(CycleRun).where(CycleRun.started_at >= since)
                                       .order_by(CycleRun.id)) if _in_day(c.started_at, start, end)]
        jobs = [j for j in s.scalars(select(Job).where(Job.updated_at >= since))
                if _in_day(j.finished_at, start, end)]
        names = {r.id: r.full_name for r in s.scalars(select(Repository))}
        scans = [x for x in s.scalars(select(RepositoryScan).where(
            RepositoryScan.started_at >= since)) if _in_day(x.finished_at, start, end)]
        findings = [f for f in s.scalars(select(ScanFinding).where(
            ScanFinding.first_seen_at >= since)) if _in_day(f.first_seen_at, start, end)]
        repairs = [r for r in s.scalars(select(RepairJob).where(RepairJob.updated_at >= since))
                   if _in_day(r.updated_at, start, end)]
        alerts = [n for n in s.scalars(select(Notification).where(
            Notification.created_at >= since)) if _in_day(n.created_at, start, end)]

        lines += ["## Nightly cycle", ""]
        if not cycles:
            lines.append("No cycle ran this day.")
        for c in cycles:
            jobs_sum = (c.summary or {}).get("jobs", {}) if isinstance(c.summary, dict) else {}
            lines.append(f"- Run #{c.id} ({c.trigger}) for {c.scheduled_slot or '-'}: "
                         f"{c.status}, started {fmt_ist(c.started_at, date=False)}"
                         + (f", {jobs_sum.get('succeeded', 0)} jobs succeeded, "
                            f"{jobs_sum.get('failed', 0)} failed" if jobs_sum else "")
                         + (f". Error: {c.error}" if c.error else ""))
        lines += ["", "## Jobs", ""]
        if jobs:
            for (kind, status), n in sorted(Counter((j.kind, j.status) for j in jobs).items()):
                lines.append(f"- {kind}: {n} {status}")
        else:
            lines.append("No job finished this day.")
        lines += ["", "## Scans", ""]
        if scans:
            for x in sorted(scans, key=lambda x: x.id):
                health = f", health {x.health_score:.0f}" if x.health_score is not None else ""
                lines.append(f"- {names.get(x.repository_id, '?')}: {x.status}{health}")
        else:
            lines.append("No scan finished this day.")
        lines += ["", "## New findings", ""]
        if findings:
            for sev, n in Counter(f.severity for f in findings).most_common():
                lines.append(f"- {sev}: {n}")
        else:
            lines.append("No new finding.")
        lines += ["", "## Repairs", ""]
        if repairs:
            for r in repairs:
                r_name = names.get(r.repository_id, "?")
                sha_note = f", commit {r.head_sha[:12]}" if r.head_sha else ""
                br_note = (
                    f", branch https://github.com/{r_name}/tree/{r.branch}"
                    if r.branch and r.head_sha
                    else ""
                )
                pr = f", PR {r.pr_url}" if r.pr_url else ""
                lines.append(
                    f"- {r_name} ({r.job_kind or 'defect'}): {r.status}{sha_note}{br_note}{pr}"
                )
        else:
            lines.append("No repair changed this day.")
        lines += ["", "## Alerts", ""]
        if alerts:
            for n in alerts:
                lines.append(f"- {n.severity} at {fmt_ist(n.created_at, date=False)}: {n.title}")
        else:
            lines.append("No alert.")
    lines.append("")
    from nexus.ops.contribution_report import sanitize_text

    return sanitize_text("\n".join(lines))


# ---------------------------------------------------------------------------- state helpers
def _get(db: Database, key: str) -> str | None:
    with db.session() as s:
        row = s.get(SystemState, key)
        return row.value if row else None


def _put(db: Database, key: str, value: str) -> None:
    with db.session() as s:
        row = s.get(SystemState, key)
        if row is None:
            s.add(SystemState(key=key, value=value))
        else:
            row.value = value


def _claim(db: Database, key: str, value: str) -> bool:
    try:
        with db.session() as s:
            s.add(SystemState(key=key, value=value))
        return True
    except IntegrityError:
        return False


def _drop(db: Database, key: str) -> None:
    with db.session() as s:
        row = s.get(SystemState, key)
        if row is not None:
            s.delete(row)


def _audit(db: Database, action: str, target: str | None, details: dict[str, Any]) -> None:
    with db.session() as s:
        audit.append(s, ACTOR, action, target, details)


def _report(db: Database, settings: Settings, severity: Severity, title: str, message: str,
            key: str) -> None:
    notify(db, settings, Event(Category.DAILY_COMMIT, severity, title, message,
                               source="daily-commit", dedupe_key=key,
                               always_to=REPORT_CHANNELS))


# ---------------------------------------------------------------------------- the guard
def _default_writer(credential: GitHubCredential, settings: Settings, db: Database) -> Any:
    from nexus.core.policy import WritePolicy
    from nexus.github.writer import GitHubWriter

    return GitHubWriter(credential, WritePolicy(settings, db), db, settings.github_api_url)


async def _commit_day(db: Database, settings: Settings, day: date, now: datetime,
                      credential: GitHubCredential, writer: Any) -> dict[str, Any]:
    if settings.stop_file.exists():
        raise RuntimeError("emergency stop is active")
    full_name = settings.daily_commit_full_name
    async with writer:
        repo = await writer.repository(full_name)
        created = repo is None
        if created:
            repo = await writer.create_private_repository(
                settings.daily_commit_repo,
                "NEXUS daily log: one report per day, committed when there was no other commit.")
        if repo.get("private") is not True:
            raise RuntimeError(
                f"{full_name} must be private before committing daily log; refusing public write"
            )
        owner = str((repo.get("owner") or {}).get("login") or settings.github_owner)
        if owner.lower() != settings.github_owner.lower():
            raise RuntimeError(f"{full_name} owner {owner!r} does not match configured owner")
        branch = str(repo.get("default_branch") or "main")
        head = await writer.ref_sha(full_name, branch)
        if head is None:
            raise RuntimeError(f"{full_name} has no {branch} branch yet")
        path = f"logs/{day.isoformat()}.md"
        content = build_report(db, settings, day, now)
        result = await writer.commit_files(
            full_name, branch, branch, head, {path: content},
            f"NEXUS daily log {day.isoformat()}")
    url = f"https://github.com/{full_name}/blob/{branch}/{path}"
    return {"repository": full_name, "created": created, "branch": branch, "path": path,
            "sha": result.sha, "url": url, "bytes": len(content.encode("utf-8")),
            "report": content}


async def check_daily_commit(db: Database, settings: Settings, *,
                             now: datetime | None = None,
                             credential: GitHubCredential | None = None,
                             transport: httpx.AsyncBaseTransport | None = None,
                             writer_factory: Callable[..., Any] | None = None,
                             force: bool = False, test: bool = False) -> dict[str, Any]:
    """One pass of the guard. Never raises; returns what it did.

    ``test`` (the owner's `nexus daily-commit --test`) commits today even if there are commits
    or it is before the window, and says so in the report; still one commit per day."""
    try:
        return await _check(db, settings, now=now, credential=credential, transport=transport,
                            writer_factory=writer_factory, force=force or test, test=test)
    except Exception as exc:  # noqa: BLE001 - a health check must never fail because of this
        log.exception("daily commit check failed")
        return {"action": "error", "error": str(exc)[:300]}


async def _check(db: Database, settings: Settings, *, now: datetime | None,
                 credential: GitHubCredential | None,
                 transport: httpx.AsyncBaseTransport | None,
                 writer_factory: Callable[..., Any] | None, force: bool,
                 test: bool = False) -> dict[str, Any]:
    if not settings.daily_commit:
        return {"action": "disabled"}
    now = (now or now_ist()).astimezone(IST)
    today = now.date()
    after = parse_clock(settings.daily_commit_after)
    if _get(db, MONITOR_KEY) is None:
        _put(db, MONITOR_KEY, now.isoformat())
    if settings.stop_file.exists():
        return {"action": "stopped", "reason": "emergency stop is on"}
    if not force:
        last = _get(db, LAST_CHECK_KEY)
        if last and now - datetime.fromisoformat(last) < CHECK_COOLDOWN:
            return {"action": "recently_checked"}
    credential = credential or resolve_write_credential(settings.github_auth_mode, os.environ)
    _put(db, LAST_CHECK_KEY, now.isoformat())
    outcome: dict[str, Any] = {"day": today.isoformat(), "after": fmt_clock(after)}
    missed = await _report_missed_yesterday(db, settings, today, now, credential, transport)
    if missed:
        outcome["yesterday"] = missed

    if now.time() < after and not test:
        return {**outcome, "action": "not_yet"}
    done_key = f"daily_commit:{today.isoformat()}"
    ok_key = f"daily_commit:ok:{today.isoformat()}"
    if _get(db, done_key) is not None:
        return {**outcome, "action": "already_committed"}
    if _get(db, ok_key) is not None and not test:
        return {**outcome, "action": "has_commits"}
    start, _end = day_bounds(today)
    login, commits = await commit_contributions(credential, settings, start, now,
                                                transport=transport)
    outcome["login"] = login
    if commits > 0 and not test:
        _put(db, ok_key, str(commits))
        return {**outcome, "action": "has_commits", "commits": commits}
    if not _claim(db, done_key, "started"):
        return {**outcome, "action": "already_committed"}
    factory = writer_factory or (lambda cred: _default_writer(cred, settings, db))
    try:
        made = await _commit_day(db, settings, today, now, credential, factory(credential))
    except Exception as exc:
        _drop(db, done_key)  # the next check may try again before midnight
        reason = str(exc)[:300]
        _audit(db, "daily_commit.failed", settings.daily_commit_full_name,
               {"day": today.isoformat(), "error": reason})
        _report(db, settings, Severity.ERROR, f"Daily GitHub commit failed ({today:%d %b})",
                f"At {fmt_ist(now)} you had no GitHub commit today, and NEXUS could not make "
                f"one: {reason}. The next check (hourly while the PC is on) tries again until "
                "midnight.", f"daily_commit:failed:{today.isoformat()}")
        return {**outcome, "action": "failed", "error": reason}
    _put(db, done_key, made["sha"])
    _audit(db, "daily_commit.made", made["repository"],
           {"day": today.isoformat(), "sha": made["sha"], "path": made["path"],
            "created_repository": made["created"]})
    title = (f"Daily commit test succeeded ({today:%d %b})" if test
             else f"NEXUS made today's GitHub commit ({today:%d %b})")
    _report(db, settings, Severity.SUCCESS, title,
            _success_message(made, login, now, after, test_commits=commits if test else None),
            f"daily_commit:{today.isoformat()}")
    report = {k: v for k, v in made.items() if k != "report"}
    return {**outcome, "action": "committed", **report}


def _success_message(made: dict[str, Any], login: str, now: datetime, after: time, *,
                     test_commits: int | None = None) -> str:
    created = (f"Created the private repository {made['repository']} (it did not exist yet). "
               if made["created"] else "")
    first_lines = [ln for ln in made["report"].splitlines()
                   if ln.startswith("- ")][:8]
    return (
        (f"What happened: TEST run you asked for at {fmt_ist(now)}. You already had "
         f"{test_commits} commit(s) today, so normally NEXUS would not commit; this one proves "
         "the path works. " if test_commits is not None else
         f"What happened: at {fmt_ist(now)} GitHub showed no commit by {login} today "
         f"(checked from {fmt_clock(after)} IST). ")
        + f"What NEXUS did:{created}Committed {made['path']} ({made['bytes']} bytes) to "
        f"{made['repository']} on {made['branch']}, commit {made['sha'][:10]}. "
        f"Link: {made['url']} . "
        "What the file contains (today's NEXUS report): " + " | ".join(first_lines)
        + ". Nothing else was changed; no other repository was touched.")


async def _report_missed_yesterday(db: Database, settings: Settings, today: date,
                                   now: datetime, credential: GitHubCredential,
                                   transport: httpx.AsyncBaseTransport | None
                                   ) -> dict[str, Any] | None:
    """Once per day: if yesterday ended with no commit at all (the PC was off or offline all
    evening), say so instead of faking one."""
    yesterday = today - timedelta(days=1)
    key = f"daily_commit:checked:{yesterday.isoformat()}"
    if _get(db, key) is not None or _get(db, f"daily_commit:{yesterday.isoformat()}") \
            or _get(db, f"daily_commit:ok:{yesterday.isoformat()}"):
        return None
    since = _get(db, MONITOR_KEY)
    y_start, y_end = day_bounds(yesterday)
    after = parse_clock(settings.daily_commit_after)
    if since is None or datetime.fromisoformat(since) > \
            datetime.combine(yesterday, after, tzinfo=IST):
        _put(db, key, "not_monitored")
        return None
    _login, commits = await commit_contributions(credential, settings, y_start, y_end,
                                                 transport=transport)
    _put(db, key, str(commits))
    if commits > 0:
        return {"day": yesterday.isoformat(), "commits": commits}
    _audit(db, "daily_commit.missed", settings.daily_commit_full_name,
           {"day": yesterday.isoformat()})
    _report(db, settings, Severity.WARNING, f"No GitHub commit on {yesterday:%d %b}",
            f"{yesterday:%a %d %b %Y} ended with no commit from you, and NEXUS could not add "
            f"one: no check ran between {fmt_clock(after)} IST and midnight (the PC was off, "
            "asleep or offline). NEXUS does not backdate commits, so that day stays empty. "
            f"Seen at {fmt_ist(now)}.", f"daily_commit:missed:{yesterday.isoformat()}")
    return {"day": yesterday.isoformat(), "commits": 0, "reported": True}


def check_daily_commit_sync(db: Database, settings: Settings) -> dict[str, Any]:
    """For the API's health loop thread and the CLI."""
    return asyncio.run(check_daily_commit(db, settings))
