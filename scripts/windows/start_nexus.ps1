<#
.SYNOPSIS
  Safely starts the NEXUS API (127.0.0.1:8765) and dashboard (localhost:3000) without duplicates.
.DESCRIPTION
  Acquires a per-user Windows mutex, checks whether the API and dashboard are already listening
  and healthy, launches only missing services, and polls both health endpoints before exiting.
  Use -NoBrowser for unattended/sign-in startup, or -CheckOnly to verify health without launching.

  While an update is being installed (data\UPDATING, docs/SELF_CARE.md) this script starts
  nothing. If the update was cut off, for example by a power loss, it first runs the updater's
  own recovery, which puts the old version back and starts it. -Updating is used by the updater.
#>
param(
    [string]$Root = (Resolve-Path "$PSScriptRoot\..\..").Path,
    [switch]$NoBrowser,
    [switch]$CheckOnly,
    [switch]$Updating,
    [int]$DashboardPort = 3000,
    [int]$TimeoutSeconds = 30
)
$ErrorActionPreference = "Stop"

function Read-DotEnvValue([string]$EnvPath, [string]$Key, [string]$Default) {
    $fromProcess = [Environment]::GetEnvironmentVariable($Key)
    if (-not [string]::IsNullOrWhiteSpace($fromProcess)) { return $fromProcess.Trim() }
    if (Test-Path -LiteralPath $EnvPath) {
        foreach ($raw in [System.IO.File]::ReadAllLines($EnvPath, [System.Text.Encoding]::UTF8)) {
            $line = $raw.Trim()
            if (-not $line -or $line.StartsWith("#") -or -not $line.Contains("=")) { continue }
            $parts = $line.Split("=", 2)
            if ($parts[0].Trim() -eq $Key) {
                $val = $parts[1].Trim().Trim("'`"")
                if (-not [string]::IsNullOrWhiteSpace($val)) { return $val }
            }
        }
    }
    return $Default
}

function Get-ListeningPid([int]$Port) {
    $conn = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($null -ne $conn) { return [int]$conn.OwningProcess }
    return $null
}

function Test-ApiHealth([string]$ApiHost, [int]$ApiPort) {
    try {
        $resp = Invoke-RestMethod -Uri "http://${ApiHost}:${ApiPort}/api/health" -TimeoutSec 2
        return ($resp.status -eq "ok" -and $resp.database -eq "ok")
    } catch {
        return $false
    }
}

function Test-DashboardHealth {
    try {
        $resp = Invoke-WebRequest -UseBasicParsing -Uri "http://127.0.0.1:$DashboardPort" -TimeoutSec 2
        return ($resp.StatusCode -eq 200)
    } catch {
        return $false
    }
}

$envFile = Join-Path $Root ".env"
$apiHost = Read-DotEnvValue $envFile "NEXUS_API_HOST" "127.0.0.1"
$apiPort = [int](Read-DotEnvValue $envFile "NEXUS_API_PORT" "8765")
$dashDir = Join-Path $Root "apps\dashboard"
$logDir = Join-Path $Root "data\logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$startupLog = Join-Path $logDir "startup.log"

if ($CheckOnly) {
    $apiOk = Test-ApiHealth $apiHost $apiPort
    $dashOk = Test-DashboardHealth
    $out = [ordered]@{
        mode = "check_only"
        api = @{ host = $apiHost; port = $apiPort; pid = (Get-ListeningPid $apiPort); healthy = $apiOk }
        dashboard = @{ port = $DashboardPort; pid = (Get-ListeningPid $DashboardPort); healthy = $dashOk }
        healthy = ($apiOk -and $dashOk)
    } | ConvertTo-Json -Depth 4
    Write-Output $out
    if (-not ($apiOk -and $dashOk)) { exit 1 }
    exit 0
}

$marker = Join-Path $Root "data\UPDATING"
if (-not $Updating -and (Test-Path -LiteralPath $marker)) {
    $update = $null
    try { $update = [System.IO.File]::ReadAllText($marker) | ConvertFrom-Json } catch { }
    if ($null -eq $update) { throw "$marker cannot be read; see docs/SELF_CARE.md." }
    . (Join-Path $PSScriptRoot "update_marker.ps1")
    if (Test-NexusUpdaterRunning $update) {
        Write-Output '{"status": "update_in_progress"}'
        exit 0
    }
    & $update.python -I $update.script --recover $update.plan
    Write-Output ('{"status": "update_recovered", "exit": ' + $LASTEXITCODE + '}')
    exit $LASTEXITCODE
}

$mutex = New-Object System.Threading.Mutex($false, "Local\NexusAiStartupLock")
$locked = $false
try {
    $locked = $mutex.WaitOne([TimeSpan]::FromSeconds(15))
    if (-not $locked) {
        throw "Another NEXUS startup instance holds Local\NexusAiStartupLock."
    }

    $apiAction = "already_running"
    if (-not (Test-ApiHealth $apiHost $apiPort)) {
        $existingApiPid = Get-ListeningPid $apiPort
        if ($null -ne $existingApiPid) {
            throw "Port $apiPort is already in use by PID $existingApiPid, but /api/health is unhealthy."
        }
        $uv = (Get-Command uv -ErrorAction Stop).Source
        $apiLog = Join-Path $logDir "api.log"
        $apiCmd = "Set-Location -LiteralPath '$Root'; & '$uv' run nexus serve *>> '$apiLog'"
        Start-Process -WorkingDirectory $Root -WindowStyle Hidden powershell.exe `
            -ArgumentList "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", $apiCmd | Out-Null
        $apiAction = "started"
    }

    $dashAction = "already_running"
    if (-not (Test-DashboardHealth)) {
        $existingDashPid = Get-ListeningPid $DashboardPort
        if ($null -ne $existingDashPid) {
            throw "Port $DashboardPort is already in use by PID $existingDashPid, but http://localhost:$DashboardPort is unhealthy."
        }
        if (-not (Test-Path (Join-Path $dashDir ".next\BUILD_ID"))) {
            Push-Location $dashDir
            try { npm ci; npm run build } finally { Pop-Location }
        }
        $npm = (Get-Command npm.cmd -ErrorAction Stop).Source
        $dashLog = Join-Path $logDir "dashboard.log"
        # The dashboard asks port 8765 unless told otherwise: that could be another NEXUS.
        if ($apiPort -ne 8765 -and -not $env:NEXUS_API_URL) {
            $env:NEXUS_API_URL = "http://${apiHost}:${apiPort}"
        }
        $dashCmd = "Set-Location -LiteralPath '$dashDir'; & '$npm' run start -- --port $DashboardPort *>> '$dashLog'"
        Start-Process -WorkingDirectory $dashDir -WindowStyle Hidden powershell.exe `
            -ArgumentList "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", $dashCmd | Out-Null
        $dashAction = "started"
    }

    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    $apiOk = $false
    $dashOk = $false
    do {
        if (-not $apiOk) { $apiOk = Test-ApiHealth $apiHost $apiPort }
        if (-not $dashOk) { $dashOk = Test-DashboardHealth }
        if ($apiOk -and $dashOk) { break }
        Start-Sleep -Milliseconds 500
    } while ((Get-Date) -lt $deadline)

    $summary = [ordered]@{
        timestamp = (Get-Date).ToString("o")
        api = @{ action = $apiAction; host = $apiHost; port = $apiPort; pid = (Get-ListeningPid $apiPort); healthy = $apiOk }
        dashboard = @{ action = $dashAction; port = $DashboardPort; pid = (Get-ListeningPid $DashboardPort); healthy = $dashOk }
        healthy = ($apiOk -and $dashOk)
    }
    $json = $summary | ConvertTo-Json -Depth 4 -Compress
    Add-Content -Path $startupLog -Value $json -Encoding UTF8
    Write-Output ($summary | ConvertTo-Json -Depth 4)

    if (-not ($apiOk -and $dashOk)) {
        throw "NEXUS startup health check failed within ${TimeoutSeconds}s (api=$apiOk, dashboard=$dashOk)."
    }

    if (-not $NoBrowser) {
        Start-Process "http://localhost:$DashboardPort"
    }
} finally {
    if ($locked) { $mutex.ReleaseMutex() }
    $mutex.Dispose()
}
