#!/usr/bin/env python3
"""Unit tests for the unified single-writer feeder (0x31 + 0x32)."""

import json
import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "feeder"))
import ds5_feeder  # noqa: E402
import ds5_haptics as h  # noqa: E402
import ds5_haptics_feeder  # noqa: E402


class FakeClock:
    def __init__(self, t=0.0):
        self.t = t

    def __call__(self):
        return self.t


def make_args(**overrides):
    values = dict(
        api_host="127.0.0.1",
        api_port=3242,
        device_type="dualsense_full",
        audio_host="127.0.0.1",
        audio_port=5000,
        haptics_queue=2,
        haptics_buffer=h.DEFAULT_BUFFER_LENGTH,
        haptics_double=False,
        haptics_idle_timeout=0.5,
        feedback_refresh=0.5,
        max_feedback_per_loop=16,
        hidraw=None,
        accept_bad_crc=False,
        stats_interval=60.0,
        log_file=None,
        log_level="INFO",
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def audio_packets(count, base_l=4096, base_r=-4096):
    import struct

    out = bytearray()
    for _ in range(count):
        vals = []
        for i in range(48):
            vals.extend((0, 0, base_l + (i % 100), base_r - (i % 100)))
        out.extend(struct.pack("<" + "h" * (48 * 4), *vals))
    return bytes(out)


class TestHapticsPacer(unittest.TestCase):
    def test_bounded_queue_drops_oldest(self):
        p = h.HapticsPacer(max_pending=2, clock=FakeClock())
        for i in range(4):
            p.enqueue(bytes((i,)))
        self.assertEqual(len(p.queue), 2)
        self.assertEqual(list(p.queue), [bytes((2,)), bytes((3,))])
        self.assertEqual(p.dropped, 2)

    def test_pacing_no_burst_and_idle_recovery(self):
        clock = FakeClock()
        p = h.HapticsPacer(max_pending=2, clock=clock)
        p.enqueue(b"a")
        p.enqueue(b"b")
        self.assertEqual(p.pop_due(0.0), b"a")
        self.assertAlmostEqual(p.next_write, h.HAPTICS_REPORT_INTERVAL)
        self.assertIsNone(p.pop_due(h.HAPTICS_REPORT_INTERVAL * 0.5))
        self.assertEqual(p.pop_due(h.HAPTICS_REPORT_INTERVAL), b"b")
        self.assertAlmostEqual(p.next_write, h.HAPTICS_REPORT_INTERVAL * 2)
        self.assertIsNone(p.pop_due(10.0))  # empty
        p.enqueue(b"c")
        self.assertEqual(p.pop_due(10.0), b"c")
        self.assertAlmostEqual(p.next_write, 10.0 + h.HAPTICS_REPORT_INTERVAL)
        self.assertEqual(p.pop_due(10.0 + h.HAPTICS_REPORT_INTERVAL * 0.5), None)

    def test_small_lateness_does_not_slow_cadence(self):
        clock = FakeClock()
        p = h.HapticsPacer(max_pending=4, clock=clock)
        for i in range(3):
            p.enqueue(bytes((i,)))
        self.assertEqual(p.pop_due(0.0), b"\x00")
        self.assertAlmostEqual(p.next_write, h.HAPTICS_REPORT_INTERVAL)
        # Waking 5% late must advance the fixed schedule, not stretch the period.
        self.assertEqual(p.pop_due(h.HAPTICS_REPORT_INTERVAL * 1.05), b"\x01")
        self.assertAlmostEqual(p.next_write, h.HAPTICS_REPORT_INTERVAL * 2)
        # A real stall resynchronizes to now + interval.
        self.assertEqual(p.pop_due(h.HAPTICS_REPORT_INTERVAL * 3.5), b"\x02")
        self.assertAlmostEqual(
            p.next_write, h.HAPTICS_REPORT_INTERVAL * 3.5 + h.HAPTICS_REPORT_INTERVAL
        )

    def test_next_due(self):
        p = h.HapticsPacer(max_pending=2, clock=FakeClock())
        self.assertIsNone(p.next_due(0.0))
        p.enqueue(b"a")
        self.assertEqual(p.next_due(5.0), 5.0)
        p.pop_due(5.0)
        self.assertIsNone(p.next_due(5.0))
        p.enqueue(b"b")
        self.assertAlmostEqual(p.next_due(5.0), 5.0 + h.HAPTICS_REPORT_INTERVAL)


class TestUnifiedFeeder(unittest.TestCase):
    def test_device_add_options_include_audio_port(self):
        opts = json.loads(ds5_feeder.Feeder(make_args()).device_add_options())
        self.assertEqual(opts["type"], "dualsense_full")
        self.assertEqual(opts["deviceSpecific"]["audio_port"], 5000)

        standard = json.loads(
            ds5_feeder.Feeder(
                make_args(device_type="dualsense", audio_port=0)
            ).device_add_options()
        )
        self.assertEqual(standard, {"type": "dualsense"})

    def test_0x31_and_0x32_share_single_fd_and_paced_writes(self):
        feeder = ds5_feeder.Feeder(make_args())
        clock = FakeClock()
        feeder.haptics.clock = clock
        feeder.hid_fd = 123  # fake fd; os.write is patched below
        writes = []

        def fake_write(fd, data):
            writes.append((fd, bytes(data)))
            return len(data)

        orig_write = ds5_feeder.os.write
        ds5_feeder.os.write = fake_write
        try:
            feeder.handle_feedback(bytes(37))
            feeder.handle_audio_bytes(audio_packets(16))
            self.assertEqual(feeder.stats["haptics_reports"], 1)
            self.assertEqual(len(feeder.haptics.queue), 1)
            feeder.flush_haptics(clock.t)
            self.assertEqual(len(feeder.haptics.queue), 0)
            self.assertEqual(feeder.stats["haptics_ok"], 1)
        finally:
            ds5_feeder.os.write = orig_write

        self.assertEqual(len(writes), 2)
        (fd1, out31), (fd2, out32) = writes
        self.assertEqual(fd1, 123)
        self.assertEqual(fd2, 123)
        self.assertEqual(len(out31), 78)
        self.assertEqual(out31[0], 0x31)
        self.assertEqual(len(out32), 142)
        self.assertEqual(out32[0], 0x32)
        # Shared 4-bit output sequence: 0x31 used 0, 0x32 used 1.
        self.assertEqual(out31[1] >> 4, 0)
        self.assertEqual(out32[1] >> 4, 1)
        self.assertEqual(feeder.stats["bt_out_ok"], 1)

    def test_dualsense_full_feedback_frame_size_37(self):
        feeder = ds5_feeder.Feeder(make_args())
        self.assertEqual(feeder.feedback_size, 37)
        standard = ds5_feeder.Feeder(make_args(device_type="dualsense", audio_port=0))
        self.assertEqual(standard.feedback_size, 31)

        base = bytes(
            [0x0F, 0x14, 0x04, 0x44, 0x55, 0x11, 0x22, 0x33, 0x1F, 0x02]
            + list(range(0x10, 0x1A))
            + [0x01]
            + list(range(0x20, 0x2A))
        )
        self.assertEqual(len(base), 31)
        frame = base + bytes([0xAA, 0xBB, 0xCC, 0xDD, 0xEE, 0xFF])
        self.assertEqual(len(frame), 37)

        writes = []
        feeder.hid_fd = 123
        orig_write = ds5_feeder.os.write

        def fake_write(fd, data):
            writes.append((fd, bytes(data)))
            return len(data)

        ds5_feeder.os.write = fake_write
        try:
            feeder.handle_feedback(frame)
        finally:
            ds5_feeder.os.write = orig_write

        self.assertEqual(feeder.stats["feedback"], 1)
        self.assertEqual(feeder.stats["bt_out_ok"], 1)
        self.assertEqual(len(writes), 1)
        fd, out31 = writes[0]
        self.assertEqual(fd, 123)
        self.assertEqual(len(out31), 78)
        self.assertEqual(out31[0], 0x31)
        self.assertEqual(out31[3], 0x0F)  # valid_flag0
        self.assertEqual(out31[4], 0x14)  # valid_flag1
        self.assertEqual(out31[5], 0x44)  # rumble small
        self.assertEqual(out31[6], 0x55)  # rumble large
        self.assertEqual(out31[13], 0x02)  # R2 mode
        self.assertEqual(out31[24], 0x01)  # L2 mode
        self.assertEqual(out31[41], 0x04)  # valid_flag2
        self.assertEqual(out31[46], 0x1F)  # player LEDs
        self.assertEqual(out31[47:50], bytes([0x11, 0x22, 0x33]))

    def test_bounded_haptics_queue_under_burst(self):
        feeder = ds5_feeder.Feeder(make_args(haptics_queue=2))
        feeder.hid_fd = 123
        # 64 packets -> 6 encoded reports into a max-2 queue.
        feeder.handle_audio_bytes(audio_packets(64))
        self.assertEqual(feeder.stats["haptics_reports"], 6)
        self.assertEqual(len(feeder.haptics.queue), 2)
        self.assertEqual(feeder.stats["haptics_drops"], 4)

    def test_no_hidraw_drops_haptics_without_queueing(self):
        feeder = ds5_feeder.Feeder(make_args())
        self.assertIsNone(feeder.hid_fd)
        feeder.handle_audio_bytes(audio_packets(16))
        self.assertEqual(feeder.stats["haptics_reports"], 1)
        self.assertEqual(feeder.stats["haptics_drops"], 1)
        self.assertEqual(len(feeder.haptics.queue), 0)

    def test_duplicate_feedback_is_suppressed_then_refreshed(self):
        feeder = ds5_feeder.Feeder(make_args(feedback_refresh=0.5))
        feeder.hid_fd = 123
        writes = []
        orig_write = ds5_feeder.os.write

        def fake_write(fd, data):
            writes.append(bytes(data))
            return len(data)

        ds5_feeder.os.write = fake_write
        try:
            fb = bytes(31)
            feeder.handle_feedback(fb)
            feeder.handle_feedback(fb)
            self.assertEqual(len(writes), 1)
            self.assertEqual(feeder.stats["feedback"], 2)
            self.assertEqual(feeder.stats["feedback_skipped"], 1)
            # A different state is sent immediately.
            feeder.handle_feedback(bytes([1]) + bytes(30))
            self.assertEqual(len(writes), 2)
            # The same state is refreshed after the refresh interval.
            feeder.last_feedback_time -= 1.0
            feeder.handle_feedback(bytes([1]) + bytes(30))
            self.assertEqual(len(writes), 3)
        finally:
            ds5_feeder.os.write = orig_write

    def test_microphone_payload_packets_are_ignored(self):
        feeder = ds5_feeder.Feeder(make_args())
        report = bytearray(78)
        report[0] = 0x31
        report[1] = 0x02  # microphone/audio payload tag
        feeder.handle_input_report(bytes(report))
        self.assertEqual(feeder.stats["input_mic"], 1)
        self.assertEqual(feeder.stats["input_valid"], 0)
        self.assertEqual(len(feeder.tx_buf), 0)

    def test_silent_haptics_are_suppressed_and_resume_clears_stale_queue(self):
        import time

        feeder = ds5_feeder.Feeder(make_args(haptics_idle_timeout=0.5))
        feeder.hid_fd = 123
        # Never-active silence is not sent to Bluetooth at all.
        feeder.handle_audio_bytes(bytes(384 * 32))
        self.assertEqual(feeder.stats["haptics_idle_skipped"], 3)
        self.assertEqual(len(feeder.haptics.queue), 0)
        # Real audio resumes and queues normally.
        feeder.handle_audio_bytes(audio_packets(16))
        self.assertEqual(len(feeder.haptics.queue), 1)
        feeder.haptics.clear()
        # Recently active silence is sent briefly as a clean stop tail.
        feeder.enc.last_active = time.monotonic()
        feeder.handle_audio_bytes(bytes(384 * 16))
        self.assertGreaterEqual(len(feeder.haptics.queue), 1)
        # After the idle timeout, silence is skipped and stale queued frames are cleared.
        feeder.enc.last_active = time.monotonic() - 1.0
        before = feeder.stats["haptics_idle_skipped"]
        feeder.handle_audio_bytes(bytes(384 * 16))
        self.assertGreater(feeder.stats["haptics_idle_skipped"], before)
        self.assertEqual(len(feeder.haptics.queue), 0)

    def test_haptics_double_and_buffer_length_from_args(self):
        feeder = ds5_feeder.Feeder(
            make_args(haptics_double=True, haptics_buffer=127, haptics_queue=3)
        )
        self.assertEqual(feeder.enc.frames_per_report, 2)
        self.assertEqual(feeder.enc.buffer_len, 127)
        self.assertAlmostEqual(
            feeder.haptics.interval, h.HAPTICS_DOUBLE_INTERVAL
        )

    def test_feedback_burst_merges_flag_fields(self):
        feeder = ds5_feeder.Feeder(make_args())
        feeder.hid_fd = 123
        writes = []
        orig_write = ds5_feeder.os.write

        def fake_write(fd, data):
            writes.append(bytes(data))
            return len(data)

        ds5_feeder.os.write = fake_write
        try:
            frame_a = bytearray(37)
            frame_a[0] = 0x04  # R2 trigger valid
            frame_a[1] = 0x04  # lightbar valid
            frame_a[3:5] = bytes((99, 88))  # ignored: rumble flag not set
            frame_a[5:8] = bytes((0x11, 0x22, 0x33))
            frame_a[9] = 0x21
            frame_a[10:20] = bytes(range(10))

            frame_b = bytearray(37)
            frame_b[0] = 0x01  # rumble valid
            frame_b[1] = 0x10  # player LEDs valid
            frame_b[3:5] = bytes((0x44, 0x55))
            frame_b[5:8] = bytes((0x99, 0x99, 0x99))  # ignored: LED flag not set
            frame_b[8] = 0x1F

            feeder.queue_feedback(bytes(frame_a))
            feeder.queue_feedback(bytes(frame_b))
            self.assertEqual(len(writes), 0)  # merged, not written per frame
            feeder.flush_feedback()
            self.assertEqual(len(writes), 1)
            out31 = writes[0]
            self.assertEqual(out31[3], 0x05)  # union of valid_flag0
            self.assertEqual(out31[4], 0x14)  # union of valid_flag1
            self.assertEqual(out31[5:7], bytes((0x44, 0x55)))
            self.assertEqual(out31[13], 0x21)  # R2 mode retained from frame A
            self.assertEqual(out31[46], 0x1F)
            self.assertEqual(out31[47:50], bytes((0x11, 0x22, 0x33)))
            self.assertEqual(feeder.stats["feedback"], 2)
            self.assertEqual(feeder.stats["bt_out_ok"], 1)
        finally:
            ds5_feeder.os.write = orig_write

    def test_dualsense_full_audio_fields_forwarded_and_base_audio_flags_masked(self):
        feeder = ds5_feeder.Feeder(make_args())
        feeder.hid_fd = 123
        writes = []
        orig_write = ds5_feeder.os.write

        def fake_write(fd, data):
            writes.append(bytes(data))
            return len(data)

        ds5_feeder.os.write = fake_write
        try:
            frame = bytearray(37)
            frame[0] = 0xA0  # speaker volume + audio control
            frame[1] = 0x80  # audio control 2
            frame[31:37] = bytes((0x64, 0x30, 0x31, 0x01, 0x10, 0x02))
            feeder.queue_feedback(bytes(frame))
            feeder.flush_feedback()
            out31 = writes[0]
            self.assertEqual(out31[8], 0x64)   # speaker volume
            self.assertEqual(out31[9], 0x30)   # microphone volume
            self.assertEqual(out31[10], 0x31)  # audio control
            self.assertEqual(out31[11], 0x01)  # mic mute LED
            self.assertEqual(out31[12], 0x10)  # power-save control
            self.assertEqual(out31[40], 0x02)  # audio control 2
        finally:
            ds5_feeder.os.write = orig_write

        base = bytearray(31)
        base[0] = 0xE0  # audio flags only
        base[1] = 0x83  # mic mute LED + power-save + audio control 2
        out = ds5_feeder.build_bt_output(bytes(base), 0)
        self.assertEqual(out[3] & 0xE0, 0)
        self.assertEqual(out[4] & 0x83, 0)

    def test_wrapper_self_test(self):
        ds5_haptics_feeder.self_test()


if __name__ == "__main__":
    unittest.main()
