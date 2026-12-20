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
    [string]$At = "",
    [string]$TaskName = "",
    [string]$HealthCheckTaskName = "",
    [switch]$Scratch,
    [switch]$HealthCheckAtLogon,
    [switch]$WakeToRun
)
$ErrorActionPreference = "Stop"
$codeRoot = (Resolve-Path "$PSScriptRoot\..\..").Path
if ($Scratch) {
    if ($Root.TrimEnd('\').ToLowerInvariant() -eq $codeRoot.TrimEnd('\').ToLowerInvariant()) {
        throw "Scratch task registration refuses the production root ($codeRoot). Pass -Root F:\Nexus-E2E."
    }
    if (-not $At) { $At = "01:00" }
    if (-not $TaskName) { $TaskName = "NEXUS AI Scratch daily cycle" }
    if (-not $HealthCheckTaskName) { $HealthCheckTaskName = "NEXUS AI Scratch health check" }
    if ($TaskName -eq "NEXUS AI daily cycle" -or $HealthCheckTaskName -eq "NEXUS AI health check") {
        throw "Scratch task registration must not overwrite production scheduled task names."
    }
} else {
    if (-not $At) { $At = "02:00" }
    if (-not $TaskName) { $TaskName = "NEXUS AI daily cycle" }
    if (-not $HealthCheckTaskName) { $HealthCheckTaskName = "NEXUS AI health check" }
}
$uv = (Get-Command uv -ErrorAction Stop).Source
$log = Join-Path $Root "data\logs\scheduler.log"
$runner = Join-Path $Root "scripts\windows\run_nexus_task.ps1"
if (-not (Test-Path -LiteralPath $runner)) {
    $runner = Join-Path $codeRoot "scripts\windows\run_nexus_task.ps1"
}
# run_nexus_task.ps1 keeps the log UTF-8 and makes the task's Last Run Result the NEXUS exit code
# (0 ok, 1 failed, 2 work postponed because Docker was down, 3 skipped).
$taskArgs = "-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass " +
    "-File `"$runner`" -Command cycle -Root `"$Root`" -ProjectRoot `"$codeRoot`" -Uv `"$uv`""
$action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument $taskArgs `
    -WorkingDirectory $codeRoot
$trigger = New-ScheduledTaskTrigger -Daily -At $At
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -DontStopOnIdleEnd `
    -ExecutionTimeLimit (New-TimeSpan -Hours 6) -MultipleInstances IgnoreNew -WakeToRun:$WakeToRun
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
    -Settings $settings -Description "NEXUS AI: discover, scan, repair (policy-gated), merge gate" `
    -Force | Out-Null
Write-Output "Registered '$TaskName' at $At (wake to run: $([bool]$WakeToRun); log: $log)"

if ($HealthCheckAtLogon) {
    # Started through run_hidden.vbs so the console has no window: at sign-in Windows would hand
    # a plain powershell.exe to Windows Terminal, whose window can be closed (0xC000013A).
    $hidden = Join-Path $Root "scripts\windows\run_hidden.vbs"
    if (-not (Test-Path -LiteralPath $hidden)) {
        $hidden = Join-Path $codeRoot "scripts\windows\run_hidden.vbs"
    }
    $checkArgs = "//B //Nologo `"$hidden`" powershell.exe -NoProfile -NonInteractive " +
        "-WindowStyle Hidden -ExecutionPolicy Bypass " +
        "-File `"$runner`" -Command health-check -Root `"$Root`" -ProjectRoot `"$codeRoot`" -Uv `"$uv`" -DelaySeconds 60"
    $checkAction = New-ScheduledTaskAction -Execute "$env:SystemRoot\System32\wscript.exe" `
        -Argument $checkArgs -WorkingDirectory $codeRoot
    . (Join-Path $PSScriptRoot "health_check_triggers.ps1")
    $checkTriggers = New-NexusHealthCheckTriggers
    $checkSettings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 10) `
        -MultipleInstances IgnoreNew
    Register-ScheduledTask -TaskName $HealthCheckTaskName -Action $checkAction `
        -Trigger $checkTriggers -Settings $checkSettings -Force `
        -Description ("NEXUS AI: detect missed, failed or interrupted $At IST cycles and " +
            "start the catch-up (sign-in, hourly, wake)") | Out-Null
    Write-Output "Registered '$HealthCheckTaskName' at sign-in, hourly and on wake"
}
