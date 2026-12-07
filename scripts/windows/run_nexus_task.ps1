<#
.SYNOPSIS
  Runs one NEXUS command for Task Scheduler and appends its output to data\logs\scheduler.log.
.DESCRIPTION
  cmd.exe does the redirection, so the log stays UTF-8 and Windows PowerShell 5.1 does not wrap
  the program's stderr lines in NativeCommandError records. (Before this script the task ran the
  command inline with `*>>`: the log was written as UTF-16 and the task reported "Last Run
  Result 1" even when the cycle had succeeded.)
  The task's Last Run Result is the NEXUS exit code:
    cycle:        0 ok, 1 failed or jobs failed, 2 finished with work postponed (Docker was
                  unavailable), 3 skipped (another cycle was running)
    health-check: 0
#>
param(
    [ValidateSet("cycle", "health-check")][string]$Command = "cycle",
    [string]$Root = (Resolve-Path "$PSScriptRoot\..\..").Path,
    [string]$Uv = "",
    [int]$DelaySeconds = 0
)
$ErrorActionPreference = "Stop"
if (-not $Uv) {
    $found = Get-Command uv -ErrorAction SilentlyContinue
    $Uv = if ($found) { $found.Source } else { Join-Path $env:USERPROFILE ".local\bin\uv.exe" }
}
$log = Join-Path $Root "data\logs\scheduler.log"
New-Item -ItemType Directory -Force -Path (Split-Path $log) | Out-Null
# One JSON line before and after the command (UTF-8, no BOM), so a run that Windows stops
# early (sign-out, shutdown, time limit) still leaves a trace: a "start" with no "end".
$utf8 = New-Object System.Text.UTF8Encoding($false)
function Write-Marker([string]$Phase, [hashtable]$Extra = @{}) {
    $entry = @{ wrapper = $Phase; command = $Command; pid = $PID;
                at = (Get-Date).ToString("o") } + $Extra
    [IO.File]::AppendAllText($log, ($entry | ConvertTo-Json -Compress) + "`n", $utf8)
}
Write-Marker "start" @{ delay_s = $DelaySeconds }
if ($DelaySeconds -gt 0) { Start-Sleep -Seconds $DelaySeconds }
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"
# --no-sync: a scheduled run never installs anything. The API (`nexus serve`) keeps
# .venv\Scripts\nexus.exe open, so a reinstall after `git pull` or a pyproject.toml change would
# fail with "os error 32" and the cycle would not start. Upgrades run `uv sync` by hand
# (docs/DEPLOYMENT.md §4).
$uvArgs = if ($Command -eq "cycle") { "run --no-sync nexus cycle --scheduled" } else { "run --no-sync nexus health-check" }
# /s: cmd strips exactly the outer pair of quotes, so quoted paths with spaces survive.
$line = "/d /s /c `"`"$Uv`" $uvArgs >> `"$log`" 2>&1`""
$p = Start-Process -FilePath "cmd.exe" -ArgumentList $line -WorkingDirectory $Root `
    -WindowStyle Hidden -PassThru
$null = $p.Handle  # makes ExitCode available after the process exits (PowerShell 5.1)
$p.WaitForExit()
Write-Marker "end" @{ exit = $p.ExitCode }
exit $p.ExitCode
