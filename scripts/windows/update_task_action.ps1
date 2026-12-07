<#
.SYNOPSIS
  Points the existing NEXUS scheduled tasks at scripts\windows\run_nexus_task.ps1.
.DESCRIPTION
  Changes only each task's action (the command it runs). Triggers, power conditions
  (DisallowStartIfOnBatteries, StopIfGoingOnBatteries), wake settings and the time limit are
  left exactly as they are, and the script prints them before and after so you can check.
#>
param(
    [string]$Root = (Resolve-Path "$PSScriptRoot\..\..").Path
)
$ErrorActionPreference = "Stop"
$uv = (Get-Command uv -ErrorAction Stop).Source
$runner = Join-Path $Root "scripts\windows\run_nexus_task.ps1"

function Show-TaskState([string]$Name) {
    $t = Get-ScheduledTask -TaskName $Name
    [pscustomobject]@{
        Task = $Name
        OnBatteries = "DisallowStart=$($t.Settings.DisallowStartIfOnBatteries) StopIfGoing=$($t.Settings.StopIfGoingOnBatteries)"
        Wake = $t.Settings.WakeToRun
        Limit = $t.Settings.ExecutionTimeLimit
        Triggers = ($t.Triggers | ForEach-Object { $_.CimClass.CimClassName + "@" + $_.StartBoundary }) -join "; "
        Action = ($t.Actions | ForEach-Object { "$($_.Execute) $($_.Arguments)" }) -join "; "
    }
}

$tasks = @{
    "NEXUS AI daily cycle"  = "-Command cycle"
    "NEXUS AI health check" = "-Command health-check -DelaySeconds 60"
}
foreach ($name in $tasks.Keys) {
    if (-not (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue)) {
        Write-Output "skip: '$name' is not registered"
        continue
    }
    Write-Output "before:"; Show-TaskState $name | Format-List
    $taskArgs = "-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass " +
        "-File `"$runner`" $($tasks[$name]) -Root `"$Root`" -Uv `"$uv`""
    $action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument $taskArgs `
        -WorkingDirectory $Root
    Set-ScheduledTask -TaskName $name -Action $action | Out-Null
    Write-Output "after:"; Show-TaskState $name | Format-List
}
