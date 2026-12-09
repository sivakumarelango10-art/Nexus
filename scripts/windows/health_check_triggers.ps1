<#
.SYNOPSIS
  Triggers of 'NEXUS AI health check' (dot-source this file; it defines one function).
.DESCRIPTION
  The health check notices a 02:00 IST cycle that was missed, failed or cut off, and starts the
  catch-up in its own process. It runs:
    - at sign-in (after a restart or shutdown),
    - every hour (a PC that stays on and signed in but missed the run, or a failed run waiting
      for its retry; Task Scheduler starts a missed hourly run when the PC is on again),
    - when Windows returns from sleep or hibernation (Power-Troubleshooter event 1).
  The task's MultipleInstances=IgnoreNew keeps these from overlapping, and NEXUS itself claims
  each catch-up attempt in the database, so a day is never run twice.
#>
function New-NexusHealthCheckTriggers {
    param([string]$User = "$env:USERDOMAIN\$env:USERNAME")
    $logon = New-ScheduledTaskTrigger -AtLogOn -User $User
    # Midnight IST start, repeated hourly with no end.
    $hourly = New-ScheduledTaskTrigger -Once -At ([datetime]::Today) `
        -RepetitionInterval (New-TimeSpan -Hours 1)
    $class = Get-CimClass -Namespace "Root/Microsoft/Windows/TaskScheduler" `
        -ClassName "MSFT_TaskEventTrigger"
    $wake = New-CimInstance -CimClass $class -ClientOnly
    $wake.Enabled = $true
    $wake.Subscription = '<QueryList><Query Id="0" Path="System"><Select Path="System">' +
        "*[System[Provider[@Name='Microsoft-Windows-Power-Troubleshooter'] and EventID=1]]" +
        '</Select></Query></QueryList>'
    return @($logon, $hourly, $wake)
}
