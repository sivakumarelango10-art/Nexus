"""Keep the API and dashboard running (2026-12-12).

The owner found the dashboard down (Tailscale answered 502): the process had been started from a
session that later ended, and nothing restarts it before the next sign-in. The health check
(sign-in, hourly, on wake) now probes both and, if either is down, starts
`scripts/windows/start_nexus.ps1 -NoBrowser` in its own process. That script is idempotent: it
starts only what is missing and never stops anything.
"""

from __future__ import annotations

import logging
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from nexus import audit
from nexus.config import Settings
from nexus.db.models import SystemState
from nexus.db.session import Database
from nexus.timeutil import now_ist

log = logging.getLogger(__name__)
REQUEST_KEY = "services:restart_requested_at"
COOLDOWN = timedelta(minutes=10)
API_URL = "http://127.0.0.1:8765/api/health"
DASHBOARD_URL = "http://127.0.0.1:3000/"


def is_up(url: str, timeout_s: float = 5.0) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout_s) as resp:  # noqa: S310 - fixed loopback URLs
            return 200 <= resp.status < 400
    except (urllib.error.URLError, OSError, ValueError):
        return False


def spawn_start_script(settings: Settings) -> int:
    """Run start_nexus.ps1 outside the calling task's job, so what it starts keeps running."""
    script = settings.project_root / "scripts" / "windows" / "start_nexus.ps1"
    cmd = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
           "-WindowStyle", "Hidden", "-File", str(script), "-Root", str(settings.project_root),
           "-NoBrowser", "-TimeoutSeconds", "120"]
    base = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW  # type: ignore[attr-defined]
    last: OSError | None = None
    for flags in (base | subprocess.CREATE_BREAKAWAY_FROM_JOB, base):  # type: ignore[attr-defined]
        try:
            proc = subprocess.Popen(cmd, cwd=str(settings.project_root),  # noqa: S603 - fixed argv
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, creationflags=flags)
            return proc.pid
        except OSError as exc:  # the job does not allow breakaway
            last = exc
    raise last or OSError("could not start start_nexus.ps1")


def ensure_services(settings: Settings, db: Database, *, now: datetime | None = None,
                    probe: Callable[[str], bool] = is_up,
                    launcher: Callable[[Settings], int] | None = None) -> dict[str, Any]:
    """Probe the API and dashboard; start the missing ones (at most every 10 minutes).
    Never raises."""
    try:
        api, dashboard = probe(API_URL), probe(DASHBOARD_URL)
        out: dict[str, Any] = {"api": api, "dashboard": dashboard}
        if api and dashboard:
            return {**out, "action": "none"}
        if sys.platform != "win32" and launcher is None:
            return {**out, "action": "unsupported_platform"}
        now = now or now_ist()
        with db.session() as s:
            row = s.get(SystemState, REQUEST_KEY)
            if row is not None and now - datetime.fromisoformat(row.value) < COOLDOWN:
                return {**out, "action": "recently_requested"}
            if row is None:
                s.add(SystemState(key=REQUEST_KEY, value=now.isoformat()))
            else:
                row.value = now.isoformat()
        pid = (launcher or spawn_start_script)(settings)
        down = [name for name, ok in (("api", api), ("dashboard", dashboard)) if not ok]
        with db.session() as s:
            audit.append(s, "health-check", "services.restart_requested", None,
                         {"down": down, "pid": pid})
        log.warning("restarting NEXUS services that were down: %s", ", ".join(down))
        return {**out, "action": "started", "down": down, "pid": pid}
    except Exception as exc:  # noqa: BLE001 - a health check must never fail because of this
        log.exception("service check failed")
        return {"action": "error", "error": str(exc)[:300]}
