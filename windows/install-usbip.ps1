param(
    [string]$InstallerPath = "",
    [string]$LogPath = "",
    [string]$ExpectedSha256 = "38cad6d4432b52d5bb9409d9ad03b72fdffc4ada4cd3a48fbeca1a2752a8518a"
)

$ErrorActionPreference = "Continue"
if (-not $LogPath) {
    $LogPath = Join-Path (Join-Path $PSScriptRoot "..\logs") "usbip-install.log"
}
$logDir = Split-Path -Parent $LogPath
if ($logDir -and -not (Test-Path $logDir)) {
    New-Item -ItemType Directory -Force -Path $logDir | Out-Null
}
Start-Transcript -Path $LogPath -Force

function Log($m) { Write-Output ("[{0}] {1}" -f (Get-Date -Format o), $m) }

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
Log "Elevated admin token: $isAdmin"
if (-not $isAdmin) { Log "WARNING: run this script from an elevated PowerShell." }
Log "User: $env:USERNAME  Computer: $env:COMPUTERNAME"

if (-not $InstallerPath) {
    $binDir = Join-Path $PSScriptRoot "..\bin"
    if (Test-Path $binDir) {
        $candidate = Get-ChildItem -Path $binDir -Filter "USBip-*.exe" -File -ErrorAction SilentlyContinue |
            Sort-Object Name -Descending | Select-Object -First 1
        if ($candidate) { $InstallerPath = $candidate.FullName }
    }
}
if (-not $InstallerPath -or -not (Test-Path $InstallerPath)) {
    Log "Installer not found. Pass -InstallerPath <path-to-usbip-win2-installer.exe>."
    Stop-Transcript
    exit 1
}

Log "=== PRE-STATE ==="
$preCmd = Get-Command usbip -ErrorAction SilentlyContinue
Log "Pre usbip command: $(if ($preCmd) { $preCmd.Source } else { 'MISSING' })"
$preSvc = Get-Service *usbip* -ErrorAction SilentlyContinue
if ($preSvc) { $preSvc | ForEach-Object { Log "Pre service: $($_.Name) $($_.Status)" } } else { Log "Pre services: none" }

Log "=== RESTORE POINT ==="
try {
    $existing = Get-ComputerRestorePoint -ErrorAction Stop
    Log "Existing restore points: $($existing.Count)"
} catch {
    Log "Get-ComputerRestorePoint error: $($_.Exception.Message)"
}
try {
    Checkpoint-Computer -Description "Before DS5Forwarder usbip-win2 install" -RestorePointType MODIFY_SETTINGS -ErrorAction Stop
    $latest = Get-ComputerRestorePoint -ErrorAction Stop | Sort-Object CreationTime -Descending | Select-Object -First 1
    Log "Restore point created: $($latest | Out-String)"
} catch {
    Log "Checkpoint-Computer FAILED: $($_.Exception.Message)"
}

Log "=== INSTALLER VERIFY ==="
$actual = (Get-FileHash -Path $InstallerPath -Algorithm SHA256).Hash.ToLowerInvariant()
Log "Installer path: $InstallerPath"
Log "Installer SHA256: $actual"
Log "Expected SHA256:  $ExpectedSha256"
if ($actual -ne $ExpectedSha256.ToLowerInvariant()) {
    Log "HASH MISMATCH - aborting install. Pass -ExpectedSha256 to override."
    Stop-Transcript
    exit 2
}
Log "SHA256 OK"

Log "=== INSTALL ==="
$installArgs = "/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /SP- /LOG=C:\Windows\Temp\usbip-install.log"
Log "Launching: $InstallerPath $installArgs"
$p = Start-Process -FilePath $InstallerPath -ArgumentList $installArgs -Wait -PassThru
Log "Installer exit code: $($p.ExitCode)"

Log "=== POST-STATE ==="
$postCmd = Get-Command usbip -ErrorAction SilentlyContinue
Log "Post usbip command: $(if ($postCmd) { $postCmd.Source } else { 'MISSING' })"
Get-ChildItem "C:\Program Files","C:\Program Files (x86)" -Filter usbip.exe -Recurse -ErrorAction SilentlyContinue |
    ForEach-Object { Log "Found usbip.exe: $($_.FullName)" }
Get-Service *usbip* -ErrorAction SilentlyContinue |
    ForEach-Object { Log "Post service: $($_.Name) status=$($_.Status) start=$($_.StartType)" }
Get-PnpDevice -ErrorAction SilentlyContinue |
    Where-Object { $_.FriendlyName -match "USBip|VHCI|UDE" -or $_.InstanceId -match "usbip" } |
    ForEach-Object { Log "Pnp: status=$($_.Status) class=$($_.Class) name=$($_.FriendlyName)" }

Log "=== TRUSTED ROOT CERTS MATCHING USBIP ==="
$certOutput = & certutil.exe -store Root 2>&1 | Out-String
$lines = $certOutput -split "`r?`n"
for ($i = 0; $i -lt $lines.Length; $i++) {
    if ($lines[$i] -match "USBIP|Vadym|usbip-win2") {
        $start = [Math]::Max(0, $i - 2)
        $end = [Math]::Min($lines.Length - 1, $i + 6)
        Log ("Cert context: " + (($lines[$start..$end]) -join " | "))
    }
}

$rebootKey = Test-Path "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\WindowsUpdate\Auto Update\RebootRequired"
Log "Windows Update RebootRequired key: $rebootKey"
$pending = (Get-ItemProperty "HKLM:\SYSTEM\CurrentControlSet\Control\Session Manager" -Name PendingFileRenameOperations -ErrorAction SilentlyContinue) -ne $null
Log "PendingFileRenameOperations present: $pending"

Log "DONE"
Stop-Transcript
