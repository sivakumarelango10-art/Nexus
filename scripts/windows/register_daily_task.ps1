<#
.SYNOPSIS
  Registers the NEXUS daily cycle in Windows Task Scheduler (runs as the current user).
.DESCRIPTION
  Runs `uv run nexus cycle` from the NEXUS folder every day at the given time. The task only runs
  while you are logged on, so it uses your existing `gh` login and Docker Desktop. Remove it with:
  Unregister-ScheduledTask -TaskName 'NEXUS AI daily cycle' -Confirm:$false
#>
param(
    [string]$Root = (Resolve-Path "$PSScriptRoot\..\..").Path,
    [string]$At = "02:00"
)
$ErrorActionPreference = "Stop"
$uv = (Get-Command uv -ErrorAction Stop).Source
$log = Join-Path $Root "data\logs\scheduler.log"
$command = "Set-Location -LiteralPath '$Root'; & '$uv' run nexus cycle *>> '$log'"
$action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -NonInteractive -WindowStyle Hidden -Command `"$command`""
$trigger = New-ScheduledTaskTrigger -Daily -At $At
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -DontStopOnIdleEnd `
    -ExecutionTimeLimit (New-TimeSpan -Hours 6) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName "NEXUS AI daily cycle" -Action $action -Trigger $trigger `
    -Settings $settings -Description "NEXUS AI: discover, scan, repair (policy-gated), merge gate" `
    -Force | Out-Null
Write-Output "Registered 'NEXUS AI daily cycle' at $At (log: $log)"
