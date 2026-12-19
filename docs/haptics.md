# DualSense Bluetooth HD haptics

This document describes how DS5Forwarder forwards HD haptics to a Bluetooth
DualSense while the controller is presented to a Windows streaming PC as a wired USB
DualSense via VIIPER.

## Audio path

VIIPER's `dualsense_full` device type adds the DualSense USB audio interfaces.
It exposes the audio as raw TCP PCM on a configurable local port
(`--audio-port`, default `5000`):

- 48 kHz, signed 16-bit little-endian, 4 interleaved channels
- channels 0/1: speaker audio
- channels 2/3: haptics audio
- 384-byte packets (48 frames / 1 ms)

The Host PC feeder connects to that local audio port, extracts channels 2/3,
boxcar-decimates 16:1 to 3 kHz, converts to signed 8-bit stereo, and writes
the result to the controller as Bluetooth report `0x32`.

## Bluetooth report `0x32`

Report `0x32` is 142 bytes total: report ID, 137-byte payload, and CRC32 LE at
offset 138 with seed `0xA2` (the same CRC family as output report `0x31`).

Layout:

| Offset | Content |
| --- | --- |
| 0 | report ID `0x32` |
| 1 | sequence nibble (high) + tag 0 (low), shared with `0x31` |
| 2-7 | packet `0x11`: `0x91 0x04 0x66 <len> <len> <counter>` |
| 8-9 | packet `0x12`: `0x92 0x40` (64 B) or `0xD2 0x40` (128 B) |
| 10-137 | haptics PCM, one or two 64-byte blocks, zero padded |
| 138-141 | CRC32 LE |

The `len` fields set the controller-side audio buffer length (16-127, default
100; 48 is the firmware default). The counter advances by one or two frames
per report.

### Init-prime

Before sending `0x11`/`0x12` haptics frames, the feeder sends a 142-byte
init-prime report: report ID `0x32`, sequence/tag byte `0x10`, packet `0x10`
(`0x90 0x3F`) carrying a 47-byte state blob. Without this prime the controller
acknowledges packets but does not drive the actuators.

### Framing conventions

The encoder follows the public reverse-engineering work used by DS5Dongle,
XephyLon/dualsense-bt-haptics, yyusvf/ds5-bt-haptics, KROU4/dualsense-bt, and
SAxense. The init-prime state blob matches the DSX SetStateData blob used by
those implementations.

## Single-writer feeder

One process owns the DualSense hidraw fd with an exclusive `flock` and writes
both output report `0x31` (triggers, rumble, LEDs) and `0x32` (haptics) through
the same event loop:

- `0x31` feedback is serviced immediately.
- `0x32` haptics reports use a bounded paced queue (default max 4 pending;
  drop-oldest) and fixed 10.667 ms slots.
- Unchanged `0x31` output state is deduplicated and resent at `--feedback-refresh`
  intervals.
- Bursts of distinct `0x31` reports are merged before writing.
- Silent `0x32` traffic stops after `--haptics-idle-timeout` (default 0.5 s).
- `--haptics-double` packs two 64-byte frames per report (21.333 ms cadence,
  half the Bluetooth packet rate).
- `--haptics-buffer` sets the controller-side buffer length (16-127, default 100).

Systemd runs the feeder with `SCHED_RR` priority 10. The installer also disables
Bluetooth USB autosuspend and Wi-Fi power-save for lower jitter.

## Testing

Run the unit tests:

```bash
python3 -m unittest discover -s tests
```

Optional VIIPER smoke test (uses alternate localhost ports and does not touch
the running service):

```bash
python3 tests/viiper_dualsense_full_smoke.py --viiper-bin "$HOME/ds5forwarder/bin/viiper-linux-amd64"
```

Streaming PC haptics test tone (5 seconds, 60 Hz, amplitude 30000):

```bash
python windows/ds5_haptics_tone.py 5 60 30000
```

The feeder log should show `haptics_init=1`, increasing `haptics_out`,
`haptics_err=0`, and `bad_crc=0`.
