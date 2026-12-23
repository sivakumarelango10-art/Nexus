"""The updater against a small fake installation: a real git checkout, a real NEXUS database and
a real web server. Each failure is injected into the *new version* or into the switcher, and
the old installation must be running, unchanged, afterwards."""

# ruff: noqa: S603, S607 - the tests start their own small programs
from __future__ import annotations

import dataclasses
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import textwrap
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import pytest

from nexus import audit
from nexus.config import Settings
from nexus.db.models import CycleRun, Notification, SelfUpdate
from nexus.db.session import Database
from nexus.github.auth import AuthMode, GitHubCredential
from nexus.github.client import GitHubClient
from nexus.orchestrator import monitor
from nexus.orchestrator.queue import JobQueue
from nexus.updater import UpdateError, Updater, service, switch
from nexus.updater.recipe import Command, Recipe, Service, staged_env, windows_recipe

pytestmark = pytest.mark.anyio
windows = pytest.mark.skipif(sys.platform != "win32", reason="needs Windows")

# What the fake NEXUS consists of. `break.txt` in a version names the step it fails.
TOOL = """
import os, sqlite3, sys
from pathlib import Path
step, here = sys.argv[1], Path.cwd()
staged = here.name == "source"
broken = Path("break.txt").read_text().split() if Path("break.txt").exists() else []
if step in broken and staged or step + "-live" in broken and not staged:
    sys.exit(f"{step} is broken in this version")
if step == "install":
    Path(".venv").mkdir(exist_ok=True)
    Path(".venv/version").write_text(Path("version.txt").read_text())
if step == "database":
    data = Path(os.environ["NEXUS_DATA_DIR"])
    assert (data / "STOP").exists(), "the copy must not be able to act"
    db = sqlite3.connect(data / "database" / "nexus.db")
    db.execute("CREATE TABLE only_in_copy (x)")
    db.commit()
"""
SERVER = """
import sqlite3, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
staged = Path.cwd().name == "source"
broken = Path("break.txt").read_text().split() if Path("break.txt").exists() else []
if not staged and Path("version.txt").read_text() == "new":
    db = sqlite3.connect("data/database/nexus.db")
    db.execute("CREATE TABLE new_version_was_here (x)")
    db.execute("DELETE FROM system_state")
    db.commit()
    db.close()
class H(BaseHTTPRequestHandler):
    def do_GET(self):
        bad = ("services" if staged else "health") in broken
        self.send_response(500 if bad else 200)
        self.end_headers()
        self.wfile.write(Path("version.txt").read_bytes())
    def log_message(self, *a): pass
HTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
"""
CONTROL = """
import os, signal, subprocess, sys, time
from pathlib import Path
action, port = sys.argv[1], sys.argv[2]
pid = Path("data/server.pid")
if action == "stop":
    if pid.exists():
        try: os.kill(int(pid.read_text()), signal.SIGTERM)
        except OSError: pass
        pid.unlink()
else:
    if "start" in (Path("break.txt").read_text() if Path("break.txt").exists() else ""):
        sys.exit("cannot start")
    p = subprocess.Popen([sys.executable, "server.py", port], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    pid.write_text(str(p.pid))
"""


def sh(cwd: Path, *args: str) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
           "GIT_CONFIG_GLOBAL": os.devnull}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True,
                          text=True).stdout.strip()


class Installation:
    def __init__(self, tmp: Path) -> None:
        self.origin, self.root = tmp / "origin", tmp / "nexus"
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.origin.mkdir()
        sh(self.origin, "init", "-q", "-b", "main")
        for name, text in (("tool.py", TOOL), ("server.py", SERVER), ("control.py", CONTROL),
                           ("version.txt", "old"), (".gitignore", ".venv\ndata/\nworkspace/\n")):
            (self.origin / name).write_text(textwrap.dedent(text), encoding="utf-8")
        sh(self.origin, "add", ".")
        sh(self.origin, "commit", "-qm", "old version")
        sh(tmp, "clone", "-q", str(self.origin), str(self.root))
        (self.root / ".venv").mkdir()
        (self.root / ".venv" / "version").write_text("old")
        self.settings = Settings.load(env={"NEXUS_GITHUB_OWNER": "me"}, root=self.root)
        self.db = Database(self.settings.database_url)
        self.db.create_all()
        with self.db.session() as s:
            audit.append(s, "test", "installed", None, {})
        self.old = sh(self.root, "rev-parse", "HEAD")
        self.new = self.old
        self.control("start")
        self.wait_for("old")

    def release(self, broken: str = "") -> str:
        (self.origin / "version.txt").write_text("new")
        (self.origin / "break.txt").write_text(broken)
        sh(self.origin, "add", ".")
        sh(self.origin, "commit", "-qm", "new version")
        self.new = sh(self.origin, "rev-parse", "HEAD")
        return self.new

    def control(self, action: str) -> None:
        subprocess.run([sys.executable, "control.py", action, str(self.port)], cwd=self.root,
                       check=True)

    def answer(self) -> str | None:
        try:
            socket.create_connection(("127.0.0.1", self.port), timeout=0.5).close()
            r = httpx.get(f"http://127.0.0.1:{self.port}/", timeout=2)
            return r.text if r.status_code == 200 else None
        except (httpx.HTTPError, OSError):
            return None

    def wait_for(self, version: str) -> None:
        for _ in range(100):
            if self.answer() == version:
                return
            time.sleep(0.05)
        raise AssertionError(f"the {version} version does not answer")

    def recipe(self, _scripts: Path) -> Recipe:
        py = sys.executable
        ctl = (py, "control.py")
        return Recipe(
            install=(Command("install packages", (py, "tool.py", "install")),),
            database=(Command("open the database copy", (py, "tool.py", "database")),),
            tests=(Command("run the tests", (py, "tool.py", "tests")),),
            services=(Service((py, "server.py", "{port}"), "/"),),
            stop=(*ctl, "stop", str(self.port)), start=(*ctl, "start", str(self.port)),
            health=(f"http://127.0.0.1:{self.port}/",), replaced=(".venv",))

    def tables(self) -> set[str]:
        con = sqlite3.connect(self.root / "data" / "database" / "nexus.db")
        try:
            return {r[0] for r in con.execute("SELECT name FROM sqlite_master")}
        finally:
            con.close()

    def assert_old(self) -> None:
        """The old version runs, with its code, packages and data as they were."""
        assert sh(self.root, "rev-parse", "HEAD") == self.old
        assert sh(self.root, "rev-parse", "--abbrev-ref", "HEAD") == "main"
        assert sh(self.root, "status", "--porcelain") == ""
        assert (self.root / "version.txt").read_text() == "old"
        assert (self.root / ".venv" / "version").read_text() == "old"
        assert not {"new_version_was_here", "only_in_copy"} & self.tables()
        assert not (self.root / "data" / "UPDATING").exists()
        self.wait_for("old")
        with self.db.session() as s:
            assert audit.verify(s).ok


@pytest.fixture
def nexus(tmp_path: Path) -> Iterator[Installation]:
    it = Installation(tmp_path)
    yield it
    it.db.dispose()
    it.control("stop")


def github(it: Installation, *, status: str = "ahead", signed: bool = True,
           checks: list[tuple[str, str, str | None]] | None = None,
           required: tuple[str, ...] = ("backend", "dashboard"),
           calls: list[str] | None = None) -> Callable[[Settings], GitHubClient]:
    runs = checks if checks is not None else [("backend", "completed", "success"),
                                              ("dashboard", "completed", "success")]

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        path = request.url.path
        if calls is not None:
            calls.append(path)
        body: Any = {"default_branch": "main"}
        if path.endswith("/check-runs"):
            body = {"total_count": len(runs), "check_runs": [
                {"name": n, "status": s, "conclusion": c} for n, s, c in runs]}
        elif "/branches/" in path:
            body = {"protection": {"required_status_checks": {"contexts": list(required)}}}
        elif "/compare/" in path:
            body = {"status": status, "ahead_by": 1, "commits": [
                {"sha": it.new, "parents": [{}], "commit": {"message": "new version\n\nbody"}}]}
        elif "/commits/" in path:
            body = {"sha": it.new, "commit": {
                "message": "Merge pull request #7 from me/x\n\nBetter things",
                "committer": {"date": "2026-12-22T10:00:00Z"},
                "verification": {"verified": signed}}}
        return httpx.Response(200, json=body)

    return lambda _s: GitHubClient(GitHubCredential(AuthMode.ENV_TOKEN, "x", purpose="read"),
                                   transport=httpx.MockTransport(handler))


@pytest.fixture
def updater(nexus: Installation, monkeypatch: pytest.MonkeyPatch) -> Updater:
    def local_clone(_full: str, branch: str, sha: str, target: Path, **_kw: Any) -> None:
        sh(nexus.origin, "clone", "-q", "--branch", branch, str(nexus.origin), str(target))
        sh(target, "checkout", "-q", "--detach", sha)

    monkeypatch.setattr(service, "clone_release", local_clone)
    # the test starts the switcher itself, in this process, after prepare() returned
    monkeypatch.setattr("nexus.orchestrator.launch.spawn_detached",
                        lambda *_a, **_k: os.getpid())
    return Updater(nexus.settings, nexus.db, client_factory=github(nexus), recipe=nexus.recipe,
                   launcher=lambda _id: os.getpid())


async def prepared(it: Installation, up: Updater, broken: str = "") -> int:
    if it.new == it.old:
        it.release(broken)
    seen = await up.check()
    assert seen["state"] == "ready", seen
    update_id = up.start(it.new, requested_by="test")
    up.prepare(update_id)
    return update_id


def staged(it: Installation, up: Updater, broken: str = "") -> int:
    """The state right after a successful prepare(), without testing the version again: these
    tests are about the switch (prepare() has its own above)."""
    if it.new == it.old:
        it.release(broken)
    with it.db.session() as s:
        s.add(update := SelfUpdate(from_sha=it.old, to_sha=it.new, requested_by="test"))
        s.flush()
        update_id = update.id
    work = up.work_dir(update_id)
    work.mkdir(parents=True)
    service.clone_release("me/Nexus", "main", it.new, work / "source")
    up._hand_over(update_id, it.old, it.new, work, work / "source", it.recipe(work))
    return update_id


def switcher(it: Installation, up: Updater, update_id: int, **changes: Any) -> switch.Switch:
    path = up.work_dir(update_id) / "plan.json"
    plan = {**json.loads(path.read_text(encoding="utf-8")), "wait_pid": 0, "busy_wait_s": 0,
            "health_timeout_s": 2, "move_wait_s": 5, **changes}
    path.write_text(json.dumps(plan), encoding="utf-8")
    return switch.Switch(path)


def row(it: Installation, update_id: int) -> SelfUpdate:
    with it.db.session() as s:
        found = s.get_one(SelfUpdate, update_id)
        s.expunge(found)
        return found


# ------------------------------------------------------------------ the whole way

async def test_a_good_version_is_tested_and_installed(nexus: Installation, updater: Updater
                                                      ) -> None:
    update_id = await prepared(nexus, updater)
    assert row(nexus, update_id).status == "switching"
    nexus.assert_old()  # testing changed nothing
    # The real thing: the copied file alone, isolated, run by the base interpreter.
    switcher(nexus, updater, update_id)
    work = updater.work_dir(update_id)
    python = getattr(sys, "_base_executable", None) or sys.executable
    done = subprocess.run([python, "-I", str(work / "switch.py"), str(work / "plan.json")],
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stdout + done.stderr + (work / "result.json").read_text()

    nexus.wait_for("new")
    assert sh(nexus.root, "rev-parse", "HEAD") == nexus.new
    assert sh(nexus.root, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert (nexus.root / ".venv" / "version").read_text() == "new"
    assert not updater.marker.exists()
    assert not (work / "source").exists()
    assert updater.settle() == [update_id]
    seen = updater.overview()
    assert seen["updates"][0]["status"] == "installed"
    assert [x["status"] for x in seen["updates"][0]["steps"]] == ["passed"] * len(
        seen["updates"][0]["steps"])
    assert seen["check"] is None  # the stored check was about the old version
    with nexus.db.session() as s:
        assert audit.verify(s).ok
        assert s.query(Notification).filter_by(category="self_update").one().severity == "SUCCESS"


@pytest.mark.parametrize(("broken", "step"), [
    ("install", "install packages"), ("database", "open the database copy"),
    ("tests", "run the tests"), ("services", "start it on spare ports")])
async def test_a_version_that_fails_its_tests_never_touches_the_installation(
        nexus: Installation, updater: Updater, broken: str, step: str,
        monkeypatch: pytest.MonkeyPatch) -> None:
    if broken == "services":
        clock = iter(range(0, 100_000, 50))
        monkeypatch.setattr(service.time, "monotonic", lambda: float(next(clock)))
    pid = (nexus.root / "data" / "server.pid").read_text()
    update_id = await prepared(nexus, updater, broken)
    seen = row(nexus, update_id)
    assert seen.status == "failed"
    assert seen.error is not None and step in seen.error
    assert seen.steps[-1]["name"] == step and seen.steps[-1]["status"] == "failed"
    assert not (updater.work_dir(update_id) / "plan.json").exists()  # nothing to switch to
    nexus.assert_old()
    assert (nexus.root / "data" / "server.pid").read_text() == pid  # never even restarted


@pytest.mark.parametrize("broken", ["install-live", "start", "health"])
async def test_a_failed_switch_goes_back(nexus: Installation, updater: Updater,
                                         broken: str) -> None:
    update_id = staged(nexus, updater, broken)
    assert switcher(nexus, updater, update_id).run() == 1
    nexus.assert_old()
    updater.settle()
    seen = row(nexus, update_id)
    assert seen.status == "rolled_back", seen.error
    assert seen.steps[-1]["name"] == "check the old version"
    with nexus.db.session() as s:
        n = s.query(Notification).filter_by(category="self_update").one()
        assert n.severity == "ERROR" and "old version is running again" in n.message


SWITCH_STEPS = ["stop NEXUS", "copy the database", "set the old version aside",
                "move the code forward", "install packages", "start the new version",
                "check the new version"]


# "before step 2" is the same moment as "after step 1", so only the first step needs both.
@pytest.mark.parametrize(("cut", "when"), [(SWITCH_STEPS[0], "before"),
                                           *((step, "after") for step in SWITCH_STEPS)])
async def test_a_power_cut_during_the_switch_is_recovered(
        nexus: Installation, updater: Updater, cut: str, when: str) -> None:
    class PowerCut(BaseException):
        pass

    update_id = staged(nexus, updater)
    first = switcher(nexus, updater, update_id)
    real = first.step

    def step(name: str, work: Callable[[], Any]) -> None:
        if name == cut and when == "before":
            raise PowerCut
        real(name, work)
        if name == cut:
            raise PowerCut

    first.step = step  # type: ignore[method-assign]
    with pytest.raises(PowerCut):
        first.run()
    marker = json.loads(updater.marker.read_text(encoding="utf-8"))
    assert Path(marker["plan"]) == updater.work_dir(update_id) / "plan.json"
    assert switcher(nexus, updater, update_id).recover() == 1
    nexus.assert_old()
    updater.settle()
    assert row(nexus, update_id).status == "rolled_back"


async def test_a_cut_while_files_were_written_keeps_a_copy_and_resets(
        nexus: Installation, updater: Updater) -> None:
    update_id = staged(nexus, updater)
    first = switcher(nexus, updater, update_id)
    first.previous.mkdir(parents=True)
    first.marker.write_text('{"pid": 0}')
    first.save()
    (nexus.root / "version.txt").write_text("half-written")
    (nexus.root / ".git" / "index.lock").write_text("")
    assert switcher(nexus, updater, update_id).recover() == 1
    nexus.assert_old()
    assert "half-written" in (first.failed / "changed-files.patch").read_text()


async def test_a_damaged_database_is_replaced(nexus: Installation, updater: Updater) -> None:
    update_id = staged(nexus, updater)
    sw = switcher(nexus, updater, update_id)
    nexus.db.dispose()

    def ruin() -> None:
        nexus.control("stop")
        for suffix in ("-wal", "-shm"):
            Path(f"{sw.database}{suffix}").unlink(missing_ok=True)
        sw.database.write_bytes(b"not a database" * 1000)
        raise switch.SwitchError("the new version ruined the database")

    checks = iter([ruin, sw.healthy])  # the new version's check, then the old one's
    sw.healthy = lambda: next(checks)()  # type: ignore[method-assign]
    assert sw.run() == 1
    nexus.assert_old()


async def test_going_back_that_fails_is_reported_as_such(nexus: Installation, updater: Updater
                                                         ) -> None:
    update_id = staged(nexus, updater, "health")
    sw = switcher(nexus, updater, update_id)

    def broken() -> None:
        raise switch.SwitchError("disk is full")

    sw.restore_code = broken  # type: ignore[method-assign]
    assert sw.run() == 1
    updater.settle()
    seen = row(nexus, update_id)
    assert seen.status == "rollback_failed" and "disk is full" in (seen.error or "")
    assert updater.marker.exists()  # so the start script tries again
    with nexus.db.session() as s:
        n = s.query(Notification).filter_by(category="self_update").one()
        assert n.severity == "CRITICAL"
    assert updater.settle() == []  # told once

    # What the old version wrote in the meantime is kept: the database is restored only once.
    con = sqlite3.connect(nexus.root / "data" / "database" / "nexus.db")
    con.execute("CREATE TABLE written_since (x)")
    con.close()
    assert switcher(nexus, updater, update_id).recover() == 1
    nexus.assert_old()
    assert "written_since" in nexus.tables()
    assert updater.settle() == [update_id]
    seen = row(nexus, update_id)
    assert seen.status == "rolled_back"
    names = [(x["name"], x["started_at"]) for x in seen.steps]
    assert len(names) == len(set(names))


# ------------------------------------------------------------------ emergency STOP

async def test_stop_refuses_and_ends_an_update(nexus: Installation, updater: Updater) -> None:
    nexus.release()
    await updater.check()
    nexus.settings.stop_file.write_text("x")
    with pytest.raises(UpdateError, match="STOP"):
        updater.start(nexus.new, requested_by="test")
    nexus.settings.stop_file.unlink()

    update_id = updater.start(nexus.new, requested_by="test")
    nexus.settings.stop_file.write_text("x")  # between the click and the work
    assert updater.prepare(update_id) == "failed"
    nexus.assert_old()
    nexus.settings.stop_file.unlink()

    update_id = await prepared(nexus, updater, "")
    nexus.settings.stop_file.write_text("x")  # tested, not yet switched
    assert switcher(nexus, updater, update_id).run() == 1
    nexus.assert_old()
    updater.settle()
    assert row(nexus, update_id).status == "failed"


async def test_stop_during_the_switch_goes_back(nexus: Installation, updater: Updater) -> None:
    update_id = staged(nexus, updater)
    sw = switcher(nexus, updater, update_id)
    real = sw.move_code

    def then_stop() -> None:
        real()
        nexus.settings.stop_file.write_text("x")

    sw.move_code = then_stop  # type: ignore[method-assign]
    assert sw.run() == 1
    nexus.assert_old()
    assert "STOP" in json.loads(sw.journal_path.read_text())["error"]
    assert nexus.settings.stop_file.exists()  # and STOP stays on


# ------------------------------------------------------------------ what may be installed

@pytest.mark.parametrize(("answer", "state", "why"), [
    ({}, "ready", "2 GitHub checks passed"),
    ({"signed": False}, "blocked", "no signature"),
    ({"status": "diverged"}, "blocked", "not on GitHub"),
    ({"checks": []}, "blocked", "no complete list"),
    ({"checks": [("backend", "completed", "skipped"), ("dashboard", "completed", "success")]},
     "blocked", "required test did not run for it (backend)"),
    # the moments after a merge: a quick check of another app is done, the tests are not there yet
    ({"checks": [("GitGuardian", "completed", "success")]}, "waiting",
     "not started all of its tests yet (backend, dashboard)"),
    ({"checks": [("GitGuardian", "completed", "success"), ("backend", "completed", "success")]},
     "waiting", "(dashboard)"),
    ({"required": ()}, "blocked", "requires no tests"),
    ({"checks": [("a", "completed", "failure"), ("b", "queued", None)]}, "blocked", "failed"),
    ({"checks": [("a", "completed", "success"), ("b", "in_progress", None)]}, "waiting",
     "still running"),
])
async def test_only_a_signed_tested_successor_is_ready(
        nexus: Installation, answer: dict[str, Any], state: str, why: str) -> None:
    nexus.release()
    up = Updater(nexus.settings, nexus.db, client_factory=github(nexus, **answer),
                 recipe=nexus.recipe, launcher=lambda _i: 1)
    seen = await up.check()
    assert (seen["state"], why in seen["reason"]) == (state, True), seen
    assert seen["latest"]["title"] == "Better things"
    if state != "ready":
        with pytest.raises(UpdateError, match="not ready"):
            up.start(nexus.new, requested_by="test")


async def test_the_newest_version_needs_nothing(nexus: Installation) -> None:
    calls: list[str] = []
    up = Updater(nexus.settings, nexus.db, client_factory=github(nexus, calls=calls),
                 recipe=nexus.recipe)
    assert (await up.check())["state"] == "current"
    assert calls == ["/repos/me/Nexus", "/repos/me/Nexus/commits/main"]


async def test_start_refuses_when_this_pc_is_not_ready(nexus: Installation, updater: Updater
                                                       ) -> None:
    nexus.release()
    await updater.check()
    with pytest.raises(UpdateError, match="not ready"):
        updater.start("f" * 40, requested_by="test")  # never a version nobody checked

    (nexus.root / "version.txt").write_text("edited by hand")
    assert any("changed by hand" in b for b in updater.blockers())
    sh(nexus.root, "checkout", "-q", "version.txt")

    with nexus.db.session() as s:
        s.add(CycleRun(trigger="manual", status="running", pid=os.getpid()))
    with pytest.raises(UpdateError, match="nightly cycle"):
        updater.start(nexus.new, requested_by="test")
    with nexus.db.session() as s:
        s.query(CycleRun).delete()

    def click(_i: int) -> int | str:
        try:
            return updater.start(nexus.new, requested_by="test")
        except UpdateError as exc:
            return str(exc)

    with ThreadPoolExecutor(3) as pool:  # an impatient triple click
        got = list(pool.map(click, range(3)))
    [first] = [x for x in got if isinstance(x, int)]
    assert [f"#{first} is still in progress" in x for x in got if isinstance(x, str)] == [True] * 2


async def test_the_switch_waits_for_work_that_started_meanwhile(
        nexus: Installation, updater: Updater) -> None:
    update_id = staged(nexus, updater)
    with nexus.db.session() as s:
        s.add(CycleRun(trigger="scheduled", status="running", pid=os.getpid()))
    assert switcher(nexus, updater, update_id).run() == 1
    updater.settle()
    assert "still busy: the nightly cycle" in (row(nexus, update_id).error or "")
    nexus.assert_old()


def test_no_new_work_starts_while_an_update_is_switching(
        nexus: Installation, updater: Updater) -> None:
    update_id = staged(nexus, updater)
    queue = JobQueue(nexus.db)
    queue.enqueue("scan", "me/Other")
    assert queue.claim() is None
    started: list[int] = []

    def worker(_s: Settings, _db: Database) -> int:
        started.append(1)
        return 1

    settings = dataclasses.replace(nexus.settings, monitor_hours=6)
    assert monitor.tick(settings, nexus.db, launcher=worker) == {"action": "updating"}
    assert not started

    # The switcher was ended while it was still waiting: work goes on.
    work = updater.work_dir(update_id)
    dead = subprocess.Popen([sys.executable, "-c", ""])
    dead.wait()
    with nexus.db.session() as s:
        s.get_one(SelfUpdate, update_id).pid = dead.pid
    journal = {"status": "running", "changed": True, "pid": dead.pid}
    (work / "result.json").write_text(json.dumps(journal))
    assert updater.settle() == []  # half-way: the start script goes back first
    (work / "result.json").write_text(json.dumps({**journal, "changed": False}))
    assert updater.settle() == [update_id]
    assert row(nexus, update_id).status == "failed"
    assert queue.claim() is not None


async def test_a_changed_copy_or_moved_installation_is_not_installed(
        nexus: Installation, updater: Updater) -> None:
    update_id = staged(nexus, updater)
    sw = switcher(nexus, updater, update_id, digest="0" * 64)
    assert sw.run() == 1
    assert "SHA-256" in json.loads(sw.journal_path.read_text())["error"]
    nexus.assert_old()
    sw = switcher(nexus, updater, update_id, from_sha=nexus.new)
    assert sw.run() == 1
    nexus.assert_old()


async def test_an_update_process_that_died_is_closed(nexus: Installation, updater: Updater
                                                     ) -> None:
    nexus.release()
    await updater.check()
    update_id = updater.start(nexus.new, requested_by="test")
    dead = subprocess.Popen([sys.executable, "-c", ""])
    dead.wait()
    with nexus.db.session() as s:
        s.get_one(SelfUpdate, update_id).pid = dead.pid
    assert updater.settle() == [update_id]
    assert row(nexus, update_id).status == "failed"


@windows
async def test_a_reused_process_number_is_not_the_update_process(
        nexus: Installation, updater: Updater) -> None:
    """After a restart another program may have the number of the updater or the switcher."""
    pid, started = os.getpid(), switch.pid_started(os.getpid())
    assert started is not None
    assert switch.pid_running(pid) and switch.pid_running(pid, started)
    assert not switch.pid_running(pid, started - 1)

    nexus.release()
    await updater.check()
    update_id = updater.start(nexus.new, requested_by="test")
    assert updater.settle() == []
    with nexus.db.session() as s:
        s.get_one(SelfUpdate, update_id).pid_started = started - 1
    assert updater.settle() == [update_id]
    assert row(nexus, update_id).status == "failed"


@windows
async def test_a_power_cut_is_recovered_when_the_switchers_number_was_reused(
        nexus: Installation, updater: Updater) -> None:
    update_id = staged(nexus, updater)
    first = switcher(nexus, updater, update_id)
    other = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    try:
        started = switch.pid_started(other.pid)
        assert started is not None
        first.stop_services()
        first.copy_database()
        first.set_old_aside()
        first.state.update(changed=True, pid=other.pid, pid_started=started)
        first.save()
        switch.write_whole(first.marker, {"pid": other.pid, "pid_started": started})
        assert switcher(nexus, updater, update_id).recover() == 3  # it is really still working
        first.state["pid_started"] = started - 1
        first.save()
        assert switcher(nexus, updater, update_id).recover() == 1
    finally:
        other.communicate(b"\n")
    nexus.assert_old()


def test_a_file_cut_off_while_it_is_written_leaves_the_old_one(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "UPDATING"
    switch.write_whole(path, {"pid": 1})

    def cut(_fd: int) -> None:
        raise OSError("power cut")

    monkeypatch.setattr(os, "fsync", cut)
    with pytest.raises(OSError, match="power cut"):
        switch.write_whole(path, {"pid": 2})
    assert json.loads(path.read_text(encoding="utf-8")) == {"pid": 1}


# ------------------------------------------------------------------ commands and scripts

def test_the_tested_copy_gets_no_settings_or_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("NEXUS_API_TOKEN", "NEXUS_DATA_DIR", "GITHUB_TOKEN", "GH_TOKEN", "GROQ_API_KEY",
                 "SMTP_PASSWORD", "MY_SECRET", "VIRTUAL_ENV", "GIT_DIR"):
        monkeypatch.setenv(name, "x")
    env = staged_env({"NEXUS_DATA_DIR": "copy"})
    assert "PATH" in {k.upper() for k in env}
    assert [k for k, v in env.items() if v == "x"] == []
    assert env["NEXUS_DATA_DIR"] == "copy"


def test_the_switcher_uses_only_the_standard_library() -> None:
    text = Path(switch.__file__).read_text(encoding="utf-8")
    imported = {line.split()[1].split(".")[0] for line in text.splitlines()
                if line.startswith(("import ", "from "))}
    assert imported <= set(sys.stdlib_module_names) | {"__future__"}


SCRIPTS = Path(__file__).resolve().parents[2] / "scripts" / "windows"


def powershell(script: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy",
                           "Bypass", "-File", str(SCRIPTS / script), *args],
                          capture_output=True, text=True, timeout=60)


@windows
def test_the_real_recipe_names_existing_scripts(nexus: Installation, tmp_path: Path) -> None:
    if not (shutil.which("uv") and shutil.which("npm.cmd")):
        pytest.skip("uv or npm is not installed")
    recipe = windows_recipe(nexus.settings, tmp_path)
    assert recipe is not None
    assert str(tmp_path / "stop_nexus.ps1") in recipe.stop
    assert (SCRIPTS / "stop_nexus.ps1").is_file()
    assert "-Updating" in recipe.start


@windows
def test_stop_script_stops_only_programs_of_this_installation(nexus: Installation) -> None:
    pid = int((nexus.root / "data" / "server.pid").read_text())
    ports = ("-ApiPort", str(nexus.port), "-DashboardPort", "1")
    refused = powershell("stop_nexus.ps1", "-Root", str(nexus.root), *ports)
    assert refused.returncode != 0 and "another program" in refused.stderr.replace("\n", "")
    assert switch.pid_running(pid) and nexus.answer() == "old"

    nexus.control("stop")
    own = nexus.root / ".venv" / "server.py"  # runs from this installation's folder
    shutil.copy2(nexus.root / "server.py", own)
    proc = subprocess.Popen([sys.executable, str(own), str(nexus.port)], cwd=nexus.root)
    nexus.wait_for("old")
    stopped = powershell("stop_nexus.ps1", "-Root", str(nexus.root), *ports)
    assert stopped.returncode == 0, stopped.stderr
    assert nexus.answer() is None
    proc.wait(timeout=10)


@windows
def test_start_script_leaves_a_running_update_alone_and_recovers_a_cut_off_one(
        nexus: Installation, tmp_path: Path) -> None:
    marker = nexus.root / "data" / "UPDATING"
    script = tmp_path / "recover.py"
    script.write_text("import sys, pathlib; pathlib.Path(sys.argv[2]).write_text(sys.argv[1])")
    seen = tmp_path / "seen.txt"
    info = {"pid": os.getpid(), "python": sys.executable, "script": str(script),
            "plan": str(seen)}
    marker.write_text(json.dumps(info))
    out = powershell("start_nexus.ps1", "-Root", str(nexus.root), "-NoBrowser")
    assert out.returncode == 0 and "update_in_progress" in out.stdout and not seen.exists()

    started = switch.pid_started(os.getpid())
    assert started is not None
    marker.write_text(json.dumps({**info, "pid_started": started}))
    out = powershell("start_nexus.ps1", "-Root", str(nexus.root), "-NoBrowser")
    assert out.returncode == 0 and "update_in_progress" in out.stdout and not seen.exists()

    dead = subprocess.Popen([sys.executable, "-c", ""])
    dead.wait()
    # the second: a program that got the number of the updater after a restart
    for gone in ({"pid": dead.pid}, {"pid_started": started - 1}):
        marker.write_text(json.dumps({**info, **gone}))
        out = powershell("start_nexus.ps1", "-Root", str(nexus.root), "-NoBrowser")
        assert out.returncode == 0, out.stderr
        assert "update_recovered" in out.stdout and seen.read_text() == "--recover"
        seen.unlink()


@windows
@pytest.mark.parametrize(("own", "expected"), [
    ("", "http://127.0.0.1:{port}"), ("http://127.0.0.1:9", "http://127.0.0.1:9")])
def test_start_script_tells_the_dashboard_which_api_is_its_own(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own: str, expected: str) -> None:
    """Without it, a second NEXUS on other ports would show the first one's data."""
    root, bin_dir, seen = tmp_path / "root", tmp_path / "bin", tmp_path / "seen.txt"
    build = root / "apps" / "dashboard" / ".next" / "BUILD_ID"
    build.parent.mkdir(parents=True)
    build.write_text("x")
    bin_dir.mkdir()
    (bin_dir / "uv.cmd").write_text("@exit /b 0\n")
    (bin_dir / "npm.cmd").write_text(f'@echo %NEXUS_API_URL%>"{seen}"\n')
    port = service._free_port()
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("NEXUS_API_PORT", str(port))
    monkeypatch.setenv("NEXUS_API_URL", own)
    powershell("start_nexus.ps1", "-Root", str(root), "-NoBrowser", "-DashboardPort",
               str(service._free_port()), "-TimeoutSeconds", "5")
    assert seen.read_text().strip() == expected.format(port=port)
