<#
.SYNOPSIS
  Registers the NEXUS daily cycle in Windows Task Scheduler (runs as the current user).
.DESCRIPTION
  Runs `uv run nexus cycle --scheduled` from the NEXUS folder every day at the given time. The task
  only runs while you are logged on, so it uses your existing `gh` login and Docker Desktop.
  With -HealthCheckAtLogon it also registers 'NEXUS AI health check', which runs
  `uv run nexus health-check` at sign-in, every hour and on wake from sleep or hibernation
  (health_check_triggers.ps1): it reports a cycle that was cut off (interrupted), failed or never
  started (missed), and starts the automatic catch-up in its own process.
  With -WakeToRun the task may wake the PC from sleep (not from shutdown or hibernate on most
  PCs). Windows only honours that when the power plan allows wake timers:
  Settings > System > Power > "Allow wake timers" (or powercfg ... RTCWAKE).
  Keep -At in step with NEXUS_CYCLE_TIME in .env (missed-run detection uses that time).
  The task only starts on mains power (Windows default DisallowStartIfOnBatteries); this script
  does not change that. To change only the command of tasks that already exist, keeping their
  triggers and power settings, run scripts\windows\update_task_action.ps1.
  Remove them with:
  Unregister-ScheduledTask -TaskName 'NEXUS AI daily cycle' -Confirm:$false
  Unregister-ScheduledTask -TaskName 'NEXUS AI health check' -Confirm:$false
#>
param(
    [string]$Root = (Resolve-Path "$PSScriptRoot\..\..").Path,
    [string]$At = "02:00",
    [switch]$HealthCheckAtLogon,
    [switch]$WakeToRun
)
$ErrorActionPreference = "Stop"
$uv = (Get-Command uv -ErrorAction Stop).Source
$log = Join-Path $Root "data\logs\scheduler.log"
$runner = Join-Path $Root "scripts\windows\run_nexus_task.ps1"
# run_nexus_task.ps1 keeps the log UTF-8 and makes the task's Last Run Result the NEXUS exit code
# (0 ok, 1 failed, 2 work postponed because Docker was down, 3 skipped).
$taskArgs = "-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass " +
    "-File `"$runner`" -Command cycle -Root `"$Root`" -Uv `"$uv`""
$action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument $taskArgs `
    -WorkingDirectory $Root
$trigger = New-ScheduledTaskTrigger -Daily -At $At
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -DontStopOnIdleEnd `
    -ExecutionTimeLimit (New-TimeSpan -Hours 6) -MultipleInstances IgnoreNew -WakeToRun:$WakeToRun
Register-ScheduledTask -TaskName "NEXUS AI daily cycle" -Action $action -Trigger $trigger `
    -Settings $settings -Description "NEXUS AI: discover, scan, repair (policy-gated), merge gate" `
    -Force | Out-Null
Write-Output "Registered 'NEXUS AI daily cycle' at $At (wake to run: $([bool]$WakeToRun); log: $log)"

if ($HealthCheckAtLogon) {
    # Started through run_hidden.vbs so the console has no window: at sign-in Windows would hand
    # a plain powershell.exe to Windows Terminal, whose window can be closed (0xC000013A).
    $hidden = Join-Path $Root "scripts\windows\run_hidden.vbs"
    $checkArgs = "//B //Nologo `"$hidden`" powershell.exe -NoProfile -NonInteractive " +
        "-WindowStyle Hidden -ExecutionPolicy Bypass " +
        "-File `"$runner`" -Command health-check -Root `"$Root`" -Uv `"$uv`" -DelaySeconds 60"
    $checkAction = New-ScheduledTaskAction -Execute "$env:SystemRoot\System32\wscript.exe" `
        -Argument $checkArgs -WorkingDirectory $Root
    . (Join-Path $PSScriptRoot "health_check_triggers.ps1")
    $checkTriggers = New-NexusHealthCheckTriggers
    $checkSettings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 10) `
        -MultipleInstances IgnoreNew
    Register-ScheduledTask -TaskName "NEXUS AI health check" -Action $checkAction `
        -Trigger $checkTriggers -Settings $checkSettings -Force `
        -Description ("NEXUS AI: detect missed, failed or interrupted 02:00 IST cycles and " +
            "start the catch-up (sign-in, hourly, wake)") | Out-Null
    Write-Output "Registered 'NEXUS AI health check' at sign-in, hourly and on wake"
}
