#!/usr/bin/env python3
"""Unit tests for the DualSense BT 0x32 haptics encoder (stdlib only)."""

import os
import struct
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "feeder"))
import ds5_haptics as h  # noqa: E402


def saxense_crc32(data: bytes) -> int:
    """Reference bitwise CRC from egormanga/SAxense SAxense.c."""
    crc = (~0xEADA2D49) & 0xFFFFFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0xEDB88320 & -(crc & 1))
    return (~crc) & 0xFFFFFFFF


class TestHapticsReport(unittest.TestCase):
    def test_crc_matches_saxense_reference(self):
        for payload in (
            bytes(138),
            bytes(range(138)),
            bytes((i * 37) & 0xFF for i in range(138)),
        ):
            self.assertEqual(h.crc32_seed_a2(payload), saxense_crc32(payload))

    def test_report_layout(self):
        pcm = bytes((i - 128) & 0xFF for i in range(64))
        rep = h.build_haptics_report(pcm, counter=0x5A, seq=0x7, buffer_len=100)
        self.assertEqual(len(rep), 142)
        self.assertEqual(rep[0], 0x32)
        self.assertEqual(rep[1], 0x70)
        self.assertEqual(rep[2], 0x91)
        self.assertEqual(rep[3], 0x04)
        self.assertEqual(rep[4], 0x66)
        self.assertEqual(rep[5], 100)
        self.assertEqual(rep[6], 100)
        self.assertEqual(rep[7], 0x5A)
        self.assertEqual(rep[8], 0x92)
        self.assertEqual(rep[9], 0x40)
        self.assertEqual(rep[10:74], pcm)
        self.assertEqual(rep[74:138], bytes(64))
        stored_crc = struct.unpack_from("<I", rep, 138)[0]
        self.assertEqual(stored_crc, saxense_crc32(rep[:138]))

    def test_double_frame_report_layout(self):
        pcm = bytes((i * 7) & 0xFF for i in range(128))
        rep = h.build_haptics_report(pcm, counter=2, seq=3, buffer_len=127)
        self.assertEqual(len(rep), 142)
        self.assertEqual(rep[1], 0x30)
        self.assertEqual(rep[5:8], bytes((127, 127, 2)))
        self.assertEqual(rep[8], 0xD2)
        self.assertEqual(rep[9], 0x40)
        self.assertEqual(rep[10:138], pcm)
        stored_crc = struct.unpack_from("<I", rep, 138)[0]
        self.assertEqual(stored_crc, saxense_crc32(rep[:138]))

    def test_buffer_length_and_payload_validation(self):
        with self.assertRaises(ValueError):
            h.build_haptics_report(bytes(64), buffer_len=15)
        with self.assertRaises(ValueError):
            h.build_haptics_report(bytes(64), buffer_len=128)
        with self.assertRaises(ValueError):
            h.build_haptics_report(bytes(65))
        with self.assertRaises(ValueError):
            h.build_haptics_report(bytes(96))

    def test_silence_detection(self):
        silent = h.build_haptics_report(bytes(64), counter=0, seq=0)
        silent2 = h.build_haptics_report(bytes(128), counter=0, seq=0)
        loud = h.build_haptics_report(b"\x01" + bytes(63), counter=0, seq=0)
        self.assertTrue(h.haptics_report_is_silent(silent))
        self.assertTrue(h.haptics_report_is_silent(silent2))
        self.assertFalse(h.haptics_report_is_silent(loud))

    def test_report_size_142(self):
        self.assertEqual(h.REPORT_TOTAL_SIZE, 142)
        self.assertEqual(h.CRC_OFFSET, 138)
        self.assertEqual(h.PAYLOAD_SIZE, 137)


def make_packet(base_l, base_r, speaker=0, frames=48, ramp=True):
    values = []
    for i in range(frames):
        jitter = (i % 100) if ramp else 0
        values.extend((speaker, speaker, base_l + jitter, base_r - jitter))
    return struct.pack("<" + "h" * (frames * 4), *values)


class TestInitPrimeReport(unittest.TestCase):
    def test_init_prime_layout(self):
        rep = h.build_init_prime_report()
        self.assertEqual(len(rep), 142)
        self.assertEqual(rep[0], 0x32)
        self.assertEqual(rep[1], 0x10)
        self.assertEqual(rep[2], 0x90)
        self.assertEqual(rep[3], 0x3F)
        self.assertEqual(len(h.INIT_PRIME_STATE), 47)
        self.assertEqual(rep[4:51], h.INIT_PRIME_STATE)
        self.assertEqual(rep[51:138], bytes(87))
        stored_crc = struct.unpack_from("<I", rep, 138)[0]
        self.assertEqual(stored_crc, saxense_crc32(rep[:138]))

    def test_init_prime_rejects_wrong_state_size(self):
        with self.assertRaises(ValueError):
            h.build_init_prime_report(bytes(46))


class TestHapticsEncoder(unittest.TestCase):
    def test_decimation_and_report_cadence(self):
        enc = h.HapticsEncoder()
        reports = []
        # 16 packets = 768 frames -> 48 decimated samples -> one 32-frame report emitted
        for _ in range(16):
            reports.extend(enc.feed_bytes(make_packet(4096, -4096)))
        self.assertEqual(len(reports), 1)
        rep = reports[0]
        self.assertEqual(len(rep), 142)
        # 4096 >> 8 = 16, -4096 >> 8 = -16; ±(i%100) averaged over 16 samples <= 7
        payload = rep[10:74]
        vals = struct.unpack_from("<64b", payload, 0)
        l_vals = vals[0::2]
        r_vals = vals[1::2]
        for v in l_vals:
            self.assertTrue(14 <= v <= 23, v)
        for v in r_vals:
            self.assertTrue(-23 <= v <= -14, v)
        # No speaker contribution: zeroing channels 2/3 gives zero payload even with loud c0/c1.
        enc2 = h.HapticsEncoder()
        reps2 = []
        for _ in range(16):
            reps2.extend(enc2.feed_bytes(make_packet(0, 0, speaker=20000, ramp=False)))
        self.assertEqual(reps2[0][10:74], bytes(64))

    def test_seq_counter_increment(self):
        enc = h.HapticsEncoder()
        reports = []
        for _ in range(32):  # 1536 frames -> 96 decimated frames -> 3 reports
            reports.extend(enc.feed_bytes(make_packet(0, 0)))
        self.assertEqual(len(reports), 3)
        self.assertEqual([r[1] >> 4 for r in reports], [0, 1, 2])
        self.assertEqual([r[7] for r in reports], [0, 1, 2])

    def test_double_frames_and_counter_step(self):
        enc = h.HapticsEncoder(frames_per_report=2, buffer_len=127)
        reports = []
        for _ in range(32):  # 1536 frames -> 96 decimated -> 2 x 64-byte blocks = 1 report
            reports.extend(enc.feed_bytes(make_packet(4096, -4096)))
        self.assertEqual(len(reports), 1)
        rep = reports[0]
        self.assertEqual(rep[8], 0xD2)
        self.assertEqual(rep[5], 127)
        self.assertNotEqual(rep[10:138], bytes(128))
        enc2 = h.HapticsEncoder(frames_per_report=2)
        reports2 = []
        for _ in range(64):  # 2 reports, counter advances by 2 frames each
            reports2.extend(enc2.feed_bytes(make_packet(0, 0)))
        self.assertEqual([r[7] for r in reports2], [0, 2, 4])

    def test_shared_sequence_source(self):
        counter = iter(range(10))
        enc = h.HapticsEncoder(seq_source=lambda: next(counter))
        reports = []
        for _ in range(32):
            reports.extend(enc.feed_bytes(make_packet(0, 0)))
        self.assertEqual([r[1] >> 4 for r in reports], [0, 1, 2])

    def test_idle_silence_skipped_without_advancing_counter_or_seq(self):
        clock = [0.0]
        seq_calls = []

        def seq_source():
            seq_calls.append(len(seq_calls))
            return len(seq_calls) - 1

        enc = h.HapticsEncoder(
            idle_timeout=0.5, clock=lambda: clock[0], seq_source=seq_source
        )
        # Initial silence is skipped entirely: no reports, no counter/seq use.
        reports = enc.feed_bytes(make_packet(0, 0, ramp=False) * 32)
        self.assertEqual(reports, [])
        self.assertEqual(enc.idle_skipped, 3)
        self.assertEqual(seq_calls, [])
        # Real audio after the gap starts at counter 0 / seq 0.
        clock[0] = 10.0
        reports = enc.feed_bytes(make_packet(4096, -4096) * 16)
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0][7], 0)
        self.assertEqual(reports[0][1] >> 4, 0)
        self.assertEqual(seq_calls, [0])

    def test_partial_packets_buffered(self):
        enc = h.HapticsEncoder()
        reports = []
        pkt = make_packet(0, 0)
        for i in range(0, len(pkt), 17):
            reports.extend(enc.feed_bytes(pkt[i : i + 17]))
        self.assertEqual(len(reports), 0)  # 1 packet = 48 frames < 512


if __name__ == "__main__":
    unittest.main()
