<#
.SYNOPSIS
  Points the existing NEXUS scheduled tasks at scripts\windows\run_nexus_task.ps1.
.DESCRIPTION
  Changes only each task's action (the command it runs). Triggers, power conditions
  (DisallowStartIfOnBatteries, StopIfGoingOnBatteries), wake settings and the time limit are
  left exactly as they are, and the script prints them before and after so you can check.
#>
param(
    [string]$Root = (Resolve-Path "$PSScriptRoot\..\..").Path,
    # Change only this task (for example 'NEXUS AI health check'); default: both.
    [string]$Only = ""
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
# The sign-in check starts through run_hidden.vbs: at sign-in Windows hands a plain
# powershell.exe to Windows Terminal, whose window can be closed (0xC000013A, see that file).
$hidden = Join-Path $Root "scripts\windows\run_hidden.vbs"
foreach ($name in $tasks.Keys) {
    if ($Only -and $name -ne $Only) { continue }
    if (-not (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue)) {
        Write-Output "skip: '$name' is not registered"
        continue
    }
    Write-Output "before:"; Show-TaskState $name | Format-List
    $taskArgs = "-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass " +
        "-File `"$runner`" $($tasks[$name]) -Root `"$Root`" -Uv `"$uv`""
    if ($name -eq "NEXUS AI health check") {
        $action = New-ScheduledTaskAction -Execute "$env:SystemRoot\System32\wscript.exe" `
            -Argument "//B //Nologo `"$hidden`" powershell.exe $taskArgs" -WorkingDirectory $Root
    } else {
        $action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument $taskArgs `
            -WorkingDirectory $Root
    }
    Set-ScheduledTask -TaskName $name -Action $action | Out-Null
    Write-Output "after:"; Show-TaskState $name | Format-List
}
