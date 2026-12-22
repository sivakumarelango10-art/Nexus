"""Start a missed-cycle recovery in its own process (the dashboard's button, the API's health
loop and the scheduled health check).

The recovery runs `nexus health-check --recover`, which re-checks every safeguard itself
(emergency stop, a cycle already running, the catch-up window, one recovery per slot) before it
runs at most one catch-up cycle. The command line is fixed: nothing from the request reaches it.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from nexus.config import Settings
from nexus.db.session import Database

RECOVERY_LOG = "scheduler-recovery.log"


def append_only_fd(path: Path) -> int:
    """Open ``path`` so that every write lands at the end of the file, also from a child
    process that inherits the handle.

    Python's ``open(path, "ab")`` only emulates append inside this process: the handle a child
    inherits writes at the position the file had when it was opened. On 2026-12-09 the
    detached catch-up's output overwrote the health-check wrapper's ``end`` line that was
    appended a moment after the handle was opened (D-15). On Windows the handle is opened with
    FILE_APPEND_DATA only, so the system itself puts each write at the end; elsewhere O_APPEND
    does the same.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32":
        return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel32.CreateFileW
    create.restype = wintypes.HANDLE
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    file_append_data, synchronize = 0x0004, 0x00100000
    share_all = 0x1 | 0x2 | 0x4  # read, write, delete (log rotation may rename it)
    open_always, attribute_normal = 4, 0x80
    handle = create(str(path), file_append_data | synchronize, share_all, None, open_always,
                    attribute_normal, None)
    if handle is None or handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    return msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_APPEND)


def spawn_recovery(settings: Settings) -> int:
    """Start the recovery detached from the API process; returns its pid.

    Its output goes to its own log, never to scheduler.log, which the task wrapper appends its
    ``start``/``end`` lines to while the catch-up runs.
    """
    child_env = dict(os.environ)
    child_env["NEXUS_ROOT"] = str(settings.project_root)
    child_env["NEXUS_DATA_DIR"] = str(settings.data_dir)
    child_env["NEXUS_DATABASE_URL"] = settings.database_url
    child_env["NEXUS_DAILY_COMMIT"] = "true" if settings.daily_commit else "false"
    child_env["NEXUS_SCAN_ALLOWLIST"] = ",".join(settings.scan_allowlist)
    child_env["NEXUS_WRITE_ALLOWLIST"] = ",".join(settings.write_allowlist)
    child_env["NEXUS_BRANCH_PUSH_ENABLED"] = (
        "true" if settings.branch_push_enabled else "false"
    )
    child_env["NEXUS_BRANCH_PUSH_SCOPE"] = settings.branch_push_scope
    child_env["NEXUS_BRANCH_PUSH_ALLOWLIST"] = ",".join(settings.branch_push_allowlist)
    child_env["NEXUS_AUTO_OPEN_PR"] = "true" if settings.auto_open_pr else "false"
    child_env["NEXUS_AUTO_MERGE"] = "true" if settings.auto_merge else "false"
    child_env["NEXUS_SNAPSHOT_PUBLISH"] = "true" if settings.snapshot_publish else "false"
    child_env["NEXUS_FIXTURE_MODE_ENABLED"] = (
        "true" if settings.fixture_mode_enabled else "false"
    )
    return spawn_detached([sys.executable, "-m", "nexus.cli", "health-check", "--recover"],
                          cwd=settings.project_root, env=child_env,
                          log_path=settings.log_dir / RECOVERY_LOG)


def spawn_detached(argv: list[str], *, cwd: Path, env: dict[str, str], log_path: Path) -> int:
    """Start a fixed command that outlives this process, output appended to ``log_path``."""
    flag_sets = [0]
    if sys.platform == "win32":
        base = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        # Leave the scheduled task's job object, so the child keeps running after the task
        # ends; without permission to break away, start it normally.
        flag_sets = [base | subprocess.CREATE_BREAKAWAY_FROM_JOB, base]
    last_error: OSError | None = None
    out = append_only_fd(log_path)
    try:
        for flags in flag_sets:
            try:
                process = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
                    argv, cwd=cwd, env=env,
                    stdin=subprocess.DEVNULL, stdout=out,
                    stderr=subprocess.STDOUT, creationflags=flags,
                    start_new_session=sys.platform != "win32")
                return process.pid
            except OSError as exc:  # access denied: the job does not allow breakaway
                last_error = exc
    finally:
        os.close(out)  # the child has its own copy of the handle
    raise last_error or OSError("could not start the process")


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
