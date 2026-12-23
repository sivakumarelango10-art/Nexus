<#
.SYNOPSIS
  Runs one NEXUS command for Task Scheduler. The command's output goes to
  data\logs\scheduler-<command>.log; this wrapper's own lines go to data\logs\scheduler.log.
.DESCRIPTION
  cmd.exe does the redirection, so the output stays UTF-8 and Windows PowerShell 5.1 does not wrap
  the program's stderr lines in NativeCommandError records. (Before this script the task ran the
  command inline with `*>>`: the log was written as UTF-16 and the task reported "Last Run
  Result 1" even when the cycle had succeeded.)

  cmd's `>>` keeps its file open with read-only sharing for the whole run, so nothing else can
  write to it until the command ends. Each command therefore has its own output file (the cycle
  and the sign-in check can overlap; two runs of one command cannot, see the lock below), and
  scheduler.log is only ever opened for a moment, with shared access, by every writer.

  Every run leaves JSON lines (UTF-8, no BOM) in data\logs\scheduler.log:
    {"wrapper":"start", ...}   before anything else: time, pid, identity, session, paths
    {"wrapper":"signal", ...}  Windows sent this console a control event (ctrl_c, ctrl_break,
                               close, logoff, shutdown): the reason a run was cut off
    {"wrapper":"skipped", ...} the same command was already running (exit 3)
    {"wrapper":"end", ...}     in a finally block: exit code, seconds, timeout or wrapper error
  A "start" with no "end" means Windows killed the wrapper itself; the "signal" line says how.
  (2026-12-07: after a real restart the sign-in health check ended with 0xC000013A,
  STATUS_CONTROL_C_EXIT, and left nothing behind. A Task Scheduler stop gives 0x41306 instead.)

  The command runs in its own hidden console (CreateNoWindow), so a console event sent to this
  wrapper (a closed window, Ctrl+C) does not stop the NEXUS run, and the wrapper ignores
  Ctrl+C and Ctrl+Break so it can still record the result. It is bounded by -TimeoutSeconds:
  after that the whole process tree is stopped and the exit code is 124.

  The task's Last Run Result is the exit code:
    cycle:        0 ok, 1 failed or jobs failed, 2 finished with work postponed (Docker was
                  unavailable), 3 skipped (another cycle was running)
    health-check: 0 checked, 5 could not check (database not ready, a check failed)
    wrapper:      3 skipped (this command's wrapper is already running), 124 timed out,
                  125 the wrapper could not start the command (bad -Root, uv not found)
#>
param(
    [ValidateSet("cycle", "health-check")][string]$Command = "cycle",
    [string]$Root = "",
    [string]$ProjectRoot = "",
    [string]$Uv = "",
    [int]$DelaySeconds = 0,
    [int]$TimeoutSeconds = 0
)
$ErrorActionPreference = "Stop"
$started = Get-Date
$utf8 = New-Object System.Text.UTF8Encoding($false)
$codeRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
if (-not $Root) { $Root = $codeRoot }
if (-not $ProjectRoot) {
    $ProjectRoot = if (Test-Path -LiteralPath (Join-Path $Root "pyproject.toml")) { $Root } else { $codeRoot }
}
if ($TimeoutSeconds -le 0) {
    # Below the tasks' own limits (cycle 6 h, sign-in check 10 min), so the end line is written.
    $TimeoutSeconds = if ($Command -eq "cycle") { 21000 } else { 540 }
}
$rootOk = Test-Path -LiteralPath $Root -PathType Container
if ($rootOk) {
    $Root = (Resolve-Path -LiteralPath $Root).Path
    $log = Join-Path $Root "data\logs\scheduler.log"
    $out = Join-Path $Root "data\logs\scheduler-$Command.log"
} else {
    # No NEXUS folder to log into: leave the trace where the owner can still find it.
    $base = if ($env:LOCALAPPDATA) { $env:LOCALAPPDATA } else { [IO.Path]::GetTempPath() }
    $log = Join-Path $base "NEXUS\scheduler-wrapper.log"
    $out = ""
}

function Write-Marker([string]$Phase, [hashtable]$Extra = @{}) {
    $entry = [ordered]@{ wrapper = $Phase; command = $Command; pid = $PID;
                         at = (Get-Date).ToString("o") }
    foreach ($k in $Extra.Keys) { $entry[$k] = $Extra[$k] }
    try {
        New-Item -ItemType Directory -Force -Path (Split-Path $log) | Out-Null
        # FileShare.ReadWrite: a running command's `>>` keeps the log open for writing, and a
        # plain append would be refused (and the line lost) for as long as that run lasts.
        $bytes = $utf8.GetBytes(($entry | ConvertTo-Json -Compress) + "`n")
        $fs = New-Object IO.FileStream($log, [IO.FileMode]::Append, [IO.FileAccess]::Write,
                                       [IO.FileShare]::ReadWrite)
        try { $fs.Write($bytes, 0, $bytes.Length) } finally { $fs.Dispose() }
    } catch { }  # a log write must never be the reason a run fails
}

# An earlier wrapper of this command that left a "start" or "signal" but no "end": Windows
# stopped it before it could finish (the 2026-12-07 sign-in check). Reported on the next run.
function Get-UnfinishedRun {
    try {
        $fs = New-Object IO.FileStream($log, [IO.FileMode]::Open, [IO.FileAccess]::Read,
                                       [IO.FileShare]::ReadWrite)
        try {
            $fs.Seek([Math]::Max(0, $fs.Length - 262144), [IO.SeekOrigin]::Begin) | Out-Null
            $tail = (New-Object IO.StreamReader($fs, $utf8)).ReadToEnd()
        } finally { $fs.Dispose() }
        # Per wrapper process, its last line. This run holds the lock, so any other wrapper of
        # this command whose last line is not "end" is no longer running.
        $lastByPid = [ordered]@{}
        foreach ($line in $tail -split "`n") {
            if ($line.StartsWith('{"wrapper"') -and $line.Contains("`"command`":`"$Command`"")) {
                try { $m = $line | ConvertFrom-Json } catch { continue }
                if ($m.pid -eq $PID) { continue }
                # A run that got as far as its "end" line already reported anything before it.
                if ($m.wrapper -eq "end" -and -not $m.skipped) { $lastByPid.Clear(); continue }
                $lastByPid.Remove("$($m.pid)"); $lastByPid["$($m.pid)"] = $m
            }
        }
        $last = $null
        foreach ($m in $lastByPid.Values) { if ($m.wrapper -in @("start", "signal")) { $last = $m } }
        if ($last) {
            $info = @{ pid = $last.pid; at = $last.at; last_line = $last.wrapper }
            if ($last.wrapper -eq "signal") { $info["event"] = $last.event }
            return $info
        }
    } catch { }
    return $null
}

# Record console control events. The handler is plain C#: it runs on a thread Windows creates,
# without PowerShell. Ctrl+C and Ctrl+Break are ignored (nobody types into a scheduled task);
# close, logoff and shutdown cannot be refused, so the line is the last thing written.
# Installed right after the start line (compiling it takes a second or two).
function Install-CtrlHandler {
  try {
    if (-not ("NexusTaskConsole" -as [type])) {
        Add-Type -TypeDefinition @"
using System;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
public static class NexusTaskConsole {
    delegate bool HandlerRoutine(uint ctrlType);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool SetConsoleCtrlHandler(HandlerRoutine handler, bool add);
    static HandlerRoutine keep;
    static string logPath, command;
    static int pid;
    public static bool Install(string log, string cmd, int processId) {
        logPath = log; command = cmd; pid = processId;
        keep = new HandlerRoutine(OnEvent);
        // A parent can pass on "ignore Ctrl+C" to its children; turn it off so the event
        // reaches the handler below and is recorded (it is still ignored there).
        SetConsoleCtrlHandler(null, false);
        return SetConsoleCtrlHandler(keep, true);
    }
    static bool OnEvent(uint ctrlType) {
        string name;
        switch (ctrlType) {
            case 0: name = "ctrl_c"; break;
            case 1: name = "ctrl_break"; break;
            case 2: name = "close"; break;
            case 5: name = "logoff"; break;
            case 6: name = "shutdown"; break;
            default: name = "event_" + ctrlType; break;
        }
        bool ignore = ctrlType == 0 || ctrlType == 1;
        try {
            string line = "{\"wrapper\":\"signal\",\"command\":\"" + command + "\",\"pid\":" + pid +
                ",\"at\":\"" + DateTime.Now.ToString("o") + "\",\"event\":\"" + name +
                "\",\"ignored\":" + (ignore ? "true" : "false") + "}\n";
            byte[] bytes = new UTF8Encoding(false).GetBytes(line);
            using (FileStream fs = new FileStream(logPath, FileMode.Append, FileAccess.Write,
                                                  FileShare.ReadWrite)) {
                fs.Write(bytes, 0, bytes.Length);
            }
        } catch { }
        return ignore;
    }
}
"@
    }
    return [NexusTaskConsole]::Install($log, $Command, $PID)
  } catch { return $false }
}

$identity = try { [Security.Principal.WindowsIdentity]::GetCurrent().Name } catch { "unknown" }
$mutex = $null
$owned = $false
$code = 125
$extra = @{}
try {
    if (-not $Uv) {
        $found = Get-Command uv -ErrorAction SilentlyContinue
        $Uv = if ($found) { $found.Source } elseif ($env:USERPROFILE) {
            Join-Path $env:USERPROFILE ".local\bin\uv.exe" } else { "" }
    }
    Write-Marker "start" @{
        delay_s = $DelaySeconds; timeout_s = $TimeoutSeconds; root = $Root; cwd = (Get-Location).Path
        output = $out
        uv = $Uv; user = $identity; session = (Get-Process -Id $PID).SessionId
        interactive = [Environment]::UserInteractive
    }
    $extra["ctrl_handler"] = [bool](Install-CtrlHandler)
    if (-not $rootOk) { throw "NEXUS folder not found: $Root" }
    if (-not $Uv) { throw "uv not found: not on PATH and USERPROFILE is not set" }
    if (-not (Test-Path -LiteralPath $Uv -PathType Leaf)) { throw "uv not found: $Uv" }

    # One wrapper per command at a time (the sign-in check and a manual run, two clicks on Run).
    # Scoped to this NEXUS folder, so a test copy never blocks the real task.
    $sha = [Security.Cryptography.SHA256]::Create()
    $rootKey = -join ($sha.ComputeHash($utf8.GetBytes($Root.ToLowerInvariant()))[0..5] |
        ForEach-Object { $_.ToString("x2") })
    $sha.Dispose()
    $mutex = New-Object System.Threading.Mutex($false, "Local\NexusTask-$Command-$rootKey")
    try { $owned = $mutex.WaitOne(0) }
    catch [System.Threading.AbandonedMutexException] { $owned = $true }
    if (-not $owned) {
        Write-Marker "skipped" @{ reason = "another $Command wrapper is running" }
        $code = 3
        $extra["skipped"] = $true
    } else {
        $unfinished = Get-UnfinishedRun
        if ($unfinished) { $extra["previous_run_unfinished"] = $unfinished }
        if ($DelaySeconds -gt 0) { Start-Sleep -Seconds $DelaySeconds }
        # An update swaps .venv for a few minutes (docs/SELF_CARE.md): wait for it, and if it
        # was cut off let the start script put the old version back first.
        . (Join-Path $PSScriptRoot "update_marker.ps1")
        $updating = Join-Path $Root "data\UPDATING"
        $waitUntil = (Get-Date).AddSeconds([Math]::Min(3600, $TimeoutSeconds / 2))
        while ((Test-Path -LiteralPath $updating) -and (Get-Date) -lt $waitUntil) {
            $extra["waited_for_update"] = $true
            $updater = try { [IO.File]::ReadAllText($updating) | ConvertFrom-Json } catch { $null }
            if ($updater -and -not (Test-NexusUpdaterRunning $updater)) {
                & powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File `
                    (Join-Path $PSScriptRoot "start_nexus.ps1") -Root $Root -NoBrowser | Out-Null
                break
            }
            Start-Sleep -Seconds 2
        }
        if (Test-Path -LiteralPath $updating) { throw "an update is being installed" }
        $env:PYTHONUTF8 = "1"
        $env:PYTHONIOENCODING = "utf-8"
        # --no-sync: a scheduled run never installs anything. The API (`nexus serve`) keeps
        # .venv\Scripts\nexus.exe open, so a reinstall after `git pull` or a pyproject.toml
        # change would fail with "os error 32" and the cycle would not start. Upgrades run
        # `uv sync` by hand (docs/DEPLOYMENT.md §4).
        $uvArgs = if ($Command -eq "cycle") { "run --no-sync nexus cycle --scheduled" } else { "run --no-sync nexus health-check" }
        $psi = New-Object System.Diagnostics.ProcessStartInfo
        $psi.FileName = Join-Path $env:SystemRoot "System32\cmd.exe"
        # /s: cmd strips exactly the outer pair of quotes, so quoted paths with spaces survive.
        $psi.Arguments = "/d /s /c `"`"$Uv`" $uvArgs >> `"$out`" 2>&1`""
        # Keep scratch roots (which lack pyproject.toml/.venv) bound to NEXUS_ROOT while running uv
        # against ProjectRoot so runtime DB, logs, .env, and STOP stay strictly isolated to $Root.
        $workDir = if ((Test-Path -LiteralPath (Join-Path $Root "pyproject.toml")) -or
                       -not (Test-Path -LiteralPath (Join-Path $ProjectRoot "pyproject.toml"))) {
            $Root
        } else {
            $ProjectRoot
        }
        $psi.WorkingDirectory = $workDir
        $psi.EnvironmentVariables["NEXUS_ROOT"] = $Root
        $psi.EnvironmentVariables["NEXUS_DATA_DIR"] = Join-Path $Root "data"
        $defaultDb = "sqlite:///" + ((Join-Path $Root "data\database\nexus.db") -replace "\\", "/")
        if ($Root.ToLowerInvariant() -ne $codeRoot.ToLowerInvariant()) {
            $psi.EnvironmentVariables["NEXUS_DATABASE_URL"] = $defaultDb
            # Isolate non-code roots (such as F:\Nexus-E2E) from ambient parent environment overrides.
            $scratchEnvPath = Join-Path $Root ".env"
            $scratchOverrides = @{
                "NEXUS_SCAN_ALLOWLIST" = ""
                "NEXUS_WRITE_ALLOWLIST" = ""
                "NEXUS_BRANCH_PUSH_ENABLED" = "false"
                "NEXUS_BRANCH_PUSH_ALLOWLIST" = ""
                "NEXUS_DAILY_COMMIT" = "false"
                "NEXUS_AUTO_OPEN_PR" = "false"
                "NEXUS_AUTO_MERGE" = "false"
                "NEXUS_FIXTURE_MODE_ENABLED" = "false"
                "NEXUS_SNAPSHOT_PUBLISH" = "false"
            }
            if (Test-Path -LiteralPath $scratchEnvPath -PathType Leaf) {
                foreach ($rawLine in Get-Content -LiteralPath $scratchEnvPath -Encoding UTF8) {
                    $line = $rawLine.Trim()
                    if (-not $line -or $line.StartsWith("#") -or -not $line.Contains("=")) { continue }
                    $eq = $line.IndexOf("=")
                    $k = $line.Substring(0, $eq).Trim()
                    $v = $line.Substring($eq + 1).Trim()
                    if ($v.Length -ge 2 -and (($v.StartsWith('"') -and $v.EndsWith('"')) -or
                                              ($v.StartsWith("'") -and $v.EndsWith("'")))) {
                        $v = $v.Substring(1, $v.Length - 2)
                    }
                    if ($k) { $scratchOverrides[$k] = $v }
                }
            }
            foreach ($k in $scratchOverrides.Keys) {
                if ($k -notin @("NEXUS_ROOT", "NEXUS_DATA_DIR", "NEXUS_DATABASE_URL")) {
                    $psi.EnvironmentVariables[$k] = $scratchOverrides[$k]
                }
            }
        } elseif (-not $psi.EnvironmentVariables.ContainsKey("NEXUS_DATABASE_URL")) {
            $psi.EnvironmentVariables["NEXUS_DATABASE_URL"] = $defaultDb
        }
        $psi.UseShellExecute = $false
        $psi.CreateNoWindow = $true  # its own hidden console: our console's events skip it
        $p = [System.Diagnostics.Process]::Start($psi)
        $extra["child_pid"] = $p.Id
        if ($p.WaitForExit($TimeoutSeconds * 1000)) {
            $p.WaitForExit()
            $code = $p.ExitCode
        } else {
            & (Join-Path $env:SystemRoot "System32\taskkill.exe") /T /F /PID $p.Id 2>&1 | Out-Null
            $p.WaitForExit(15000) | Out-Null
            $code = 124
            $extra["timeout"] = $true
        }
    }
} catch {
    $code = 125
    $extra["error"] = "$($_.Exception.Message)"
} finally {
    $extra["exit"] = $code
    $extra["seconds"] = [math]::Round(((Get-Date) - $started).TotalSeconds, 1)
    Write-Marker "end" $extra
    if ($owned) { $mutex.ReleaseMutex() }
    if ($mutex) { $mutex.Dispose() }
}
exit $code
