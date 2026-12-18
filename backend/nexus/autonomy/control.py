"""Kill switch and worker launch for approved actions.

Emergency stop (`nexus stop`) pauses side effects until `nexus resume`. The kill switch goes
further: it engages the stop, drops the global autonomy limit to mode 1 (observe), cancels every
queued job and asks every running job to stop at its next safe point. `resume` clears only the
stop; the autonomy limit stays at observe until a person raises it again, deliberately.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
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


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def worker_lock_path(settings: Settings) -> Path:
    return settings.data_dir / "worker.lock"


def acquire_worker_lock(settings: Settings) -> bool:
    """Acquire an exclusive non-blocking worker lock file for `settings.data_dir`."""
    lock = worker_lock_path(settings)
    lock.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"pid": os.getpid(), "started_at": datetime.now(UTC).isoformat()})
    for _ in range(2):
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            try:
                info = json.loads(lock.read_text(encoding="utf-8"))
                holder = int(info.get("pid", 0))
            except (OSError, ValueError, TypeError):
                holder = 0
            if holder and holder != os.getpid() and _pid_alive(holder):
                return False
            with contextlib.suppress(OSError):
                lock.unlink(missing_ok=True)
            continue
        try:
            os.write(fd, payload.encode("utf-8"))
        finally:
            os.close(fd)
        return True
    return False


def release_worker_lock(settings: Settings) -> None:
    lock = worker_lock_path(settings)
    try:
        info = json.loads(lock.read_text(encoding="utf-8"))
        if int(info.get("pid", 0)) == os.getpid():
            lock.unlink(missing_ok=True)
    except (OSError, ValueError, TypeError):
        pass


def worker_active(db: Database, settings: Settings | None = None) -> bool:
    if settings is not None:
        lock = worker_lock_path(settings)
        if lock.exists():
            try:
                info = json.loads(lock.read_text(encoding="utf-8"))
                if _pid_alive(int(info.get("pid", 0))):
                    return True
            except (OSError, ValueError, TypeError):
                pass
    with db.session() as s:
        return s.scalars(select(Job.id).where(Job.status == "running")).first() is not None


def spawn_worker(settings: Settings, db: Database) -> int | None:
    """Start `nexus worker` detached so an approved action runs now rather than at the next
    cycle. Does nothing when a worker is already active: it will claim the new job itself,
    so two workers never compete. Fixed argv; nothing from a request reaches it."""
    if worker_active(db, settings) or settings.stop_file.exists():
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
