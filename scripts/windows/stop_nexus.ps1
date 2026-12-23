<#
.SYNOPSIS
  Stops the NEXUS API and dashboard of one installation (used by the updater).
.DESCRIPTION
  Stops only the program listening on each port, and only when its command line shows that it
  runs from this NEXUS folder. Anything else on the port is an error, never stopped.
#>
param(
    [Parameter(Mandatory = $true)][string]$Root,
    [int]$ApiPort = 8765,
    [int]$DashboardPort = 3000
)
$ErrorActionPreference = "Stop"
$Root = (Resolve-Path -LiteralPath $Root).Path.TrimEnd("\")
$parts = @{ $ApiPort = "$Root\.venv\"; $DashboardPort = "$Root\apps\dashboard\" }
$found = @()
foreach ($port in $parts.Keys) {
    $conn = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($null -eq $conn) { continue }
    $proc = Get-CimInstance Win32_Process -Filter "ProcessId=$($conn.OwningProcess)"
    $line = "$($proc.CommandLine)".Replace("/", "\")
    if ($line.IndexOf($parts[$port], [StringComparison]::OrdinalIgnoreCase) -lt 0) {
        throw "Port $port is used by another program (PID $($conn.OwningProcess)), not by NEXUS in $Root."
    }
    $found += [int]$conn.OwningProcess
}
# Both ports were checked before anything is stopped.
foreach ($id in $found) {
    Stop-Process -Id $id -Force
    Wait-Process -Id $id -Timeout 20 -ErrorAction SilentlyContinue
}
Write-Output (@{ stopped = $found } | ConvertTo-Json -Compress)
