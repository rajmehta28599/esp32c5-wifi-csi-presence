#!/usr/bin/env python3
"""
fake_board.py - a stand-in for the ESP32-C5 count-lab firmware, for testing
lab_server.py and the trainer with no board. Synthetic data only: nothing
it produces says anything about real CSI.

It follows the board side of the count-lab contract:
  A) listens on UDP --port (default 5011) for b"CS11HELLO" (+ optional JSON);
     the latest sender holds a 10 s lease; with no lease nothing is sent.
  B) streams CS11 datagrams at --rate Hz (default 47): 490-byte int8
     (imag, real) CSI from the "AP" MAC (flags bit0|bit1), plus about 1 in
     --other-every frames from a second MAC (flags 0) so the source table
     has two rows. --shape lltf sends 106-byte 12-bit L-LTF frames instead.
  C) one JS11 datagram per second with the same keys, in the same order,
     as Step 11's detect line (t_ms, state, present, motion_sd, dev_sd,
     level, rssi, rate_hz, nsub, fw). motion_sd and dev_sd are computed
     from the synthetic amplitudes of the last second only (no direct
     count or walking term), so a trainer cannot read the hidden truth
     from the JSON line. "present" still comes from the truth (count > 0).

The hidden truth: a seeded schedule of (count, walking) segments. The
amplitude's packet-to-packet variance grows with the number of people and
walkers add a ~1 Hz swing, so a trainer has something learnable. Import it:

    from fake_board import make_schedule, truth_at
    sched = make_schedule(seed=7, total_s=3600)
    truth_at(sched, t_rel)   # -> (count, walking), t_rel = s since start

--truth FILE appends {"t": unix, "count", "walking"} at every change, in
host unix time, so a session's labels can be scored against it.
--drop-every N skips a seq number every N datagrams (a simulated loss).

Usage: python3 fake_board.py [--port 5011] [--bind 127.0.0.1] [--seed 7]
"""

from __future__ import annotations

import argparse
import json
import math
import random
import socket
import struct
import sys
import threading
import time

import numpy as np

HEADER_FMT = "<4sBBHIQbbBB6sBB"
LEASE_S = 10.0
AP_MAC = bytes.fromhex("a0b1c2d3e4f5")
OTHER_MAC = bytes.fromhex("112233445566")


def make_schedule(seed: int = 7, total_s: float = 3600.0,
                  seg_min: float = 20.0, seg_max: float = 60.0,
                  max_count: int = 4) -> list[tuple[float, float, int, int]]:
    """Segments (t_start, t_end, count, walking), t relative to start."""
    rng = random.Random(seed)
    out, t = [], 0.0
    while t < total_s:
        d = rng.uniform(seg_min, seg_max)
        count = rng.randint(0, max_count)
        walking = rng.randint(0, count) if count else 0
        out.append((t, t + d, count, walking))
        t += d
    return out


def truth_at(schedule, t_rel: float) -> tuple[int, int]:
    for a, b, c, w in schedule:
        if a <= t_rel < b:
            return c, w
    return schedule[-1][2], schedule[-1][3]


class FakeBoard:
    def __init__(self, args):
        self.a = args
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind((args.bind, args.port))
        self.sock.settimeout(0.2)
        self.lock = threading.Lock()
        self.sub = None          # (ip, port)
        self.lease_until = 0.0
        self.seq = 0
        self.t0 = time.time()
        self.sched = make_schedule(args.seed, args.total)
        self.rng = np.random.default_rng(args.seed)
        nsub = 245 if args.shape == "int8" else 26
        k = np.arange(nsub)
        # a smooth, fixed frequency profile (the "empty room")
        self.base = (28 + 8 * np.sin(k / nsub * 2 * math.pi * 1.5)
                     + 4 * np.cos(k / 7.0)).astype(np.float32)
        if args.shape == "lltf":
            self.base *= 20  # 12-bit samples are larger
        self.phase = self.rng.uniform(-math.pi, math.pi, nsub)
        self.sent = 0
        self.stop = threading.Event()
        self.last_truth = None

    # ------------------------------------------------------------ CSI
    def _amplitude(self, t_rel: float, count: int, walking: int):
        sd = 0.015 + 0.035 * count            # people -> more variance
        a = self.base * (1 + self.rng.normal(0, sd, self.base.shape))
        if walking:
            sw = 0.06 * walking * math.sin(2 * math.pi * 1.1 * t_rel)
            a = a * (1 + sw * np.sin(np.arange(len(a)) / 9.0 + t_rel))
        return np.clip(a, 0, None)

    def _raw(self, a) -> bytes:
        im = a * np.sin(self.phase)
        re = a * np.cos(self.phase)
        if self.a.shape == "int8":
            iq = np.empty(2 * len(a), dtype=np.int8)
            iq[0::2] = np.clip(np.round(im), -127, 127)
            iq[1::2] = np.clip(np.round(re), -127, 127)
            return iq.tobytes()
        # L-LTF: 12-bit two's complement in LE 16-bit words, imag then real
        im12 = np.clip(np.round(im), -2048, 2047).astype(np.int32) & 0xFFF
        re12 = np.clip(np.round(re), -2048, 2047).astype(np.int32) & 0xFFF
        w = np.empty(2 * len(a), dtype="<u2")
        w[0::2] = im12
        w[1::2] = re12
        return w.tobytes() + b"\x00\x00"   # 104 valid + 2 = 106 bytes

    def _cs11(self, mac: bytes, flags: int, raw: bytes, rssi: int) -> bytes:
        hdr = struct.pack(HEADER_FMT, b"CS11", 1, flags, len(raw),
                          self.seq & 0xFFFFFFFF,
                          int((time.time() - self.t0) * 1e6),
                          rssi, -96, 36, 0, mac, 0, 0)
        self.seq = (self.seq + 1) & 0xFFFFFFFF
        return hdr + raw

    # ------------------------------------------------------------ loops
    def rx_loop(self):
        while not self.stop.is_set():
            try:
                data, addr = self.sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                continue
            if data.startswith(b"CS11HELLO"):
                with self.lock:
                    if addr != self.sub:
                        print(f"fake_board: lease to {addr[0]}:{addr[1]}",
                              flush=True)
                    self.sub = addr
                    self.lease_until = time.time() + LEASE_S

    def _send(self, d: bytes):
        with self.lock:
            sub = self.sub if time.time() < self.lease_until else None
        if sub is None:
            return False
        try:
            self.sock.sendto(d, sub)
            return True
        except OSError:
            return False

    def tx_loop(self):
        period = 1.0 / self.a.rate
        nxt = time.time()
        last_js = 0.0
        n = 0
        win: list = []
        while not self.stop.is_set():
            now = time.time()
            if now < nxt:
                time.sleep(min(nxt - now, 0.05))
                continue
            nxt += period
            if nxt < now - 1:          # fell far behind: resynchronise
                nxt = now + period
            t_rel = now - self.t0
            count, walking = truth_at(self.sched, t_rel)
            if self.a.truth and (count, walking) != self.last_truth:
                self.last_truth = (count, walking)
                with open(self.a.truth, "a", encoding="utf-8") as f:
                    f.write(json.dumps({"t": now, "count": count,
                                        "walking": walking}) + "\n")
            with self.lock:
                leased = self.sub is not None and now < self.lease_until
            if not leased:
                continue
            n += 1
            if self.a.drop_every and n % self.a.drop_every == 0:
                self.seq = (self.seq + 1) & 0xFFFFFFFF   # a lost datagram
            rssi = int(-48 - 2 * count + self.rng.normal(0, 1.5))
            a = self._amplitude(t_rel, count, walking)
            if self._send(self._cs11(AP_MAC, 0x03, self._raw(a), rssi)):
                self.sent += 1
                win.append(a)
            if self.a.other_every and n % self.a.other_every == 0:
                raw2 = bytes(self.rng.integers(-20, 20, 128, dtype=np.int8))
                self._send(self._cs11(OTHER_MAC, 0x00, raw2, rssi - 15))
            if now - last_js >= 1.0:
                last_js = now
                # Detector-like statistics of the last second's amplitudes
                # only: motion = spread of the per-packet mean (relative),
                # deviation = mean per-subcarrier temporal spread (relative).
                if len(win) > 2:
                    W = np.vstack(win)
                    m = W.mean(axis=1)
                    motion = float(np.std(m) / max(float(np.mean(m)), 1e-9))
                    dev = float(np.mean(np.std(W, axis=0) /
                                        np.maximum(self.base, 1e-9)))
                else:
                    motion = dev = 0.0
                win = []
                js = {"t_ms": int(t_rel * 1000), "state": "detect",
                      "present": 1 if count else 0,
                      "motion_sd": round(motion * 100, 2),
                      "dev_sd": round(dev * 10, 2),
                      "level": 120, "rssi": rssi, "rate_hz": self.a.rate,
                      "nsub": len(self.base),
                      "fw": "fake_board 00000000"}
                self._send(b"JS11" + json.dumps(
                    js, separators=(",", ":")).encode())


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--port", type=int, default=5011)
    ap.add_argument("--bind", default="127.0.0.1")
    ap.add_argument("--rate", type=float, default=47.0)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--total", type=float, default=7200.0,
                    help="schedule length in s (the last segment holds after)")
    ap.add_argument("--shape", choices=("int8", "lltf"), default="int8")
    ap.add_argument("--other-every", type=int, default=10)
    ap.add_argument("--drop-every", type=int, default=0)
    ap.add_argument("--truth", default=None, help="append truth changes here")
    ap.add_argument("--duration", type=float, default=0,
                    help="exit after this many s (0 = run until Ctrl+C)")
    a = ap.parse_args(argv)
    fb = FakeBoard(a)
    print(f"fake_board: stream: waiting for HELLO on udp/{a.port} "
          f"({a.bind}), seed {a.seed}, {a.shape}", flush=True)
    th = [threading.Thread(target=fb.rx_loop, daemon=True),
          threading.Thread(target=fb.tx_loop, daemon=True)]
    for t in th:
        t.start()
    try:
        if a.duration:
            time.sleep(a.duration)
        else:
            while True:
                time.sleep(1)
    except KeyboardInterrupt:
        pass
    fb.stop.set()
    print(f"fake_board: sent {fb.sent} CSI datagrams", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
