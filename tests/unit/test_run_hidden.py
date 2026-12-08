"""Runs scripts/windows/run_hidden.vbs for real (Windows only).

The sign-in health-check task starts through this launcher so its console has no window that
Windows Terminal could show and someone could close (docs/operations/REAL_REBOOT_VERIFICATION.md,
restart 2). The task's Last Run Result must still be the program's exit code.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows Script Host launcher")

LAUNCHER = Path(__file__).resolve().parents[2] / "scripts" / "windows" / "run_hidden.vbs"
ECHO = ("import json, sys; open(sys.argv[1], 'w').write(json.dumps(sys.argv[2:]));"
        " sys.exit(int(sys.argv[2]))")


def _launch(*args: str) -> int:
    # wscript reads its own command line literally between quotes, as Task Scheduler passes it
    line = f'wscript.exe //B //Nologo "{LAUNCHER}" ' + " ".join(
        f'"{a}"' if " " in a or not a else a for a in args)
    return subprocess.run(line, check=False, timeout=60).returncode  # noqa: S603


def test_passes_arguments_and_exit_code_through(tmp_path: Path) -> None:
    script = tmp_path / "echo prog.py"
    script.write_text(ECHO, encoding="utf-8")
    out = tmp_path / "out dir" / "args.json"
    out.parent.mkdir()
    args = ["7", "two words", "C:\\path with space\\", "-Root", "F:\\Nexus", "plain"]
    assert _launch(sys.executable, str(script), str(out), *args) == 7
    assert json.loads(out.read_text(encoding="utf-8")) == args


def test_zero_exit_code_stays_zero(tmp_path: Path) -> None:
    script = tmp_path / "echo.py"
    script.write_text(ECHO, encoding="utf-8")
    assert _launch(sys.executable, str(script), str(tmp_path / "a.json"), "0") == 0


def test_a_program_that_cannot_start_is_126(tmp_path: Path) -> None:
    assert _launch(str(tmp_path / "missing.exe")) == 126
    assert _launch() == 126
