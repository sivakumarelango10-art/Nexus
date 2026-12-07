"""`nexus health-check` at sign-in: "could not check" is never reported as "healthy".

2026-12-07: after a real restart the sign-in check was cut off by Windows. Looking into it
showed a second gap: when the database could not be read, the check logged the error, printed
all-zero counts and exited 0, the same output as a healthy system.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.exc import OperationalError

from nexus.db.session import Database
from nexus.orchestrator import cycle as cycle_mod


@pytest.fixture
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    data_dir = tmp_path / "data"
    monkeypatch.setenv("NEXUS_DATA_DIR", str(data_dir))
    monkeypatch.setenv("NEXUS_NOTIFY_DESKTOP", "false")
    monkeypatch.setenv("NEXUS_CYCLE_AUTO_RECOVER", "false")
    return data_dir


def _locked(*_args: Any, **_kwargs: Any) -> None:
    raise OperationalError("PRAGMA journal_mode=WAL", {}, Exception("database is locked"))


def _run_cli(capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any]]:
    from nexus import cli

    code = cli.main(["health-check"])
    return code, json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def test_healthy_run_says_ok(isolated: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out = _run_cli(capsys)
    assert code == 0
    assert out["status"] == "ok" and out["errors"] == []
    assert out["health"] == {"interrupted": 0, "unresponsive": 0, "missed": 0, "stalled_jobs": 0}


def test_database_not_ready_is_reported_as_not_ready_not_healthy(
        isolated: Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    from nexus import cli

    pauses: list[float] = []
    monkeypatch.setattr(Database, "create_all", _locked)
    monkeypatch.setattr(cycle_mod.time_mod, "sleep", pauses.append)
    code, out = _run_cli(capsys)
    assert code == cli.HEALTH_NOT_CHECKED == 5
    assert out == {"status": "not_ready", "component": "database",
                   "detail": "Exception: database is locked", "retryable": True}
    assert "health" not in out  # no counts at all, so nothing can read them as "0 problems"
    assert pauses == [5.0, 5.0]  # three attempts, bounded


def test_database_that_becomes_ready_during_the_retries_is_checked(
        isolated: Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    real = Database.create_all
    calls = {"n": 0}

    def flaky(self: Database) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            _locked()
        real(self)

    monkeypatch.setattr(Database, "create_all", flaky)
    monkeypatch.setattr(cycle_mod.time_mod, "sleep", lambda _s: None)
    code, out = _run_cli(capsys)
    assert code == 0 and out["status"] == "ok"
    assert calls["n"] == 2


def test_a_check_that_fails_is_not_reported_as_zero_problems(
        isolated: Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(cycle_mod, "_check_running", _locked)
    code, out = _run_cli(capsys)
    assert code == 5
    assert out["status"] == "check_failed"
    assert out["errors"] == ["Exception: database is locked"]


def test_health_check_does_not_need_docker(
        isolated: Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    # Docker Desktop is often still starting (or not set to start) at sign-in. The check reads
    # the database only, so a slow Docker can never turn into a failed or "corrupt" result.
    from nexus.execution import docker_host

    def no_docker(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("health-check must not touch Docker")

    real_popen = subprocess.Popen

    def guarded_popen(args: Any, *a: Any, **k: Any) -> Any:
        if "docker" in str(args).lower():
            no_docker()
        return real_popen(args, *a, **k)

    monkeypatch.setattr(docker_host, "ensure_docker", no_docker)
    monkeypatch.setattr(subprocess, "Popen", guarded_popen)
    code, out = _run_cli(capsys)
    assert code == 0 and out["status"] == "ok"


def test_wait_for_database_on_a_real_file(tmp_path: Path) -> None:
    db = Database(f"sqlite:///{(tmp_path / 'nexus.db').as_posix()}")
    try:
        assert cycle_mod.wait_for_database(db, attempts=1) is None
    finally:
        db.dispose()
    blocker = tmp_path / "x.db"
    blocker.mkdir()  # a folder where the database file should be: SQLite cannot open it
    missing = Database(f"sqlite:///{blocker.as_posix()}")
    try:
        problem = cycle_mod.wait_for_database(missing, attempts=2, sleep=lambda _s: None)
    finally:
        missing.dispose()
    assert problem is not None and "unable to open database file" in problem
    assert "corrupt" not in problem


def test_error_text_is_redacted_and_one_line() -> None:
    token = "ghp_" + "A1b2C3d4E5" * 4
    text = cycle_mod.describe_error(RuntimeError(f"auth failed {token}\ntraceback line"))
    assert token not in text and "traceback" not in text
    assert text.startswith("RuntimeError: auth failed")
