"""Replace the running NEXUS with a tested version, and put the old one back if anything fails.

This file is copied out of the installation and run on its own by the base Python interpreter
(``python -I switch.py plan.json``), because the installation's own environment is one of the
things it replaces. It therefore uses the standard library only and never imports ``nexus``.

What it changes, in order: the services are stopped, the database is copied, the installed
packages and the dashboard build are set aside, the code moves forward, packages and dashboard
are installed, the services start and must answer. Until the last check passes, everything
needed to go back is on disk, and going back needs no network.

``result.json`` next to the plan is a journal, rewritten at every step. If the PC loses power
half-way, ``start_nexus.ps1`` finds the marker file and runs ``switch.py --recover plan.json``,
which goes back to the old version.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class SwitchError(RuntimeError):
    pass


def now() -> str:
    return datetime.now(UTC).isoformat()


def git(cwd: Path, *args: str, timeout_s: float = 300) -> str:
    """Git without hooks, prompts or credentials: everything here is local."""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    done = subprocess.run(  # noqa: S603 - fixed program, no shell
        ["git", "-c", f"core.hooksPath={os.devnull}", *args],  # noqa: S607 - git from PATH
        cwd=cwd, env=env, capture_output=True, timeout=timeout_s, creationflags=NO_WINDOW,
        check=False)
    if done.returncode != 0:
        said = (done.stderr or done.stdout).decode("utf-8", "replace").strip()
        raise SwitchError(f"git {args[0]} failed: {said[:400]}")
    return done.stdout.decode("utf-8", "replace").strip()


def tree_digest(repo: Path, sha: str) -> str:
    """SHA-256 over every file of one commit, independent of this PC's line-ending settings."""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    done = subprocess.run(  # noqa: S603 - fixed program, no shell
        ["git", "-c", "core.autocrlf=false", "-c", "core.eol=lf",  # noqa: S607
         "archive", "--format=tar", sha],
        cwd=repo, env=env, capture_output=True, timeout=300, creationflags=NO_WINDOW,
        check=False)
    if done.returncode != 0:
        raise SwitchError(f"git archive failed: {done.stderr.decode('utf-8', 'replace')[:300]}")
    return hashlib.sha256(done.stdout).hexdigest()


def answers(url: str, timeout_s: float = 5.0) -> bool:
    try:
        # Windows takes 2 s to report that nothing listens; a listening program connects at once.
        parts = urllib.parse.urlsplit(url)
        socket.create_connection((parts.hostname or "", parts.port or 80), timeout=0.5).close()
        with urllib.request.urlopen(url, timeout=timeout_s) as r:  # noqa: S310 - loopback only
            return 200 <= r.status < 400
    except (urllib.error.URLError, OSError, ValueError):
        return False


def _windows_process(pid: int) -> tuple[bool, int | None]:
    """(is it running, when it started as Windows counts time)."""
    if sys.platform != "win32":
        return False, None
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE,
                                         *[ctypes.POINTER(wintypes.FILETIME)] * 4]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.OpenProcess(0x1000, False, pid)  # query limited information
    if not handle:
        return False, None
    try:
        code = wintypes.DWORD()
        running = bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and (
            code.value == 259)  # STILL_ACTIVE
        times = [wintypes.FILETIME() for _ in range(4)]
        if not kernel32.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
            return running, None
        return running, times[0].dwHighDateTime << 32 | times[0].dwLowDateTime
    finally:
        kernel32.CloseHandle(handle)


def pid_started(pid: int) -> int | None:
    """When a process started. With its number this names one process for good: Windows gives the
    number of an ended process to a new one, above all after a restart. None where unknown."""
    return _windows_process(pid)[1] if sys.platform == "win32" else None


def pid_running(pid: int, started: int | None = None) -> bool:
    """Is this process running, and is it still the one that started at ``started``?"""
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True
    running, seen = _windows_process(pid)
    return running and (started is None or seen == started)


def write_whole(path: Path, data: dict[str, Any]) -> None:
    """Write a file that is complete or absent, also when the power fails while it is written.
    A half-written marker or journal would keep NEXUS from starting."""
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as out:
        out.write(json.dumps(data, indent=2))
        out.flush()
        os.fsync(out.fileno())
    os.replace(tmp, path)


def remove_tree(path: Path) -> None:
    """Delete a folder this update created; read-only files (git objects) included."""
    def writable(func: Callable[..., Any], name: str, _exc: BaseException) -> None:
        with contextlib.suppress(OSError):
            os.chmod(name, stat.S_IWRITE)
            func(name)

    if path.exists():
        shutil.rmtree(path, onexc=writable)


def copy_sqlite(source: Path, target: Path) -> None:
    """A consistent, checked copy; replaces what ``target`` holds."""
    src, dst = sqlite3.connect(source), sqlite3.connect(target, timeout=30)
    try:
        src.backup(dst)
        result = dst.execute("PRAGMA integrity_check").fetchone()
    finally:
        dst.close()
        src.close()
    if not result or result[0] != "ok":
        raise SwitchError(f"the database copy failed its check: {result}")


class Switch:
    def __init__(self, plan_path: Path) -> None:
        self.plan: dict[str, Any] = json.loads(plan_path.read_text(encoding="utf-8"))
        p = self.plan
        self.work = plan_path.parent.resolve()
        self.root, self.source = Path(p["root"]), Path(p["source"])
        self.stop_file, self.marker = Path(p["stop_file"]), Path(p["marker"])
        self.database = Path(p["database"])
        self.previous, self.failed = self.work / "previous", self.work / "failed"
        self.db_copy = self.previous / "nexus.db"
        self.journal_path = self.work / "result.json"
        self.log_path = self.work / "switch.log"
        self.state: dict[str, Any] = {
            "status": "running", **self.myself(), "from_sha": p["from_sha"],
            "to_sha": p["to_sha"], "started_at": now(), "steps": [], "error": None,
            "changed": False, "new_version_started": False}
        self.move_wait_s = float(p.get("move_wait_s", 90))

    # ------------------------------------------------------------------ journal

    @staticmethod
    def myself() -> dict[str, Any]:
        return {"pid": os.getpid(), "pid_started": pid_started(os.getpid())}

    def save(self) -> None:
        write_whole(self.journal_path, self.state)

    def step(self, name: str, work: Callable[[], Any]) -> None:
        entry: dict[str, Any] = {"name": name, "status": "running", "started_at": now()}
        self.state["steps"].append(entry)
        self.save()
        t0 = time.monotonic()
        try:
            work()
            entry["status"] = "passed"
        except Exception as exc:
            entry["status"], entry["detail"] = "failed", f"{exc}"[:600]
            raise
        finally:
            entry["seconds"] = round(time.monotonic() - t0, 1)
            self.save()

    def finish(self, status: str, error: str | None = None) -> int:
        self.state.update(status=status, error=error, finished_at=now())
        self.save()
        if status != "rollback_failed":  # its marker makes the start script try again
            self.marker.unlink(missing_ok=True)
        return 0 if status == "installed" else 1

    # ------------------------------------------------------------------ helpers

    def command(self, argv: list[str], cwd: str | None = None, timeout_s: float = 900) -> None:
        env = {k: v for k, v in os.environ.items() if k.upper() != "VIRTUAL_ENV"}
        with self.log_path.open("ab") as out:
            out.write(f"\n[{now()}] {' '.join(argv)}\n".encode())
            out.flush()
            try:
                # stdout goes to a file, never a pipe: services started here keep it open
                done = subprocess.run(  # noqa: S603 - argv written by nexus.updater
                    argv, cwd=cwd or self.root, env=env, stdin=subprocess.DEVNULL, stdout=out,
                    stderr=subprocess.STDOUT, timeout=timeout_s, creationflags=NO_WINDOW,
                    check=False)
            except subprocess.TimeoutExpired:
                raise SwitchError(f"{Path(argv[0]).stem} took longer than "
                                  f"{timeout_s:.0f} s") from None
            except OSError as exc:
                raise SwitchError(f"could not start {argv[0]}: {exc}") from None
        if done.returncode != 0:
            raise SwitchError(f"{Path(argv[0]).stem} ended with exit code {done.returncode}; "
                              "see switch.log")

    def not_stopped(self) -> None:
        if self.stop_file.exists():
            raise SwitchError("emergency STOP was turned on")

    def move(self, src: Path, dst: Path) -> None:
        """Rename a folder; a process that is still closing its files gets time to finish."""
        dst.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self.move_wait_s
        while True:
            try:
                os.rename(src, dst)
                return
            except PermissionError as exc:
                if time.monotonic() >= deadline:
                    raise SwitchError(f"{src} is still in use by another program: {exc}"
                                      ) from None
                time.sleep(0.5)

    def set_aside_as_failed(self, path: Path) -> None:
        for n in range(100):
            target = self.failed / f"{path.name}-{n}"
            if not target.exists():
                self.move(path, target)
                return

    def working(self) -> str:
        """A nightly cycle or job that is running now; an update never cuts one off."""
        if not self.database.exists():
            return ""
        at = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
        db = sqlite3.connect(self.database)
        try:
            for (pid,) in db.execute("SELECT pid FROM cycle_runs WHERE status='running'"):
                if pid and pid_running(int(pid)):
                    return "the nightly cycle"
            row = db.execute("SELECT kind FROM jobs WHERE status='running' "
                             "AND lease_expires_at > ? LIMIT 1", (at,)).fetchone()
            return f"job {row[0]}" if row else ""
        finally:
            db.close()

    # ------------------------------------------------------------------ steps

    def check(self) -> None:
        p = self.plan
        self.not_stopped()
        launcher = int(p.get("wait_pid") or 0)
        deadline = time.monotonic() + 60
        while launcher and pid_running(launcher):
            if time.monotonic() >= deadline:
                raise SwitchError(f"the process that prepared this update ({launcher}) is "
                                  "still running")
            time.sleep(0.2)
        if self.previous.exists():
            raise SwitchError("this update was already tried")
        deadline = time.monotonic() + float(p.get("busy_wait_s", 600))
        while busy := self.working():
            self.not_stopped()
            if time.monotonic() >= deadline:
                raise SwitchError(f"NEXUS is still busy: {busy}")
            time.sleep(5)
        branch = git(self.root, "rev-parse", "--abbrev-ref", "HEAD")
        if branch != p["branch"]:
            raise SwitchError(f"the installation is on branch {branch}, not {p['branch']}")
        head = git(self.root, "rev-parse", "HEAD")
        if head != p["from_sha"]:
            raise SwitchError(f"the installation moved to {head[:9]} while the update was "
                              "being tested")
        if git(self.root, "status", "--porcelain", "--untracked-files=no"):
            raise SwitchError("the installation has changed files")
        if git(self.source, "rev-parse", "HEAD") != p["to_sha"]:
            raise SwitchError("the tested copy is not at the approved version")
        git(self.source, "merge-base", "--is-ancestor", p["from_sha"], p["to_sha"])
        if tree_digest(self.source, p["to_sha"]) != p["digest"]:
            raise SwitchError("the tested copy does not match its SHA-256")

    def stop_services(self) -> None:
        self.command(self.plan["commands"]["stop"], timeout_s=120)
        deadline = time.monotonic() + 20
        while any(answers(u, 2) for u in self.plan["health"]):
            if time.monotonic() >= deadline:
                raise SwitchError("NEXUS still answers after it was asked to stop")
            time.sleep(0.5)

    def copy_database(self) -> None:
        self.previous.mkdir(parents=True, exist_ok=True)
        if not self.database.exists():
            return
        tmp = self.db_copy.with_suffix(".part")
        copy_sqlite(self.database, tmp)
        os.replace(tmp, self.db_copy)

    def set_old_aside(self) -> None:
        for rel in self.plan["replace"]:
            if (self.root / rel).exists():
                self.move(self.root / rel, self.previous / rel)

    def move_code(self) -> None:
        p = self.plan
        git(self.root, "fetch", "--no-tags", "--quiet", str(self.source), p["to_sha"])
        git(self.root, "merge", "--ff-only", "--quiet", p["to_sha"])
        if git(self.root, "rev-parse", "HEAD") != p["to_sha"]:
            raise SwitchError("the code did not move to the approved version")
        if tree_digest(self.root, p["to_sha"]) != p["digest"]:
            raise SwitchError("the installed code does not match the tested SHA-256")
        if git(self.root, "status", "--porcelain", "--untracked-files=no"):
            raise SwitchError("the installed files differ from the approved version")

    def start_services(self) -> None:
        self.command(self.plan["commands"]["start"], timeout_s=300)

    def healthy(self) -> None:
        deadline = time.monotonic() + float(self.plan.get("health_timeout_s", 120))
        waiting = list(self.plan["health"])
        while waiting:
            waiting = [u for u in waiting if not answers(u)]
            if waiting and time.monotonic() >= deadline:
                raise SwitchError(f"no healthy answer from {', '.join(waiting)}")
            if waiting:
                time.sleep(0.5)

    # ------------------------------------------------------------------ going back

    def restore_database(self) -> None:
        """Only after the new version ran: it may have changed the database. Only once: the old
        version may have written to it since."""
        if (not self.state["new_version_started"] or self.state.get("database_restored")
                or not self.db_copy.exists()):
            return
        self.failed.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(sqlite3.Error, SwitchError):  # kept for a later look
            copy_sqlite(self.database, self.failed / "nexus.db")
        try:
            # Written through SQLite, so it works while another program has the file open.
            copy_sqlite(self.db_copy, self.database)
        except sqlite3.Error:  # the live file is damaged: replace it
            for suffix in ("-wal", "-shm", ""):
                live = Path(f"{self.database}{suffix}")
                if live.exists():
                    self.set_aside_as_failed(live)
            copy_sqlite(self.db_copy, self.database)
        self.state["database_restored"] = True  # saved with this step

    def restore_folders(self) -> None:
        for rel in self.plan["replace"]:
            old, live = self.previous / rel, self.root / rel
            if old.exists():
                if live.exists():
                    self.set_aside_as_failed(live)
                self.move(old, live)

    def restore_code(self) -> None:
        old = self.plan["from_sha"]
        dirty = git(self.root, "status", "--porcelain", "--untracked-files=no")
        if git(self.root, "rev-parse", "HEAD") == old and not dirty:
            return
        if dirty:  # interrupted while files were being written: keep a copy, then reset
            self.failed.mkdir(parents=True, exist_ok=True)
            (self.failed / "changed-files.patch").write_text(
                git(self.root, "diff", "HEAD"), encoding="utf-8")
        git(self.root, "reset", "--hard" if dirty else "--keep", "--quiet", old)
        if git(self.root, "rev-parse", "HEAD") != old:
            raise SwitchError("the code did not return to the old version")

    def go_back(self, why: str) -> int:
        self.state["error"] = why
        try:
            self.step("stop the new version", self.stop_services)
            self.step("restore the database", self.restore_database)
            self.step("restore packages and dashboard", self.restore_folders)
            self.step("restore the code", self.restore_code)
            self.step("start the old version", self.start_services)
            self.step("check the old version", self.healthy)
        except Exception as exc:  # noqa: BLE001 - reported to the owner
            return self.finish("rollback_failed", f"{why}. Going back failed too: {exc}")
        return self.finish("rolled_back", why)

    # ------------------------------------------------------------------ entry points

    def run(self) -> int:
        try:
            self.step("check before switching", self.check)
        except Exception as exc:  # noqa: BLE001 - nothing was changed
            return self.finish("failed", f"{exc}")
        try:
            self.marker.parent.mkdir(parents=True, exist_ok=True)
            write_whole(self.marker, {
                **self.myself(), "python": sys.executable, "script": str(Path(__file__)),
                "plan": str(self.work / "plan.json"), "since": now()})
            self.state["changed"] = True
            self.step("stop NEXUS", self.stop_services)
            self.step("copy the database", self.copy_database)
            self.step("set the old version aside", self.set_old_aside)
            self.not_stopped()
            self.step("move the code forward", self.move_code)
            for item in self.plan["install"]:
                self.not_stopped()
                self.step(item["name"], lambda i=item: self.command(
                    i["argv"], i.get("cwd"), float(i.get("timeout_s", 900))))
            self.state["new_version_started"] = True
            self.step("start the new version", self.start_services)
            self.step("check the new version", self.healthy)
        except Exception as exc:  # noqa: BLE001 - every failure goes back
            return self.go_back(f"{exc}")
        code = self.finish("installed")
        with contextlib.suppress(OSError):
            remove_tree(self.source)
            remove_tree(self.failed)
        return code

    def recover(self) -> int:
        """The switch was cut off (power loss, killed) or could not go back. Go back now."""
        if self.journal_path.exists():
            seen = json.loads(self.journal_path.read_text(encoding="utf-8"))
            if seen.get("status") not in ("running", "rollback_failed"):
                self.marker.unlink(missing_ok=True)
                return 0
            if (seen["status"] == "running" and seen.get("pid") != os.getpid()
                    and pid_running(int(seen.get("pid") or 0), seen.get("pid_started"))):
                return 3  # still working
            self.state = {**seen, **self.myself(), "status": "running"}
            write_whole(self.marker, {**json.loads(self.marker.read_text(encoding="utf-8")),
                                      **self.myself()})
        lock = self.root / ".git" / "index.lock"
        if lock.exists():  # left by the git command that was cut off
            self.set_aside_as_failed(lock)
        return self.go_back(self.state["error"] or "the update was cut off half-way")


def main(argv: list[str]) -> int:
    recover = "--recover" in argv
    paths = [a for a in argv if not a.startswith("--")]
    if len(paths) != 1:
        print("usage: switch.py [--recover] plan.json", file=sys.stderr)
        return 2
    switch = Switch(Path(paths[0]))
    return switch.recover() if recover else switch.run()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
