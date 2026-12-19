#!/usr/bin/env python3
"""DS5Forwarder unified feeder entry point (0x31 + 0x32 single hidraw writer).

This script is a thin launcher around ``ds5_feeder.Feeder`` with
``--device-type dualsense_full --audio-port 5000`` as defaults, sharing the
single-writer event loop, hidraw fd, bounded haptics queue, and pacing.

Only ONE of ``ds5_feeder.py`` or ``ds5_haptics_feeder.py`` may run at a time:
both open the DualSense hidraw node with an exclusive ``flock`` and refuse a
second writer. The systemd unit launches
``ds5_feeder.py --device-type dualsense_full --audio-port 5000`` explicitly.
"""

import gc
import logging
import signal
import struct
import sys

import ds5_feeder
from ds5_haptics import HapticsEncoder, crc32_seed_a2


def self_test():
    def _saxense_crc32(data):
        crc = (~0xEADA2D49) & 0xFFFFFFFF
        for byte in data:
            crc ^= byte
            for _ in range(8):
                crc = (crc >> 1) ^ (0xEDB88320 & -(crc & 1))
        return (~crc) & 0xFFFFFFFF

    payload = bytes((i * 3) & 0xFF for i in range(138))
    assert crc32_seed_a2(payload) == _saxense_crc32(payload)
    pkt = bytearray(384)
    for i in range(48):
        struct.pack_into("<hhhh", pkt, i * 8, 20000, -20000, 4096, -4096)
    enc = HapticsEncoder()
    reports = []
    for _ in range(16):
        reports.extend(enc.feed_bytes(bytes(pkt)))
    assert len(reports) == 1, len(reports)
    rep = reports[0]
    assert len(rep) == 142 and rep[0] == 0x32 and rep[2] == 0x91
    assert rep[5] == 0x64 and rep[6] == 0x64  # buffer length 100
    assert rep[8] == 0x92 and rep[9] == 0x40
    assert rep[10:74] != bytes(64)
    print("SELF_TEST_OK reports=1 size=142 report_id=0x%02x" % rep[0])


def main(argv=None):
    parser = ds5_feeder.build_parser()
    parser.description = "DS5Forwarder unified feeder (0x31 + 0x32)"
    parser.set_defaults(device_type="dualsense_full", audio_port=5000)
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Run the offline CRC/encoder self-test and exit",
    )
    args = parser.parse_args(argv)

    if args.self_test:
        self_test()
        return
    if args.audio_port and args.device_type != "dualsense_full":
        parser.error("--audio-port requires --device-type dualsense_full")
    if not (
        ds5_feeder.MIN_BUFFER_LENGTH <= args.haptics_buffer <= ds5_feeder.MAX_BUFFER_LENGTH
    ):
        parser.error(
            "--haptics-buffer must be %d..%d"
            % (ds5_feeder.MIN_BUFFER_LENGTH, ds5_feeder.MAX_BUFFER_LENGTH)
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
    feeder = ds5_feeder.Feeder(args)
    signal.signal(signal.SIGINT, feeder.stop)
    signal.signal(signal.SIGTERM, feeder.stop)
    logging.getLogger("ds5feeder").info(
        "Starting unified ds5_haptics_feeder (VIIPER %s:%d type=%s audio_port=%d queue=%d)",
        args.api_host,
        args.api_port,
        args.device_type,
        args.audio_port,
        args.haptics_queue,
    )
    feeder.run()
    logging.getLogger("ds5feeder").info("Feeder stopped. Final stats: %s", feeder.stats)


if __name__ == "__main__":
    main()
