param(
    [Parameter(Mandatory = $true)]
    [string]$PowerAiDir,
    [int]$TimeoutSeconds = 15
)

$ErrorActionPreference = "SilentlyContinue"
$root = [IO.Path]::GetFullPath($PowerAiDir)
if (-not $root.EndsWith([IO.Path]::DirectorySeparatorChar)) {
    $root += [IO.Path]::DirectorySeparatorChar
}

$historianPath = [IO.Path]::GetFullPath((Join-Path $root "historian\battery-historian-win.exe"))
$agentMarker = $root + "power_ai_agent.py"
$reservedPorts = @(8000, 9998, 9999)

function Test-PowerAiProcess {
    param($ProcessInfo)

    $name = [string]$ProcessInfo.Name
    $commandLine = [string]$ProcessInfo.CommandLine
    $executablePath = [string]$ProcessInfo.ExecutablePath

    if ($name -match '^python(w)?\.exe$' -and $commandLine -like "*$agentMarker*") {
        return $true
    }

    if ($executablePath -and ([IO.Path]::GetFullPath($executablePath) -ieq $historianPath)) {
        return $true
    }

    if ($commandLine -like "*$historianPath*") {
        return $true
    }

    return $false
}

function Get-ProcessSnapshot {
    @(Get-CimInstance Win32_Process)
}

function Get-ListenerSnapshot {
    @(Get-NetTCPConnection -State Listen | Where-Object { $reservedPorts -contains $_.LocalPort })
}

$initialProcesses = Get-ProcessSnapshot
$targetIds = New-Object 'System.Collections.Generic.HashSet[int]'

foreach ($processInfo in $initialProcesses) {
    if (Test-PowerAiProcess $processInfo) {
        [void]$targetIds.Add([int]$processInfo.ProcessId)
    }
}

foreach ($connection in (Get-ListenerSnapshot)) {
    $owner = $initialProcesses | Where-Object { $_.ProcessId -eq $connection.OwningProcess } | Select-Object -First 1
    if ($owner -and (Test-PowerAiProcess $owner)) {
        [void]$targetIds.Add([int]$connection.OwningProcess)
    }
}

if ($targetIds.Count -gt 0) {
    Write-Output ("[Power AI] Stopping process IDs: " + (($targetIds | Sort-Object) -join ", "))
    foreach ($processId in ($targetIds | Sort-Object)) {
        Stop-Process -Id $processId -Force -ErrorAction SilentlyContinue
    }
}

$deadline = (Get-Date).AddSeconds($TimeoutSeconds)
$remaining = @()
do {
    Start-Sleep -Milliseconds 250
    $processes = Get-ProcessSnapshot
    $listeners = Get-ListenerSnapshot
    $remaining = @()

    foreach ($connection in $listeners) {
        $owner = $processes | Where-Object { $_.ProcessId -eq $connection.OwningProcess } | Select-Object -First 1
        $ownerName = if ($owner) { $owner.Name } else { "unknown" }
        $remaining += ("port {0} (PID {1}, {2})" -f $connection.LocalPort, $connection.OwningProcess, $ownerName)
    }
} while ($listeners.Count -gt 0 -and (Get-Date) -lt $deadline)

if ($remaining.Count -gt 0) {
    Write-Output ("ERROR: Power AI ports are still in use: " + ($remaining -join "; "))
    exit 1
}

Write-Output "[Power AI] Ports 8000, 9998, 9999 are available."
exit 0
