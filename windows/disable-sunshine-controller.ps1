param(
    [string]$SunshineConfig = "C:\Program Files\Sunshine\config\sunshine.conf",
    [string]$BackupPath = "",
    [string]$ServiceName = "SunshineService",
    [string]$LogPath = ""
)

$ErrorActionPreference = "Stop"
if (-not $LogPath) {
    $LogPath = Join-Path (Join-Path $PSScriptRoot "..\logs") "sunshine-controller.log"
}
$logDir = Split-Path -Parent $LogPath
if ($logDir -and -not (Test-Path $logDir)) {
    New-Item -ItemType Directory -Force -Path $logDir | Out-Null
}
Start-Transcript -Path $LogPath -Force

function Log($m) { Write-Output ("[{0}] {1}" -f (Get-Date -Format o), $m) }

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
Log "Elevated admin token: $isAdmin"

if (-not (Test-Path $SunshineConfig)) {
    Log "Sunshine config not found: $SunshineConfig"
    Stop-Transcript
    exit 1
}
if (-not $BackupPath) {
    $BackupPath = "$SunshineConfig.pre-ds5forwarder"
}
if (-not (Test-Path $BackupPath)) {
    Copy-Item -Path $SunshineConfig -Destination $BackupPath -Force
    Log "Created backup: $BackupPath"
} else {
    Log "Backup already exists: $BackupPath"
}

$text = [System.IO.File]::ReadAllText($SunshineConfig)
if ($text -match '(?m)^\s*controller\s*=\s*') {
    $newText = [regex]::Replace($text, '(?m)^(\s*controller\s*=\s*)enabled(\s*)$', '${1}disabled${2}')
    if ($newText -eq $text) {
        Log "controller is already disabled or set to a non-enabled value."
    } else {
        [System.IO.File]::WriteAllText($SunshineConfig, $newText, (New-Object System.Text.UTF8Encoding($false)))
        Log "Replaced 'controller = enabled' with 'controller = disabled'"
    }
} else {
    $separator = if ($text.Length -gt 0 -and -not $text.EndsWith("`n")) { "`n" } else { "" }
    $newText = $text + $separator + "controller = disabled`n"
    [System.IO.File]::WriteAllText($SunshineConfig, $newText, (New-Object System.Text.UTF8Encoding($false)))
    Log "Added 'controller = disabled'"
}

Log "Controller line(s):"
Select-String -Path $SunshineConfig -Pattern "controller" | ForEach-Object { Log $_.Line }

if (Get-Service -Name $ServiceName -ErrorAction SilentlyContinue) {
    try {
        Restart-Service -Name $ServiceName -Force -ErrorAction Stop
        Start-Sleep -Seconds 2
        $svc = Get-Service $ServiceName
        Log "$ServiceName status after restart: $($svc.Status)"
    } catch {
        Log "Restart-Service failed: $($_.Exception.Message)"
    }
} else {
    Log "Service not found: $ServiceName"
}

Log "DONE"
Stop-Transcript
