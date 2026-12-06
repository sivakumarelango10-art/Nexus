"""Kill switch and worker launch for approved actions.

Emergency stop (`nexus stop`) pauses side effects until `nexus resume`. The kill switch goes
further: it engages the stop, drops the global autonomy limit to mode 1 (observe), cancels every
queued job and asks every running job to stop at its next safe point. `resume` clears only the
stop; the autonomy limit stays at observe until a person raises it again, deliberately.
"""

from __future__ import annotations

import subprocess
import sys
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from nexus import audit
from nexus.config import Settings
from nexus.core.policy.autonomy import K_BEFORE_KILL, AutonomyPolicy
from nexus.db.models import Job, SystemState
from nexus.db.session import Database
from nexus.orchestrator.queue import JobQueue


def kill_switch(settings: Settings, db: Database, actor: str, reason: str) -> dict[str, Any]:
    policy = AutonomyPolicy(settings, db)
    before = policy.global_settings()["mode"]
    settings.stop_file.parent.mkdir(parents=True, exist_ok=True)
    settings.stop_file.write_text(f"kill switch {datetime.now(UTC).isoformat()} by {actor}\n",
                                  encoding="utf-8")
    policy.set_global(actor, reason, mode=1)
    queue = JobQueue(db)
    cancelled = queue.cancel_queued()
    with db.session() as s:
        running = list(s.scalars(select(Job.id).where(Job.status == "running")))
        if before > 1:
            row = s.get(SystemState, K_BEFORE_KILL)
            if row is None:
                s.add(SystemState(key=K_BEFORE_KILL, value=str(before)))
            else:
                row.value = str(before)
    for job_id in running:
        queue.request_cancel(job_id)
    result = {"stop": True, "mode": 1, "mode_before": before, "cancelled": cancelled,
              "cancel_requested": running}
    with db.session() as s:
        audit.append(s, actor, "autonomy.kill_switch", None, {**result, "reason": reason[:300]})
    return result


def worker_active(db: Database) -> bool:
    with db.session() as s:
        return s.scalars(select(Job.id).where(Job.status == "running")).first() is not None


def spawn_worker(settings: Settings, db: Database) -> int | None:
    """Start `nexus worker` detached so an approved action runs now rather than at the next
    cycle. Does nothing when a worker is already running jobs: it will claim the new job itself,
    so two workers never compete. Fixed argv; nothing from a request reaches it."""
    if worker_active(db) or settings.stop_file.exists():
        return None
    log_path = settings.log_dir / "worker.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    flags = 0
    if sys.platform == "win32":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    with log_path.open("ab") as out:
        process = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
            [sys.executable, "-m", "nexus.cli", "worker"],
            cwd=settings.project_root, stdin=subprocess.DEVNULL, stdout=out,
            stderr=subprocess.STDOUT, creationflags=flags,
            start_new_session=sys.platform != "win32")
    return process.pid
