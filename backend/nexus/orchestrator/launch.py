"""Start a missed-cycle recovery in its own process (the dashboard's button, the API's health
loop and the scheduled health check).

The recovery runs `nexus health-check --recover`, which re-checks every safeguard itself
(emergency stop, a cycle already running, the catch-up window, one recovery per slot) before it
runs at most one catch-up cycle. The command line is fixed: nothing from the request reaches it.
"""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from nexus.config import Settings
from nexus.db.session import Database


def spawn_recovery(settings: Settings) -> int:
    """Start the recovery detached from the API process; returns its pid."""
    log_path = settings.log_dir / "scheduler.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    flag_sets = [0]
    if sys.platform == "win32":
        base = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        # Leave the scheduled task's job object, so the catch-up keeps running after the
        # health-check task ends; without permission to break away, start it normally.
        flag_sets = [base | subprocess.CREATE_BREAKAWAY_FROM_JOB, base]
    last_error: OSError | None = None
    with log_path.open("ab") as out:
        for flags in flag_sets:
            try:
                process = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
                    [sys.executable, "-m", "nexus.cli", "health-check", "--recover"],
                    cwd=settings.project_root, stdin=subprocess.DEVNULL, stdout=out,
                    stderr=subprocess.STDOUT, creationflags=flags,
                    start_new_session=sys.platform != "win32")
                return process.pid
            except OSError as exc:  # access denied: the job does not allow breakaway
                last_error = exc
    raise last_error or OSError("could not start the recovery process")


REQUEST_KEY = "cycle_recovery_requested_at"


def request_automatic_recovery(db: Database, settings: Settings, plan: dict[str, Any], *,
                               actor: str, cooldown: timedelta = timedelta(minutes=15),
                               launcher: Callable[[Settings], int] | None = None,
                               now: datetime | None = None) -> dict[str, Any]:
    """Start a detached catch-up when ``plan`` (from assess_recovery) has an eligible slot.

    Used by the API's health loop and by the scheduled health check. The detached process is
    not bound by the health-check task's 10-minute limit, and it re-checks every safeguard and
    claims the slot itself, so a request that races another one cannot run a day twice. The
    cooldown only stops repeated launches while a catch-up is starting.
    """
    from sqlalchemy.exc import IntegrityError

    from nexus import audit
    from nexus.db.models import SystemState

    slot = plan.get("recommended_slot")
    if not settings.cycle_auto_recover or slot is None or plan.get("cycle_running"):
        return {"started": False, "slot": slot, "reason": "nothing_to_start"}
    now = now or datetime.now(UTC)
    try:
        with db.session() as s:
            row = s.get(SystemState, REQUEST_KEY)
            if row is not None:
                try:
                    last: datetime | None = datetime.fromisoformat(row.value)
                except ValueError:
                    last = None
                if last is not None and now - last < cooldown:
                    return {"started": False, "slot": slot, "reason": "recently_requested"}
                row.value = now.isoformat()
            else:
                s.add(SystemState(key=REQUEST_KEY, value=now.isoformat()))
            audit.append(s, actor, "cycle.recovery.auto_requested", None, {"slot": slot})
    except IntegrityError:
        return {"started": False, "slot": slot, "reason": "recently_requested"}
    pid = (launcher or spawn_recovery)(settings)
    return {"started": True, "slot": slot, "pid": pid, "reason": None}
