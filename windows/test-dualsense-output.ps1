$ErrorActionPreference = "Stop"

# Locate the present VIIPER-emulated DualSense HID interface path from DeviceClasses.
$present = Get-PnpDevice -PresentOnly | Where-Object {
    $_.InstanceId -match '^HID\\VID_054C&PID_0CE6(&MI_[0-9A-Fa-f]+)?\\'
} | Select-Object -First 1
if (-not $present) { throw "Present DualSense HID game controller not found" }
Write-Output "Present instance: $($present.Status) | $($present.FriendlyName) | $($present.InstanceId)"

$guid = '{4d1e55b2-f16f-11cf-88cb-001111000030}'
$keyRoot = "HKLM:\SYSTEM\CurrentControlSet\Control\DeviceClasses\$guid"
$instLower = $present.InstanceId.ToLowerInvariant()  # hid\vid_054c&pid_0ce6\3&3a6ad738&0&0000
$keyName = '##?#' + 'HID#' + $instLower.Substring(4).Replace('\', '#') + '#' + $guid
$devicePath = '\\?\' + $keyName.Substring(4)
Write-Output "Key name: $keyName"
Write-Output "Device path: $devicePath"
if (-not (Test-Path (Join-Path $keyRoot $keyName))) {
    $found = Get-ChildItem $keyRoot | Where-Object { $_.PSChildName -ieq $keyName } | Select-Object -First 1
    if ($found) { Write-Output "Matched existing key: $($found.PSChildName)" } else { Write-Output "WARNING: registry key not matched exactly" }
}

Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;
public static class HidIo {
    [DllImport("kernel32.dll", SetLastError=true, CharSet=CharSet.Unicode)]
    public static extern SafeFileHandle CreateFile(string lpFileName, uint dwDesiredAccess,
        uint dwShareMode, IntPtr lpSecurityAttributes, uint dwCreationDisposition,
        uint dwFlagsAndAttributes, IntPtr hTemplateFile);
    [DllImport("kernel32.dll", SetLastError=true)]
    public static extern bool WriteFile(SafeFileHandle hFile, byte[] lpBuffer,
        uint nNumberOfBytesToWrite, out uint lpNumberOfBytesWritten, IntPtr lpOverlapped);
    [DllImport("kernel32.dll", SetLastError=true)]
    public static extern bool ReadFile(SafeFileHandle hFile, [Out] byte[] lpBuffer,
        uint nNumberOfBytesToRead, out uint lpNumberOfBytesRead, IntPtr lpOverlapped);
}
"@

$GENERIC_READ = [uint32]2147483648
$GENERIC_WRITE = [uint32]1073741824
$FILE_SHARE_READ_WRITE = 0x00000003
$OPEN_EXISTING = 3
$FILE_ATTRIBUTE_NORMAL = 0x80

$handle = [HidIo]::CreateFile($devicePath, ($GENERIC_READ -bor $GENERIC_WRITE), $FILE_SHARE_READ_WRITE, [IntPtr]::Zero, $OPEN_EXISTING, $FILE_ATTRIBUTE_NORMAL, [IntPtr]::Zero)
if ($handle.IsInvalid) {
    $err = [System.Runtime.InteropServices.Marshal]::GetLastWin32Error()
    throw "CreateFile failed: Win32 error $err ($devicePath)"
}
Write-Output "Opened HID device OK"

# Read one input report (DualSense USB input report 0x01, 64 bytes including report ID).
try {
    $inBuf = New-Object byte[] 64
    [uint32]$inRead = 0
    $okRead = [HidIo]::ReadFile($handle, $inBuf, 64, [ref]$inRead, [IntPtr]::Zero)
    if ($okRead) {
        Write-Output ("InputReport: len={0} id=0x{1:X2} sticks={2},{3},{4},{5} trigL2={6} trigR2={7}" -f $inRead, $inBuf[0], $inBuf[1], $inBuf[2], $inBuf[3], $inBuf[4], $inBuf[5], $inBuf[6])
    } else {
        Write-Output ("ReadFile failed: Win32 error {0}" -f [System.Runtime.InteropServices.Marshal]::GetLastWin32Error())
    }
} catch {
    Write-Output "ReadFile exception: $($_.Exception.Message)"
}

# Build a 63-byte DualSense USB output report 0x02 with adaptive trigger effects + rumble + LEDs.
$out = New-Object byte[] 63
$out[0] = 0x02            # report ID
$out[1] = 0x0F            # valid_flag0: compatible vibration(0x01)+haptics select(0x02)+R2(0x04)+L2(0x08)
$out[2] = 0x14            # valid_flag1: lightbar(0x04)+player LEDs(0x10)
$out[3] = 0x44            # motor_right (small)
$out[4] = 0x55            # motor_left (large)
$out[11] = 0x02           # R2 trigger mode = SimpleWeapon
for ($i = 0; $i -lt 10; $i++) { $out[12 + $i] = [byte](0x10 + $i) }   # R2 params
$out[22] = 0x01           # L2 trigger mode = SimpleFeedback
for ($i = 0; $i -lt 10; $i++) { $out[23 + $i] = [byte](0x20 + $i) }   # L2 params
$out[39] = 0x04           # valid_flag2: improved rumble (COMPATIBLE_VIBRATION2)
$out[44] = 0x1F           # player LEDs
$out[45] = 0x11           # lightbar R
$out[46] = 0x22           # lightbar G
$out[47] = 0x33           # lightbar B

[uint32]$written = 0
Write-Output ('WriteTimestampUtc=' + [DateTimeOffset]::UtcNow.ToString('o'))
$ok = [HidIo]::WriteFile($handle, $out, 63, [ref]$written, [IntPtr]::Zero)
if ($ok) {
    Write-Output "OutputReport WriteFile OK: wrote $written / 63 bytes"
} else {
    Write-Output ("OutputReport WriteFile FAILED: Win32 error {0}, wrote {1}" -f [System.Runtime.InteropServices.Marshal]::GetLastWin32Error(), $written)
}
$handle.Close()
