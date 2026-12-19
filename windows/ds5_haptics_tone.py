#!/usr/bin/env python3
"""Play a 4-channel 48 kHz tone to the DualSense virtual audio endpoint.

Channels 0/1 stay silent; channels 2/3 carry the haptics tone. Requires the
``dualsense_full`` VIIPER device attached on Windows (endpoint appears as
"Speakers (DualSense Wireless Controller)").

Usage: python ds5_haptics_tone.py [duration_s] [freq_hz] [amplitude]
Example: python ds5_haptics_tone.py 5 60 30000
"""

import ctypes
import math
import struct
import sys
import time
import uuid
from ctypes import wintypes

winmm = ctypes.WinDLL('winmm')

class WAVEOUTCAPSW(ctypes.Structure):
    _fields_ = [
        ('wMid', wintypes.WORD), ('wPid', wintypes.WORD),
        ('vDriverVersion', wintypes.UINT), ('szPname', wintypes.WCHAR * 32),
        ('dwFormats', wintypes.DWORD), ('wChannels', wintypes.WORD),
        ('wReserved1', wintypes.WORD), ('dwSupport', wintypes.DWORD),
    ]

class WAVEFORMATEX(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ('wFormatTag', wintypes.WORD), ('nChannels', wintypes.WORD),
        ('nSamplesPerSec', wintypes.DWORD), ('nAvgBytesPerSec', wintypes.DWORD),
        ('nBlockAlign', wintypes.WORD), ('wBitsPerSample', wintypes.WORD),
        ('cbSize', wintypes.WORD),
    ]

class GUID(ctypes.Structure):
    _fields_ = [
        ('Data1', wintypes.DWORD), ('Data2', wintypes.WORD),
        ('Data3', wintypes.WORD), ('Data4', ctypes.c_ubyte * 8),
    ]

class WAVEFORMATEXTENSIBLE(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ('Format', WAVEFORMATEX), ('wValidBitsPerSample', wintypes.WORD),
        ('dwChannelMask', wintypes.DWORD), ('SubFormat', GUID),
    ]

class WAVEHDR(ctypes.Structure):
    _fields_ = [
        ('lpData', ctypes.c_void_p), ('dwBufferLength', wintypes.DWORD),
        ('dwBytesRecorded', wintypes.DWORD), ('dwUser', ctypes.c_size_t),
        ('dwFlags', wintypes.DWORD), ('dwLoops', wintypes.DWORD),
        ('lpNext', ctypes.c_void_p), ('reserved', ctypes.c_size_t),
    ]

winmm.waveOutGetNumDevs.restype = ctypes.c_uint
winmm.waveOutGetDevCapsW.argtypes = [ctypes.c_void_p, ctypes.POINTER(WAVEOUTCAPSW), ctypes.c_uint]
winmm.waveOutGetDevCapsW.restype = ctypes.c_uint
winmm.waveOutOpen.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD]
winmm.waveOutOpen.restype = ctypes.c_uint
winmm.waveOutPrepareHeader.argtypes = [ctypes.c_void_p, ctypes.POINTER(WAVEHDR), ctypes.c_uint]
winmm.waveOutPrepareHeader.restype = ctypes.c_uint
winmm.waveOutWrite.argtypes = [ctypes.c_void_p, ctypes.POINTER(WAVEHDR), ctypes.c_uint]
winmm.waveOutWrite.restype = ctypes.c_uint
winmm.waveOutReset.argtypes = [ctypes.c_void_p]
winmm.waveOutReset.restype = ctypes.c_uint
winmm.waveOutUnprepareHeader.argtypes = [ctypes.c_void_p, ctypes.POINTER(WAVEHDR), ctypes.c_uint]
winmm.waveOutUnprepareHeader.restype = ctypes.c_uint
winmm.waveOutClose.argtypes = [ctypes.c_void_p]
winmm.waveOutClose.restype = ctypes.c_uint

duration = float(sys.argv[1]) if len(sys.argv) > 1 else 3.0
freq = float(sys.argv[2]) if len(sys.argv) > 2 else 180.0
amp = int(sys.argv[3]) if len(sys.argv) > 3 else 20000
rate = 48000
channels = 4

n = winmm.waveOutGetNumDevs()
dev = None
for i in range(n):
    caps = WAVEOUTCAPSW()
    winmm.waveOutGetDevCapsW(ctypes.c_void_p(i), ctypes.byref(caps), ctypes.sizeof(caps))
    name = caps.szPname
    print('waveOut', i, repr(name))
    if 'DualSense' in name:
        dev = i
if dev is None:
    raise SystemExit('DualSense waveOut device not found')

wfx = WAVEFORMATEXTENSIBLE()
wfx.Format.wFormatTag = 0xFFFE
wfx.Format.nChannels = channels
wfx.Format.nSamplesPerSec = rate
wfx.Format.nBlockAlign = channels * 2
wfx.Format.nAvgBytesPerSec = rate * channels * 2
wfx.Format.wBitsPerSample = 16
wfx.Format.cbSize = 22
wfx.wValidBitsPerSample = 16
wfx.dwChannelMask = 0x33  # FL FR BL BR
sub = uuid.UUID('00000001-0000-0010-8000-00aa00389b71').bytes_le
wfx.SubFormat.Data1 = int.from_bytes(sub[0:4], 'little')
wfx.SubFormat.Data2 = int.from_bytes(sub[4:6], 'little')
wfx.SubFormat.Data3 = int.from_bytes(sub[6:8], 'little')
for k in range(8):
    wfx.SubFormat.Data4[k] = sub[8 + k]

frames = int(rate * duration)
data = bytearray()
for i in range(frames):
    t = i / rate
    env = min(1.0, t / 0.05, (duration - t) / 0.05)
    s = int(max(-1.0, min(1.0, env)) * amp * math.sin(2 * math.pi * freq * t))
    data.extend(struct.pack('<hhhh', 0, 0, s, s))

buf = ctypes.create_string_buffer(bytes(data))
hwo = ctypes.c_void_p()
rc = winmm.waveOutOpen(ctypes.byref(hwo), ctypes.c_void_p(dev), ctypes.byref(wfx), None, None, 0)
print('waveOutOpen rc=', rc, 'device=', dev, 'ch=', channels, 'rate=', rate, 'dur=', duration, 'freq=', freq)
if rc != 0:
    raise SystemExit('waveOutOpen failed')

hdr = WAVEHDR()
hdr.lpData = ctypes.cast(buf, ctypes.c_void_p)
hdr.dwBufferLength = len(data)
hdr.dwLoops = 0
rc = winmm.waveOutPrepareHeader(hwo, ctypes.byref(hdr), ctypes.sizeof(hdr))
print('waveOutPrepareHeader rc=', rc)
t0 = time.monotonic()
rc = winmm.waveOutWrite(hwo, ctypes.byref(hdr), ctypes.sizeof(hdr))
print('waveOutWrite rc=', rc, 'bytes=', len(data))
time.sleep(duration + 0.5)
winmm.waveOutReset(hwo)
winmm.waveOutUnprepareHeader(hwo, ctypes.byref(hdr), ctypes.sizeof(hdr))
winmm.waveOutClose(hwo)
print('played in %.2fs' % (time.monotonic() - t0))
