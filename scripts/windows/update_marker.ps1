<#
.SYNOPSIS
  Dot-sourced: tells whether the updater named in data\UPDATING is still running.
.DESCRIPTION
  Windows gives the number of an ended process to a new one, above all after a restart. So the
  time the process started must match too. A process whose start time this user may not read is
  not the updater, which runs as this user. Keep in step with pid_running in
  backend/nexus/updater/switch.py.
#>
function Test-NexusUpdaterRunning($Update) {
    if (-not $Update.pid) { return $false }
    $process = Get-Process -Id $Update.pid -ErrorAction SilentlyContinue
    if ($null -eq $process) { return $false }
    if (-not $Update.pid_started) { return $true }  # written by an older version
    try { return "$($process.StartTime.ToFileTimeUtc())" -eq "$($Update.pid_started)" }
    catch { return $false }
}
