<#
.SYNOPSIS
  Opt-in setup to start the NEXUS API and dashboard automatically at Windows sign-in.
.DESCRIPTION
  Creates (or removes with -Unregister) a per-user Startup folder shortcut that launches
  `start_nexus.ps1 -NoBrowser` when you sign in. Using the Startup folder avoids Task
  Scheduler's job-object teardown on long-lived child servers and matches `Ollama.lnk`.
  The underlying script holds a Windows mutex and checks `/api/health` + port 3000 so
  repeated runs never launch duplicate processes.
#>
param(
    [string]$Root = (Resolve-Path "$PSScriptRoot\..\..").Path,
    [switch]$Unregister
)
$ErrorActionPreference = "Stop"

$startupDir = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Startup"
$shortcutPath = Join-Path $startupDir "NEXUS AI.lnk"

if ($Unregister) {
    if (Test-Path -LiteralPath $shortcutPath) {
        Remove-Item -LiteralPath $shortcutPath -Force
        Write-Output "Removed startup shortcut: $shortcutPath"
    } else {
        Write-Output "Startup shortcut not present: $shortcutPath"
    }
    exit 0
}

$scriptPath = Join-Path $Root "scripts\windows\start_nexus.ps1"
if (-not (Test-Path -LiteralPath $scriptPath)) {
    throw "Missing startup script: $scriptPath"
}

$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($shortcutPath)
$shortcut.TargetPath = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
$shortcut.Arguments = "-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$scriptPath`" -NoBrowser"
$shortcut.WorkingDirectory = $Root
$shortcut.Description = "Start NEXUS AI API and dashboard (duplicate-safe, health-checked)"
$shortcut.WindowStyle = 7  # Minimized
$shortcut.Save()

Write-Output "Installed startup shortcut: $shortcutPath"
