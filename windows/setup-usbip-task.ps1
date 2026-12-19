param(
    [Parameter(Mandatory=$true)][string[]]$RemoteHosts,
    [int]$TcpPort = 3241,
    [string]$BusId = "1-1",
    [string]$UsbipPath = "C:\Program Files\USBip\usbip.exe",
    [string]$InstallDir = "C:\ProgramData\DS5Forwarder",
    [string]$LogPath = "",
    [switch]$SkipReattachTest
)

$ErrorActionPreference = "Stop"
if (-not $LogPath) {
    $LogPath = Join-Path $InstallDir "task-setup.log"
}
$logDir = Split-Path -Parent $LogPath
if ($logDir -and -not (Test-Path $logDir)) {
    New-Item -ItemType Directory -Force -Path $logDir | Out-Null
}
Start-Transcript -Path $LogPath -Force

function Log($m) { Write-Output ("[{0}] {1}" -f (Get-Date -Format o), $m) }

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
Log "Elevated admin token: $isAdmin"

$remoteCandidates = @(
    $RemoteHosts |
        ForEach-Object { ([string]$_).Split(',') } |
        ForEach-Object { $_.Trim() } |
        Where-Object { $_ }
)
if ($remoteCandidates.Count -eq 0) {
    Log "No Host PC addresses provided."
    Stop-Transcript
    exit 1
}

if (-not (Test-Path $UsbipPath)) {
    $cmd = Get-Command usbip -ErrorAction SilentlyContinue
    if ($cmd) { $UsbipPath = $cmd.Source }
}
if (-not (Test-Path $UsbipPath)) {
    Log "usbip.exe not found. Install usbip-win2 or pass -UsbipPath."
    Stop-Transcript
    exit 1
}

$srcDir = $InstallDir
$src = Join-Path $srcDir "attach-usbip-resilient.ps1"
$attachLog = Join-Path $srcDir "attach-usbip.log"
$configPath = Join-Path $srcDir "config.json"
New-Item -ItemType Directory -Force -Path $srcDir | Out-Null
Copy-Item -Path (Join-Path $PSScriptRoot "attach-usbip-resilient.ps1") -Destination $src -Force
Log "Copied attach script to $src"

$config = [ordered]@{
    RemoteHosts = @($remoteCandidates)
    TcpPort = $TcpPort
    BusId = $BusId
    UsbipPath = $UsbipPath
    LogPath = $attachLog
}
[System.IO.File]::WriteAllText(
    $configPath,
    (ConvertTo-Json -InputObject $config -Depth 4),
    (New-Object System.Text.UTF8Encoding($false))
)
Log "Wrote config to $configPath"

$taskName = "DS5Forwarder-USBipAttach"
if (Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
    Log "Removed existing task $taskName"
}

$action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$src`""

$trigger = New-ScheduledTaskTrigger -AtStartup
try { $trigger.Delay = "PT15S" } catch { Log "Trigger delay note: $($_.Exception.Message)" }

$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)

$principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger `
    -Settings $settings -Principal $principal `
    -Description "DS5Forwarder: keep usbip-win2 attached to the VIIPER DualSense" -Force | Out-Null
Log "Registered scheduled task $taskName"

if (-not $SkipReattachTest) {
    $escapedHosts = ($remoteCandidates | ForEach-Object { [regex]::Escape($_) }) -join '|'
    $markerRegex = 'usbip://(?:' + $escapedHosts + '):' + $TcpPort + '/' + [regex]::Escape($BusId)

    $portOut = (& $UsbipPath port 2>&1 | Out-String)
    $portMatches = [regex]::Matches($portOut, '(?ms)^Port\s+(\d+):\s*(.*?)(?=^Port\s+\d+:|\z)')
    foreach ($m in $portMatches) {
        if ($m.Groups[2].Value -match $markerRegex) {
            $num = [int]$m.Groups[1].Value
            $detachOut = (& $UsbipPath detach -p $num 2>&1 | Out-String).Trim()
            Log "Detached port ${num} for task test: $detachOut"
            Start-Sleep -Milliseconds 750
        }
    }
    Start-Sleep -Seconds 2

    Start-ScheduledTask -TaskName $taskName
    Log "Started scheduled task $taskName; waiting up to 25s for attach..."
    $reattached = $false
    for ($i = 0; $i -lt 25; $i++) {
        Start-Sleep -Seconds 1
        $portOut = (& $UsbipPath port 2>&1 | Out-String)
        if ($portOut -match $markerRegex -and $portOut -notmatch "not connected") {
            $reattached = $true
            Log "Reattach observed after $($i + 1)s"
            Log $portOut.Trim()
            break
        }
    }
    if (-not $reattached) { Log "WARNING: task did not reattach within 25s" }
}

$task = Get-ScheduledTask -TaskName $taskName
$info = $task | Get-ScheduledTaskInfo
Log "Task state: $($task.State); LastResult: $($info.LastTaskResult); LastRun: $($info.LastRunTime)"
Log "Task action: $($task.Actions | Out-String)"
Log "Task trigger: $($task.Triggers | Out-String)"
Log "Attach log tail:"
if (Test-Path $attachLog) { Get-Content $attachLog -Tail 20 | ForEach-Object { Log $_ } }

Log "DONE"
Stop-Transcript
