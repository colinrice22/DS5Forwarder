param(
    [int]$Iterations = 0,
    [string]$ConfigPath = "",
    [string]$LogPath = "",
    [string[]]$RemoteHosts = @(),
    [int]$TcpPort = 0,
    [string]$BusId = "",
    [string]$UsbipPath = ""
)

$ErrorActionPreference = "Continue"

if (-not $ConfigPath) {
    $ConfigPath = Join-Path $PSScriptRoot "config.json"
}
if (Test-Path $ConfigPath) {
    try {
        $cfg = Get-Content -Path $ConfigPath -Raw | ConvertFrom-Json
        if ($RemoteHosts.Count -eq 0 -and $cfg.RemoteHosts) { $RemoteHosts = @($cfg.RemoteHosts) }
        if ($TcpPort -le 0 -and $cfg.TcpPort) { $TcpPort = [int]$cfg.TcpPort }
        if (-not $BusId -and $cfg.BusId) { $BusId = [string]$cfg.BusId }
        if (-not $UsbipPath -and $cfg.UsbipPath) { $UsbipPath = [string]$cfg.UsbipPath }
        if (-not $LogPath -and $cfg.LogPath) { $LogPath = [string]$cfg.LogPath }
    } catch {
        Write-Error "Failed to read config ${ConfigPath}: $($_.Exception.Message)"
        exit 1
    }
}
if ($TcpPort -le 0) { $TcpPort = 3241 }
if (-not $BusId) { $BusId = "1-1" }
if (-not $UsbipPath) { $UsbipPath = "C:\Program Files\USBip\usbip.exe" }
if (-not $LogPath) { $LogPath = Join-Path $PSScriptRoot "attach-usbip.log" }

$remoteCandidates = @(
    $RemoteHosts |
        ForEach-Object { ([string]$_).Split(',') } |
        ForEach-Object { $_.Trim() } |
        Where-Object { $_ }
)
if ($remoteCandidates.Count -eq 0) {
    Write-Error "No Host PC addresses configured. Pass -RemoteHosts or create $ConfigPath."
    exit 1
}

if (-not (Test-Path $UsbipPath)) {
    $cmd = Get-Command usbip -ErrorAction SilentlyContinue
    if ($cmd) { $UsbipPath = $cmd.Source }
}
if (-not (Test-Path $UsbipPath)) {
    Write-Error "usbip.exe not found at $UsbipPath"
    exit 1
}

$logDir = Split-Path -Parent $LogPath
if ($logDir -and -not (Test-Path $logDir)) {
    New-Item -ItemType Directory -Force -Path $logDir | Out-Null
}

function Log($m) {
    $line = "[{0}] {1}" -f (Get-Date -Format o), $m
    try { Add-Content -Path $LogPath -Value $line -Encoding UTF8 } catch { }
}

$escapedHosts = ($remoteCandidates | ForEach-Object { [regex]::Escape($_) }) -join '|'
$markerRegex = 'usbip://(?:' + $escapedHosts + '):' + $TcpPort + '/' + [regex]::Escape($BusId)

function Get-MatchingPorts {
    $out = (& $UsbipPath port 2>&1 | Out-String)
    $result = @()
    $matches = [regex]::Matches($out, '(?ms)^Port\s+(\d+):\s*(.*?)(?=^Port\s+\d+:|\z)')
    foreach ($m in $matches) {
        $num = [int]$m.Groups[1].Value
        $block = $m.Groups[2].Value
        if ($block -match $markerRegex) {
            $active = ($block -match 'device in use') -and ($block -notmatch 'not connected')
            $flat = ($block -replace "\s+", " ").Trim()
            $result += [pscustomobject]@{ Port = $num; Active = $active; Block = $flat }
        }
    }
    return $result
}

function Test-RemoteTcp([string]$remote) {
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $iar = $client.BeginConnect($remote, $TcpPort, $null, $null)
        if ($iar.AsyncWaitHandle.WaitOne(2000, $false) -and $client.Connected) {
            return $true
        }
        return $false
    } catch {
        return $false
    } finally {
        try { $client.Close() } catch { }
    }
}

Log "attach-usbip-resilient starting (iterations=$Iterations candidates=$($remoteCandidates -join ',') port=$TcpPort bus=$BusId)"
$lastState = ""
$iteration = 0

while ($Iterations -eq 0 -or $iteration -lt $Iterations) {
    $iteration++

    $ports = @(Get-MatchingPorts)
    $active = @($ports | Where-Object { $_.Active })

    # Healthy state: exactly one matching port and it is active.
    if ($ports.Count -eq 1 -and $active.Count -eq 1) {
        if ($lastState -ne "attached") {
            Log "Healthy: single active attach on port $($active[0].Port) ($($active[0].Block))"
            $lastState = "attached"
        }
        Start-Sleep -Seconds 5
        continue
    }

    # Reconciler: remove any duplicate or stale matching ports.
    if ($ports.Count -gt 0) {
        $nums = ($ports | ForEach-Object { $_.Port }) -join ","
        Log "Reconciling ports [$nums] (total=$($ports.Count) active=$($active.Count)); detaching matching ports"
        foreach ($p in $ports) {
            $d = (& $UsbipPath detach -p $p.Port 2>&1 | Out-String)
            Log "detach -p $($p.Port): $(($d -replace '\s+', ' ').Trim())"
            Start-Sleep -Milliseconds 750
        }
        $lastState = "detached-duplicates"
        Start-Sleep -Seconds 1
        continue
    }

    $chosen = $null
    foreach ($candidate in $remoteCandidates) {
        if (Test-RemoteTcp $candidate) { $chosen = $candidate; break }
    }
    if (-not $chosen) {
        if ($lastState -ne "remote-unreachable") {
            Log "Host PC candidates unreachable ($($remoteCandidates -join ', ')); will retry"
            $lastState = "remote-unreachable"
        }
        Start-Sleep -Seconds 3
        continue
    }

    $attachOut = (& $UsbipPath -t $TcpPort attach -r $chosen -b $BusId --once 2>&1 | Out-String)
    $code = $LASTEXITCODE
    $flat = ($attachOut -replace "\s+", " ").Trim()
    if ($code -eq 0) {
        Log "Attach OK via $chosen (exit=$code): $flat"
        $lastState = "attached"
    } else {
        Log "Attach failed via $chosen (exit=$code): $flat"
        $lastState = "attach-failed"
    }
    Start-Sleep -Seconds 5
}

Log "attach-usbip-resilient finished (iterations=$Iterations)"
