"""Static checks on the Windows scripts the scheduled tasks run."""

from __future__ import annotations

import re
from pathlib import Path

WRAPPER = Path(__file__).resolve().parents[2] / "scripts" / "windows" / "run_nexus_task.ps1"


def test_scheduled_runs_never_sync_the_environment() -> None:
    # The always-running API holds .venv\Scripts\nexus.exe. If a scheduled `uv run` tried to
    # reinstall the project (after a pull or a pyproject.toml change), it would fail with
    # os error 32 and the nightly cycle would never start.
    source = WRAPPER.read_text(encoding="utf-8")
    runs = re.findall(r'"run\b[^"]*"', source)
    assert runs, "no uv run command found in the wrapper"
    for command in runs:
        assert "--no-sync" in command, command
    assert any("nexus cycle --scheduled" in c for c in runs)
    assert any("nexus health-check" in c for c in runs)


def test_wrapper_leaves_a_trace_when_windows_stops_the_run() -> None:
    # 2026-12-07: the sign-in health check ended with 0xC000013A after a real reboot and left
    # nothing in scheduler.log (the command prints only when it finishes), and the Task
    # Scheduler history log is off on this PC. The wrapper writes a "start" line before the
    # command and an "end" line in a finally block. Behaviour: tests/unit/test_task_wrapper.py.
    source = WRAPPER.read_text(encoding="utf-8")
    start = source.index('Write-Marker "start"')
    assert start < source.index("Start-Sleep") < source.index("Process]::Start(")
    finally_at = source.index("} finally {\n    $extra[\"exit\"]")
    assert source.index("WaitForExit(") < finally_at < source.index('Write-Marker "end"')
    assert "UTF8Encoding($false)" in source  # same UTF-8 (no BOM) as the redirected output
    assert "Add-Content" not in source and "Out-File" not in source
    # Every writer of scheduler.log shares it; the command's own output has its own file.
    assert "[IO.FileShare]::ReadWrite" in source and "FileShare.ReadWrite" in source
    assert ">> `\"$out`\"" in source and ">> `\"$log`\"" not in source
    assert "CreateNoWindow = $true" in source
