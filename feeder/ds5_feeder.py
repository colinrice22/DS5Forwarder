#!/usr/bin/env python3
"""DS5Forwarder feeder daemon (single-writer DualSense BT to VIIPER).

Reads a Bluetooth PS5 DualSense from Linux hidraw (report 0x31, 78 bytes)
and feeds a VIIPER virtual USB DualSense over its localhost TCP API.
Translates 31-byte VIIPER feedback packets back into DualSense Bluetooth
output report 0x31 (78 bytes, CRC32 seed 0xA2) and writes them to hidraw.

With ``--device-type dualsense_full --audio-port N`` it also consumes VIIPER's
4-channel 48 kHz s16le audio TCP stream, extracts channels 2/3, encodes the
142-byte Bluetooth report 0x32 (CRC32 seed 0xA2), and writes it through the
same hidraw fd and event loop. A single process/fd owns both 0x31 and 0x32.

Uses only the Python standard library.
"""

import argparse
import errno
import gc
import glob
import json
import logging
import os
import select
import signal
import socket
import struct
import sys
import time
import zlib

try:
    import fcntl
except ImportError:  # Windows unit-test host
    fcntl = None

from ds5_haptics import (
    VIIPER_PACKET_SIZE,
    DEFAULT_BUFFER_LENGTH,
    HAPTICS_DOUBLE_INTERVAL,
    HAPTICS_REPORT_INTERVAL,
    MAX_BUFFER_LENGTH,
    MIN_BUFFER_LENGTH,
    HapticsEncoder,
    HapticsPacer,
    build_init_prime_report,
)

# DualSense Bluetooth report constants (Linux hid-playstation).
BT_INPUT_REPORT_ID = 0x31
BT_INPUT_REPORT_SIZE = 78
BT_OUTPUT_REPORT_ID = 0x31
BT_OUTPUT_REPORT_SIZE = 78
BT_OUTPUT_TAG = 0x10
INPUT_CRC_SEED = 0xA1
OUTPUT_CRC_SEED = 0xA2

# VIIPER DualSense input state size / feedback size.
VIIPER_INPUT_STATE_SIZE = 33
VIIPER_FEEDBACK_SIZE = 31
# dualsense_full appends 6 audio fields (speaker/mic volume, audio control,
# mic mute LED, power-save control, audio control 2) to the 31-byte feedback.
VIIPER_FEEDBACK_SIZE_FULL = VIIPER_FEEDBACK_SIZE + 6

# DPad hat index -> VIIPER DPad bitfield (Up=1, Down=2, Left=4, Right=8).
HAT_TO_DPAD = {
    0: 0x01,  # up
    1: 0x01 | 0x08,  # up-right
    2: 0x08,  # right
    3: 0x02 | 0x08,  # down-right
    4: 0x02,  # down
    5: 0x02 | 0x04,  # down-left
    6: 0x04,  # left
    7: 0x01 | 0x04,  # up-left
    8: 0x00,  # neutral
}

log = logging.getLogger("ds5feeder")


def _hidraw_get_feature(fd, report_id, length):
    """Read a hidraw feature report via HIDIOCGFEATURE (Linux only)."""
    if fcntl is None or not sys.platform.startswith("linux"):
        return None
    # _IOC(_IOC_READ | _IOC_WRITE, 'H', 0x07, length)
    request = (3 << 30) | (length << 16) | (ord("H") << 8) | 0x07
    buf = bytearray(length)
    buf[0] = report_id & 0xFF
    try:
        fcntl.ioctl(fd, request, buf, True)
    except OSError:
        return None
    return bytes(buf)


def crc32_report(seed: int, data: bytes) -> int:
    """Linux ps_check_crc32 / dualsense CRC: zlib.crc32(seed_byte + data)."""
    return zlib.crc32(bytes((seed,)) + data) & 0xFFFFFFFF


def find_dualsense_hidraw(preferred=None):
    """Locate the BT DualSense hidraw node via sysfs."""
    if preferred:
        return preferred if os.path.exists(preferred) else None

    # Exact Bluetooth hid device path (0005:054C:0CE6 = bus 5, VID 054C, PID 0CE6).
    candidates = []
    for hid_dir in glob.glob("/sys/bus/hid/devices/0005:054C:0CE6.*"):
        for node in glob.glob(os.path.join(hid_dir, "hidraw", "hidraw*")):
            candidates.append("/dev/" + os.path.basename(node))
    if candidates:
        return sorted(candidates)[0]

    # Fallback: scan hidraw uevent files (Bluetooth bus 0x0005 only).
    for uevent in glob.glob("/sys/class/hidraw/hidraw*/device/uevent"):
        try:
            text = open(uevent, "r", encoding="utf-8", errors="replace").read().upper()
        except OSError:
            continue
        if "0005:" in text and "054C" in text and "0CE6" in text:
            name = os.path.basename(os.path.dirname(os.path.dirname(uevent)))
            return "/dev/" + name
    return None


def build_neutral_state() -> bytes:
    buf = bytearray(VIIPER_INPUT_STATE_SIZE)
    # Sticks 0 (center), buttons 0, dpad 0, triggers 0, touch inactive,
    # gyro 0, accel (0, 0, -8192) matching VIIPER's resting default.
    struct.pack_into("<hhh", buf, 27, 0, 0, -8192)
    return bytes(buf)


def parse_bt_input(report: bytes) -> bytes:
    """Translate a 78-byte DualSense BT input 0x31 report into VIIPER's 33-byte state."""
    p = report[2:65]  # common dualsense_input_report (63 bytes)

    # Sticks: DualSense 0..255 (128 center) -> VIIPER int8 -128..127 (0 center).
    # Two's-complement byte of (raw - 128) is (raw - 128) & 0xFF.
    sticks = bytes(((p[i] - 128) & 0xFF) for i in range(4))

    buttons0 = p[7] & 0xF0  # strip hat nibble
    buttons = buttons0 | (p[8] << 8) | (p[9] << 16) | (p[10] << 24)
    hat = p[7] & 0x0F
    dpad = HAT_TO_DPAD.get(hat, 0x00)

    l2 = p[4]
    r2 = p[5]

    def parse_touch(off):
        contact = p[off]
        active = (contact & 0x80) == 0
        if not active:
            return 0, 0, False
        x = p[off + 1] | ((p[off + 2] & 0x0F) << 8)
        y = (p[off + 2] >> 4) | (p[off + 3] << 4)
        return min(x, 1920), min(y, 1080), True

    t1x, t1y, t1a = parse_touch(32)
    t2x, t2y, t2a = parse_touch(36)

    gyro = struct.unpack_from("<hhh", p, 15)
    accel = struct.unpack_from("<hhh", p, 21)

    buf = bytearray(VIIPER_INPUT_STATE_SIZE)
    buf[0:4] = sticks
    struct.pack_into("<I", buf, 4, buttons)
    buf[8] = dpad
    buf[9] = l2
    buf[10] = r2
    struct.pack_into("<HHB", buf, 11, t1x, t1y, 1 if t1a else 0)
    struct.pack_into("<HHB", buf, 16, t2x, t2y, 1 if t2a else 0)
    struct.pack_into("<hhh", buf, 21, *gyro)
    struct.pack_into("<hhh", buf, 27, *accel)
    return bytes(buf)


def build_bt_output(feedback: bytes, seq: int) -> bytes:
    """Translate VIIPER feedback (31, or 37 for dualsense_full) into BT report 0x31."""
    if len(feedback) not in (VIIPER_FEEDBACK_SIZE, VIIPER_FEEDBACK_SIZE_FULL):
        raise ValueError("feedback must be 31 or 37 bytes")

    flags1, flags2, flags3 = feedback[0], feedback[1], feedback[2]
    rumble_small, rumble_large = feedback[3], feedback[4]
    led_r, led_g, led_b = feedback[5], feedback[6], feedback[7]
    player_leds = feedback[8]
    r2_mode, r2_params = feedback[9], feedback[10:20]
    l2_mode, l2_params = feedback[20], feedback[21:31]

    # Rebuild the USB-style output report (0x02 + 47-byte common area) with the
    # same offsets VIIPER uses, then shift the common area into the BT layout.
    usb = bytearray(48)
    usb[0] = 0x02
    usb[1] = flags1  # valid_flag0
    usb[2] = flags2  # valid_flag1
    usb[3] = rumble_small  # motor_right
    usb[4] = rumble_large  # motor_left
    usb[11] = r2_mode
    usb[12:22] = r2_params
    usb[22] = l2_mode
    usb[23:33] = l2_params
    usb[39] = flags3  # valid_flag2
    usb[44] = player_leds
    usb[45] = led_r
    usb[46] = led_g
    usb[47] = led_b

    if len(feedback) >= VIIPER_FEEDBACK_SIZE_FULL:
        # dualsense_full appends the audio/control fields after the 31-byte base.
        (
            speaker_volume,
            mic_volume,
            audio_control,
            mic_mute_led,
            power_save_control,
            audio_control2,
        ) = feedback[31:37]
        usb[6] = speaker_volume      # common offset 5
        usb[7] = mic_volume          # common offset 6
        usb[8] = audio_control       # common offset 7
        usb[9] = mic_mute_led        # common offset 8
        usb[10] = power_save_control  # common offset 9
        usb[38] = audio_control2     # common offset 37
    else:
        # The base device has no audio fields; do not advertise audio validity
        # bits with zero values (that would reset the physical controller audio).
        flags1 &= ~(0x20 | 0x40 | 0x80)
        flags2 &= ~(0x01 | 0x02 | 0x80)
        usb[1] = flags1
        usb[2] = flags2

    out = bytearray(BT_OUTPUT_REPORT_SIZE)
    out[0] = BT_OUTPUT_REPORT_ID
    out[1] = (seq & 0x0F) << 4  # high nibble sequence, low nibble tag (0)
    out[2] = BT_OUTPUT_TAG  # 0x10 magic tag
    out[3:50] = usb[1:48]  # 47-byte common area
    crc = crc32_report(OUTPUT_CRC_SEED, bytes(out[:74]))
    struct.pack_into("<I", out, 74, crc)
    return bytes(out)


class Feeder:
    def __init__(self, args):
        self.args = args
        self.device_type = getattr(args, "device_type", "dualsense")
        self.feedback_size = (
            VIIPER_FEEDBACK_SIZE_FULL
            if self.device_type.endswith("_full")
            else VIIPER_FEEDBACK_SIZE
        )
        self.running = True
        self.sock = None
        self.tx_buf = bytearray()
        self.fb_buf = bytearray()
        self.hid_fd = None
        self.hid_path = None
        self.bus_id = None
        self.dev_id = None
        self.out_seq = 0
        self.neutral_state = build_neutral_state()
        self.last_feedback = None
        self.last_feedback_time = 0.0
        self.pending_feedback = None
        self.last_feature_request = 0.0

        self.audio_port = int(getattr(args, "audio_port", 0) or 0)
        self.audio_host = getattr(args, "audio_host", "127.0.0.1")
        self.audio_enabled = self.audio_port > 0
        self.audio_sock = None
        self.next_audio_connect = 0.0
        self.audio_connect_logged = 0.0
        self.haptics_buffer = int(
            getattr(args, "haptics_buffer", DEFAULT_BUFFER_LENGTH)
        )
        self.haptics_double = bool(getattr(args, "haptics_double", False))
        self.haptics_idle_timeout = float(
            getattr(args, "haptics_idle_timeout", 0.5)
        )
        self.enc = self._new_encoder() if self.audio_enabled else None
        self.haptics = (
            HapticsPacer(
                max_pending=getattr(args, "haptics_queue", 4),
                interval=(
                    HAPTICS_DOUBLE_INTERVAL
                    if self.haptics_double
                    else HAPTICS_REPORT_INTERVAL
                ),
            )
            if self.audio_enabled
            else None
        )

        self.stats = {
            "input_valid": 0,
            "input_bad_crc": 0,
            "input_other": 0,
            "input_mic": 0,
            "feedback": 0,
            "feedback_skipped": 0,
            "feedback_logged": 0,
            "bt_out_ok": 0,
            "bt_out_err": 0,
            "stream_reconnects": 0,
            "hid_reopens": 0,
            "audio_bytes": 0,
            "audio_reconnects": 0,
            "haptics_init": 0,
            "haptics_reports": 0,
            "haptics_ok": 0,
            "haptics_err": 0,
            "haptics_drops": 0,
            "haptics_idle_skipped": 0,
        }
        self.last_input_time = 0.0
        self.last_neutral_time = 0.0
        self.last_stats_time = time.monotonic()
        self.last_no_input_warn = 0.0
        self.bad_crc_logged = 0
        self.saw_hid = False

    def _new_encoder(self):
        return HapticsEncoder(
            frames_per_report=2 if self.haptics_double else 1,
            buffer_len=self.haptics_buffer,
            seq_source=self.next_bt_seq,
            idle_timeout=self.haptics_idle_timeout,
        )

    def next_bt_seq(self):
        """Shared 4-bit sequence nibble for all Bluetooth output reports."""
        seq = self.out_seq & 0x0F
        self.out_seq = (self.out_seq + 1) & 0x0F
        return seq

    # ---- VIIPER API helpers ------------------------------------------------
    def api_request(self, cmd: str):
        payload = (cmd + "\0").encode("utf-8")
        with socket.create_connection(
            (self.args.api_host, self.args.api_port), timeout=3.0
        ) as s:
            s.settimeout(3.0)
            s.sendall(payload)
            chunks = []
            while True:
                try:
                    chunk = s.recv(4096)
                except socket.timeout:
                    break
                if not chunk:
                    break
                chunks.append(chunk)
        raw = b"".join(chunks).strip()
        if not raw:
            return None
        return json.loads(raw.decode("utf-8", errors="replace"))

    def ensure_device(self):
        self.api_request("ping")
        bus_list = self.api_request("bus/list") or {}
        buses = bus_list.get("buses") or []
        if buses:
            self.bus_id = buses[0]
        else:
            resp = self.api_request("bus/create")
            self.bus_id = resp["busId"]

        devices = (self.api_request(f"bus/{self.bus_id}/list") or {}).get(
            "devices"
        ) or []
        for dev in devices:
            if dev.get("type") == self.args.device_type:
                self.dev_id = str(dev["devId"])
                log.info(
                    "Reusing VIIPER device bus=%s dev=%s", self.bus_id, self.dev_id
                )
                return
        resp = self.api_request(f"bus/{self.bus_id}/add {self.device_add_options()}")
        self.dev_id = str(resp["devId"])
        log.info(
            "Created VIIPER device type=%s bus=%s dev=%s response=%s",
            self.args.device_type,
            self.bus_id,
            self.dev_id,
            resp,
        )

    def device_add_options(self):
        opts = {"type": self.args.device_type}
        if self.audio_enabled:
            opts["deviceSpecific"] = {"audio_port": self.audio_port}
        return json.dumps(opts, separators=(",", ":"))

    def connect_stream(self):
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None
        self.ensure_device()
        s = socket.create_connection(
            (self.args.api_host, self.args.api_port), timeout=3.0
        )
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        s.sendall(f"bus/{self.bus_id}/{self.dev_id}\0".encode("ascii"))
        s.setblocking(False)
        self.sock = s
        self.tx_buf.clear()
        self.fb_buf.clear()
        self.pending_feedback = None
        log.info("Connected VIIPER stream bus=%s dev=%s", self.bus_id, self.dev_id)
        self.queue_tx(self.neutral_state)

    def queue_tx(self, data: bytes):
        if len(self.tx_buf) < 4096:
            self.tx_buf.extend(data)
        else:
            # Drop oldest states if the stream is wedged.
            del self.tx_buf[: len(self.tx_buf) // 2]
            self.tx_buf.extend(data)

    def flush_tx(self):
        if not self.tx_buf or self.sock is None:
            return
        try:
            n = self.sock.send(self.tx_buf)
        except (BlockingIOError, InterruptedError):
            return
        except OSError as exc:
            raise ConnectionError(f"VIIPER stream send failed: {exc}") from exc
        if n:
            del self.tx_buf[:n]

    # ---- VIIPER dualsense_full audio -> BT 0x32 haptics --------------------
    def close_audio(self, reason=""):
        if self.audio_sock is not None:
            try:
                self.audio_sock.close()
            except OSError:
                pass
            if reason:
                log.warning("Closed VIIPER audio (%s)", reason)
        self.audio_sock = None
        self.enc = self._new_encoder() if self.audio_enabled else None
        if self.haptics is not None:
            self.drop_pending_haptics()

    def connect_audio(self):
        if not self.audio_enabled:
            return
        self.close_audio()
        s = socket.create_connection((self.audio_host, self.audio_port), timeout=3.0)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        s.setblocking(False)
        self.audio_sock = s
        log.info(
            "Connected VIIPER audio %s:%d (channels 2/3 -> BT 0x32)",
            self.audio_host,
            self.audio_port,
        )

    def drop_pending_haptics(self):
        if self.haptics is not None:
            dropped = self.haptics.clear()
            if dropped:
                self.stats["haptics_drops"] += dropped

    def handle_audio_bytes(self, data: bytes):
        if not self.audio_enabled or not data:
            return
        self.stats["audio_bytes"] += len(data)
        before_skipped = self.enc.idle_skipped
        reports = self.enc.feed_bytes(data)
        skipped = self.enc.idle_skipped - before_skipped
        if skipped:
            # Windows keeps the USB audio endpoint streaming zeros; once the
            # haptics stream pauses, do not let stale queued frames linger.
            self.stats["haptics_idle_skipped"] += skipped
            self.drop_pending_haptics()
        for report in reports:
            self.stats["haptics_reports"] += 1
            if self.hid_fd is None:
                self.stats["haptics_drops"] += 1
            else:
                before = self.haptics.dropped
                self.haptics.enqueue(report)
                if self.haptics.dropped != before:
                    self.stats["haptics_drops"] += 1

    def flush_haptics(self, now=None):
        if self.haptics is None:
            return
        if self.hid_fd is None:
            self.drop_pending_haptics()
            return
        report = self.haptics.pop_due(now)
        if report is None:
            return
        try:
            n = os.write(self.hid_fd, report)
        except OSError as exc:
            self.stats["haptics_err"] += 1
            self.close_hidraw(f"haptics write error: {exc}")
            return
        if n == len(report):
            self.stats["haptics_ok"] += 1
        else:
            self.stats["haptics_err"] += 1
            log.warning("short haptics hidraw write %d/%d", n, len(report))

    # ---- hidraw ------------------------------------------------------------
    def open_hidraw(self):
        path = find_dualsense_hidraw(self.args.hidraw)
        if not path:
            return False
        try:
            fd = os.open(path, os.O_RDWR)
        except OSError as exc:
            log.debug("open hidraw %s failed: %s", path, exc)
            return False
        if fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in (errno.EACCES, errno.EAGAIN):
                    log.error(
                        "Refusing second hidraw writer: %s is locked by another process",
                        path,
                    )
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                    return False
                log.debug("flock unsupported on hidraw %s: %s", path, exc)
        self.hid_fd = fd
        self.hid_path = path
        self.saw_hid = True
        self.last_feedback = None
        self.stats["hid_reopens"] += 1
        log.info("Opened DualSense hidraw %s (single writer)", path)
        # Reading feature 0x05 asks the controller for full 0x31 input reports
        # (the same trick hid-playstation and other BT bridges use). Harmless if
        # the kernel driver already did it.
        if _hidraw_get_feature(fd, 0x05, 41) is None:
            log.debug("HID feature 0x05 request failed on %s (continuing)", path)
        if self.audio_enabled:
            try:
                prime = build_init_prime_report()
                n = os.write(fd, prime)
                if n != len(prime):
                    log.warning(
                        "short haptics init-prime hidraw write %d/%d", n, len(prime)
                    )
                else:
                    self.stats["haptics_init"] += 1
            except OSError as exc:
                log.warning("haptics init-prime write error: %s", exc)
                self.close_hidraw(f"haptics init-prime error: {exc}")
                return False
        return True

    def close_hidraw(self, reason=""):
        if self.hid_fd is not None:
            try:
                os.close(self.hid_fd)
            except OSError:
                pass
            log.warning("Closed DualSense hidraw %s (%s)", self.hid_path, reason)
        self.hid_fd = None
        self.hid_path = None
        self.last_feedback = None
        self.pending_feedback = None
        self.drop_pending_haptics()

    def handle_input_report(self, report: bytes):
        if (
            len(report) >= 2
            and report[0] == BT_INPUT_REPORT_ID
            and (report[1] & 0x02)
        ):
            # Bluetooth microphone/audio payload, not controller state.
            self.stats["input_mic"] += 1
            return
        if len(report) != BT_INPUT_REPORT_SIZE or report[0] != BT_INPUT_REPORT_ID:
            self.stats["input_other"] += 1
            if (
                len(report) > 0
                and report[0] == 0x01
                and self.hid_fd is not None
                and time.monotonic() - self.last_feature_request > 1.0
            ):
                # Controller is still in short simple-BT report mode.
                self.last_feature_request = time.monotonic()
                _hidraw_get_feature(self.hid_fd, 0x05, 41)
            return
        expected = struct.unpack_from("<I", report, 74)[0]
        actual = crc32_report(INPUT_CRC_SEED, report[:74])
        if expected != actual:
            self.stats["input_bad_crc"] += 1
            if self.args.accept_bad_crc:
                pass
            else:
                if self.bad_crc_logged < 5 or self.stats["input_bad_crc"] % 100 == 0:
                    log.error(
                        "BT input CRC mismatch: got=0x%08X calc=0x%08X (total=%d)",
                        expected,
                        actual,
                        self.stats["input_bad_crc"],
                    )
                    self.bad_crc_logged += 1
                return
        state = parse_bt_input(report)
        self.stats["input_valid"] += 1
        self.last_input_time = time.monotonic()
        if self.stats["input_valid"] == 1:
            log.info(
                "First valid BT input report: sticks=(%d,%d,%d,%d) trig=(L2=%d,R2=%d)",
                struct.unpack_from("<b", state, 0)[0],
                struct.unpack_from("<b", state, 1)[0],
                struct.unpack_from("<b", state, 2)[0],
                struct.unpack_from("<b", state, 3)[0],
                state[9],
                state[10],
            )
        self.queue_tx(state)

    def queue_feedback(self, fb: bytes):
        """Merge one VIIPER feedback frame into the pending output state."""
        if len(fb) > VIIPER_FEEDBACK_SIZE_FULL:
            fb = fb[:VIIPER_FEEDBACK_SIZE_FULL]
        if len(fb) < VIIPER_FEEDBACK_SIZE:
            return
        self.stats["feedback"] += 1
        if self.pending_feedback is None:
            pending = bytearray(self.feedback_size)
            pending[: len(fb)] = fb
            self.pending_feedback = pending
            return

        p = self.pending_feedback
        f1, f2, f3 = fb[0], fb[1], fb[2]
        # Each frame only changes fields whose valid flags are set. Merge a
        # burst into one state carrying the union of the flags and the latest
        # value of each field so stale intermediate reports do not reach BT.
        p[0] |= f1
        p[1] |= f2
        p[2] |= f3
        if f1 & 0x03:  # rumble / haptics select
            p[3:5] = fb[3:5]
        if f2 & 0x04:  # lightbar colour
            p[5:8] = fb[5:8]
        if f2 & 0x10:  # player LEDs
            p[8] = fb[8]
        if f1 & 0x04:  # R2 trigger effect
            p[9:20] = fb[9:20]
        if f1 & 0x08:  # L2 trigger effect
            p[20:31] = fb[20:31]
        if (
            len(p) >= VIIPER_FEEDBACK_SIZE_FULL
            and len(fb) >= VIIPER_FEEDBACK_SIZE_FULL
        ):
            if f1 & 0x20:
                p[31] = fb[31]  # speaker volume
            if f1 & 0x40:
                p[32] = fb[32]  # microphone volume
            if f1 & 0x80:
                p[33] = fb[33]  # audio control
            if f2 & 0x01:
                p[34] = fb[34]  # mic mute LED
            if f2 & 0x02:
                p[35] = fb[35]  # power-save control
            if f2 & 0x80:
                p[36] = fb[36]  # audio control 2

    def flush_feedback(self, now=None):
        """Write the merged 0x31 state to hidraw, suppressing redundant repeats."""
        if self.pending_feedback is None:
            return
        fb = bytes(self.pending_feedback)
        self.pending_feedback = None
        if now is None:
            now = time.monotonic()
        refresh = float(getattr(self.args, "feedback_refresh", 0.5))
        if (
            refresh > 0
            and fb == self.last_feedback
            and now - self.last_feedback_time < refresh
        ):
            self.stats["feedback_skipped"] += 1
            return
        self.last_feedback = fb
        self.last_feedback_time = now

        flags1, flags2, flags3 = fb[0], fb[1], fb[2]
        rumble_small, rumble_large = fb[3], fb[4]
        led_r, led_g, led_b = fb[5], fb[6], fb[7]
        player = fb[8]
        r2_mode, r2_params = fb[9], fb[10:20]
        l2_mode, l2_params = fb[20], fb[21:31]

        status = "no-hidraw"
        if self.hid_fd is not None:
            try:
                out = build_bt_output(fb, self.next_bt_seq())
                n = os.write(self.hid_fd, out)
                if n == len(out):
                    self.stats["bt_out_ok"] += 1
                    status = f"bt-out-ok(seq={self.out_seq},bytes={n})"
                else:
                    self.stats["bt_out_err"] += 1
                    status = f"bt-out-short({n}/{len(out)})"
                    self.close_hidraw("short bt out write")
            except OSError as exc:
                self.stats["bt_out_err"] += 1
                status = f"bt-out-error({exc})"
                self.close_hidraw(f"bt out error: {exc}")

        level = logging.DEBUG
        if self.stats["feedback_logged"] < 8:
            self.stats["feedback_logged"] += 1
            level = logging.INFO
        log.log(
            level,
            "Feedback #%d f1=0x%02X f2=0x%02X f3=0x%02X rumble=%d/%d "
            "led=%02X%02X%02X player=0x%02X "
            "R2=mode:0x%02X params:%s L2=mode:0x%02X params:%s -> %s",
            self.stats["feedback"],
            flags1,
            flags2,
            flags3,
            rumble_small,
            rumble_large,
            led_r,
            led_g,
            led_b,
            player,
            r2_mode,
            r2_params.hex(),
            l2_mode,
            l2_params.hex(),
            status,
        )

    def handle_feedback(self, fb: bytes):
        """Queue and immediately flush one feedback frame (single-frame helper)."""
        self.queue_feedback(fb)
        self.flush_feedback()

    # ---- main loop ---------------------------------------------------------
    def stop(self, *_):
        self.running = False

    def maybe_log_stats(self):
        now = time.monotonic()
        if now - self.last_stats_time >= self.args.stats_interval:
            self.last_stats_time = now
            log.info(
                "Stats: valid=%d bad_crc=%d other=%d mic=%d feedback=%d "
                "feedback_skip=%d bt_out_ok=%d "
                "bt_out_err=%d stream_reconnects=%d hid_reopens=%d hidraw=%s "
                "audio_port=%d audio_reconnects=%d haptics_init=%d "
                "haptics_in=%d haptics_out=%d haptics_err=%d haptics_drop=%d "
                "haptics_idle_skip=%d",
                self.stats["input_valid"],
                self.stats["input_bad_crc"],
                self.stats["input_other"],
                self.stats["input_mic"],
                self.stats["feedback"],
                self.stats["feedback_skipped"],
                self.stats["bt_out_ok"],
                self.stats["bt_out_err"],
                self.stats["stream_reconnects"],
                self.stats["hid_reopens"],
                self.hid_path or "none",
                self.audio_port,
                self.stats["audio_reconnects"],
                self.stats["haptics_init"],
                self.stats["haptics_reports"],
                self.stats["haptics_ok"],
                self.stats["haptics_err"],
                self.stats["haptics_drops"],
                self.stats["haptics_idle_skipped"],
            )

    def run(self):
        while self.running:
            # Establish VIIPER stream.
            if self.sock is None:
                try:
                    self.connect_stream()
                except Exception as exc:
                    log.error(
                        "VIIPER connect failed (%s:%s): %s",
                        self.args.api_host,
                        self.args.api_port,
                        exc,
                    )
                    time.sleep(1.0)
                    continue

            # Establish hidraw (log once per appearance attempt).
            if self.hid_fd is None:
                if not self.open_hidraw():
                    if not getattr(self, "_waiting_hid_logged", False):
                        log.info(
                            "Waiting for Bluetooth DualSense hidraw (0005:054C:0CE6)..."
                        )
                        self._waiting_hid_logged = True
                    time.sleep(0.25)
                else:
                    self._waiting_hid_logged = False

            # Establish VIIPER audio (dualsense_full haptics) if configured.
            now = time.monotonic()
            if (
                self.audio_enabled
                and self.audio_sock is None
                and now >= self.next_audio_connect
            ):
                try:
                    self.connect_audio()
                    self.audio_connect_logged = 0.0
                except OSError as exc:
                    self.next_audio_connect = time.monotonic() + 1.0
                    if time.monotonic() - self.audio_connect_logged >= 10.0:
                        log.warning(
                            "VIIPER audio connect failed (%s:%d): %s",
                            self.audio_host,
                            self.audio_port,
                            exc,
                        )
                        self.audio_connect_logged = time.monotonic()

            rlist = [self.sock]
            if self.hid_fd is not None:
                rlist.append(self.hid_fd)
            if self.audio_sock is not None:
                rlist.append(self.audio_sock)

            timeout = 0.05
            if len(self.fb_buf) >= self.feedback_size:
                timeout = 0.0
            if (
                self.audio_enabled
                and self.hid_fd is not None
                and self.haptics is not None
                and self.haptics.queue
            ):
                now = time.monotonic()
                due = self.haptics.next_due(now)
                timeout = max(0.0, min(timeout, due - now))

            try:
                readable, _, _ = select.select(rlist, [], [], timeout)
            except (OSError, ValueError) as exc:
                if self.hid_fd is not None:
                    self.close_hidraw(f"select error: {exc}")
                else:
                    log.warning("select error on stream: %s", exc)
                    try:
                        self.sock.close()
                    except Exception:
                        pass
                    self.sock = None
                if self.audio_sock is not None:
                    self.close_audio(f"select error: {exc}")
                    self.stats["audio_reconnects"] += 1
                    self.next_audio_connect = time.monotonic() + 0.3
                continue

            # Input from DualSense first so the virtual USB input stays fresh.
            if self.hid_fd is not None and self.hid_fd in readable:
                try:
                    report = os.read(self.hid_fd, 512)
                except OSError as exc:
                    self.close_hidraw(f"read error: {exc}")
                    report = None
                if report is not None:
                    if not report:
                        self.close_hidraw("EOF")
                    else:
                        self.handle_input_report(report)

            # Feedback from VIIPER: drain available bytes, merge bursts into one
            # 0x31 state, then write once.
            if self.sock in readable:
                stream_closed = False
                while True:
                    try:
                        data = self.sock.recv(4096)
                    except (BlockingIOError, InterruptedError):
                        break
                    except OSError as exc:
                        log.warning("VIIPER stream recv error: %s", exc)
                        data = b""
                    if data == b"":
                        stream_closed = True
                        break
                    self.fb_buf.extend(data)
                    if len(self.fb_buf) > self.feedback_size * 4096:
                        break
                if stream_closed:
                    log.warning("VIIPER stream closed; reconnecting")
                    try:
                        self.sock.close()
                    except Exception:
                        pass
                    self.sock = None
                    self.stats["stream_reconnects"] += 1
                    time.sleep(0.2)
                    continue

            max_fb = max(
                1, int(getattr(self.args, "max_feedback_per_loop", 256))
            )
            processed = 0
            while processed < max_fb and len(self.fb_buf) >= self.feedback_size:
                fb = bytes(self.fb_buf[: self.feedback_size])
                del self.fb_buf[: self.feedback_size]
                self.queue_feedback(fb)
                processed += 1
            self.flush_feedback()

            # Audio from VIIPER dualsense_full -> bounded, paced BT 0x32 queue.
            if self.audio_sock is not None and self.audio_sock in readable:
                try:
                    data = self.audio_sock.recv(8192)
                except (BlockingIOError, InterruptedError):
                    data = None
                except OSError as exc:
                    log.warning("VIIPER audio recv error: %s", exc)
                    data = b""
                if data == b"":
                    log.warning("VIIPER audio stream closed; reconnecting")
                    self.close_audio("stream closed")
                    self.stats["audio_reconnects"] += 1
                    self.next_audio_connect = time.monotonic() + 0.3
                elif data:
                    self.handle_audio_bytes(data)

            # 0x31 feedback was written immediately above; pace one 0x32 slot.
            now = time.monotonic()
            self.flush_haptics(now)

            # Flush queued input states / keep-alive neutrals.
            if (
                self.hid_fd is None or now - self.last_input_time > 0.25
            ) and now - self.last_neutral_time > 0.1:
                self.queue_tx(self.neutral_state)
                self.last_neutral_time = now
                if (
                    self.saw_hid
                    and self.hid_fd is not None
                    and now - self.last_no_input_warn > 5.0
                ):
                    log.warning("hidraw open but no valid input reports for >0.25s")
                    self.last_no_input_warn = now

            try:
                self.flush_tx()
            except ConnectionError as exc:
                log.warning("%s; reconnecting", exc)
                try:
                    self.sock.close()
                except Exception:
                    pass
                self.sock = None
                self.stats["stream_reconnects"] += 1
                time.sleep(0.2)

            self.maybe_log_stats()

        # Shutdown
        self.close_hidraw("shutdown")
        self.close_audio("shutdown")
        if self.sock is not None:
            try:
                self.sock.close()
            except Exception:
                pass


def build_parser():
    ap = argparse.ArgumentParser(description="DualSense BT hidraw -> VIIPER feeder")
    ap.add_argument("--api-host", default="127.0.0.1")
    ap.add_argument("--api-port", type=int, default=3242)
    ap.add_argument("--device-type", default="dualsense")
    ap.add_argument(
        "--audio-host",
        default="127.0.0.1",
        help="VIIPER dualsense_full audio TCP host",
    )
    ap.add_argument(
        "--audio-port",
        type=int,
        default=0,
        help="VIIPER dualsense_full audio TCP port (0 disables 0x32 haptics)",
    )
    ap.add_argument(
        "--haptics-queue",
        type=int,
        default=4,
        help="Max pending 0x32 reports before dropping oldest (default 4)",
    )
    ap.add_argument(
        "--haptics-buffer",
        type=int,
        default=DEFAULT_BUFFER_LENGTH,
        help="Controller-side audio buffer length byte, 16..127 (default 100)",
    )
    ap.add_argument(
        "--haptics-double",
        action="store_true",
        help="Pack two 64-byte haptics frames per 0x32 report (21.33 ms, half packet rate)",
    )
    ap.add_argument(
        "--haptics-idle-timeout",
        type=float,
        default=0.5,
        help="Stop 0x32 stream after this many seconds of silent PCM (0 disables)",
    )
    ap.add_argument(
        "--feedback-refresh",
        type=float,
        default=0.5,
        help="Resend unchanged 0x31 output state at most this often (0 disables dedupe)",
    )
    ap.add_argument(
        "--max-feedback-per-loop",
        type=int,
        default=256,
        help="Max VIIPER feedback frames merged per event-loop iteration (default 256)",
    )
    ap.add_argument("--hidraw", default=None, help="Explicit /dev/hidrawN override")
    ap.add_argument(
        "--accept-bad-crc",
        action="store_true",
        help="Parse reports even when input CRC32 does not match",
    )
    ap.add_argument("--stats-interval", type=float, default=5.0)
    ap.add_argument("--log-file", default=None)
    ap.add_argument("--log-level", default="INFO")
    return ap


def main(argv=None):
    ap = build_parser()
    args = ap.parse_args(argv)
    if args.audio_port and args.device_type != "dualsense_full":
        ap.error("--audio-port requires --device-type dualsense_full")
    if not MIN_BUFFER_LENGTH <= args.haptics_buffer <= MAX_BUFFER_LENGTH:
        ap.error(
            "--haptics-buffer must be %d..%d"
            % (MIN_BUFFER_LENGTH, MAX_BUFFER_LENGTH)
        )

    handlers = [logging.StreamHandler(sys.stdout)]
    if args.log_file:
        handlers.append(logging.FileHandler(args.log_file))
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=handlers,
    )

    gc.disable()  # avoid cyclic-GC pauses in the realtime-ish event loop
    feeder = Feeder(args)
    signal.signal(signal.SIGINT, feeder.stop)
    signal.signal(signal.SIGTERM, feeder.stop)
    log.info(
        "Starting ds5_feeder (VIIPER %s:%d type=%s audio_port=%d)",
        args.api_host,
        args.api_port,
        args.device_type,
        args.audio_port,
    )
    feeder.run()
    log.info("Feeder stopped. Final stats: %s", feeder.stats)


if __name__ == "__main__":
    main()
