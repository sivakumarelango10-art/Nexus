<#
.SYNOPSIS
  Starts the NEXUS API (127.0.0.1:8765) and the command-center dashboard (localhost:3000).
#>
param([string]$Root = (Resolve-Path "$PSScriptRoot\..\..").Path)
$ErrorActionPreference = "Stop"
Start-Process -WorkingDirectory $Root -WindowStyle Minimized powershell.exe `
    -ArgumentList "-NoProfile", "-Command", "uv run nexus serve"
$dash = Join-Path $Root "apps\dashboard"
if (-not (Test-Path (Join-Path $dash ".next\BUILD_ID"))) {
    Push-Location $dash; npm ci; npm run build; Pop-Location
}
Start-Process -WorkingDirectory $dash -WindowStyle Minimized powershell.exe `
    -ArgumentList "-NoProfile", "-Command", "npm run start"
Start-Sleep -Seconds 4
Start-Process "http://localhost:3000"
