#!/usr/bin/env python3
"""Measure Windows virtual DualSense HID input report cadence (end-to-end BT->WiFi->USB/IP)."""

import ctypes
import ctypes.wintypes as wt
import sys
import time
import winreg

GUID = "{4d1e55b2-f16f-11cf-88cb-001111000030}"
KEY_ROOT = r"SYSTEM\CurrentControlSet\Control\DeviceClasses" + "\\" + GUID


def find_paths():
    paths = []
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, KEY_ROOT) as root:
        i = 0
        while True:
            try:
                name = winreg.EnumKey(root, i)
            except OSError:
                break
            i += 1
            if "VID_054C&PID_0CE6" in name.upper():
                p = name.replace("##?#", "\\\\?\\")
                paths.append(p)
    return paths


kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
CreateFileW = kernel32.CreateFileW
CreateFileW.argtypes = [
    wt.LPCWSTR,
    wt.DWORD,
    wt.DWORD,
    wt.LPVOID,
    wt.DWORD,
    wt.DWORD,
    wt.HANDLE,
]
CreateFileW.restype = wt.HANDLE
ReadFile = kernel32.ReadFile
ReadFile.argtypes = [
    wt.HANDLE,
    wt.LPVOID,
    wt.DWORD,
    ctypes.POINTER(wt.DWORD),
    wt.LPVOID,
]
ReadFile.restype = wt.BOOL
CloseHandle = kernel32.CloseHandle
CloseHandle.argtypes = [wt.HANDLE]
CloseHandle.restype = wt.BOOL

INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
GENERIC_READ = 0x80000000
FILE_SHARE_READ_WRITE = 0x3
OPEN_EXISTING = 3
FILE_ATTRIBUTE_NORMAL = 0x80


def open_hid():
    last_err = None
    for p in find_paths():
        h = CreateFileW(
            p,
            GENERIC_READ,
            FILE_SHARE_READ_WRITE,
            None,
            OPEN_EXISTING,
            FILE_ATTRIBUTE_NORMAL,
            None,
        )
        if h != INVALID_HANDLE_VALUE and h != 0:
            return h, p
        last_err = ctypes.get_last_error()
    raise SystemExit(f"No readable DualSense HID interface found (last_err={last_err})")


def percentile(sorted_vals, q):
    if not sorted_vals:
        return 0.0
    idx = min(
        len(sorted_vals) - 1, max(0, int(round((q / 100.0) * (len(sorted_vals) - 1))))
    )
    return sorted_vals[idx]


def main():
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 2000
    h, path = open_hid()
    print(f"Opened {path}")
    buf = (ctypes.c_ubyte * 64)()
    read = wt.DWORD(0)
    # prime first read
    if not ReadFile(h, buf, 64, ctypes.byref(read), None):
        raise SystemExit(f"initial ReadFile failed: {ctypes.get_last_error()}")
    stamps = []
    last_t = time.perf_counter_ns()
    for _ in range(n):
        ok = ReadFile(h, buf, 64, ctypes.byref(read), None)
        t = time.perf_counter_ns()
        if not ok:
            print(
                f"ReadFile failed after {len(stamps)} reports: {ctypes.get_last_error()}"
            )
            break
        stamps.append(t - last_t)
        last_t = t
    CloseHandle(h)
    if not stamps:
        return
    ms = sorted(d / 1e6 for d in stamps)
    total_s = sum(stamps) / 1e9
    mean = sum(ms) / len(ms)
    var = sum((x - mean) ** 2 for x in ms) / len(ms)
    print(
        f"reports={len(ms)} elapsed={total_s:.3f}s approx_rate={len(ms) / total_s:.1f}Hz"
    )
    print(
        "interval_ms: "
        f"min={ms[0]:.3f} p50={percentile(ms, 50):.3f} p95={percentile(ms, 95):.3f} "
        f"p99={percentile(ms, 99):.3f} max={ms[-1]:.3f} mean={mean:.3f} stdev={var**0.5:.3f}"
    )


if __name__ == "__main__":
    main()
