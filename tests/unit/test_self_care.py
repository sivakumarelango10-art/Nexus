"""NEXUS and its own problems: what counts as one, what may leave this PC, who decides."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from nexus import audit, cli
from nexus.agents import workflows
from nexus.api.app import create_app
from nexus.config import Settings
from nexus.core.policy import AutonomyPolicy, FileChange, classify_changes
from nexus.db.models import AgentGoal, Approval, Job, Notification, RepairJob, SelfProblem
from nexus.db.session import Database
from nexus.logging_setup import configure_logging
from nexus.maintenance import Maintenance, MaintenanceError
from nexus.maintenance.nightly import look_after_self
from nexus.maintenance.problems import parse_traceback, protected, public_words
from nexus.maintenance.service import candidate_for
from nexus.updater import UpdateError
from tests.conftest import OWNER
from tests.fake_remote import FakeRemote
from tests.unit.test_agents import APPROVE, FakeServices
from tests.unit.test_repair import (
    BUGGY,
    FIXTURE,
    GOOD,
    FakeRouter,
    fixture_settings_for,
    patch_env,
    reader_for,
    seed_db,
    settings_for,
    writer_for,
)

pytestmark = pytest.mark.anyio
SELF = f"{OWNER}/Nexus"
WHY = "test of self repair"
CODE = "def top(x):\n    return inner(x)\n\ndef inner(x):\n    return x['health'] + 1\n"


def crash(value: Any, path: str = "backend/nexus/ops/thing.py", code: str = CODE) -> None:
    """Log a real traceback of code that lives at ``path``, as the API and the worker do."""
    scope: dict[str, Any] = {}
    exec(compile(code, f"F:\\Nexus\\{path}", "exec"), scope)  # noqa: S102 - the test's own code
    try:
        scope["top"](value)
    except Exception:  # noqa: BLE001 - logging it is the point
        logging.getLogger("nexus.test").exception("it failed")


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    s = settings_for(tmp_path, NEXUS_API_TOKEN="tok")
    configure_logging(s.log_dir)
    return s


@pytest.fixture
def own(settings: Settings, db: Database) -> Maintenance:
    return Maintenance(settings, db, worker_launcher=lambda _s, _d: 1)


def allow(settings: Settings, db: Database, name: str = SELF) -> None:
    seed_db(db, "a" * 40, name)
    AutonomyPolicy(settings, db).set_repository(name, "owner", WHY, fields={"mode": 3})


# ------------------------------------------------------------------ finding problems

def test_crashes_are_grouped_and_read_once(own: Maintenance, settings: Settings, db: Database
                                           ) -> None:
    crash({"health": "x"})
    crash({"health": "y"})
    crash({})
    assert len(own.collect()) == 2  # a TypeError and a KeyError in the same function
    assert own.collect() == []
    seen = {p["exception"]: p for p in own.overview()["problems"]}
    assert seen["TypeError"]["occurrences"] == 2 and seen["KeyError"]["occurrences"] == 1
    p = seen["TypeError"]
    assert (p["path"], p["function"], p["line"]) == ("backend/nexus/ops/thing.py", "inner", 5)
    assert [f["function"] for f in p["frames"]] == ["top", "inner"]

    crash({"health": "x"})
    assert own.collect() == []  # known: counted, not announced again
    assert {x["exception"]: x["occurrences"] for x in own.overview()["problems"]}[
        "TypeError"] == 3


def test_a_line_that_moved_is_the_same_problem(own: Maintenance) -> None:
    crash({})
    assert len(own.collect()) == 1
    crash({}, code="# a comment\n\n" + CODE)
    assert own.collect() == []
    assert own.overview()["problems"][0]["line"] == 7


def test_rotated_logs_are_read_too(own: Maintenance, settings: Settings) -> None:
    crash({})
    configure_logging(None)
    (settings.log_dir / "nexus.jsonl").rename(settings.log_dir / "nexus.jsonl.1")
    configure_logging(settings.log_dir)
    crash({"health": "x"})
    assert len(own.collect()) == 2


@pytest.mark.parametrize("text", [
    "", "no traceback here",
    'Traceback (most recent call last):\n  File "C:\\x\\other.py", line 1, in f\n    y\n'
    "KeyError: 1",
    'Traceback (most recent call last):\n  File "F:\\Nexus\\backend\\nexus\\github\\client.py", '
    "line 1, in get\n    y\nhttpx.ConnectError: no network",
    'Traceback (most recent call last):\n  File "F:\\Nexus\\backend\\nexus\\repair\\service.py", '
    "line 1, in f\n    y\nnexus.repair.service.RepairError: repository moved since the scan",
])
def test_other_code_and_conditions_of_the_pc_are_not_problems(text: str) -> None:
    assert parse_traceback(text, datetime.now(UTC)) is None


def test_a_crash_inside_a_library_belongs_to_the_nexus_code_that_called_it() -> None:
    found = parse_traceback(
        'Traceback (most recent call last):\n'
        '  File "F:\\Nexus\\backend\\nexus\\ops\\a.py", line 9, in run\n    json.loads(x)\n'
        '  File "C:\\Python\\Lib\\json\\decoder.py", line 1, in decode\n    raise\n'
        "json.decoder.JSONDecodeError: Expecting value: line 1\nmore text", datetime.now(UTC))
    assert found is not None
    assert (found.path, found.function, found.exception) == (
        "backend/nexus/ops/a.py", "run", "JSONDecodeError")


def test_a_broken_log_line_is_skipped(own: Maintenance, settings: Settings) -> None:
    with (settings.log_dir / "nexus.jsonl").open("a", encoding="utf-8") as f:
        f.write('{"exc": broken\n{"ts": 1, "exc": "x"}\n')
    crash({})
    assert len(own.collect()) == 1


# ------------------------------------------------------------------ what may leave this PC

def test_only_public_words_reach_the_fix(settings: Settings, db: Database, own: Maintenance,
                                         tmp_path: Path) -> None:
    secret = "KeyError: 'acme-merger' in C:\\Users\\someone\\private for bob@example.com 4711"
    assert public_words(secret, CODE) == "KeyError: '…' in … for …"
    assert public_words("unsupported operand type(s) for +: 'NoneType' and 'int'", CODE) == (
        "unsupported operand type(s) for …: 'NoneType' and 'int'")

    code = CODE.replace("x['health']", "x['health'][x['name']]")
    crash({"health": {}, "name": "acme-merger-plan"}, code=code)
    [problem] = own.collect()
    root = tmp_path / "clone"
    (root / "backend/nexus/ops").mkdir(parents=True)
    (root / "backend/nexus/ops/thing.py").write_text(code, encoding="utf-8")
    (root / "tests/unit").mkdir(parents=True)
    (root / "tests/unit/test_thing.py").write_text("", encoding="utf-8")
    found = candidate_for(db, problem, root)
    assert "acme" in own.overview()["problems"][0]["message"]  # the owner sees it here
    assert "acme" not in json.dumps(found.to_dict())           # the prompt and PR do not
    assert found.scope_paths == ("backend/nexus/ops/thing.py", "tests/unit/test_thing.py")
    assert "inner (backend/nexus/ops/thing.py:5)" in found.rationale

    (root / "backend/nexus/ops/thing.py").write_text("def other(): ...\n", encoding="utf-8")
    with pytest.raises(MaintenanceError, match="may already be fixed"):
        candidate_for(db, problem, root)


# ------------------------------------------------------------------ rules

@pytest.mark.parametrize("path", [
    "backend/nexus/core/policy/write_policy.py", "backend/nexus/audit/__init__.py",
    "backend/nexus/redaction.py", "backend/nexus/updater/switch.py",
    "backend/nexus/maintenance/service.py", "backend/nexus/autonomy/approvals.py",
    "backend/nexus/github/writer.py", "backend/nexus/github/client.py",
    "backend/nexus/workspace/clones.py", "backend/nexus/repair/merge_gate.py",
    "backend/nexus/execution/sandbox.py", "scripts/windows/start_nexus.ps1",
    "docs/SECURITY_MODEL.md"])
def test_nexus_may_not_patch_its_own_safety_code(path: str) -> None:
    assert classify_changes([FileChange(path, 1, 0)]).tier == "critical"
    assert protected(path)
    assert protected("backend/nexus/ops/thing.py") is None


def test_protected_files_are_refused(own: Maintenance, settings: Settings, db: Database) -> None:
    allow(settings, db)
    crash({}, "backend/nexus/core/policy/thing.py")
    [problem] = own.collect()
    assert own.overview()["problems"][0]["protected"]
    with pytest.raises(MaintenanceError, match="may not change this file itself"):
        own.prepare_fix(problem, requested_by="t")
    with db.session() as s:
        assert s.scalars(select(AgentGoal)).all() == []


def test_a_change_to_nexus_itself_always_needs_approval(tmp_path: Path, db: Database) -> None:
    s = fixture_settings_for(tmp_path, NEXUS_SELF_REPO=FIXTURE.split("/")[1])
    eff = AutonomyPolicy(s, db).effective(FIXTURE)
    assert eff.mode == 5 and eff.permission("branch_push") == "approval"
    other = AutonomyPolicy(fixture_settings_for(tmp_path), db).effective(FIXTURE)
    assert other.permission("branch_push") == "allow"


def test_preparing_a_fix_needs_the_owner_s_policy_and_no_stop(
        own: Maintenance, settings: Settings, db: Database) -> None:
    crash({})
    [problem] = own.collect()
    assert "inventory" in (own.blocked() or "")
    seed_db(db, "a" * 40, SELF)
    with pytest.raises(MaintenanceError, match="propose_patch"):  # default: analyze only
        own.prepare_fix(problem, requested_by="t")
    AutonomyPolicy(settings, db).set_repository(SELF, "owner", WHY, fields={"mode": 3})
    settings.stop_file.parent.mkdir(parents=True, exist_ok=True)
    settings.stop_file.write_text("x")
    with pytest.raises(MaintenanceError, match="STOP"):
        own.prepare_fix(problem, requested_by="t")
    settings.stop_file.unlink()

    out = own.prepare_fix(problem, requested_by="t")
    assert own.overview()["problems"][0]["state"] == "working"
    with db.session() as s:
        goal = s.get_one(AgentGoal, out["goal_id"])
        assert goal.kind == "repair" and goal.target == SELF
        assert goal.params == {"self_problem": problem}
        assert s.scalars(select(Job.kind)).all() == ["agents"]
        assert audit.verify(s).ok
    with pytest.raises(MaintenanceError, match="already being prepared"):
        own.prepare_fix(problem, requested_by="t")
    with pytest.raises(MaintenanceError, match="no such problem"):
        own.prepare_fix(999, requested_by="t")


# ------------------------------------------------------------------ the whole way

async def run_self_repair(tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch,
                          answers: list[dict[str, Any]], function: str = "average"
                          ) -> tuple[Maintenance, FakeRemote, FakeRouter]:
    remote = FakeRemote()
    head = remote.add_repo(FIXTURE, {"calc.py": BUGGY})
    patch_env(monkeypatch, tmp_path, head)
    seed_db(db, head)
    settings = fixture_settings_for(tmp_path, NEXUS_SELF_REPO=FIXTURE.split("/")[1])
    now = datetime.now(UTC)
    with db.session() as s:
        s.add(SelfProblem(fingerprint="f", exception="TypeError", path="calc.py",
                          function=function, line=2, message="unsupported private-name",
                          frames=[{"path": "calc.py", "line": 2, "function": function}],
                          occurrences=3, first_seen_at=now, last_seen_at=now))
    own = Maintenance(settings, db, worker_launcher=lambda _s, _d: 1)
    own.prepare_fix(1, requested_by="t")
    router = FakeRouter(answers)
    async with writer_for(remote, settings, db) as w, reader_for(remote) as r:
        await workflows.build_runtime(settings, db, FakeServices(router, w, r), retry_base_s=0,
                                      poll_s=0.02, heartbeat_s=0.05).run()
    return own, remote, router


async def test_a_fix_is_prepared_verified_and_then_waits_for_the_owner(
        tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    own, remote, router = await run_self_repair(tmp_path, db, monkeypatch, [GOOD, APPROVE])
    [p] = own.overview()["problems"]
    assert p["state"] == "prepared", p
    assert p["repair"]["files"] == ["calc.py"] and "+ 1" in p["repair"]["diff"]
    prompt = " ".join(str(vars(r)) for r in router.requests)
    assert "Fix TypeError raised in average" in prompt and "private-name" not in prompt
    # Mode 5 on the test repository, and still nothing was pushed.
    assert remote.files_at(FIXTURE, "main")["calc.py"] == BUGGY
    with db.session() as s:
        job = s.scalars(select(RepairJob)).one()
        assert job.branch is None or job.status == "awaiting_approval", job.status
        assert [a.status for a in s.scalars(select(Approval))] == ["pending"]
        job.status = "merged"
    assert own.overview()["problems"][0]["state"] == "fixed"
    with db.session() as s:
        s.get_one(SelfProblem, 1).last_seen_at = datetime.now(UTC) + timedelta(hours=1)
    assert own.overview()["problems"][0]["state"] == "open"  # it came back


async def test_a_problem_that_cannot_be_fixed_says_why(
        tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    own, _remote, router = await run_self_repair(tmp_path, db, monkeypatch, [], "gone")
    [p] = own.overview()["problems"]
    assert p["state"] == "not_fixed" and "may already be fixed" in p["repair"]["problem"]
    assert router.requests == []


# ------------------------------------------------------------------ nightly

class FakeUpdater:
    def __init__(self, state: str = "ready", tried: bool = False) -> None:
        self.state, self._tried, self.started = state, tried, []  # type: ignore[var-annotated]

    def settle(self) -> list[int]:
        return []

    async def check(self) -> dict[str, Any]:
        if self.state == "error":
            raise UpdateError("GitHub did not answer")
        return {"state": self.state, "latest": {"sha": "b" * 40, "title": "Better"}}

    def tried(self, _sha: str) -> bool:
        return self._tried

    def start(self, sha: str, *, requested_by: str) -> int:
        self.started.append((sha, requested_by))
        return 7


def notes(db: Database) -> list[str]:
    with db.session() as s:
        return sorted(s.scalars(select(Notification.category)))


async def test_nightly_tells_once_and_changes_nothing_by_default(
        settings: Settings, db: Database, own: Maintenance) -> None:
    crash({})
    up: Any = FakeUpdater()
    first = await look_after_self(settings, db, updater=up, maintenance=own)
    assert first == {"problems": {"new": 1}, "update": {"state": "ready"}}
    await look_after_self(settings, db, updater=up, maintenance=own)
    assert notes(db) == ["self_problem", "self_update"]
    assert up.started == []
    with db.session() as s:
        assert s.scalars(select(AgentGoal)).all() == []


async def test_nightly_does_nothing_under_stop(settings: Settings, db: Database) -> None:
    settings.stop_file.write_text("x")
    crash({})
    up: Any = FakeUpdater("error")
    assert await look_after_self(settings, db, updater=up) == {"skipped": "emergency stop"}
    assert notes(db) == []


async def test_nightly_off_and_errors_never_fail_the_cycle(
        settings: Settings, db: Database, own: Maintenance, tmp_path: Path) -> None:
    off = settings_for(tmp_path, NEXUS_SELF_UPDATE="off", NEXUS_SELF_REPAIR="off")
    assert await look_after_self(off, db) == {}
    up: Any = FakeUpdater("error")
    out = await look_after_self(settings, db, updater=up, maintenance=own)
    assert out["update"] == {"error": "GitHub did not answer"}


async def test_nightly_install_and_prepare_modes(db: Database, tmp_path: Path) -> None:
    s = settings_for(tmp_path, NEXUS_SELF_UPDATE="install", NEXUS_SELF_REPAIR="prepare")
    configure_logging(s.log_dir)
    own = Maintenance(s, db, worker_launcher=lambda _s, _d: 1)
    crash({"health": "x"}, "backend/nexus/audit/thing.py")  # protected: never chosen
    crash({"health": "x"}, "backend/nexus/audit/thing.py")
    crash({})
    up: Any = FakeUpdater()
    out = await look_after_self(s, db, updater=up, maintenance=own)
    assert "not_prepared" in out["problems"] and out["update"]["update_id"] == 7
    assert up.started == [("b" * 40, "maintenance")]

    allow(s, db)
    failed: Any = FakeUpdater(tried=True)  # a version that failed once is not retried by itself
    out = await look_after_self(s, db, updater=failed, maintenance=own)
    assert failed.started == [] and out["problems"]["preparing"]["goal_id"]
    with db.session() as sess:
        [goal] = sess.scalars(select(AgentGoal))
        assert sess.get_one(SelfProblem, goal.params["self_problem"]).exception == "KeyError"


def test_an_unknown_mode_is_off(tmp_path: Path) -> None:
    s = settings_for(tmp_path, NEXUS_SELF_UPDATE="always", NEXUS_SELF_REPAIR="yes")
    assert (s.self_update, s.self_repair) == ("off", "off")
    s = settings_for(tmp_path)
    assert (s.self_update, s.self_repair) == ("notify", "notify")


# ------------------------------------------------------------------ API and commands

def test_api(settings: Settings, db: Database) -> None:
    app = create_app(settings, db, health_interval_s=0, worker_launcher=lambda _s, _d: 1)

    @app.get("/boom")
    def boom() -> None:
        crash({})
        scope: dict[str, Any] = {}
        exec(compile(CODE, "F:/Nexus/backend/nexus/api/thing.py", "exec"), scope)  # noqa: S102
        scope["top"]({"health": "private"})

    tok = {"X-Nexus-Token": "tok"}
    sha = "b" * 40
    with TestClient(app, raise_server_exceptions=False) as http:
        assert http.get("/api/self-care").json()["repair"]["problems"] == []
        for path, body in (("check", {}), ("updates", {"sha": sha, "confirm": True}),
                           ("problems/1/repair", {}), ("problems/1/dismiss", {"reason": "known"})):
            assert http.post(f"/api/self-care/{path}", json=body).status_code == 401, path
        for body in ({"sha": sha}, {"sha": sha, "confirm": False}, {"sha": "x", "confirm": True},
                     {"sha": sha, "confirm": True, "force": True}):
            assert http.post("/api/self-care/updates", json=body, headers=tok).status_code == 422
        r = http.post("/api/self-care/updates", json={"sha": sha, "confirm": True}, headers=tok)
        assert r.status_code == 409

        r = http.get("/boom")
        assert r.status_code == 500 and "private" not in r.text
        Maintenance(settings, db).collect()
        seen = http.get("/api/self-care").json()["repair"]["problems"]
        assert {p["path"] for p in seen} == {"backend/nexus/ops/thing.py",
                                             "backend/nexus/api/thing.py"}
        assert http.post("/api/self-care/problems/1/repair", headers=tok).status_code == 409
        r = http.post("/api/self-care/problems/1/dismiss", json={"reason": "a known one"},
                      headers=tok)
        assert r.status_code == 200
        seen = http.get("/api/self-care").json()["repair"]["problems"]
        assert next(p for p in seen if p["id"] == 1)["state"] == "dismissed"


def test_a_dismissed_problem_returns_when_it_happens_again(own: Maintenance) -> None:
    crash({})
    [problem] = own.collect()
    with pytest.raises(MaintenanceError, match="reason"):
        own.dismiss(problem, " x ", by="t")
    own.dismiss(problem, "a known one", by="t")
    assert own.overview()["problems"][0]["state"] == "dismissed"
    crash({})
    own.collect()
    assert own.overview()["problems"][0]["state"] == "open"


def test_commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                  capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("NEXUS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("NEXUS_GITHUB_OWNER", OWNER)
    monkeypatch.delenv("NEXUS_DATABASE_URL", raising=False)

    async def no_check(self: Any) -> dict[str, Any]:
        raise UpdateError("offline in tests")

    monkeypatch.setattr("nexus.updater.Updater.check", no_check)
    assert cli.main(["update"]) == 0
    assert "not checked yet" in capsys.readouterr().out
    assert cli.main(["update", "check"]) == 1
    assert "offline in tests" in capsys.readouterr().err
    assert cli.main(["update", "run"]) == 2
    assert cli.main(["problems"]) == 0
    assert "no problems recorded" in capsys.readouterr().out
    assert cli.main(["problems", "repair"]) == 2
    assert cli.main(["problems", "dismiss", "5", "--reason", "a known one"]) == 1

    started: list[dict[str, Any]] = []
    monkeypatch.setattr("nexus.api.app.create_app",
                        lambda _s, _d, **kw: started.append(kw) or "app")
    monkeypatch.setattr("uvicorn.run", lambda *_a, **_k: None)
    assert cli.main(["serve", "--no-background", "--port", "1"]) == 0
    assert started == [{"health_interval_s": 0}]
