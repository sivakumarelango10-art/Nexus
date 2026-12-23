"""Find, test and install a newer NEXUS.

Three parts, in three processes:

1. ``check`` asks GitHub (read-only) for the newest commit of NEXUS's own default branch. It is
   installable only when it continues the installed version, GitHub signed it and CI passed.
2. ``prepare`` (its own process) downloads that commit into a separate folder, installs it
   there, opens a *copy* of the database with it, runs its tests and starts it on free ports.
   The running installation is not touched. The copy gets no settings, tokens or keys, and its
   own STOP file, so it cannot act.
3. ``switch.py`` (its own process, outside both versions) replaces the installation and goes
   back if anything fails.

Emergency STOP refuses 2 and 3, and turning it on part-way ends them.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select

from nexus import audit
from nexus.config import Settings
from nexus.db.models import Job, SelfUpdate, SystemState
from nexus.db.session import Database, _sqlite_path
from nexus.execution.process import run
from nexus.github.client import GitHubClient, GitHubError
from nexus.redaction import redact
from nexus.updater import switch
from nexus.updater.recipe import Command, Recipe, Service, staged_env, windows_recipe
from nexus.workspace.clones import CloneError, clone_release, git

CHECK_KEY = "self_update:check"
ACTIVE = ("preparing", "switching")
LOG = "self-update.log"


class UpdateError(RuntimeError):
    pass


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def required_checks(branch: Any) -> list[str]:
    """The checks GitHub demands before anything reaches this branch (its protection rules)."""
    rules = ((branch or {}).get("protection") or {}).get("required_status_checks") or {}
    return [str(name) for name in rules.get("contexts") or []]


def ci_verdict(payload: Any, required: list[str]) -> tuple[str, str]:
    """(passed|running|failed|missing, explanation) for one commit's check runs. Checks appear
    one by one after a merge, so those that ran prove nothing until every required one is there."""
    if not required:
        return "missing", "GitHub requires no tests for this branch, so none can be relied on"
    runs = [r for r in (payload or {}).get("check_runs", []) if isinstance(r, dict)]
    if not runs or int((payload or {}).get("total_count") or 0) > len(runs):
        return "missing", "GitHub shows no complete list of tests for it"
    waiting = [str(r.get("name")) for r in runs if r.get("status") != "completed"]
    bad = [str(r.get("name")) for r in runs if r.get("status") == "completed"
           and r.get("conclusion") not in ("success", "neutral", "skipped")]
    if bad:
        return "failed", f"its tests failed on GitHub ({', '.join(bad[:4])})"
    if waiting:
        return "running", f"its tests are still running on GitHub ({', '.join(waiting[:4])})"
    absent = [name for name in required if name not in {str(r.get("name")) for r in runs}]
    if absent:
        return "running", f"GitHub has not started all of its tests yet ({', '.join(absent[:4])})"
    skipped = [name for name in required if not any(
        r.get("name") == name and r.get("conclusion") == "success" for r in runs)]
    if skipped:
        return "missing", f"a required test did not run for it ({', '.join(skipped[:4])})"
    return "passed", f"{len(runs)} GitHub checks passed"


class Updater:
    def __init__(self, settings: Settings, db: Database, *,
                 client_factory: Callable[[Settings], GitHubClient] | None = None,
                 recipe: Callable[[Path], Recipe | None] | None = None,
                 launcher: Callable[[int], int] | None = None,
                 clone_base_url: str = "https://github.com") -> None:
        self.settings, self.db = settings, db
        self._client_factory = client_factory
        self._recipe = recipe or (lambda scripts: windows_recipe(settings, scripts))
        self._launcher = launcher or self._spawn
        self._clone_base_url = clone_base_url
        self.marker = settings.data_dir / "UPDATING"
        self._starting = threading.Lock()

    # ------------------------------------------------------------------ what is installed

    def installed(self) -> dict[str, Any]:
        root = self.settings.project_root
        try:
            if Path(git("rev-parse", "--show-toplevel", cwd=root)).resolve() != root.resolve():
                raise CloneError("not the top folder of a git checkout")
            sha, at, title = git("log", "-1", "--format=%H%n%cI%n%s", cwd=root).split("\n", 2)
            return {"sha": sha, "at": at, "title": redact(title)[:200],
                    "branch": git("rev-parse", "--abbrev-ref", "HEAD", cwd=root),
                    "changed_files": len([x for x in git(
                        "status", "--porcelain", "--untracked-files=no", cwd=root
                    ).splitlines() if x.strip()])}
        except (CloneError, OSError, ValueError) as exc:
            return {"sha": None, "error": redact(str(exc))[:300]}

    # ------------------------------------------------------------------ check

    async def check(self) -> dict[str, Any]:
        """Ask GitHub for the newest version. Read-only; changes nothing but the stored result."""
        here = self.installed()
        full = self.settings.self_full_name
        out: dict[str, Any] = {"checked_at": datetime.now(UTC).isoformat(), "repository": full,
                               "installed": here["sha"], "latest": None, "commits": [],
                               "state": "blocked", "reason": ""}
        if here["sha"] is None:
            out["reason"] = "this installation is not a git checkout, so it cannot be updated"
            return self._store(out)
        if self._client_factory is None:
            raise UpdateError("no GitHub client is configured")
        try:
            async with self._client_factory(self.settings) as gh:
                repo = await gh.get_json(f"/repos/{full}") or {}
                branch = str(repo.get("default_branch") or "main")
                newest = await gh.get_json(f"/repos/{full}/commits/{branch}") or {}
                sha = str(newest.get("sha") or "")
                info = newest.get("commit") or {}
                out["branch"] = branch
                out["latest"] = {
                    "sha": sha, "title": _title(info.get("message")),
                    "at": (info.get("committer") or {}).get("date"),
                    "signed": bool((info.get("verification") or {}).get("verified"))}
                if sha == here["sha"]:
                    out["state"], out["reason"] = "current", "this is the newest version"
                    return self._store(out)
                diff = await gh.get_json(f"/repos/{full}/compare/{here['sha']}...{sha}",
                                         allow=(404,))
                checks = await gh.get_json(f"/repos/{full}/commits/{sha}/check-runs",
                                           {"per_page": 100})
                rules = await gh.get_json(f"/repos/{full}/branches/{branch}")
        except (GitHubError, OSError, ValueError) as exc:
            raise UpdateError(f"could not ask GitHub: {redact(str(exc))[:200]}") from None
        if diff is None or diff.get("status") != "ahead":
            out["reason"] = ("the installed version has commits that are not on GitHub's "
                            f"{branch}, so it cannot simply move forward")
            return self._store(out)
        out["commits"] = [{"sha": str(c.get("sha")), "title": _title(
            (c.get("commit") or {}).get("message"))} for c in reversed(diff.get("commits") or [])
            if len(c.get("parents") or []) < 2][:20]
        out["ahead_by"] = int(diff.get("ahead_by") or 0)
        verdict, why = ci_verdict(checks, required_checks(rules))
        if not out["latest"]["signed"]:
            out["reason"] = "GitHub does not confirm who made the newest commit (no signature)"
        elif verdict == "running":
            out["state"], out["reason"] = "waiting", why
        elif verdict != "passed":
            out["reason"] = why
        else:
            out["state"], out["reason"] = "ready", why
        return self._store(out)

    def _store(self, result: dict[str, Any]) -> dict[str, Any]:
        with self.db.session() as s:
            row = s.get(SystemState, CHECK_KEY)
            if row is None:
                s.add(SystemState(key=CHECK_KEY, value=json.dumps(result)))
            else:
                row.value = json.dumps(result)
        return result

    def last_check(self) -> dict[str, Any] | None:
        with self.db.session() as s:
            row = s.get(SystemState, CHECK_KEY)
            return json.loads(row.value) if row is not None else None

    # ------------------------------------------------------------------ may it run now?

    def blockers(self, here: dict[str, Any] | None = None, *, ignore: int | None = None
                 ) -> list[str]:
        """Reasons on this PC why no update can start now (empty: it can)."""
        from nexus.orchestrator.cycle import _active_running_run, pid_alive

        here = here or self.installed()
        found = []
        if self.settings.stop_file.exists():
            found.append("Emergency STOP is on.")
        if here["sha"] is None:
            found.append("This installation is not a git checkout.")
        else:
            branch = (self.last_check() or {}).get("branch") or "main"
            if here["branch"] != branch:
                found.append(f"The installation is on branch {here['branch']}, not {branch}.")
            if here["changed_files"]:
                found.append(f"{here['changed_files']} files of the installation were changed "
                             "by hand.")
        if self.marker.exists():
            found.append("An update is being installed.")
        with self.db.session() as s:
            if _active_running_run(s, pid_alive) is not None:
                found.append("The nightly cycle is running.")
            jobs = s.scalars(select(Job.kind).where(
                Job.status == "running", Job.lease_expires_at > datetime.now(UTC))).all()
            if jobs:
                found.append(f"NEXUS is working ({', '.join(sorted(set(jobs))[:3])}).")
            busy = s.scalars(select(SelfUpdate).where(SelfUpdate.status.in_(ACTIVE))).first()
            if busy is not None and busy.id != ignore:
                found.append(f"Update #{busy.id} is still in progress.")
        if _sqlite_path(self.settings.database_url) is None:
            found.append("Only the local SQLite database can be backed up and restored.")
        if self._recipe(Path(".")) is None:
            found.append("Updating needs Windows with uv and npm installed.")
        return found

    def tried(self, sha: str) -> bool:
        with self.db.session() as s:
            return s.scalars(select(SelfUpdate.id).where(
                SelfUpdate.to_sha == sha)).first() is not None

    # ------------------------------------------------------------------ start

    def start(self, sha: str, *, requested_by: str) -> int:
        """Begin installing exactly the version the last check found ready."""
        with self._starting:  # two clicks must not start two updates
            return self._start(sha, requested_by)

    def _start(self, sha: str, requested_by: str) -> int:
        self.settle()
        seen = self.last_check()
        if seen is None or seen["state"] != "ready" or seen["latest"]["sha"] != sha:
            raise UpdateError("that version is not ready to install; check for updates first")
        here = self.installed()
        if seen["installed"] != here["sha"]:
            raise UpdateError("the installation changed since the last check; check again")
        blockers = self.blockers(here)
        if blockers:
            raise UpdateError(" ".join(blockers))
        with self.db.session() as s:
            row = SelfUpdate(from_sha=here["sha"], to_sha=sha, requested_by=requested_by)
            s.add(row)
            s.flush()
            update_id = row.id
            audit.append(s, requested_by, "update.requested", self.settings.self_full_name,
                         {"update": update_id, "from": here["sha"], "to": sha})
        try:
            pid = self._launcher(update_id)
        except OSError as exc:
            self._end(update_id, "failed", f"could not start the update: {exc}")
            raise UpdateError(f"could not start the update: {exc}") from None
        with self.db.session() as s:
            started = s.get(SelfUpdate, update_id)
            if started is not None and started.pid is None:
                started.pid, started.pid_started = pid, switch.pid_started(pid)
        return update_id

    def _spawn(self, update_id: int) -> int:
        from nexus.orchestrator.launch import spawn_detached

        env = {**os.environ, "NEXUS_ROOT": str(self.settings.project_root),
               "NEXUS_DATA_DIR": str(self.settings.data_dir),
               "NEXUS_DATABASE_URL": self.settings.database_url}
        return spawn_detached([sys.executable, "-m", "nexus.cli", "update", "run",
                               str(update_id)], cwd=self.settings.project_root, env=env,
                              log_path=self.settings.log_dir / LOG)

    # ------------------------------------------------------------------ prepare

    def work_dir(self, update_id: int) -> Path:
        # Same drive as the installation, so setting the old version aside is a rename.
        return self.settings.project_root / "workspace" / "updates" / str(update_id)

    def prepare(self, update_id: int) -> str:
        """Test the new version in its own folder, then hand over to the switcher.
        Returns the update's status. Until the hand-over the installation is untouched."""
        with self.db.session() as s:
            row = s.get(SelfUpdate, update_id)
            if row is None or row.status != "preparing":
                raise UpdateError(f"update #{update_id} is not waiting to run")
            row.pid, row.pid_started = os.getpid(), switch.pid_started(os.getpid())
            from_sha, to_sha = row.from_sha, row.to_sha
        work = self.work_dir(update_id)
        source, data = work / "source", work / "data"
        try:
            blockers = self.blockers(ignore=update_id)
            if blockers:
                raise UpdateError(" ".join(blockers))
            if self.installed()["sha"] != from_sha:
                raise UpdateError("the installation changed since the update was requested")
            self._clear_old(update_id)
            work.mkdir(parents=True)
            scripts = self.settings.project_root / "scripts" / "windows" / "stop_nexus.ps1"
            if scripts.is_file():
                shutil.copy2(scripts, work / scripts.name)
            recipe = self._recipe(work)
            if recipe is None:
                raise UpdateError("this PC cannot run the update commands")

            self._step(update_id, "back up the database", self._backup)
            self._step(update_id, "download the new version", lambda: clone_release(
                self.settings.self_full_name, self._branch(), to_sha, source,
                auth_mode=self.settings.github_auth_mode, clone_base_url=self._clone_base_url))
            for cmd in recipe.install:
                self._command(update_id, cmd, source, work, {})
            self._step(update_id, "copy the database", lambda: self._copy_database(data))
            own = {"NEXUS_DATA_DIR": str(data)}
            for cmd in recipe.database:
                self._command(update_id, cmd, source, work, own)
            for cmd in recipe.tests:
                self._command(update_id, cmd, source, work, {})
            self._step(update_id, "start it on spare ports",
                       lambda: self._try_services(recipe.services, source, work, own))
            self._step(update_id, "hand over to the switcher", lambda: self._hand_over(
                update_id, from_sha, to_sha, work, source, recipe))
            return "switching"
        except Exception as exc:  # noqa: BLE001 - reported; nothing was changed
            self._end(update_id, "failed", redact(str(exc))[:800])
            switch.remove_tree(source)
            switch.remove_tree(data)
            return "failed"

    def _branch(self) -> str:
        return str((self.last_check() or {}).get("branch") or "main")

    def _step(self, update_id: int, name: str, work: Callable[[], Any]) -> None:
        if self.settings.stop_file.exists():
            raise UpdateError("emergency STOP was turned on")
        entry: dict[str, Any] = {"name": name, "status": "running",
                                 "started_at": datetime.now(UTC).isoformat()}
        self._write_step(update_id, entry)
        t0 = time.monotonic()
        try:
            work()
            entry["status"] = "passed"
        except Exception as exc:
            entry["status"], entry["detail"] = "failed", redact(str(exc))[:600]
            raise UpdateError(f"{name}: {exc}") from exc
        finally:
            entry["seconds"] = round(time.monotonic() - t0, 1)
            self._write_step(update_id, entry)

    def _write_step(self, update_id: int, entry: dict[str, Any]) -> None:
        with self.db.session() as s:
            row = s.get(SelfUpdate, update_id)
            if row is not None:
                kept = [x for x in row.steps if x["name"] != entry["name"]]
                row.steps = [*kept, dict(entry)]

    def _command(self, update_id: int, cmd: Command, source: Path, work: Path,
                 env: dict[str, str]) -> None:
        def go() -> None:
            res = run(list(cmd.argv), cwd=source / cmd.cwd, env=staged_env(env),
                      timeout_s=cmd.timeout_s, should_cancel=self.settings.stop_file.exists)
            text = redact(f"\n== {cmd.name}\n{res.stdout}\n{res.stderr}\n")
            with (work / "prepare.log").open("a", encoding="utf-8") as log:
                log.write(text)
            if res.cancelled:
                raise UpdateError("emergency STOP was turned on")
            if res.timed_out:
                raise UpdateError(f"took longer than {cmd.timeout_s:.0f} s")
            if not res.ok:
                last = [x for x in (res.stdout + "\n" + res.stderr).splitlines() if x.strip()]
                raise UpdateError(f"exit code {res.returncode}: {' / '.join(last[-3:])[:400]}")

        self._step(update_id, cmd.name, go)

    def _backup(self) -> None:
        from nexus.db.backup import backup_database, verify_restore

        verify_restore(self.settings, self.db, backup_database(self.settings, self.db).path)

    def _copy_database(self, data: Path) -> None:
        from nexus.db.backup import latest_backup

        backup = latest_backup(self.settings)
        if backup is None:
            raise UpdateError("there is no backup to test with")
        (data / "database").mkdir(parents=True)
        # Its own STOP: the copy holds real queued work and must never act on it.
        (data / "STOP").write_text("the tested copy never acts\n", encoding="utf-8")
        shutil.copy2(backup, data / "database" / "nexus.db")

    def _try_services(self, services: tuple[Service, ...], source: Path, work: Path,
                      env: dict[str, str]) -> None:
        started: list[subprocess.Popen[bytes]] = []
        api = ""
        try:
            with (work / "services.log").open("ab") as log:
                for svc in services:
                    port = _free_port()
                    fill = {"{port}": str(port), "{api}": api}
                    own = {k: _fill(v, fill) for k, v in svc.env.items()}
                    started.append(subprocess.Popen(  # noqa: S603 - fixed argv from the recipe
                        [_fill(a, fill) for a in svc.argv], cwd=source / svc.cwd,
                        env=staged_env({**env, **own}), stdin=subprocess.DEVNULL, stdout=log,
                        stderr=subprocess.STDOUT, creationflags=switch.NO_WINDOW))
                    url = f"http://127.0.0.1:{port}"
                    api = api or url
                    deadline = time.monotonic() + 90
                    while not switch.answers(url + svc.path):
                        if started[-1].poll() is not None or time.monotonic() >= deadline:
                            raise UpdateError(f"{Path(svc.argv[0]).stem} "
                                              f"{' '.join(svc.argv[1:4])} did not answer")
                        time.sleep(0.5)
        finally:
            for proc in reversed(started):
                _stop_tree(proc)

    def _hand_over(self, update_id: int, from_sha: str, to_sha: str, work: Path, source: Path,
                   recipe: Recipe) -> None:
        from nexus.orchestrator.launch import spawn_detached

        root = self.settings.project_root
        database = _sqlite_path(self.settings.database_url)
        if database is None:
            raise UpdateError("only the local SQLite database can be backed up and restored")
        plan = {
            "root": str(root), "source": str(source), "from_sha": from_sha, "to_sha": to_sha,
            "branch": self._branch(), "digest": switch.tree_digest(source, to_sha),
            "database": str(database.resolve()), "stop_file": str(self.settings.stop_file),
            "marker": str(self.marker), "replace": list(recipe.replaced),
            "install": [{"name": c.name, "argv": list(c.argv), "cwd": str(root / c.cwd),
                         "timeout_s": c.timeout_s} for c in recipe.install],
            "commands": {"stop": list(recipe.stop), "start": list(recipe.start)},
            "health": list(recipe.health), "wait_pid": os.getpid()}
        (work / "plan.json").write_text(json.dumps(plan, indent=2), encoding="utf-8")
        script = work / "switch.py"
        shutil.copy2(Path(switch.__file__), script)
        # The base interpreter: the one in .venv is among the things being replaced.
        python = getattr(sys, "_base_executable", None) or sys.executable
        with self.db.session() as s:
            s.get_one(SelfUpdate, update_id).status = "switching"
            audit.append(s, "updater", "update.tested", self.settings.self_full_name,
                         {"update": update_id, "to": to_sha, "digest": plan["digest"]})
        pid = spawn_detached([python, "-I", str(script), str(work / "plan.json")],
                             cwd=work, env=dict(os.environ), log_path=work / "switch.log")
        with self.db.session() as s:
            row = s.get_one(SelfUpdate, update_id)
            row.pid, row.pid_started = pid, switch.pid_started(pid)

    def _clear_old(self, update_id: int) -> None:
        """Remove folders of earlier, finished updates (NEXUS made them; only numbers match)."""
        folder = self.work_dir(update_id).parent
        if folder.is_dir():
            for old in folder.iterdir():
                if old.name.isdigit() and int(old.name) < update_id and not old.is_symlink():
                    switch.remove_tree(old)

    # ------------------------------------------------------------------ result

    def settle(self) -> list[int]:
        """Copy finished switch results into the database, audit log and notifications."""
        with self.db.session() as s:
            open_rows = [(r.id, r.status, r.pid, r.pid_started) for r in s.scalars(
                select(SelfUpdate).where(SelfUpdate.status.in_((*ACTIVE, "rollback_failed"))))]
        done = []
        for update_id, status, pid, started in open_rows:
            alive = pid is not None and switch.pid_running(pid, started)
            journal = _read_json(self.work_dir(update_id) / "result.json")
            if journal is not None and journal.get("status") not in ("running", status):
                self._end(update_id, str(journal["status"]), journal.get("error"),
                          journal.get("steps") or [])
                done.append(update_id)
            elif status == "preparing" and pid is not None and not alive:
                self._end(update_id, "failed", "the update process ended unexpectedly; the "
                                               "installation was not changed")
                done.append(update_id)
            elif status == "switching" and not alive and (journal is None or not (
                    journal.get("changed") or self.marker.exists()
                    or switch.pid_running(int(journal.get("pid") or 0),
                                              journal.get("pid_started")))):
                self._end(update_id, "failed", "the switcher did not start or was ended before "
                                               "it began; the installation was not changed")
                done.append(update_id)
        return done

    def _end(self, update_id: int, status: str, error: str | None,
             more_steps: list[dict[str, Any]] | None = None) -> None:
        from nexus.notify.service import Category, Event, Severity, notify

        error = redact(error) if error else None
        with self.db.session() as s:
            row = s.get(SelfUpdate, update_id)
            # Going back can succeed at a later try.
            if row is None or not (row.status in ACTIVE or (row.status, status) == (
                    "rollback_failed", "rolled_back")):
                return
            row.status, row.error = status, error
            row.finished_at = datetime.now(UTC)
            more = more_steps or []
            row.steps = [*(x for x in row.steps if x not in more), *more]
            to_sha = row.to_sha
            audit.append(s, "updater", f"update.{status}", self.settings.self_full_name,
                         {"update": update_id, "from": row.from_sha, "to": to_sha,
                          "error": error})
        severity, title = {
            "installed": (Severity.SUCCESS, "NEXUS was updated"),
            "failed": (Severity.WARNING, "NEXUS update not installed"),
            "rolled_back": (Severity.ERROR, "NEXUS update undone"),
        }.get(status, (Severity.CRITICAL, "NEXUS update needs your help"))
        text = {
            "installed": f"Now running {to_sha[:9]}.",
            "failed": f"Nothing was changed. {error}",
            "rolled_back": f"The old version is running again. {error}",
        }.get(status, f"{error} See docs/SELF_CARE.md, \"If going back fails\".")
        notify(self.db, self.settings, Event(Category.SELF_UPDATE, severity, title, text,
                                             source="updater",
                                             dedupe_key=f"self-update:{update_id}:{status}"))

    def progress(self, row: SelfUpdate) -> dict[str, Any]:
        steps = list(row.steps)
        if row.status == "switching":
            steps += (_read_json(self.work_dir(row.id) / "result.json") or {}).get("steps") or []
        return {"id": row.id, "from_sha": row.from_sha, "to_sha": row.to_sha,
                "status": row.status, "error": row.error, "requested_by": row.requested_by,
                "steps": steps, "created_at": _iso(row.created_at),
                "finished_at": _iso(row.finished_at)}

    def overview(self) -> dict[str, Any]:
        self.settle()
        here = self.installed()
        with self.db.session() as s:
            rows = list(s.scalars(select(SelfUpdate).order_by(SelfUpdate.id.desc()).limit(5)))
        seen = self.last_check()
        if seen is not None and seen["installed"] != here["sha"]:
            seen = None  # about another version than the one that is running
        return {"mode": self.settings.self_update, "repository": self.settings.self_full_name,
                "installed": here, "check": seen, "blockers": self.blockers(here),
                "updates": [self.progress(r) for r in rows]}


def _title(message: Any) -> str:
    lines = [x.strip() for x in str(message or "").splitlines() if x.strip()]
    if not lines:
        return ""
    # "Merge pull request #7 from …" says nothing; the next line is the pull request's title.
    pick = lines[1] if lines[0].startswith("Merge pull request") and len(lines) > 1 else lines[0]
    return redact(pick)[:200]


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _fill(text: str, values: dict[str, str]) -> str:
    for key, value in values.items():
        text = text.replace(key, value)
    return text


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _stop_tree(proc: subprocess.Popen[bytes]) -> None:
    """Stop a program this process started, with what it started (uv and npm start children)."""
    if proc.poll() is None and sys.platform == "win32":
        run(["taskkill.exe", "/T", "/F", "/PID", str(proc.pid)], timeout_s=30)
    if proc.poll() is None:
        proc.kill()
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=15)
