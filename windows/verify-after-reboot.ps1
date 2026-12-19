param(
    [string]$LogPath = "",
    [string]$InstallDir = "C:\ProgramData\DS5Forwarder",
    [string]$UsbipPath = "C:\Program Files\USBip\usbip.exe",
    [string]$SunshineConfig = "C:\Program Files\Sunshine\config\sunshine.conf",
    [string]$SunshineService = "SunshineService"
)
$ErrorActionPreference = "Continue"
if (-not $LogPath) {
    $LogPath = Join-Path (Join-Path $PSScriptRoot "..\logs") "after-reboot-verify.log"
}
$logDir = Split-Path -Parent $LogPath
if ($logDir -and -not (Test-Path $logDir)) {
    New-Item -ItemType Directory -Force -Path $logDir | Out-Null
}
Start-Transcript -Path $LogPath -Force
function Log($m) { Write-Output ("[{0}] {1}" -f (Get-Date -Format o), $m) }

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
Log "Elevated admin token: $isAdmin"

Log "=== SCHEDULED TASK ==="
$t = Get-ScheduledTask -TaskName "DS5Forwarder-USBipAttach" -ErrorAction SilentlyContinue
if ($t) {
    $info = $t | Get-ScheduledTaskInfo
    Log "Task $($t.TaskName): State=$($t.State) LastRun=$($info.LastRunTime) LastResult=$($info.LastTaskResult)"
} else {
    Log "TASK NOT FOUND"
}

Log "=== USBIP PORT ==="
if (Test-Path $UsbipPath) {
    $po = (& $UsbipPath port 2>&1 | Out-String)
    Log $po.Trim()
    Log "Marker count: $(([regex]::Matches($po, 'usbip://')).Count)"
} else {
    Log "usbip.exe not found at $UsbipPath"
}

Log "=== PRESENT 054C:0CE6 DEVICES ==="
Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -match "VID_054C&PID_0CE6" } |
    ForEach-Object { Log "  $($_.Status) | $($_.FriendlyName) | $($_.InstanceId)" }

Log "=== SUNSHINE ==="
if (Test-Path $SunshineConfig) {
    Select-String -Path $SunshineConfig -Pattern "controller" | ForEach-Object { Log "  $($_.Line)" }
} else {
    Log "Sunshine config not found: $SunshineConfig"
}
$svc = Get-Service $SunshineService -ErrorAction SilentlyContinue
if ($svc) { Log "  $($svc.Name): $($svc.Status)" }

Log "=== ATTACH LOG TAIL ==="
$attachLog = Join-Path $InstallDir "attach-usbip.log"
if (Test-Path $attachLog) {
    Get-Content $attachLog -Tail 30 | ForEach-Object { Log $_ }
}

Log "DONE"
Stop-Transcript
