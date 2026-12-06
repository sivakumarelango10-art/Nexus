"""Start a missed-cycle recovery in its own process (used by the API's dashboard action).

The recovery runs `nexus health-check --recover`, which re-checks every safeguard itself
(emergency stop, a cycle already running, the catch-up window, one recovery per slot) before it
runs at most one catch-up cycle. The command line is fixed: nothing from the request reaches it.
"""

from __future__ import annotations

import subprocess
import sys

from nexus.config import Settings


def spawn_recovery(settings: Settings) -> int:
    """Start the recovery detached from the API process; returns its pid."""
    log_path = settings.log_dir / "scheduler.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    flags = 0
    if sys.platform == "win32":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    with log_path.open("ab") as out:
        process = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
            [sys.executable, "-m", "nexus.cli", "health-check", "--recover"],
            cwd=settings.project_root, stdin=subprocess.DEVNULL, stdout=out,
            stderr=subprocess.STDOUT, creationflags=flags,
            start_new_session=sys.platform != "win32")
    return process.pid
