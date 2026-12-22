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


def test_sign_in_check_starts_without_a_closable_window() -> None:
    # 2026-12-08 restart: the sign-in check got CTRL_CLOSE_EVENT 19 s after it started and ended
    # 0xC000013A. Its plain powershell.exe had been handed to Windows Terminal (default terminal
    # "Let Windows decide"), which opens a visible, closable window. Both registration paths
    # start the check through run_hidden.vbs (hidden, exit code passed through); the nightly
    # cycle's action is unchanged. Launcher behaviour: tests/unit/test_run_hidden.py.
    scripts = WRAPPER.parent
    for name in ("register_daily_task.ps1", "update_task_action.ps1"):
        text = (scripts / name).read_text(encoding="utf-8")
        assert 'Join-Path $Root "scripts\\windows\\run_hidden.vbs"' in text, name
        assert '-Execute "$env:SystemRoot\\System32\\wscript.exe"' in text, name
        assert "//B //Nologo `\"$hidden`\" powershell.exe" in text, name
        assert "conhost.exe" not in text, name  # --headless always returns 0
    daily = (scripts / "register_daily_task.ps1").read_text(encoding="utf-8")
    cycle = daily[: daily.index("if ($HealthCheckAtLogon)")]
    assert 'New-ScheduledTaskAction -Execute "powershell.exe"' in cycle
    assert "wscript" not in cycle


def test_health_check_runs_at_sign_in_and_on_wake() -> None:
    # 2026-12-09: the PC was shut down (hibernated) before 02:00 and opened at 09:33; the only
    # check was at sign-in. The check now also runs when Windows wakes, and both the setup
    # script and the live-update script take the triggers from one definition. 2026-12-23, owner
    # request: one time-based schedule only (the daily check at 00:10), so no hourly trigger.
    scripts = WRAPPER.parent
    triggers = (scripts / "health_check_triggers.ps1").read_bytes().decode("ascii")
    assert "New-ScheduledTaskTrigger -AtLogOn" in triggers
    assert "RepetitionInterval" not in triggers and "-Once" not in triggers
    assert "Microsoft-Windows-Power-Troubleshooter'] and EventID=1" in triggers
    register = (scripts / "register_daily_task.ps1").read_text(encoding="utf-8")
    assert "-Trigger $checkTriggers" in register
    assert "New-ScheduledTaskTrigger -Daily -At $At" in register
    assert '$At = "00:10"' in register
    update = (scripts / "update_health_check_triggers.ps1").read_bytes().decode("ascii")
    assert 'Get-ScheduledTask -TaskName $name' in update and '"NEXUS AI health check"' in update
    assert "Export-ScheduledTask" in update  # backup before the change
    assert update.index("Export-ScheduledTask") < update.index("Set-ScheduledTask")
    assert "SupportsShouldProcess" in update  # -WhatIf
    for forbidden in ("NEXUS AI daily cycle\"", "-Settings", "-Action", "Unregister"):
        assert forbidden not in update, forbidden  # triggers only, never the cycle task


def test_restart_evidence_collector_is_read_only_and_one_shot() -> None:
    path = WRAPPER.parent / "collect_restart_evidence.ps1"
    text = path.read_bytes().decode("ascii")  # PowerShell 5.1 reads BOM-less files as ANSI
    # never changes tasks, never restarts or stops anything, never syncs the environment
    for forbidden in ("Register-ScheduledTask", "Set-ScheduledTask", "Unregister-ScheduledTask",
                      "Restart-Computer", "Stop-Computer", "shutdown", "Stop-Process",
                      "uv sync", "run nexus cycle"):
        assert forbidden.lower() not in text.lower(), forbidden
    assert "run --no-sync nexus" in text
    # does nothing unless armed and the boot time changed; disarms itself after collecting
    assert "if (-not (Test-Path -LiteralPath $armFile)) { exit 0 }" in text
    assert "AddSeconds(-5)) { exit 0 }  # no restart yet" in text
    assert 'Move-Item -LiteralPath $armFile -Destination "$armFile.done"' in text
    assert "Remove-Item -LiteralPath $shortcutPath" in text
    assert "InvariantCulture" in text  # boot times compare the same in every locale


def test_scratch_daily_task_registration_isolates_from_production() -> None:
    reg = (WRAPPER.parent / "register_daily_task.ps1").read_text(encoding="utf-8")
    assert "[switch]$Scratch" in reg
    assert "01:00" in reg
    assert "NEXUS AI Scratch daily cycle" in reg
    assert "refuses the production root" in reg
