"""DualSense Bluetooth haptics (report 0x32) encoder and pacer.

Wire layout follows current public reverse-engineering work (DS5Dongle,
XephyLon/dualsense-bt-haptics, yyusvf/ds5-bt-haptics, KROU4/dualsense-bt,
SAxense): sub-packet 0x11 carries the controller-side audio buffer length and
packet counter; sub-packet 0x12 carries 1 or 2 blocks of 32 stereo signed 8-bit
frames at 3 kHz. Report 0x32 is 142 bytes with a CRC32 seeded 0xA2.

The input side follows VIIPER's ``dualsense_full`` audio stream: 48 kHz signed
16-bit little-endian, 4 interleaved channels (0/1 speaker, 2/3 haptics),
384-byte packets (48 frames = 1 ms).

This module is pure stdlib.
"""

import struct
import time
import zlib
from collections import deque

REPORT_ID = 0x32
REPORT_TOTAL_SIZE = 142  # report ID + 137-byte payload + 4-byte CRC
PAYLOAD_SIZE = 137
CRC_OFFSET = REPORT_TOTAL_SIZE - 4
HAPTICS_PAYLOAD_SIZE = 64  # 32 stereo s8 frames @ 3 kHz (10.667 ms)
HAPTICS_FRAMES = 32
HAPTICS_MAX_FRAMES = 2 * HAPTICS_FRAMES
HAPTICS_MAX_PAYLOAD = 2 * HAPTICS_PAYLOAD_SIZE  # 128 bytes (21.333 ms)
HAPTICS_RATE = 3000
HAPTICS_REPORT_INTERVAL = HAPTICS_FRAMES / HAPTICS_RATE  # ~10.667 ms (93.75 Hz)
HAPTICS_DOUBLE_INTERVAL = HAPTICS_MAX_FRAMES / HAPTICS_RATE  # ~21.333 ms
HAPTICS_PCM_OFFSET = 10
DEFAULT_BUFFER_LENGTH = 100  # controller-side audio buffer (16..127); 48 is firmware default
MIN_BUFFER_LENGTH = 16
MAX_BUFFER_LENGTH = 127

VIIPER_AUDIO_RATE = 48000
VIIPER_AUDIO_CHANNELS = 4
VIIPER_FRAMES_PER_PACKET = 48  # 1 ms
VIIPER_PACKET_SIZE = VIIPER_FRAMES_PER_PACKET * VIIPER_AUDIO_CHANNELS * 2  # 384
DECIMATION = VIIPER_AUDIO_RATE // 3000  # 16 -> 3000 Hz

# Sub-packet headers: bit7 = sized, bit6 = double frame, bits0-5 = packet id.
PACKET_0X11_HEADER = 0x91
PACKET_0X12_HEADER_SINGLE = 0x92
PACKET_0X12_HEADER_DOUBLE = 0xD2
PACKET_0X12_FRAME_BYTES = 64
AUDIO_CONTROL_MASK = 0x66  # bits 1,2,5,6: two buffer-length bytes, counter, mandatory bit
AUDIO_CONTROL_POPCOUNT = 4

# Legacy SAxense framing constants kept for the init-prime report below.
PACKET_0X11_LENGTH = 7
PACKET_0X11_DATA = bytes((0xFE, 0x00, 0x00, 0x00, 0x00, 0xFF))
PACKET_0X11_COUNTER_OFFSET = 6
PACKET_0X12_HEADER = 0x92
PACKET_0X12_LENGTH = 64

_ZERO_PCM_REGION = bytes(CRC_OFFSET - HAPTICS_PCM_OFFSET)


def crc32_seed_a2(data: bytes) -> int:
    """CRC32 with the DualSense BT output/test seed 0xA2 (matches kernel/SAxense)."""
    return zlib.crc32(bytes((0xA2,)) + data) & 0xFFFFFFFF


def build_haptics_report(
    haptics_pcm_s8: bytes,
    *,
    counter: int = 0,
    seq: int = 0,
    buffer_len: int = DEFAULT_BUFFER_LENGTH,
) -> bytes:
    """Build a 142-byte Bluetooth report 0x32 carrying 64 or 128 bytes of stereo s8 haptics.

    Layout (DS5Dongle / XephyLon / yyusvf):
      [0]       0x32 report ID
      [1]       seq (high nibble) | tag (low nibble, 0)
      [2:8]     packet 0x11: 0x91 0x04 0x66 <buffer_len> <buffer_len> <counter>
      [8:10]    packet 0x12: 0x92 (64 B) or 0xD2 (128 B), frame size 0x40
      [10:138]  haptics PCM (1 or 2 blocks of 64 bytes), zero padded
      [138:142] CRC32 LE over bytes [0:138] with seed 0xA2
    """
    if len(haptics_pcm_s8) not in (HAPTICS_PAYLOAD_SIZE, HAPTICS_MAX_PAYLOAD):
        raise ValueError(
            "haptics payload must be 64 or 128 bytes, got %d" % len(haptics_pcm_s8)
        )
    buffer_len = int(buffer_len)
    if not MIN_BUFFER_LENGTH <= buffer_len <= MAX_BUFFER_LENGTH:
        raise ValueError(
            "buffer_len must be %d..%d, got %d"
            % (MIN_BUFFER_LENGTH, MAX_BUFFER_LENGTH, buffer_len)
        )

    double = len(haptics_pcm_s8) == HAPTICS_MAX_PAYLOAD
    report = bytearray(REPORT_TOTAL_SIZE)
    report[0] = REPORT_ID
    report[1] = (seq & 0x0F) << 4
    report[2] = PACKET_0X11_HEADER
    report[3] = AUDIO_CONTROL_POPCOUNT
    report[4] = AUDIO_CONTROL_MASK
    report[5] = buffer_len
    report[6] = buffer_len
    report[7] = counter & 0xFF
    report[8] = PACKET_0X12_HEADER_DOUBLE if double else PACKET_0X12_HEADER_SINGLE
    report[9] = PACKET_0X12_FRAME_BYTES
    report[HAPTICS_PCM_OFFSET : HAPTICS_PCM_OFFSET + len(haptics_pcm_s8)] = haptics_pcm_s8
    struct.pack_into(
        "<I", report, CRC_OFFSET, crc32_seed_a2(bytes(report[:CRC_OFFSET]))
    )
    return bytes(report)


def haptics_report_is_silent(report: bytes) -> bool:
    """True when a 0x32 report carries only zero PCM samples."""
    return report[HAPTICS_PCM_OFFSET:CRC_OFFSET] == _ZERO_PCM_REGION


# 47-byte host state for the 0x32 init-prime (packet 0x10) that opens the controller's
# Bluetooth audio/haptics stream. Matches the DSX SetStateData blob used by
# awalol/dualsense-bt-haptics and DualSenseClient's BuildInitPrime.
INIT_PRIME_STATE = bytes(
    (
        0xFD, 0xF7, 0x00, 0x00, 0x7F, 0x7F,
        0xFF, 0x09, 0x00, 0x0F, 0x00, 0x00, 0x00, 0x00,
        0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
        0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
        0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x0A,
        0x07, 0x00, 0x00, 0x02, 0x01,
        0x00,
        0xFF, 0xD7, 0x00,
    )
)
INIT_PRIME_STATE_SIZE = 47


def build_init_prime_report(state: bytes = INIT_PRIME_STATE) -> bytes:
    """Build the 142-byte Bluetooth report 0x32 init-prime (packet 0x10).

    Sending this state sub-packet opens the DualSense Bluetooth haptics stream
    before the 0x11/0x12 haptics frames are sent.
    """
    if len(state) != INIT_PRIME_STATE_SIZE:
        raise ValueError(
            f"init-prime state must be {INIT_PRIME_STATE_SIZE} bytes, got {len(state)}"
        )
    report = bytearray(REPORT_TOTAL_SIZE)
    report[0] = REPORT_ID
    report[1] = 0x10  # sequence/tag nibble used by known-working init-prime reports
    report[2] = 0x90  # packet 0x10 | sized
    report[3] = 0x3F  # 63-byte body: 47-byte state + zero tail
    report[4 : 4 + INIT_PRIME_STATE_SIZE] = state
    struct.pack_into(
        "<I", report, CRC_OFFSET, crc32_seed_a2(bytes(report[:CRC_OFFSET]))
    )
    return bytes(report)


def _s16_to_s8(sample: int) -> int:
    value = sample >> 8
    if value < -128:
        return -128
    if value > 127:
        return 127
    return value


class HapticsEncoder:
    """Convert VIIPER 4ch 48 kHz s16le PCM into DualSense BT report 0x32.

    Feeds arbitrary chunks of the TCP stream and returns complete 142-byte reports.
    Channels 0/1 (speaker) are ignored; channels 2/3 are boxcar-decimated 16:1
    to 3 kHz, converted to s8 stereo, and packed into one or two 32-frame blocks.

    ``frames_per_report=2`` doubles each report to 128 bytes at a 21.333 ms
    cadence, halving the Bluetooth packet rate. ``seq_source`` lets the feeder
    share one 4-bit output sequence counter across 0x31 and 0x32 reports.
    """

    def __init__(
        self,
        frames_per_report=1,
        buffer_len=DEFAULT_BUFFER_LENGTH,
        seq_source=None,
        idle_timeout=0.0,
        clock=time.monotonic,
    ):
        if frames_per_report not in (1, 2):
            raise ValueError("frames_per_report must be 1 or 2")
        self.frames_per_report = int(frames_per_report)
        self.payload_size = HAPTICS_PAYLOAD_SIZE * self.frames_per_report
        self.buffer_len = int(buffer_len)
        if not MIN_BUFFER_LENGTH <= self.buffer_len <= MAX_BUFFER_LENGTH:
            raise ValueError(
                "buffer_len must be %d..%d, got %d"
                % (MIN_BUFFER_LENGTH, MAX_BUFFER_LENGTH, self.buffer_len)
            )
        self.seq_source = seq_source
        self.idle_timeout = float(idle_timeout)
        self.clock = clock
        self.last_active = 0.0
        self.idle_skipped = 0
        self._raw = bytearray()
        self._sum_l = 0
        self._sum_r = 0
        self._dec_count = 0
        self._frames = bytearray()  # accumulated stereo s8 frames (2 bytes/frame)
        self._counter = 0
        self._seq = 0
        self.packets_in = 0
        self.reports_out = 0

    def _next_seq(self):
        if self.seq_source is not None:
            return int(self.seq_source()) & 0x0F
        seq = self._seq
        self._seq = (self._seq + 1) & 0x0F
        return seq

    def feed_bytes(self, data: bytes):
        self._raw.extend(data)
        reports = []
        while len(self._raw) >= VIIPER_PACKET_SIZE:
            packet = bytes(self._raw[:VIIPER_PACKET_SIZE])
            del self._raw[:VIIPER_PACKET_SIZE]
            self._feed_packet(packet, reports)
        return reports

    def _feed_packet(self, packet: bytes, reports):
        self.packets_in += 1
        samples = struct.unpack("<" + "h" * (VIIPER_PACKET_SIZE // 2), packet)
        # Interleaved [c0, c1, c2, c3]; haptics = channels 2/3.
        for frame in range(VIIPER_FRAMES_PER_PACKET):
            base = frame * 4
            self._sum_l += samples[base + 2]
            self._sum_r += samples[base + 3]
            self._dec_count += 1
            if self._dec_count >= DECIMATION:
                avg_l = self._sum_l // DECIMATION
                avg_r = self._sum_r // DECIMATION
                self._sum_l = 0
                self._sum_r = 0
                self._dec_count = 0
                self._frames.append(_s16_to_s8(avg_l) & 0xFF)
                self._frames.append(_s16_to_s8(avg_r) & 0xFF)
                if len(self._frames) >= self.payload_size:
                    payload = bytes(self._frames[: self.payload_size])
                    del self._frames[: self.payload_size]
                    silent = not any(payload)
                    if silent:
                        now = self.clock()
                        if self.idle_timeout > 0 and (
                            self.last_active <= 0
                            or now - self.last_active >= self.idle_timeout
                        ):
                            # Windows streams silent audio continuously; do not
                            # emit 0x32 reports (or advance counter/seq) while idle.
                            self.idle_skipped += 1
                            continue
                    else:
                        self.last_active = self.clock()
                    reports.append(
                        build_haptics_report(
                            payload,
                            counter=self._counter,
                            seq=self._next_seq(),
                            buffer_len=self.buffer_len,
                        )
                    )
                    self._counter = (
                        self._counter + self.frames_per_report
                    ) & 0xFF
                    self.reports_out += 1


class HapticsPacer:
    """Bounded, paced queue of 142-byte 0x32 reports for a single hidraw writer.

    The queue keeps at most ``max_pending`` reports (default 2), dropping the
    oldest when the writer falls behind so latency stays bounded. ``pop_due``
    releases at most one report per report slot; a backlog never produces a
    burst of back-to-back BT writes.

    Pacing advances on a fixed monotonic schedule instead of resetting to
    ``now + interval`` after every late wakeup: a small wakeup delay must not
    permanently slow the stream below the encoder cadence (which would fill the
    queue and cause periodic drops). Only a stall longer than one interval
    resynchronizes the schedule.
    """

    def __init__(
        self,
        max_pending=2,
        interval=HAPTICS_REPORT_INTERVAL,
        clock=time.monotonic,
    ):
        max_pending = max(1, int(max_pending))
        self.queue = deque(maxlen=max_pending)
        self.interval = float(interval)
        self.clock = clock
        self.next_write = 0.0
        self.enqueued = 0
        self.written = 0
        self.dropped = 0

    def enqueue(self, report: bytes):
        self.enqueued += 1
        if len(self.queue) >= self.queue.maxlen:
            self.dropped += 1
        self.queue.append(report)

    def next_due(self, now=None):
        if not self.queue:
            return None
        if now is None:
            now = self.clock()
        return max(now, self.next_write)

    def pop_due(self, now=None):
        if not self.queue:
            return None
        if now is None:
            now = self.clock()
        if now < self.next_write:
            return None
        report = self.queue.popleft()
        self.next_write += self.interval
        if self.next_write <= now:
            # Stalled by more than one slot: resync without emitting a burst.
            self.next_write = now + self.interval
        self.written += 1
        return report

    def clear(self) -> int:
        dropped = len(self.queue)
        self.queue.clear()
        return dropped
