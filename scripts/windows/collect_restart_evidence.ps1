<#
.SYNOPSIS
  One-shot evidence collector for the real reboot-recovery test (acceptance criterion 24).
.DESCRIPTION
  -Arm      records the current boot time in data\evidence\restart-armed.json and installs a
            per-user Startup shortcut that runs this script once at the next sign-in.
  (no flag) run by that shortcut: if Windows has not restarted since arming, it does nothing.
            Otherwise it waits for the sign-in health check to finish (at most -WaitSeconds),
            records what happened after the restart, writes it to
            data\evidence\restart-<time>\evidence.json, then disarms (arm file renamed to
            .done, shortcut removed).
  -Test     collects now, whatever the boot time, into data\evidence\restart-test-<time>, and
            leaves any arming in place. Proves the collector works before the real restart.
  -Disarm   removes the shortcut and the arm file without collecting.

  Read-only towards NEXUS: it runs `nexus doctor`, `nexus audit-verify` and `nexus jobs`, reads
  logs and task settings, and calls the local API and dashboard. It never changes a scheduled
  task, never restarts anything, and records no secrets (NEXUS output is already redacted).
#>
param(
    [string]$Root = (Resolve-Path "$PSScriptRoot\..\..").Path,
    [string]$Uv = (Join-Path $env:USERPROFILE ".local\bin\uv.exe"),
    [int]$WaitSeconds = 600,
    [switch]$Arm,
    [switch]$Disarm,
    [switch]$Test
)
$ErrorActionPreference = "Stop"
$evidenceDir = Join-Path $Root "data\evidence"
$armFile = Join-Path $evidenceDir "restart-armed.json"
$startupDir = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Startup"
$shortcutPath = Join-Path $startupDir "NEXUS restart evidence (one-shot).lnk"
$logDir = Join-Path $Root "data\logs"
$tasks = @("NEXUS AI daily cycle", "NEXUS AI health check")

function Get-BootTime { (Get-CimInstance Win32_OperatingSystem).LastBootUpTime }
$Inv = [Globalization.CultureInfo]::InvariantCulture
function Get-Iso([datetime]$t) { $t.ToString("yyyy-MM-dd'T'HH':'mm':'ss.fffzzz", $Inv) }
function ConvertFrom-Iso([string]$s) { [DateTimeOffset]::Parse($s, $Inv).LocalDateTime }

function Write-Utf8([string]$Path, [string]$Text) {
    [IO.File]::WriteAllText($Path, $Text, (New-Object Text.UTF8Encoding($false)))
}

if ($Disarm) {
    if (Test-Path -LiteralPath $shortcutPath) { Remove-Item -LiteralPath $shortcutPath -Force }
    if (Test-Path -LiteralPath $armFile) { Remove-Item -LiteralPath $armFile -Force }
    Write-Output "disarmed"
    exit 0
}

if ($Arm) {
    New-Item -ItemType Directory -Force -Path $evidenceDir | Out-Null
    $boot = Get-BootTime
    Write-Utf8 $armFile (@{ armed_at = (Get-Iso (Get-Date)); boot_before = (Get-Iso $boot);
                             shortcut = $shortcutPath } | ConvertTo-Json)
    $shell = New-Object -ComObject WScript.Shell
    $sc = $shell.CreateShortcut($shortcutPath)
    $sc.TargetPath = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
    $sc.Arguments = "-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass " +
                    "-File `"$PSCommandPath`" -Root `"$Root`" -Uv `"$Uv`""
    $sc.WorkingDirectory = $Root
    $sc.Description = "NEXUS: collect reboot-recovery evidence once after the next restart"
    $sc.WindowStyle = 7
    $sc.Save()
    Write-Output "armed: boot_before=$(Get-Iso $boot); shortcut=$shortcutPath"
    exit 0
}

$boot = Get-BootTime
if (-not $Test) {
    if (-not (Test-Path -LiteralPath $armFile)) { exit 0 }
    $armed = Get-Content -LiteralPath $armFile -Raw | ConvertFrom-Json
    if ((ConvertFrom-Iso $armed.boot_before) -ge $boot.AddSeconds(-5)) { exit 0 }  # no restart yet
}

function Read-Markers([datetime]$Since) {
    $path = Join-Path $logDir "scheduler.log"
    $out = @()
    if (-not (Test-Path -LiteralPath $path)) { return $out }
    $fs = [IO.File]::Open($path, "Open", "Read", "ReadWrite")
    try {
        $reader = New-Object IO.StreamReader($fs, [Text.Encoding]::UTF8)
        while ($null -ne ($line = $reader.ReadLine())) {
            if (-not $line.StartsWith('{"wrapper"')) { continue }
            try { $m = $line | ConvertFrom-Json } catch { continue }
            if ((ConvertFrom-Iso $m.at) -ge $Since) { $out += $m }
        }
    } finally { $fs.Dispose() }
    return $out
}

function Invoke-Nexus([string[]]$NexusArgs) {
    $psi = New-Object Diagnostics.ProcessStartInfo
    $psi.FileName = $Uv
    $psi.Arguments = "run --no-sync nexus " + ($NexusArgs -join " ")
    $psi.WorkingDirectory = $Root
    $psi.UseShellExecute = $false
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.CreateNoWindow = $true
    $p = [Diagnostics.Process]::Start($psi)
    $stdout = $p.StandardOutput.ReadToEndAsync()
    $stderr = $p.StandardError.ReadToEndAsync()
    if (-not $p.WaitForExit(300000)) { try { $p.Kill() } catch {} ; return @{ exit = 124; output = "timed out" } }
    $text = ($stdout.Result + $stderr.Result).Trim()
    if ($text.Length -gt 6000) { $text = $text.Substring($text.Length - 6000) }
    return @{ exit = $p.ExitCode; output = $text }
}

function Get-Http([string]$Url) {
    try {
        $r = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 10
        return @{ url = $Url; status = [int]$r.StatusCode }
    } catch {
        return @{ url = $Url; status = $null; error = $_.Exception.GetType().Name }
    }
}

# Wait for the sign-in health check to finish (its trigger has a 60 s delay), bounded.
$deadline = (Get-Date).AddSeconds($WaitSeconds)
do {
    $markers = @(Read-Markers $boot | Where-Object { $_.command -eq "health-check" })
    $ended = @($markers | Where-Object { $_.wrapper -eq "end" })
    if ($Test -or $ended.Count -gt 0) { break }
    Start-Sleep -Seconds 15
} while ((Get-Date) -lt $deadline)
Start-Sleep -Seconds ($(if ($Test) { 0 } else { 30 }))  # let the API and dashboard finish starting

$markers = @(Read-Markers $boot)
$taskInfo = foreach ($name in $tasks) {
    try {
        $t = Get-ScheduledTask -TaskName $name
        $i = $t | Get-ScheduledTaskInfo
        [ordered]@{
            name = $name; state = [string]$t.State
            last_run = $(if ($i.LastRunTime) { Get-Iso $i.LastRunTime } else { $null })
            last_result = ("0x{0:X}" -f $i.LastTaskResult)
            next_run = $(if ($i.NextRunTime) { Get-Iso $i.NextRunTime } else { $null })
            ac_only = [bool]$t.Settings.DisallowStartIfOnBatteries
            stop_on_battery = [bool]$t.Settings.StopIfGoingOnBatteries
            wake_to_run = [bool]$t.Settings.WakeToRun
            multiple_instances = [string]$t.Settings.MultipleInstances
            time_limit = [string]$t.Settings.ExecutionTimeLimit
            triggers = @($t.Triggers | ForEach-Object { [ordered]@{
                kind = $_.CimClass.CimClassName; start = $_.StartBoundary; delay = $_.Delay } })
            action = (($t.Actions | ForEach-Object { "$($_.Execute) $($_.Arguments)" }) -join " ; ")
        }
    } catch { [ordered]@{ name = $name; error = $_.Exception.Message } }
}

$hcLog = Join-Path $logDir "scheduler-health-check.log"
$hcLast = $null
if (Test-Path -LiteralPath $hcLog) {
    $fs = [IO.File]::Open($hcLog, "Open", "Read", "ReadWrite")
    try { $all = (New-Object IO.StreamReader($fs, [Text.Encoding]::UTF8)).ReadToEnd() } finally { $fs.Dispose() }
    $hcLast = ($all -split "`r?`n" | Where-Object { $_.StartsWith('{"status"') } | Select-Object -Last 1)
}

$envFile = Join-Path $Root ".env"
$apiPort = "8765"
if (Test-Path -LiteralPath $envFile) {
    $m = Select-String -LiteralPath $envFile -Pattern '^\s*NEXUS_API_PORT\s*=\s*(\d+)' | Select-Object -First 1
    if ($m) { $apiPort = $m.Matches[0].Groups[1].Value }
}

$docker = "unavailable"
try {
    $v = & docker info --format "{{.ServerVersion}}" 2>$null
    if ($LASTEXITCODE -eq 0 -and $v) { $docker = "running $v" }
} catch {}

$hcStarts = @($markers | Where-Object { $_.command -eq "health-check" -and $_.wrapper -eq "start" })
$hcEnds = @($markers | Where-Object { $_.command -eq "health-check" -and $_.wrapper -eq "end" })
$evidence = [ordered]@{
    kind = $(if ($Test) { "collector-test" } else { "post-restart" })
    collected_at = Get-Iso (Get-Date)
    boot_time = Get-Iso $boot
    boot_before = $(if (-not $Test) { $armed.boot_before } else { $null })
    user = "$env:USERDOMAIN\$env:USERNAME"
    health_check = [ordered]@{
        starts = $hcStarts.Count
        ends = $hcEnds.Count
        exit_codes = @($hcEnds | ForEach-Object { $_.exit })
        signals = @($markers | Where-Object { $_.wrapper -eq "signal" })
        skipped = @($markers | Where-Object { $_.wrapper -eq "skipped" })
        unfinished_reports = @($markers | Where-Object { $_.previous_run_unfinished })
        last_output = $hcLast
    }
    markers_since_boot = $markers
    tasks = $taskInfo
    doctor = Invoke-Nexus @("doctor")
    audit_verify = Invoke-Nexus @("audit-verify")
    jobs = Invoke-Nexus @("jobs")
    api = Get-Http "http://127.0.0.1:$apiPort/api/health"
    dashboard = Get-Http "http://127.0.0.1:3000/"
    docker = $docker
}

$stamp = (Get-Date).ToString("yyyyMMdd-HHmmss")
$outDir = Join-Path $evidenceDir ($(if ($Test) { "restart-test-$stamp" } else { "restart-$stamp" }))
New-Item -ItemType Directory -Force -Path $outDir | Out-Null
$outFile = Join-Path $outDir "evidence.json"
Write-Utf8 $outFile ($evidence | ConvertTo-Json -Depth 8)
Write-Output "evidence written: $outFile"

if (-not $Test) {
    Move-Item -LiteralPath $armFile -Destination "$armFile.done" -Force
    if (Test-Path -LiteralPath $shortcutPath) { Remove-Item -LiteralPath $shortcutPath -Force }
}
exit 0
