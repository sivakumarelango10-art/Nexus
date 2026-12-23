"""Runs scripts/windows/run_nexus_task.ps1 for real (Windows only) against a fake `uv`.

Every test uses its own NEXUS folder under tmp_path, so nothing reaches data/logs of the real
installation, and the wrapper's lock is scoped to that folder, so a test never blocks (or is
blocked by) the real scheduled task.
"""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from typing import Any

import pytest

from nexus.updater import switch

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows Task Scheduler wrapper")

WRAPPER = Path(__file__).resolve().parents[2] / "scripts" / "windows" / "run_nexus_task.ps1"

# FAKE_MODE: ok (prints to stdout and stderr), fail (exit 7),
# slow (prints "fake-started", waits FAKE_SECONDS, then as ok)
FAKE_UV = (
    "@echo off\r\n"
    'if "%FAKE_MODE%"=="fail" (echo boom 1>&2 & exit /b 7)\r\n'
    'if "%FAKE_MODE%"=="slow" (echo fake-started & ping -n %FAKE_SECONDS% 127.0.0.1 >nul)\r\n'
    'echo {"fake":"%*"}\r\n'
    "echo to-stderr 1>&2\r\n"
    "exit /b 0\r\n"
)

# Attaches to the wrapper's console and sends it a console control event, the way Windows does
# when the window is closed or Ctrl+C / Ctrl+Break is pressed.
SEND_EVENT = textwrap.dedent("""
    import ctypes, sys
    k = ctypes.windll.kernel32
    HANDLER = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_uint)
    keep = HANDLER(lambda _event: 1)  # this helper ignores the event it broadcasts
    k.FreeConsole()
    if not k.AttachConsole(int(sys.argv[1])):
        sys.exit(3)
    k.SetConsoleCtrlHandler(keep, 1)
    sys.exit(0 if k.GenerateConsoleCtrlEvent(int(sys.argv[2]), 0) else 4)
""")


def _setup(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "nexus"
    root.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    uv = bin_dir / "uv.cmd"
    uv.write_text(FAKE_UV, encoding="ascii")
    return root, uv


def _command(root: Path, uv: Path | None, *extra: str) -> list[str]:
    cmd = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
           "-File", str(WRAPPER), "-Command", "health-check", "-Root", str(root)]
    if uv is not None:
        cmd += ["-Uv", str(uv)]
    return cmd + list(extra)


def _env(tmp_path: Path, **values: str) -> dict[str, str]:
    env = dict(os.environ)
    env["LOCALAPPDATA"] = str(tmp_path / "localappdata")
    env.update(values)
    return env


def _run(cmd: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, env=env, capture_output=True, text=True,  # noqa: S603
                          timeout=120, check=False)


def _hidden_console() -> dict[str, Any]:
    assert sys.platform == "win32"  # also tells the type checker on Linux CI
    info = subprocess.STARTUPINFO()
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    info.wShowWindow = 0  # SW_HIDE
    return {"creationflags": subprocess.CREATE_NEW_CONSOLE, "startupinfo": info}


def _log(root: Path) -> Path:
    return root / "data" / "logs" / "scheduler.log"


def _out(root: Path) -> Path:
    return root / "data" / "logs" / "scheduler-health-check.log"


def _markers(log: Path) -> list[dict[str, Any]]:
    if not log.exists():
        return []
    lines = log.read_text(encoding="utf-8").splitlines()
    return [json.loads(x) for x in lines if x.startswith('{"wrapper"')]


def _wait_for(log: Path, phase: str, timeout: float = 30.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = [m for m in _markers(log) if m["wrapper"] == phase]
        if found:
            return found[-1]
        time.sleep(0.2)
    raise AssertionError(f"no {phase!r} line in {log}")


def _wait_for_text(log: Path, needle: str, timeout: float = 30.0) -> None:
    """Wait until the fake uv has started: the wrapper's lock and console handler come first."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if log.exists() and needle in log.read_text(encoding="utf-8"):
            return
        time.sleep(0.2)
    raise AssertionError(f"{needle!r} never appeared in {log}")


def _alive(pid: int) -> bool:
    assert sys.platform == "win32"
    handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    code = ctypes.c_ulong()
    ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
    ctypes.windll.kernel32.CloseHandle(handle)
    return code.value == 259  # STILL_ACTIVE


def test_success_records_start_output_and_end(tmp_path: Path) -> None:
    root, uv = _setup(tmp_path)
    done = _run(_command(root, uv), _env(tmp_path, FAKE_MODE="ok"))
    assert done.returncode == 0, done.stderr
    text = _out(root).read_text(encoding="utf-8")
    assert '{"fake":"run --no-sync nexus health-check"}' in text
    assert "to-stderr" in text  # stderr is captured too
    assert "fake" not in _log(root).read_text(encoding="utf-8")  # wrapper lines only
    start, end = _markers(_log(root))
    assert start["wrapper"] == "start" and end["wrapper"] == "end"
    assert start["pid"] == end["pid"]
    for key in ("at", "cwd", "root", "uv", "user", "session", "timeout_s"):
        assert key in start, key
    assert start["root"] == str(root) and start["output"] == str(_out(root))
    assert end["exit"] == 0 and end["ctrl_handler"] is True
    assert "timeout" not in end and "error" not in end
    assert not text.startswith("\ufeff")  # UTF-8 without a BOM


def test_failing_command_exit_code_is_propagated(tmp_path: Path) -> None:
    root, uv = _setup(tmp_path)
    done = _run(_command(root, uv), _env(tmp_path, FAKE_MODE="fail"))
    assert done.returncode == 7
    assert "boom" in _out(root).read_text(encoding="utf-8")
    end = _markers(_log(root))[-1]
    assert end["wrapper"] == "end" and end["exit"] == 7


def test_timeout_stops_the_whole_process_tree(tmp_path: Path) -> None:
    root, uv = _setup(tmp_path)
    done = _run(_command(root, uv, "-TimeoutSeconds", "2"),
                _env(tmp_path, FAKE_MODE="slow", FAKE_SECONDS="30"))
    assert done.returncode == 124
    end = _markers(_log(root))[-1]
    assert end["wrapper"] == "end" and end["exit"] == 124 and end["timeout"] is True
    assert end["seconds"] < 25
    assert not _alive(int(end["child_pid"]))


@pytest.mark.parametrize(("event", "name"), [(0, "ctrl_c"), (1, "ctrl_break")])
def test_console_cancel_is_recorded_and_the_run_still_finishes(
        tmp_path: Path, event: int, name: str) -> None:
    assert sys.platform == "win32"
    root, uv = _setup(tmp_path)
    proc = subprocess.Popen(_command(root, uv),  # noqa: S603 - fixed arguments
                            env=_env(tmp_path, FAKE_MODE="slow", FAKE_SECONDS="6"),
                            **_hidden_console())
    try:
        _wait_for_text(_out(root), "fake-started")
        sender = subprocess.run(  # noqa: S603 - fixed arguments
            [sys.executable, "-c", SEND_EVENT, str(proc.pid), str(event)],
                                capture_output=True, timeout=30, check=False,
                                creationflags=subprocess.CREATE_NO_WINDOW)
        if sender.returncode == 3:
            pytest.skip("cannot attach to the wrapper's console here")
        assert sender.returncode == 0, sender.stderr
        assert proc.wait(timeout=60) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
    signal_line = _wait_for(_log(root), "signal")
    assert signal_line["event"] == name and signal_line["ignored"] is True
    end = _markers(_log(root))[-1]
    assert end["wrapper"] == "end" and end["exit"] == 0  # the command was not cut off
    assert '{"fake":' in _out(root).read_text(encoding="utf-8")


def test_missing_uv_is_a_wrapper_error_with_an_end_line(tmp_path: Path) -> None:
    root, _uv = _setup(tmp_path)
    done = _run(_command(root, tmp_path / "missing" / "uv.exe"), _env(tmp_path))
    assert done.returncode == 125
    end = _markers(_log(root))[-1]
    assert end["exit"] == 125 and "uv not found" in end["error"]


def test_missing_environment_is_reported_not_crashed(tmp_path: Path) -> None:
    root, _uv = _setup(tmp_path)
    env = _env(tmp_path)
    env.pop("USERPROFILE", None)
    env["PATH"] = str(Path(os.environ["SYSTEMROOT"]) / "System32")  # no uv on PATH
    done = _run(_command(root, None), env)
    assert done.returncode == 125
    end = _markers(_log(root))[-1]
    assert "USERPROFILE is not set" in end["error"]


def test_invalid_root_leaves_a_trace_in_local_app_data(tmp_path: Path) -> None:
    _root, uv = _setup(tmp_path)
    missing = tmp_path / "no-such-nexus"
    done = _run(_command(missing, uv), _env(tmp_path))
    assert done.returncode == 125
    fallback = tmp_path / "localappdata" / "NEXUS" / "scheduler-wrapper.log"
    start, end = _markers(fallback)
    assert start["root"] == str(missing)
    assert end["exit"] == 125 and "NEXUS folder not found" in end["error"]
    assert not missing.exists()


def test_interrupted_run_leaves_start_without_end_and_next_run_reports_it(
        tmp_path: Path) -> None:
    root, uv = _setup(tmp_path)
    proc = subprocess.Popen(_command(root, uv),  # noqa: S603
                            env=_env(tmp_path, FAKE_MODE="slow", FAKE_SECONDS="60"),
                            **_hidden_console())
    try:
        _wait_for_text(_out(root), "fake-started")
    finally:
        # What a hard stop by Windows looks like: the wrapper and its command, no cleanup.
        taskkill = Path(os.environ["SYSTEMROOT"]) / "System32" / "taskkill.exe"
        subprocess.run([str(taskkill), "/T", "/F", "/PID", str(proc.pid)],  # noqa: S603
                       capture_output=True, check=False)
        proc.wait(timeout=30)
    assert [m["wrapper"] for m in _markers(_log(root))] == ["start"]

    done = _run(_command(root, uv), _env(tmp_path, FAKE_MODE="ok"))
    assert done.returncode == 0
    end = _markers(_log(root))[-1]
    assert end["exit"] == 0
    unfinished = end["previous_run_unfinished"]
    assert unfinished["pid"] == proc.pid and unfinished["last_line"] == "start"

    done = _run(_command(root, uv), _env(tmp_path, FAKE_MODE="ok"))
    assert "previous_run_unfinished" not in _markers(_log(root))[-1]  # reported once


def test_concurrent_run_of_the_same_command_is_skipped(tmp_path: Path) -> None:
    root, uv = _setup(tmp_path)
    env = _env(tmp_path, FAKE_MODE="slow", FAKE_SECONDS="8")
    first = subprocess.Popen(_command(root, uv), env=env,  # noqa: S603
                             **_hidden_console())
    try:
        _wait_for_text(_out(root), "fake-started")
        second = _run(_command(root, uv), env)
        assert second.returncode == 3
        assert first.wait(timeout=60) == 0
    finally:
        if first.poll() is None:
            first.kill()
    phases = [(m["wrapper"], m["pid"]) for m in _markers(_log(root))]
    skipped = [pid for phase, pid in phases if phase == "skipped"]
    assert len(skipped) == 1 and skipped[0] != first.pid
    ends = {m["pid"]: m for m in _markers(_log(root)) if m["wrapper"] == "end"}
    assert ends[first.pid]["exit"] == 0
    assert ends[skipped[0]]["exit"] == 3 and ends[skipped[0]]["skipped"] is True


def test_wrapper_isolates_scratch_root_env_and_working_directory(tmp_path: Path) -> None:
    root = tmp_path / "scratch-nexus"
    root.mkdir()
    proj = tmp_path / "code-repo"
    proj.mkdir()
    (proj / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    uv = bin_dir / "uv.cmd"
    uv.write_text(
        "@echo off\r\n"
        'echo ROOT=%NEXUS_ROOT%\r\n'
        'echo DATA=%NEXUS_DATA_DIR%\r\n'
        'echo DB=%NEXUS_DATABASE_URL%\r\n'
        'echo CWD=%CD%\r\n'
        "exit /b 0\r\n",
        encoding="ascii",
    )
    env = _env(tmp_path)
    env["NEXUS_DATABASE_URL"] = "sqlite:///F:/Nexus/data/database/nexus.db"
    env["NEXUS_SCAN_ALLOWLIST"] = "restaurant,storeside,safeguard"
    env["NEXUS_WRITE_ALLOWLIST"] = "restaurant"
    env["NEXUS_BRANCH_PUSH_ENABLED"] = "true"
    env["NEXUS_DAILY_COMMIT"] = "true"
    env["NEXUS_AUTO_OPEN_PR"] = "true"
    env["NEXUS_AUTO_MERGE"] = "true"
    (root / ".env").write_text(
        "NEXUS_SCAN_ALLOWLIST=nexus-sandbox-fixture\n"
        "NEXUS_DAILY_COMMIT=false\n",
        encoding="utf-8",
    )
    uv.write_text(
        "@echo off\r\n"
        "echo ROOT=%NEXUS_ROOT%\r\n"
        "echo DATA=%NEXUS_DATA_DIR%\r\n"
        "echo DB=%NEXUS_DATABASE_URL%\r\n"
        "echo SCAN=%NEXUS_SCAN_ALLOWLIST%\r\n"
        "echo WRITE=%NEXUS_WRITE_ALLOWLIST%\r\n"
        "echo BP=%NEXUS_BRANCH_PUSH_ENABLED%\r\n"
        "echo DC=%NEXUS_DAILY_COMMIT%\r\n"
        "echo PR=%NEXUS_AUTO_OPEN_PR%\r\n"
        "echo MERGE=%NEXUS_AUTO_MERGE%\r\n"
        "echo CWD=%CD%\r\n"
        "exit /b 0\r\n",
        encoding="ascii",
    )
    done = _run(_command(root, uv, "-ProjectRoot", str(proj)), env)
    assert done.returncode == 0, done.stderr
    text = (root / "data" / "logs" / "scheduler-health-check.log").read_text(encoding="utf-8")
    assert f"ROOT={root}" in text
    assert f"DATA={root / 'data'}" in text
    assert "nexus.db" in text and "F:/Nexus/" not in text
    assert "SCAN=nexus-sandbox-fixture" in text
    assert "restaurant" not in text
    assert "WRITE=" in text and "WRITE=restaurant" not in text
    assert "BP=false" in text
    assert "DC=false" in text
    assert "PR=false" in text
    assert "MERGE=false" in text
    assert f"CWD={proj}" in text


@pytest.mark.parametrize("reused", [False, True])
def test_a_run_waits_for_an_update_and_finishes_one_that_was_cut_off(
        tmp_path: Path, reused: bool) -> None:
    """``reused``: after a restart another program has the process number of the updater."""
    root, uv = _setup(tmp_path)
    marker, recover = root / "data" / "UPDATING", tmp_path / "recover.py"
    recover.write_text("import pathlib, sys; pathlib.Path(sys.argv[2]).unlink()")
    started = switch.pid_started(os.getpid())
    assert started is not None
    marker.parent.mkdir(parents=True)
    marker.write_text(json.dumps({
        "pid": os.getpid(), "pid_started": started - 1 if reused else started,
        "python": sys.executable, "script": str(recover), "plan": str(marker)}))
    result = _run(_command(root, uv, "-TimeoutSeconds", "10"), _env(tmp_path, FAKE_MODE="ok"))
    assert marker.exists() is not reused
    assert (result.returncode == 0) is reused, result.stderr
    assert (_out(root).exists() and "fake" in _out(root).read_text("utf-8")) is reused
