#!/usr/bin/env python3
"""Non-destructive smoke test for VIIPER dualsense_full audio stream.

Starts a temporary VIIPER server on alternate localhost ports, creates a
dualsense_full device with an audio_port, connects to both the API device stream
and the audio TCP port, and reports what the audio socket emits. Does not touch
the running VIIPER service (ports 3241/3242).
"""

import argparse
import json
import os
import socket
import subprocess
import time


def api(port, cmd, timeout=3.0):
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as s:
        s.settimeout(timeout)
        s.sendall((cmd + "\0").encode())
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
    return json.loads(raw.decode()) if raw else None


def default_viiper_bin():
    env_bin = os.environ.get("VIIPER_BIN")
    if env_bin:
        return env_bin
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    candidates = [
        os.path.join(repo_root, "bin", "viiper-linux-amd64"),
        os.path.expanduser("~/ds5forwarder/bin/viiper-linux-amd64"),
    ]
    for candidate in candidates:
        if os.path.exists(candidate):
            return candidate
    return candidates[0]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--viiper-bin", default=default_viiper_bin())
    ap.add_argument("--usb-port", type=int, default=3341)
    ap.add_argument("--api-port", type=int, default=3342)
    ap.add_argument("--audio-port", type=int, default=5001)
    ap.add_argument("--duration", type=float, default=0.6)
    args = ap.parse_args()

    proc = subprocess.Popen(
        [
            args.viiper_bin,
            "server",
            "--usb.addr=127.0.0.1:%d" % args.usb_port,
            "--api.addr=127.0.0.1:%d" % args.api_port,
            "--api.auto-attach-local-client=false",
            "--log.level=warn",
            "--update-notify=none",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    api_sock = None
    audio_sock = None
    try:
        # Wait for API
        ready = False
        for _ in range(30):
            try:
                p = api(args.api_port, "ping")
                if p:
                    ready = True
                    break
            except Exception:
                time.sleep(0.1)
        if not ready:
            raise SystemExit("temp VIIPER API did not become ready")

        bus = api(args.api_port, "bus/create")["busId"]
        resp = api(
            args.api_port,
            'bus/%d/add {"type":"dualsense_full","deviceSpecific":{"audio_port":%d}}'
            % (bus, args.audio_port),
        )
        print("DEVICE_ADD_RESPONSE:", json.dumps(resp))
        dev = resp["devId"]

        # Keep the device handler alive (VIIPER removes the device if no stream
        # connects within ~5 s).
        api_sock = socket.create_connection(("127.0.0.1", args.api_port), timeout=3)
        api_sock.sendall(("bus/%d/%s\0" % (bus, dev)).encode())
        api_sock.sendall(bytes(33))

        audio_sock = socket.create_connection(("127.0.0.1", args.audio_port), timeout=3)
        audio_sock.settimeout(0.2)
        deadline = time.monotonic() + args.duration
        data = bytearray()
        while time.monotonic() < deadline:
            try:
                chunk = audio_sock.recv(65536)
            except socket.timeout:
                continue
            if not chunk:
                break
            data.extend(chunk)
        print(
            "AUDIO_BYTES=%d PACKETS_384=%d REMAINDER=%d"
            % (len(data), len(data) // 384, len(data) % 384)
        )
        if data:
            import struct

            n = (len(data) // 384) * 384
            vals = []
            for off in range(0, min(n, 384 * 10), 384):
                vals.extend(struct.unpack_from("<8h", data, off))
            print("FIRST_SAMPLES=%r" % (vals[:16],))
            print("NONZERO_BYTES=%d" % sum(1 for b in data if b != 0))
        print("SMOKE_OK")
    finally:
        for s in (audio_sock, api_sock):
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass
        proc.terminate()
        try:
            out, _ = proc.communicate(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, _ = proc.communicate()
        if out.strip():
            print("VIIPER_OUTPUT_TAIL:", out.strip()[-500:])


if __name__ == "__main__":
    main()
