<#
.SYNOPSIS
  Triggers of 'NEXUS AI health check' (dot-source this file; it defines one function).
.DESCRIPTION
  The health check notices a daily cycle (12:10 AM IST) that was missed, failed or cut off, and starts the
  catch-up in its own process. It runs:
    - at sign-in (after a restart or shutdown),
    - when Windows returns from sleep or hibernation (Power-Troubleshooter event 1).
  Neither is a time-based schedule: the only one is the daily cycle (owner request, 2026-12-23).
  While the PC stays on, the API's own loop does the same check every few minutes.
  The task's MultipleInstances=IgnoreNew keeps these from overlapping, and NEXUS itself claims
  each catch-up attempt in the database, so a day is never run twice.
#>
function New-NexusHealthCheckTriggers {
    param([string]$User = "$env:USERDOMAIN\$env:USERNAME")
    $logon = New-ScheduledTaskTrigger -AtLogOn -User $User
    $class = Get-CimClass -Namespace "Root/Microsoft/Windows/TaskScheduler" `
        -ClassName "MSFT_TaskEventTrigger"
    $wake = New-CimInstance -CimClass $class -ClientOnly
    $wake.Enabled = $true
    $wake.Subscription = '<QueryList><Query Id="0" Path="System"><Select Path="System">' +
        "*[System[Provider[@Name='Microsoft-Windows-Power-Troubleshooter'] and EventID=1]]" +
        '</Select></Query></QueryList>'
    return @($logon, $wake)
}
