"""Public read-only status snapshot, published to Cloudflare (owner request 2026-12-12).

Cloudflare now runs new Pages projects on Workers, so the site is deployed as a Worker with static
assets (`wrangler deploy --assets`); the address is `https://<project>.<account>.workers.dev`.

The NEXUS dashboard needs this PC (API, database, Docker). This module writes a small static site
(`apps/status-site` plus one `snapshot.json`) that stays reachable when the PC is off, showing
the data as of the last publish.

Privacy is by allowlist: `build_snapshot` copies chosen fields only, never a whole record. In the
default ``summary`` detail it publishes no free text from the database at all (no alert titles,
job errors or targets, finding messages) and names only public repositories; private ones appear
as counts. ``full`` (``NEXUS_SNAPSHOT_DETAIL=full``) adds private repository names, job targets
and alert titles. Secrets never enter it: no settings, tokens, paths or e-mail addresses.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import select

from nexus import __version__, audit
from nexus.config import Settings
from nexus.db.models import CycleRun, Job, Repository, ScanFinding, SystemState
from nexus.db.session import Database
from nexus.redaction import redact
from nexus.timeutil import IST, fmt_clock, fmt_ist, now_ist, parse_clock

log = logging.getLogger(__name__)
SCHEMA = 1
SITE_FILES = ("index.html", "app.js", "styles.css", "_headers")
LAST_PUBLISH_KEY = "snapshot:last_publish"
URL_KEY = "snapshot:url"
COMPATIBILITY_DATE = "2026-12-01"
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_URL = re.compile(r"https://[a-z0-9.-]+\.(?:workers|pages)\.dev\b")
DETAILS = ("summary", "full")


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    value = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()


def _next_run(settings: Settings, now: datetime) -> datetime:
    at = parse_clock(settings.cycle_time)
    local = now.astimezone(IST)
    candidate = local.replace(hour=at.hour, minute=at.minute, second=0, microsecond=0)
    return candidate if candidate > local else candidate + timedelta(days=1)


def _status(stop: bool, alerts: dict[str, Any], missed: int) -> dict[str, str]:
    by = alerts.get("by_severity") or {}
    bad = int(by.get("CRITICAL", 0)) + int(by.get("ERROR", 0))
    warn = int(by.get("WARNING", 0))
    if stop:
        return {"tone": "bad", "sentence": "Emergency stop is on: NEXUS is paused"}
    if bad:
        return {"tone": "bad", "sentence": f"{bad} alert{'s' if bad != 1 else ''} need attention"}
    if missed:
        return {"tone": "warn", "sentence": "A nightly cycle still needs catching up"}
    if warn:
        return {"tone": "warn", "sentence": f"{warn} warning{'s' if warn != 1 else ''} to review"}
    return {"tone": "good", "sentence": "All systems normal"}


def _daily_commit(settings: Settings, db: Database, now: datetime) -> dict[str, Any]:
    today = now.astimezone(IST).date().isoformat()
    with db.session() as s:
        made = s.get(SystemState, f"daily_commit:{today}")
        ok = s.get(SystemState, f"daily_commit:ok:{today}")
    state = "committed_by_nexus" if made else "has_commits" if ok else "pending"
    return {"enabled": settings.daily_commit,
            "after": fmt_clock(parse_clock(settings.daily_commit_after)), "today": state}


def build_snapshot(settings: Settings, db: Database, *, detail: str = "summary",
                   now: datetime | None = None) -> dict[str, Any]:
    """The published data. Only allowlisted fields; see the module docstring."""
    from nexus.api.app import build_state
    from nexus.ops.diagnostics import collect
    from nexus.orchestrator.cycle import assess_recovery

    if detail not in DETAILS:
        raise ValueError(f"detail must be one of {DETAILS}")
    full = detail == "full"
    now = now or now_ist()
    state = build_state(settings, db)
    plan = assess_recovery(db, settings, now=now.astimezone(UTC))
    with db.session() as s:
        repos = list(s.scalars(select(Repository).where(Repository.access_status == "accessible")
                                .order_by(Repository.full_name)))
        public_names = {r.full_name for r in repos if not r.is_private}
        runs = list(s.scalars(select(CycleRun).order_by(CycleRun.id.desc()).limit(10)))
        day_ago = now.astimezone(UTC) - timedelta(days=1)
        recent_jobs = list(s.scalars(select(Job).order_by(Job.id.desc()).limit(12)))
        jobs_24h = Counter(j.status for j in s.scalars(
            select(Job).where(Job.updated_at >= day_ago)))
        open_findings = Counter(f.severity for f in s.scalars(
            select(ScanFinding).where(ScanFinding.status == "open")))

        def shown(r: Repository) -> bool:
            return full or not r.is_private

        repositories = [{
            "name": r.name, "full_name": r.full_name, "url": r.html_url, "private": r.is_private,
            "language": r.primary_language, "category": r.category,
            "health": r.health_score, "last_scanned_at": _iso(r.last_scanned_at),
            "last_commit_at": _iso(r.last_commit_at),
        } for r in repos if shown(r)]
        cycle_runs = []
        for c in runs:
            jobs = (c.summary or {}).get("jobs", {}) if isinstance(c.summary, dict) else {}
            cycle_runs.append({
                "id": c.id, "trigger": c.trigger, "slot": c.scheduled_slot, "status": c.status,
                "started_at": _iso(c.started_at), "finished_at": _iso(c.finished_at),
                "jobs_succeeded": int(jobs.get("succeeded", 0) or 0),
                "jobs_failed": int(jobs.get("failed", 0) or 0)})
        jobs_list = []
        for j in recent_jobs:
            target = j.target if (full or j.target in public_names) else None
            jobs_list.append({"kind": j.kind, "status": j.status, "target": target,
                              "updated_at": _iso(j.updated_at)})

    alerts: dict[str, Any] = {"unread": int(state["notifications"].get("unread", 0)),
                              "by_severity": dict(state["notifications"].get("by_severity") or {})}
    if full:
        from nexus.db.models import Notification

        with db.session() as s:
            alerts["recent"] = [{"severity": n.severity, "title": redact(n.title)[:160],
                                 "at": _iso(n.created_at)}
                                for n in s.scalars(select(Notification).where(
                                    Notification.acknowledged_at.is_(None))
                                    .order_by(Notification.id.desc()).limit(10))]
    platform = [{"name": c["name"], "status": c["status"],
                 **({"summary": redact(str(c.get("summary") or ""))[:160]} if full else {})}
                for c in collect(settings, db, probe=False).get("checks", [])]
    missed = [{"date": m["slot_date"], "kind": m.get("kind", "missed"),
               "attempts": m.get("attempts", 0), "waiting": bool(m.get("waiting"))}
              for m in plan.get("missed_slots", [])]
    scored = [r.health_score for r in repos if r.health_score is not None]
    return {
        "schema": SCHEMA, "detail": detail, "version": __version__,
        "generated_at": _iso(now), "generated_ist": fmt_ist(now),
        "status": _status(bool(state.get("stop")), alerts, len(missed)),
        "emergency_stop": bool(state.get("stop")),
        "agent": {"state": state["agent"]["state"]},
        "cycle": {"time": fmt_clock(parse_clock(settings.cycle_time)),
                  "next_run": _iso(_next_run(settings, now)),
                  "auto_recover": settings.cycle_auto_recover,
                  "recent": cycle_runs, "needs_catch_up": missed},
        "daily_commit": _daily_commit(settings, db, now),
        "fleet": {"repositories": len(repos), "public": len(public_names),
                  "private": len(repos) - len(public_names), "scanned": len(scored),
                  "average_health": round(sum(scored) / len(scored), 1) if scored else None,
                  "by_category": dict(Counter(r.category for r in repos).most_common())},
        "repositories": repositories,
        "findings": {"open_by_severity": dict(open_findings.most_common())},
        "jobs": {"last_24h": dict(jobs_24h), "running": int(state["queue"].get("running", 0)),
                 "queued": int(state["queue"].get("queued", 0)), "recent": jobs_list},
        "alerts": alerts,
        "autonomy": {"mode": state["autonomy"]["mode"],
                     "mode_name": state["autonomy"]["mode_name"],
                     "pending_approvals": state["autonomy"]["pending_approvals"]},
        "platform": platform,
    }


# ---------------------------------------------------------------------------- site + publish
def site_source(settings: Settings) -> Path:
    return settings.project_root / "apps" / "status-site"


def site_output(settings: Settings) -> Path:
    return settings.data_dir / "status-site"


def export_site(settings: Settings, db: Database, *, detail: str | None = None,
                now: datetime | None = None) -> Path:
    """Write the static site (pages + snapshot.json) to data/status-site and return it."""
    detail = detail or settings.snapshot_detail
    src, out = site_source(settings), site_output(settings)
    out.mkdir(parents=True, exist_ok=True)
    for name in SITE_FILES:
        shutil.copyfile(src / name, out / name)
    data = build_snapshot(settings, db, detail=detail, now=now)
    tmp = out / "snapshot.json.tmp"
    tmp.write_text(json.dumps(data, separators=(",", ":"), default=str), encoding="utf-8")
    tmp.replace(out / "snapshot.json")
    return out


@dataclass
class PublishResult:
    action: str
    detail: str | None = None
    url: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in self.__dict__.items() if v is not None}


Runner = Callable[..., subprocess.CompletedProcess[str]]
_run: Runner = subprocess.run  # tests replace this; see conftest


def _wrangler(settings: Settings) -> list[str]:
    js = site_source(settings) / "node_modules" / "wrangler" / "bin" / "wrangler.js"
    if not js.exists():
        raise FileNotFoundError("wrangler is not installed: run `npm ci` in apps/status-site")
    node = shutil.which("node") or "node"
    return [node, str(js)]


def publish(settings: Settings, db: Database, *, force: bool = False,
            now: datetime | None = None, runner: Runner | None = None) -> PublishResult:
    """Export and deploy to Cloudflare Pages, at most every NEXUS_SNAPSHOT_EVERY_MINUTES.
    Never raises."""
    if settings.stop_file.exists():
        return PublishResult("stopped")
    if not settings.snapshot_publish or not settings.snapshot_project:
        return PublishResult("disabled")
    now = now or now_ist()
    try:
        with db.session() as s:
            row = s.get(SystemState, LAST_PUBLISH_KEY)
            last = datetime.fromisoformat(row.value) if row else None
        # 5 minutes of slack: the hourly task never fires at exactly the same second
        gap = timedelta(minutes=settings.snapshot_every_minutes - 5)
        if not force and last and now - last < gap:
            return PublishResult("recently_published")
        out = export_site(settings, db, now=now)
        cmd = [*_wrangler(settings), "deploy", "--assets", str(out),
               "--name", settings.snapshot_project,
               "--compatibility-date", COMPATIBILITY_DATE]
        from nexus.github.auth import strip_github_credential_env

        env = strip_github_credential_env(
            {k: v for k, v in os.environ.items() if not k.startswith("NEXUS_")}
        )
        env.update(WRANGLER_SEND_METRICS="false", WRANGLER_HIDE_BANNER="true",
                   NO_COLOR="1", FORCE_COLOR="0")
        run = runner or _run
        proc = run(cmd, cwd=str(site_source(settings)), env=env, capture_output=True,
                   text=True, timeout=240, encoding="utf-8", errors="replace")
        output = _ANSI.sub("", redact((proc.stdout or "") + (proc.stderr or "")))
        if proc.returncode != 0:
            reason = _first_error(output)
            _record(db, "snapshot.publish_failed", {"reason": reason})
            return PublishResult("failed", reason)
        found = _URL.search(output)
        with db.session() as s:
            previous = s.get(SystemState, URL_KEY)
            url = found.group(0) if found else (previous.value if previous else None)
            for key, value in ((LAST_PUBLISH_KEY, now.isoformat()), (URL_KEY, url)):
                if value is None:
                    continue
                row = s.get(SystemState, key)
                if row is None:
                    s.add(SystemState(key=key, value=value))
                else:
                    row.value = value
        _record(db, "snapshot.published", {"url": url, "detail": settings.snapshot_detail})
        return PublishResult("published", settings.snapshot_detail, url)
    except subprocess.TimeoutExpired:
        _record(db, "snapshot.publish_failed", {"reason": "wrangler timed out"})
        return PublishResult("failed", "wrangler timed out after 240 s")
    except Exception as exc:  # noqa: BLE001 - publishing must never break a health check
        log.exception("snapshot publish failed")
        return PublishResult("failed", redact(str(exc))[:300])


def _first_error(output: str) -> str:
    for line in output.splitlines():
        text = line.strip()
        if text and ("ERROR" in text.upper() or "not logged in" in text.lower()):
            return text[:300]
    tail = [ln.strip() for ln in output.splitlines() if ln.strip()]
    return (tail[-1] if tail else "wrangler failed")[:300]


def _record(db: Database, action: str, details: dict[str, Any]) -> None:
    try:
        with db.session() as s:
            audit.append(s, "snapshot", action, None, details)
    except Exception:  # noqa: BLE001
        log.exception("could not audit %s", action)
