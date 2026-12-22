"""`nexus doctor`: one read-only health report of the whole platform.

Every section returns a status (`ok`, `warn`, `fail`), a one-line summary and the numbers it is
based on, read from the database, the filesystem and (optionally) live probes of Docker and
local Ollama. Nothing is changed, retried or repaired here: the report tells the owner what to
do; recovery stays with the commands that already guard it (`nexus worker`, `nexus resume`,
`nexus backup --verify-restore`, the dashboard's recovery flow).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select

from nexus.config import Settings
from nexus.db.models import (
    AgentGoal,
    AgentLock,
    AgentTask,
    Approval,
    CycleRun,
    Job,
    Notification,
    NotificationDelivery,
)
from nexus.db.session import Database

OK, WARN, FAIL = "ok", "warn", "fail"
_RANK = {OK: 0, WARN: 1, FAIL: 2}


@dataclass
class Check:
    name: str
    status: str
    summary: str
    data: dict[str, Any] = field(default_factory=dict)
    hint: str | None = None


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _hours(now: datetime, dt: datetime | None) -> float | None:
    dt = _aware(dt)
    return None if dt is None else round((now - dt).total_seconds() / 3600, 1)


# ------------------------------------------------------------------ sections

def check_database(settings: Settings, db: Database, now: datetime) -> Check:
    from nexus.orchestrator.cycle import integrity_problem

    problem = integrity_problem(db)
    path = settings.database_url.removeprefix("sqlite:///")
    size = os.path.getsize(path) / 1e6 if os.path.exists(path) else None
    data = {"size_mb": round(size, 1) if size is not None else None}
    if problem:
        return Check("database", FAIL, problem, data,
                     "Restore from data/backups (docs/BACKUP_AND_RECOVERY.md).")
    return Check("database", OK, "SQLite quick_check ok; audit hash chain intact", data)


def check_backups(settings: Settings, now: datetime) -> Check:
    from nexus.db.backup import backup_dir, latest_backup

    latest = latest_backup(settings)
    folder = backup_dir(settings)
    count = len([p for p in folder.iterdir() if p.is_file()]) if folder.exists() else 0
    if latest is None:
        return Check("backups", FAIL, "no backup found", {"count": 0},
                     "Run `uv run nexus backup --verify-restore`.")
    age = (now - datetime.fromtimestamp(latest.stat().st_mtime, UTC)).total_seconds() / 3600
    data = {"latest": latest.name, "age_hours": round(age, 1), "count": count,
            "size_mb": round(latest.stat().st_size / 1e6, 2)}
    if age > 50:
        return Check("backups", WARN, f"latest backup is {age:.0f} h old", data,
                     "The nightly cycle makes one; run `uv run nexus backup` now.")
    return Check("backups", OK, f"latest {latest.name} ({age:.1f} h old), {count} kept", data)


def check_scheduler(settings: Settings, db: Database, now: datetime,
                    task_info: Callable[[], dict[str, Any] | None]) -> Check:
    with db.session() as s:
        last = s.scalars(select(CycleRun).order_by(CycleRun.id.desc()).limit(1)).first()
        last_ok = s.scalars(select(CycleRun).where(CycleRun.status == "succeeded")
                            .order_by(CycleRun.id.desc()).limit(1)).first()
        data: dict[str, Any] = {
            "last_run": None if last is None else {
                "id": last.id, "trigger": last.trigger, "status": last.status,
                "started_hours_ago": _hours(now, last.started_at),
                "jobs": (last.summary or {}).get("jobs"),
                "docker": (last.summary or {}).get("docker")},
            "last_success_hours_ago": _hours(now, last_ok.finished_at) if last_ok else None,
        }
    task = task_info()
    if task is not None:
        data["windows_task"] = task
    status, summary, hint = OK, "", None
    if last is None:
        status, summary = WARN, "no cycle has run yet"
        hint = "Register the task: scripts/windows/register_daily_task.ps1"
    elif last.status in ("failed", "interrupted"):
        status, summary = FAIL, f"last cycle #{last.id} {last.status}: {last.error or ''}"[:200]
        hint = "Notifications → Nightly cycle runs shows the plan to recover it."
    else:
        age = data["last_success_hours_ago"]
        summary = f"last cycle #{last.id} {last.status}"
        jobs = data["last_run"]["jobs"] or {}
        if jobs.get("deferred") or jobs.get("scans_failed"):
            status = WARN
            summary += (f"; {jobs.get('deferred', 0)} job(s) postponed, "
                        f"{jobs.get('scans_failed', 0)} scan(s) failed")
        if age is not None and age > 50:
            status, summary = WARN, summary + f"; no successful cycle for {age:.0f} h"
    code = (task or {}).get("last_result")
    if isinstance(code, int) and code not in (0, 267009, 267011):  # running / never run
        status = max(status, WARN, key=_RANK.__getitem__)
        meaning = {1: "failed or jobs failed", 2: "work postponed (Docker was down)",
                   3: "skipped: another cycle was running"}.get(code, "see Task Scheduler")
        summary += f"; Windows task last result {code} ({meaning})"
    if task is not None and task.get("power_online") is False:
        status = max(status, WARN, key=_RANK.__getitem__)
        summary += "; on battery now (the task starts only on mains power)"
    return Check("scheduler", status, summary, data, hint)


def check_queue(db: Database, now: datetime) -> Check:
    with db.session() as s:
        counts = dict(Counter(s.scalars(select(Job.status))))
        deferred = int(s.scalar(select(func.count()).where(
            Job.status == "queued", Job.error.like("deferred:%"))) or 0)
        stale = int(s.scalar(select(func.count()).where(
            Job.status == "running", Job.lease_expires_at < now)) or 0)
        oldest = s.scalar(select(func.min(Job.created_at)).where(Job.status == "queued"))
    data = {"by_status": counts, "deferred": deferred, "expired_leases": stale,
            "oldest_queued_hours": _hours(now, oldest)}
    queued = counts.get("queued", 0)
    if stale:
        return Check("queue", WARN, f"{stale} running job(s) with an expired lease", data,
                     "The next `uv run nexus worker` re-queues them from their checkpoint.")
    if deferred:
        return Check("queue", WARN, f"{queued} queued, {deferred} postponed (Docker was down)",
                     data, "Start Docker Desktop, then `uv run nexus worker`.")
    return Check("queue", OK, f"{queued} queued, {counts.get('running', 0)} running", data)


def check_docker(settings: Settings, db: Database, probe: bool) -> Check:
    from nexus.execution.depcache import DependencyCache

    cache = DependencyCache(settings, db).stats()
    data: dict[str, Any] = {"dependency_cache": cache}
    if not probe:
        return Check("docker", OK, "not probed (--no-probe)", data)
    from nexus.execution.sandbox import DockerSandbox

    box = DockerSandbox()
    if not box.available():
        return Check("docker", FAIL, "Docker engine not reachable: scans and repair "
                     "verification are postponed", data, "Start Docker Desktop.")
    counters = cache.get("counters", {})
    return Check("docker", OK, f"engine reachable; dependency cache "
                 f"{'on' if cache['enabled'] else 'off'} ({counters.get('hits', 0)} hits, "
                 f"{counters.get('misses', 0)} misses)", data)


def check_ai(settings: Settings, probe: bool) -> Check:
    from nexus.ai.keys import load_slots

    # the same lookup the router uses (.env, then Credential Manager); only counts leave here
    slots = load_slots(settings.env)
    groups = Counter(s.provider for s in slots)
    data: dict[str, Any] = {"cloud_key_slots": dict(groups),
                            "quota_scope": (settings.env.get("NEXUS_AI_QUOTA_SCOPE")
                                            or "provider")}
    if not probe:
        return Check("ai", OK, "not probed (--no-probe)", data)
    import httpx

    base = (settings.env.get("OLLAMA_BASE_URL") or "http://127.0.0.1:11434").rstrip("/")
    try:
        tags = httpx.get(f"{base}/api/tags", timeout=5).json()
        models = sorted(m["name"] for m in tags.get("models", []))
    except (httpx.HTTPError, ValueError) as exc:
        return Check("ai", WARN if slots else FAIL,
                     f"local Ollama not reachable ({exc.__class__.__name__}); private code "
                     "cannot be analysed", data, "Start Ollama (`ollama serve`).")
    data["ollama_models"] = models
    wanted = settings.env.get("OLLAMA_MODEL") or "qwen3:4b"
    if wanted not in models:
        return Check("ai", WARN, f"Ollama is up but {wanted} is not pulled", data,
                     f"`ollama pull {wanted}`")
    return Check("ai", OK, f"Ollama up ({len(models)} models); cloud slots "
                 f"{dict(groups) or 'none'}", data)


def check_fleet(db: Database, now: datetime) -> Check:
    from nexus.intelligence.fleet import fleet_status

    fleet = fleet_status(db, now=now)
    counts = {k: v for k, v in fleet["counts"].items() if v}
    data = {"total": fleet["total"], "counts": counts, "refresh": fleet["refresh"]}
    stale = len(fleet["refresh"])
    if stale:
        listed = ", ".join(f"{n} {name}" for name, n in counts.items())
        return Check("fleet", WARN, f"{fleet['total']} repositories; {stale} not fresh "
                     f"({listed})", data, "`uv run nexus fleet --refresh` then a worker run.")
    return Check("fleet", OK, f"{fleet['total']} repositories, all fresh or empty", data)


def check_agents(db: Database, now: datetime) -> Check:
    with db.session() as s:
        goals = dict(Counter(s.scalars(select(AgentGoal.status))))
        tasks = dict(Counter(s.scalars(select(AgentTask.status))))
        expired = int(s.scalar(select(func.count()).select_from(AgentLock).where(
            AgentLock.expires_at < now)) or 0)
        pending = int(s.scalar(select(func.count()).where(Approval.status == "pending")) or 0)
    data = {"goals": goals, "tasks": tasks, "expired_locks": expired,
            "pending_approvals": pending}
    summary = f"goals {goals or '{}'}; {pending} approval(s) waiting for you"
    if expired:
        return Check("agents", WARN, summary + f"; {expired} expired lock(s)", data,
                     "Expired locks are taken over by the next agent run.")
    return Check("agents", OK, summary, data)


def check_memory(db: Database) -> Check:
    from nexus.memory.service import stats

    data = stats(db)
    if data["not_embedded"]:
        return Check("memory", WARN, f"{data['current']} entries, {data['not_embedded']} "
                     "without embeddings (lexical recall only)", data,
                     "`uv run nexus memory reindex` once Ollama is up.")
    return Check("memory", OK, f"{data['current']} entries, all embedded", data)


def check_notifications(settings: Settings, db: Database, now: datetime) -> Check:
    week = now - timedelta(days=7)
    with db.session() as s:
        unread = int(s.scalar(select(func.count()).where(
            Notification.acknowledged_at.is_(None))) or 0)
        failed = int(s.scalar(select(func.count()).where(
            NotificationDelivery.status == "failed",
            NotificationDelivery.next_attempt_at >= week)) or 0)
    channels = {"dashboard": True, "desktop": settings.notify_desktop,
                "email": bool(settings.notify_email_to and settings.smtp_host),
                "telegram": bool(settings.telegram_chat_id)}
    from nexus.notify.channels import validate_channels

    problems = validate_channels(settings)
    data = {"unread": unread, "failed_deliveries_7d": failed, "channels": channels,
            "config_problems": problems}
    if problems:
        return Check("notifications", WARN, problems[0], data,
                     "`uv run nexus notify check` lists every problem; NOTIFICATIONS.md §3.")
    if failed:
        return Check("notifications", WARN, f"{failed} failed deliveries in 7 days", data,
                     "`uv run nexus notify test` checks each channel.")
    on = ", ".join(c for c, enabled in channels.items() if enabled)
    return Check("notifications", OK, f"{unread} unread; channels: {on}", data)


def check_safety(settings: Settings, db: Database) -> Check:
    from nexus.core.policy.autonomy import AutonomyPolicy

    g = AutonomyPolicy(settings, db).global_settings()
    data = {"global_mode": g["mode"], "mode_name": g["mode_name"], "stop": g["stop"],
            "write_allowlist": len(settings.write_allowlist),
            "auto_merge": settings.auto_merge, "cycle_auto_recover": settings.cycle_auto_recover,
            "quota_scope": settings.env.get("NEXUS_AI_QUOTA_SCOPE") or "provider"}
    if g["stop"]:
        return Check("safety", WARN, "emergency stop is ON: no new side effect starts", data,
                     "`uv run nexus resume` when you are ready.")
    return Check("safety", OK, f"global mode {g['mode']} ({g['mode_name']}); "
                 f"{len(settings.write_allowlist)} repositories in the write scope", data)


def check_disk(settings: Settings) -> Check:
    usage = shutil.disk_usage(settings.data_dir if settings.data_dir.exists()
                              else settings.project_root)
    free_gb = usage.free / 1e9
    data = {"free_gb": round(free_gb, 1), "total_gb": round(usage.total / 1e9, 1)}
    if free_gb < 5:
        return Check("disk", FAIL, f"only {free_gb:.1f} GB free", data,
                     "`uv run nexus cache clear`, remove old workspace clones.")
    if free_gb < 15:
        return Check("disk", WARN, f"{free_gb:.1f} GB free", data)
    return Check("disk", OK, f"{free_gb:.0f} GB free", data)


# ------------------------------------------------------------------ Windows task

_TASK_PS = (
    "$i = Get-ScheduledTask -TaskName 'NEXUS AI daily cycle' -ErrorAction Stop | "
    "Get-ScheduledTaskInfo; $t = Get-ScheduledTask -TaskName 'NEXUS AI daily cycle'; "
    "$b = Get-CimInstance -Namespace root/wmi -ClassName BatteryStatus "
    "-ErrorAction SilentlyContinue | Select-Object -First 1; "
    "[pscustomobject]@{last_run=$i.LastRunTime.ToString('o'); last_result=$i.LastTaskResult; "
    "next_run=$i.NextRunTime.ToString('o'); missed=$i.NumberOfMissedRuns; "
    "mains_only=$t.Settings.DisallowStartIfOnBatteries; "
    "power_online=$(if ($b) { [bool]$b.PowerOnline } else { $null })} | ConvertTo-Json -Compress"
)


def windows_task_info() -> dict[str, Any] | None:
    """Read-only: the scheduled task's last/next run and the power state. None elsewhere."""
    if os.name != "nt":
        return None
    try:
        out = subprocess.run(  # noqa: S603 - fixed command, no user input
            [os.path.join(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32",
                          "WindowsPowerShell", "v1.0", "powershell.exe"),
             "-NoProfile", "-NonInteractive", "-Command", _TASK_PS],
            capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0 or not out.stdout.strip():
        return {"registered": False}
    try:
        data = json.loads(out.stdout)
    except ValueError:
        return None
    return {"registered": True, **data}


# ------------------------------------------------------------------ report

def collect(settings: Settings, db: Database, *, probe: bool = True,
            now: datetime | None = None,
            task_info: Callable[[], dict[str, Any] | None] | None = None) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    info = task_info or (windows_task_info if probe else (lambda: None))
    sections: list[tuple[str, Callable[[], Check]]] = [
        ("database", lambda: check_database(settings, db, now)),
        ("backups", lambda: check_backups(settings, now)),
        ("scheduler", lambda: check_scheduler(settings, db, now, info)),
        ("queue", lambda: check_queue(db, now)),
        ("docker", lambda: check_docker(settings, db, probe)),
        ("ai", lambda: check_ai(settings, probe)),
        ("fleet", lambda: check_fleet(db, now)),
        ("agents", lambda: check_agents(db, now)),
        ("memory", lambda: check_memory(db)),
        ("notifications", lambda: check_notifications(settings, db, now)),
        ("safety", lambda: check_safety(settings, db)),
        ("disk", lambda: check_disk(settings)),
    ]
    checks: list[Check] = []
    for name, fn in sections:
        try:
            checks.append(fn())
        except Exception as exc:  # noqa: BLE001 - one broken section must not hide the rest
            checks.append(Check(name, FAIL,
                                f"check itself failed: {exc.__class__.__name__}: {exc}"[:200]))
    overall = max((c.status for c in checks), key=_RANK.__getitem__, default=OK)
    return {"generated_at": now.isoformat(timespec="seconds"), "status": overall,
            "checks": [asdict(c) for c in checks]}


def render(report: dict[str, Any]) -> str:
    mark = {OK: "OK  ", WARN: "WARN", FAIL: "FAIL"}
    lines = [f"NEXUS doctor {report['generated_at']}: {report['status'].upper()}"]
    for c in report["checks"]:
        lines.append(f"  [{mark[c['status']]}] {c['name']:<13} {c['summary']}")
        if c.get("hint") and c["status"] != OK:
            lines.append(f"         {'':<13} → {c['hint']}")
    return "\n".join(lines)
