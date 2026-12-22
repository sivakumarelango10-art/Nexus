<#
.SYNOPSIS
  Gives the existing 'NEXUS AI health check' task its sign-in and wake triggers (and no other).
.DESCRIPTION
  Changes only that task's triggers: its command, power settings and 10-minute limit stay as
  they are, and 'NEXUS AI daily cycle' (12:10 AM IST, mains power only, wake timer) is not
  touched. The task definition is exported to data\backups\tasks first, so it can be put back
  with: Register-ScheduledTask -TaskName 'NEXUS AI health check' -Xml (Get-Content <file> -Raw) -Force
  Use -WhatIf to see the triggers without changing anything.
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param([string]$Root = (Resolve-Path "$PSScriptRoot\..\..").Path)
$ErrorActionPreference = "Stop"
$name = "NEXUS AI health check"
$task = Get-ScheduledTask -TaskName $name
. (Join-Path $PSScriptRoot "health_check_triggers.ps1")
$triggers = New-NexusHealthCheckTriggers -User $task.Principal.UserId
if ($PSCmdlet.ShouldProcess($name, "set sign-in and wake triggers")) {
    $backupDir = Join-Path $Root "data\backups\tasks"
    New-Item -ItemType Directory -Force -Path $backupDir | Out-Null
    $stamp = Get-Date -Format "yyyyMMdd-HHmmss"
    $backup = Join-Path $backupDir ("NEXUS-AI-health-check-$stamp.xml")
    Export-ScheduledTask -TaskName $name | Out-File -FilePath $backup -Encoding utf8
    Set-ScheduledTask -TaskName $name -Trigger $triggers | Out-Null
    Write-Output "Backed up to $backup"
}
(Get-ScheduledTask -TaskName $name).Triggers | ForEach-Object {
    Write-Output ("{0}: {1}" -f $_.CimClass.CimClassName, $(if ($_.Repetition.Interval) {
        "every $($_.Repetition.Interval)" } elseif ($_.Subscription) { "on wake" } else { "at sign-in" }))
}
