#!/usr/bin/env python3
"""
lab_server.py - the count lab's host side: subscribe to the board's CSI
stream over UDP, record it, and serve a labelling page (lab.html) on which
a person in the room says how many people are there, how many walk, and
which seats are taken.

USAGE
    python3 tools/count_lab/lab_server.py --board 192.168.137.50
    then open http://localhost:8811/

    --board IP        the board's IP (printed in its boot log)  [required]
    --board-port N    the board's stream port (default 5011)
    --http-port N     the page's port (default 8811)
    --bind ADDR       the page's address (default 127.0.0.1 = this PC only).
                      To label from a phone, pass --bind 0.0.0.0 on a
                      trusted network ONLY: the page and its write API have
                      no password, so anyone who can reach the port can
                      start/stop recordings and write labels.
    --udp-port N      this side's UDP port (default 0 = any free port)
    --root DIR        where sessions go (default ~/ESP32C5_CSI_logs/count_lab)

HOW IT TALKS TO THE BOARD (the count-lab contract, parts A-C)
    Every 2 s it sends b"CS11HELLO" + {"session": "<folder or empty>"} to
    board:5011 from ONE UDP socket; the board streams to that socket's
    address for 10 s after each HELLO. It receives CS11 (CSI) and JS11
    (detector JSON) datagrams on the same socket. Datagrams from any other
    IP are counted as "foreign" and dropped.

WHAT IT WRITES (contract D), in <root>/YYYY-MM-DD_HHMMSS/ while recording
    meta.json, csi.bin, labels.jsonl, layout.json - see csi_record.py.
    Every label is stamped with THIS computer's clock (time.time()) when the
    server receives it, the same clock as csi.bin's host_unix_time.
    The last-used layout is kept at <root>/layout.json.

SECURITY
    Requests whose Host header is not "localhost" or an IP address are
    refused (DNS rebinding), and so is any request whose Origin does not
    match its Host (another web site open in the labeller's browser). POST
    and PUT need Content-Type: application/json, which a cross-site form
    cannot send without a CORS preflight, and this server answers no
    preflight. There is still no password: see --bind.

    Contract A lets any host that reaches the board's udp/5011 take the
    stream over with one HELLO (latest HELLO wins): two lab servers aimed at
    one board take turns. Run the lab on a network you trust.

FINDING THE BOARD BY MAC (--board-mac, 2026-12-02)
    Office DHCP moved both boards overnight (TESTING §5.1 row 2026-12-02).
    With --board-mac the server looks the MAC up in the kernel's neighbour
    table (`ip neigh`) at start and whenever the board has sent nothing for
    RESOLVE_AFTER_S. Only if the MAC is not there does it send ONE broadcast
    CS11HELLO per interface, so the board answers and becomes known. A
    broadcast HELLO makes every board on the network stream here for up to
    10 s (latest HELLO wins), so it is used for discovery only. --board, if
    also given, is the first guess.

HTTP API (JSON)
    GET  /                    lab.html
    GET  /api/state           live stats + current label + session (+ the
                              latest "amp" row; lab.html?poll uses this
                              instead of SSE, e.g. for headless screenshots)
    GET  /api/stream          Server-Sent Events, the same snapshot at 4 Hz
                              plus "amp", a <=64-bin amplitude vector
    GET  /api/layout          the layout;  PUT /api/layout  validates + saves
    POST /api/session/start   {"notes": str}
    POST /api/session/stop
    POST /api/label           {"count": int|null, "walking": int,
                               "seats": [ids], "event": "set"|"note"|
                               "start"|"stop", "note": str}
    POST /api/undo            re-sends the label in force before the last
                              change ("set" or "Not sure" stop) as a new
                              "set" (or "stop" when that was unlabelled),
                              note "undo"; history is never deleted

Python 3, stdlib + numpy. Run against two real C5 boards since 2026-11-20
(TESTING §5.1).
"""

from __future__ import annotations

import argparse
import collections
import datetime
import http.server
import json
import ipaddress
import os
import signal
import socket
import struct
import sys
import threading
import time
import urllib.parse

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import csi_record as cr  # noqa: E402

MHIST_S = 15.0          # detect-line motion peaks kept for the PIR view
import range_map  # noqa: E402  (window_dist for the live "dist")
import multiref  # noqa: E402  (second detector, D-189)

HERE = os.path.dirname(os.path.abspath(__file__))
RESOLVE_AFTER_S = 20.0   # --board-mac: re-look-up after this long without data


def normalise_mac(mac):
    if not mac:
        return None
    m = mac.strip().lower().replace("-", ":")
    parts = m.split(":")
    if len(parts) != 6 or not all(len(x) == 2 and all(c in "0123456789abcdef" for c in x)
                                  for x in parts):
        raise ValueError("bad MAC %r" % mac)
    return m


def ip_neigh_text():
    import subprocess
    try:
        return subprocess.run(["ip", "neigh", "show"], capture_output=True, text=True,
                              timeout=3).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def neigh_lookup(mac, text):
    """IPv4 of `mac` in `ip neigh show` output, skipping FAILED/INCOMPLETE."""
    if not mac:
        return None
    best = None
    for line in text.splitlines():
        f = line.split()
        if len(f) < 5 or "lladdr" not in f or ":" in f[0]:
            continue
        lladdr = f[f.index("lladdr") + 1].lower()
        if lladdr != mac or f[-1] in ("FAILED", "INCOMPLETE"):
            continue
        if best is None or f[-1] == "REACHABLE":
            best = f[0]
    return best


def local_broadcasts():
    """Broadcast addresses of the up IPv4 interfaces except loopback."""
    import subprocess
    out = []
    try:
        txt = subprocess.run(["ip", "-4", "-o", "addr", "show", "up"], capture_output=True,
                             text=True, timeout=3).stdout
    except (OSError, subprocess.SubprocessError):
        return out
    for line in txt.splitlines():
        f = line.split()
        if len(f) > 1 and f[1] == "lo":
            continue
        if "brd" in f:
            out.append(f[f.index("brd") + 1])
    return out
HELLO_PERIOD_S = 2.0
LEASE_S = 10.0
RATE_WINDOW_S = 5.0
SSE_HZ = 4.0
DIST_WIN_S = 1.0      # live "dist": the last second of AP frames
AMP_BINS = 64
AMP3D_S = 20.0        # /api/amp3d: full-resolution AP-frame amplitudes kept
AMP3D_DT = 0.1        # at most 10 rows a second
MR_LEARNED_EVERY_S = 600  # re-read auto_learn's quiet hours
SPEC_S = 30.0         # /api/spectrum: every AP frame of the last 30 s (full rate)
SPEC_FS = 50.0        # resampling rate (Hz) for the spectrogram
SPEC_WIN = 64         # STFT window (samples, ~1.3 s), Hann
SPEC_HOP = 16         # hop (~0.32 s)
DOM_N = 256           # dominant-frequency window (5.1 s at 50 Hz)
SPEC_TOPK = 16        # subcarriers with the largest relative variation used
SEQ_REBOOT_GAP = 5000      # a forward jump larger than this = board restart
MAX_BODY = 64 * 1024
MAX_COUNT = 50
SOURCE_IDLE_S = 60.0     # a source silent this long leaves the table


def _atomic_json(path: str, obj) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=1)
        f.write("\n")
    os.replace(tmp, path)


class Source:
    __slots__ = ("mac", "times", "n", "flags", "rssi", "last", "csi_len", "channel")

    def __init__(self, mac):
        self.mac = mac
        self.times = collections.deque()
        self.n = 0
        self.flags = 0
        self.rssi = None
        self.last = 0.0
        self.csi_len = 0
        self.channel = None


class Lab:
    """All shared state. One lock (self.lock) guards everything below,
    including the csi.bin and labels.jsonl file handles."""

    def __init__(self, a, neigh=None, broadcasts=None):
        self.a = a
        self.board_mac = normalise_mac(getattr(a, "board_mac", None))
        self._neigh = neigh or ip_neigh_text          # injectable for tests
        self._broadcasts = broadcasts or local_broadcasts
        self.resolved_at = 0.0
        self.board_moves = 0
        self.bcast_sent = 0
        self.root = os.path.abspath(os.path.expanduser(a.root))
        os.makedirs(self.root, exist_ok=True)
        self.lock = threading.Lock()
        self.cond = threading.Condition()
        self.stop_ev = threading.Event()
        self.board_ip = socket.gethostbyname(a.board) if a.board else None
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        self.sock.bind(("0.0.0.0", a.udp_port))
        self.sock.settimeout(0.25)
        self.started = time.time()
        # live stats
        self.sources: dict[str, Source] = {}
        self.times = collections.deque()
        self.n_cs11 = 0
        self.n_js11 = 0
        self.n_bad = 0
        self.n_foreign = 0
        self.drops = 0
        self.reboots = 0
        self.out_of_order = 0
        self.last_seq = None
        self.last_t_us = 0
        # (seq, t_us, drops) before the last declared restart: a stray
        # datagram is recognised when the next packet continues this
        self.prev_state = None
        self.write_err = 0          # csi.bin / meta.json write failures
        self.write_err_msg = None
        self.last_pkt = 0.0
        self.rssi = None
        self.rssi_ema = None
        self.js = None
        self.js_t = 0.0
        # (host time, motion peak) of every detect line in the last
        # MHIST_S s: the dashboard's PIR view needs every line, and it polls
        # once a second while the board sends two lines a second
        self.mhist = collections.deque()
        # (host time, csi_len, full amplitude) of AP frames, <= 10/s, last
        # AMP3D_S: the 3D amplitude view (/api/amp3d)
        self.amp3d = collections.deque()
        # (host time, csi_len, full amplitude) of EVERY AP frame, last SPEC_S
        self.spec = collections.deque()
        # second detector after Espressif's esp-radar structure (multiref.py, D-189)
        mr_path = getattr(a, "multiref", None)
        self.mr = multiref.MultiRef(os.path.expanduser(mr_path) if mr_path else None)
        self.mr_learned_t = 0.0
        self.hello_sent = 0
        self.hello_err = None
        # per kind, per csi_len: [sum, n]. One row never mixes frame sizes
        # (2026-12-01: 490 B and 212 B frames both bin to 64 values, so a
        # length check on the binned vector let them average together).
        self.amp_acc = {"det": {}, "all": {}}
        self.last_amp = None
        # (host time, csi_len, full amplitude) of the AP's frames in the
        # last DIST_WIN_S, for the live "dist" (one frame size only: the
        # binned "amp" mixes sizes, e.g. 490 B and 212 B on 2026-11-20)
        self.dist_buf = collections.deque()
        # session + labels
        self.session = None    # dict: dir, name, started, notes, f, n, bytes
        self.label = None      # the label in force (dict) or None
        self.history = []      # labels in force after each change, for
        #                        undo; None = unlabelled ("Not sure")
        self.layout = self._load_layout()
        self.layout_rev = 0
        self.snapshot = {}
        self.snap_id = 0

    # ---------------------------------------------------------- layout
    def _layout_path(self):
        return os.path.join(self.root, "layout.json")

    def _load_layout(self):
        try:
            return cr.load_layout(self._layout_path())
        except (OSError, ValueError):
            return cr.default_layout()

    def set_layout(self, lay):
        lay = cr.validate_layout(lay)
        with self.lock:
            self.layout = lay
            self.layout_rev += 1
            _atomic_json(self._layout_path(), lay)
            if self.session:
                _atomic_json(os.path.join(self.session["dir"], "layout.json"),
                             lay)
                self._write_label_locked("note", note="layout updated")
            # a seat that no longer exists leaves the current label: that is
            # a new label, written as a "set" so labels.jsonl agrees
            ids = {s["id"] for s in lay["seats"]}
            if self.label and any(x not in ids for x in self.label["seats"]):
                now = time.time()
                self.label = dict(self.label, t=now, seats=[
                    x for x in self.label["seats"] if x in ids])
                self.history.append(dict(self.label,
                                         seats=list(self.label["seats"])))
                self._write_label_locked("set", note="seat removed from layout",
                                         t=now)
            for h in self.history:
                if h is not None:
                    h["seats"] = [x for x in h["seats"] if x in ids]
        return lay

    # ---------------------------------------------------------- UDP
    def resolve_board(self, now=None, wait_s=1.5):
        """--board-mac: the board's current IP from the neighbour table;
        one broadcast HELLO per interface only when the MAC is not in it."""
        now = time.time() if now is None else now
        self.resolved_at = now
        ip = neigh_lookup(self.board_mac, self._neigh())
        if ip is None:
            for b in self._broadcasts():
                try:
                    self.sock.sendto(b"CS11HELLO" + json.dumps({"session": ""}).encode(),
                                     (b, self.a.board_port))
                    self.bcast_sent += 1
                except OSError:
                    pass
            if wait_s:
                self.stop_ev.wait(wait_s)
            ip = neigh_lookup(self.board_mac, self._neigh())
        if ip is not None and ip != self.board_ip:
            with self.lock:
                old, self.board_ip = self.board_ip, ip
                self.board_moves += old is not None
            print(f"count lab: board {self.board_mac} is at {ip}"
                  + (f" (was {old})" if old else ""), flush=True)
        return ip

    def _needs_resolve_locked(self, now):
        if not self.board_mac or now - self.resolved_at < RESOLVE_AFTER_S:
            return False
        return (self.board_ip is None or not self.last_pkt
                or now - self.last_pkt > RESOLVE_AFTER_S)

    def hello_loop(self):
        while not self.stop_ev.is_set():
            with self.lock:
                need = self._needs_resolve_locked(time.time())
            if need:
                self.resolve_board()
            with self.lock:
                name = self.session["name"] if self.session else ""
                target = self.board_ip
            if target is None:
                self.stop_ev.wait(HELLO_PERIOD_S)
                continue
            msg = b"CS11HELLO" + json.dumps({"session": name}).encode()
            try:
                self.sock.sendto(msg, (target, self.a.board_port))
                with self.lock:
                    self.hello_sent += 1
                    self.hello_err = None
            except OSError as e:
                with self.lock:
                    self.hello_err = str(e)
            self.stop_ev.wait(HELLO_PERIOD_S)

    def rx_loop(self):
        while not self.stop_ev.is_set():
            try:
                data, addr = self.sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                # e.g. ICMP port unreachable surfacing on some OSes
                time.sleep(0.05)
                continue
            now = time.time()
            if addr[0] != self.board_ip:
                with self.lock:
                    self.n_foreign += 1
                continue
            try:
                kind, hdr, payload = cr.parse_datagram(data)
            except cr.DatagramError:
                with self.lock:
                    self.n_bad += 1
                continue
            except Exception:  # never let a datagram kill the loop
                with self.lock:
                    self.n_bad += 1
                continue
            amp = full = None
            if kind == "CS11":
                try:
                    full = cr.decode_amplitude(payload,
                                               hdr["first_word_invalid"])
                    amp = cr.bin_amplitude(full, AMP_BINS)
                except Exception:
                    amp = full = None
            with self.lock:
                if kind == "CS11":
                    self._cs11_locked(now, hdr, amp)
                    if full is not None and hdr["from_ap"]:
                        self._dist_add_locked(now, hdr["csi_len"], full)
                else:
                    self.n_js11 += 1
                    self.js = payload
                    self.js_t = now
                    self._mhist_add_locked(now, payload)
                try:
                    # a full disk must not end this thread: the board keeps
                    # streaming (hello_loop renews the lease), so say so
                    self._record_locked(now, data)
                    if kind == "JS11":
                        self._maybe_firmware_locked(payload)
                except OSError as e:
                    self.write_err += 1
                    self.write_err_msg = str(e)

    def _mhist_add_locked(self, now, js):
        """Motion peak of a detect line: m_max (the max motion_sd since the
        previous line, D-180) when the firmware sends it, else motion_sd."""
        if js.get("state") == "detect":
            v = js.get("m_max")
            if not isinstance(v, (int, float)):
                v = js.get("motion_sd")
            if isinstance(v, (int, float)):
                self.mhist.append((now, float(v), 1 if js.get("present") else 0))
            self.mr.firmware(now, 1 if js.get("present") else 0,
                             float(v) if isinstance(v, (int, float)) else None)
        while self.mhist and now - self.mhist[0][0] > MHIST_S:
            self.mhist.popleft()

    def _cs11_locked(self, now, hdr, amp):
        self.n_cs11 += 1
        self.last_pkt = now
        self.times.append(now)
        src = self.sources.get(hdr["mac"])
        if src is None:
            src = self.sources[hdr["mac"]] = Source(hdr["mac"])
        src.n += 1
        src.times.append(now)
        src.flags |= hdr["flags"]
        src.rssi = hdr["rssi"]
        src.last = now
        src.csi_len = hdr["csi_len"]
        src.channel = hdr.get("channel")
        self.rssi = hdr["rssi"]
        self.rssi_ema = (hdr["rssi"] if self.rssi_ema is None
                         else 0.9 * self.rssi_ema + 0.1 * hdr["rssi"])
        self._seq_locked(hdr["seq"], hdr["t_us"])
        if amp is not None and len(amp):
            keys = ("det", "all") if hdr["fed_detector"] else ("all",)
            for k in keys:
                acc = self.amp_acc[k].get(hdr["csi_len"])
                if acc is None or len(acc[0]) != len(amp):
                    self.amp_acc[k][hdr["csi_len"]] = [amp.astype(np.float64), 1]
                else:
                    acc[0] += amp
                    acc[1] += 1

    def mr_train(self, b):
        """POST {"seconds": 30}: the user says the room is empty now."""
        try:
            sec = float(b.get("seconds", 30))
        except (TypeError, ValueError):
            raise ValueError("seconds must be a number")
        if not 5 <= sec <= 600:
            raise ValueError("seconds must be 5-600")
        with self.lock:
            self.mr.train(sec)
            return {"training_s": sec}

    def mr_reset(self):
        with self.lock:
            path = self.mr.path
            self.mr.reset()
            if path and os.path.isfile(path):
                os.replace(path, path + ".old")
            return {"reset": True}

    def _mr_hours_locked(self, now):
        """auto_learn's quiet hours for this board (central learned.json), if given."""
        f, i = getattr(self.a, "learned", None), getattr(self.a, "board_index", None)
        if not f or i is None or now - self.mr_learned_t < MR_LEARNED_EVERY_S:
            return
        self.mr_learned_t = now
        try:
            with open(os.path.expanduser(f), encoding="utf-8") as fh:
                b = json.load(fh)["boards"][i]
            ok = b.get("holdout", {}).get("passed")
            enough = ok and int(b.get("nights") or 0) >= multiref.MIN_NIGHTS
            self.mr.learned_hours = tuple(b["quiet_hours"]) if enough else None
            self.mr.motion_thr = float(b["learned_threshold"]) if ok else None
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            self.mr.learned_hours = self.mr.motion_thr = None

    def _dist_add_locked(self, now, csi_len, full):
        self._mr_hours_locked(now)
        self.mr.frame(now, csi_len, full)
        sp = self.spec
        sp.append((now, csi_len, full))
        while sp and now - sp[0][0] > SPEC_S:
            sp.popleft()
        a3 = self.amp3d
        if not a3 or now - a3[-1][0] >= AMP3D_DT:
            a3.append((now, csi_len, full))
        while a3 and now - a3[0][0] > AMP3D_S:
            a3.popleft()
        b = self.dist_buf
        b.append((now, csi_len, full))
        while b and now - b[0][0] > DIST_WIN_S:
            b.popleft()

    def amp3d_rows(self, since=0.0, now=None):
        """AP-frame amplitude rows newer than `since` (host time), of the
        most common frame length of the last AMP3D_S only (one row never
        mixes sizes). -> {"len", "nsub", "rows": [[t, [amp per subcarrier]]]}"""
        now = time.time() if now is None else now
        with self.lock:
            rows = [(t, ln, a) for t, ln, a in self.amp3d if now - t <= AMP3D_S]
        if not rows:
            return {"len": None, "nsub": 0, "rows": []}
        main = collections.Counter(ln for _, ln, _ in rows).most_common(1)[0][0]
        out = [[round(t, 3), [round(float(x), 1) for x in a]]
               for t, ln, a in rows if ln == main and round(t, 3) > since]   # as sent: no repeats
        return {"len": main, "nsub": len(out[-1][1]) if out else 0, "rows": out}

    def spectrum(self, now=None):
        """Amplitude spectrogram of the last SPEC_S: frames of the most
        common length, resampled to SPEC_FS; per subcarrier the relative
        amplitude a/mean - 1; the SPEC_TOPK subcarriers with the largest
        variation; Hann STFT; power averaged over them, in dB.
        -> {"f": Hz, "t": seconds before now (window centre), "p": [[dB per f] per t], "n": frames}
        Movement shows as power at 0.3-5 Hz; an empty room stays near the floor."""
        now = time.time() if now is None else now
        with self.lock:
            rows = [(t, ln, a) for t, ln, a in self.spec if now - t <= SPEC_S]
        empty = {"f": [], "t": [], "p": [], "n": len(rows), "fs": SPEC_FS}
        if len(rows) < SPEC_WIN:
            return empty
        main = collections.Counter(ln for _, ln, _ in rows).most_common(1)[0][0]
        rows = [(t, a) for t, ln, a in rows if ln == main]
        if len(rows) < SPEC_WIN:
            return empty
        ts = np.array([t for t, _ in rows])
        A = np.stack([a for _, a in rows]).astype(np.float64)      # frames x subcarriers
        mu = A.mean(axis=0)
        ok = mu > 1.0                                              # skip null / guard tones
        if ok.sum() < 4:
            return empty
        R = A[:, ok] / mu[ok] - 1.0
        k = min(SPEC_TOPK, R.shape[1])
        R = R[:, np.argsort(R.std(axis=0))[-k:]]
        grid = np.arange(ts[0], ts[-1], 1.0 / SPEC_FS)
        if len(grid) < SPEC_WIN:
            return empty
        X = np.stack([np.interp(grid, ts, R[:, j]) for j in range(k)], axis=1)
        X -= X.mean(axis=0)
        win = np.hanning(SPEC_WIN)[:, None]
        cols, centres = [], []
        for s0 in range(0, len(grid) - SPEC_WIN + 1, SPEC_HOP):
            seg = X[s0:s0 + SPEC_WIN] * win
            P = (np.abs(np.fft.rfft(seg, axis=0)) ** 2).mean(axis=1)
            cols.append(10.0 * np.log10(P + 1e-9))
            centres.append(grid[s0 + SPEC_WIN // 2])
        f = np.fft.rfftfreq(SPEC_WIN, 1.0 / SPEC_FS)
        # dominant movement frequency: its own window of the last DOM_N samples
        # (5.1 s, 0.2 Hz resolution), each subcarrier linearly detrended (a slow
        # drift otherwise leaks into the lowest bins and reads as ~0.8 Hz
        # "movement": found 2026-12-07), Hann; searched 0.5-12 Hz; must stand
        # >= 6 dB above the 10-25 Hz floor, else None
        dom_hz, above = None, None
        if len(grid) >= DOM_N:
            seg = X[-DOM_N:]
            tt = np.arange(DOM_N, dtype=np.float64)
            A_ = np.vstack([tt, np.ones(DOM_N)]).T
            coef, *_ = np.linalg.lstsq(A_, seg, rcond=None)
            seg = (seg - A_ @ coef) * np.hanning(DOM_N)[:, None]
            P2 = (np.abs(np.fft.rfft(seg, axis=0)) ** 2).mean(axis=1)
            f2 = np.fft.rfftfreq(DOM_N, 1.0 / SPEC_FS)
            Pd = 10.0 * np.log10(P2 + 1e-9)
            band = (f2 >= 0.5) & (f2 <= 12.0)
            floor = float(np.median(Pd[f2 >= 10.0]))
            kb = int(np.argmax(np.where(band, Pd, -1e9)))
            above = float(Pd[kb] - floor)
            dom_hz = round(float(f2[kb]), 2) if above >= 6.0 else None
        return {"dom_hz": dom_hz, "dom_db": None if above is None else round(above, 1),
                "f": [round(float(x), 3) for x in f],
                "t": [round(float(c - now), 2) for c in centres],
                "p": [[round(float(v), 1) for v in c] for c in cols],
                "n": len(rows), "fs": SPEC_FS, "len": main}

    def live_dist(self, now=None):
        """(dist, csi_len, n): range_map.window_dist over the AP frames of
        the last DIST_WIN_S that have the most common csi_len there, or
        (None, len, n) when too few. Same number as range_map.py's per
        window "dist" (a disturbance level, not presence)."""
        now = time.time() if now is None else now
        with self.lock:
            rows = [(ln, a) for t, ln, a in self.dist_buf
                    if now - t <= DIST_WIN_S]
        if not rows:
            return None, None, 0
        lens = collections.Counter(ln for ln, _ in rows)
        main = lens.most_common(1)[0][0]
        amps = [a for ln, a in rows if ln == main]
        d = range_map.window_dist(np.array(amps))
        return (None if d is None else round(d, 5)), main, len(amps)

    @staticmethod
    def _continues(seq, t_us, ref_seq, ref_t_us):
        d = (seq - ref_seq) & 0xFFFFFFFF
        return 0 < d <= SEQ_REBOOT_GAP and t_us > ref_t_us

    def _seq_locked(self, seq, t_us):
        """Drop / restart / out-of-order accounting from seq and t_us.

        A restart is declared when the board clock goes back by more than
        1 s, or seq jumps forward by more than SEQ_REBOOT_GAP. One stray
        datagram must not count as a restart plus a burst of drops: the
        state before the restart is kept, and when the next packet
        continues THAT state, the restart is undone and the stray counted
        as out_of_order."""
        p = self.prev_state
        self.prev_state = None
        if p is not None and self._continues(seq, t_us, p[0], p[1]):
            self.reboots -= 1
            self.out_of_order += 1          # the stray packet
            self.drops = p[2]
            self.last_seq, self.last_t_us = p[0], p[1]
        if self.last_seq is None:
            self.last_seq, self.last_t_us = seq, t_us
            return
        if t_us + 1_000_000 < self.last_t_us:
            self.reboots += 1                   # board clock went back
            self.prev_state = (self.last_seq, self.last_t_us, self.drops)
            self.last_seq, self.last_t_us = seq, t_us
            return
        d = (seq - self.last_seq) & 0xFFFFFFFF
        if d == 0 or d >= 0x80000000:
            self.out_of_order += 1              # duplicate or late
            return
        if d > SEQ_REBOOT_GAP:
            self.reboots += 1                   # not believable as loss
            self.prev_state = (self.last_seq, self.last_t_us, self.drops)
        else:
            self.drops += d - 1
        self.last_seq, self.last_t_us = seq, t_us

    def _maybe_firmware_locked(self, js):
        # Step 11's detect line carries "fw" (app version + first 4 bytes
        # of the ELF SHA-256); the other names are accepted too.
        s = self.session
        if not s or s.get("firmware") is not None:
            return
        for k in ("firmware", "fw", "app_version"):
            if isinstance(js.get(k), (str, int, float)):
                s["firmware"] = js[k]
                self._write_meta_locked()
                return

    # ---------------------------------------------------------- session
    def _record_locked(self, now, data):
        s = self.session
        if not s:
            return
        rec = struct.pack(cr.REC_HDR_FMT, 8 + len(data), now) + data
        s["f"].write(rec)
        s["n"] += 1
        s["bytes"] += len(rec)

    def _write_meta_locked(self, stopped=None):
        s = self.session
        meta = {"version": 1, "board_ip": self.board_ip, "board_mac": self.board_mac,
                "started": s["started"], "host": socket.gethostname(),
                "notes": s["notes"], "firmware": s.get("firmware"),
                "layout_file": "layout.json"}
        if stopped is not None:
            meta["stopped"] = stopped
        _atomic_json(os.path.join(s["dir"], "meta.json"), meta)

    def _write_label_locked(self, event, note=None, t=None):
        s = self.session
        lab = self.label
        if event == "stop":
            ev = {"t": t or time.time(), "count": None, "walking": 0,
                  "seats": [], "event": "stop"}
        else:
            ev = {"t": t or time.time(),
                  "count": lab["count"] if lab else None,
                  "walking": lab["walking"] if lab else 0,
                  "seats": list(lab["seats"]) if lab else [],
                  "event": event}
        if note:
            ev["note"] = note
        if s:
            s["lf"].write(json.dumps(ev) + "\n")
            s["lf"].flush()
            s["n_labels"] += 1
        return ev

    def start_session(self, notes):
        with self.lock:
            if self.session:
                raise RuntimeError("a session is already recording")
            now = time.time()
            name = datetime.datetime.fromtimestamp(now).strftime(
                "%Y-%m-%d_%H%M%S")
            d = os.path.join(self.root, name)
            i = 2
            while os.path.exists(d):
                d = os.path.join(self.root, f"{name}_{i}")
                i += 1
            os.makedirs(d)
            f = lf = None
            try:
                _atomic_json(os.path.join(d, "layout.json"), self.layout)
                f = open(os.path.join(d, "csi.bin"), "ab")
                lf = open(os.path.join(d, "labels.jsonl"), "a",
                          encoding="utf-8")
                self.session = {
                    "dir": d, "name": os.path.basename(d), "started": now,
                    "notes": notes, "firmware": None, "n": 0, "bytes": 0,
                    "n_labels": 0, "f": f, "lf": lf,
                }
                self._maybe_firmware_locked(self.js or {})
                self._write_meta_locked()
                self._write_label_locked("start", t=now)
                if self.label is not None:
                    # the label shown on screen before Start is in force now
                    self.label["t"] = now
                    self._write_label_locked("set", note="label at start",
                                             t=now)
            except BaseException:
                # never leave a half-started "recording" behind
                self.session = None
                for h in (f, lf):
                    if h is not None:
                        try:
                            h.close()
                        except OSError:
                            pass
                raise
            return self._session_info_locked()

    def stop_session(self):
        with self.lock:
            s = self.session
            if not s:
                raise RuntimeError("not recording")
            now = time.time()
            try:
                self._write_label_locked("stop", t=now)
                self._write_meta_locked(stopped=now)
                s["f"].flush()
            finally:
                # whatever failed above, the files close and the server
                # leaves the recording state
                info = self._session_info_locked()
                for h in (s["f"], s["lf"]):
                    try:
                        h.close()
                    except OSError:
                        pass
                self.session = None
                self.label = None
                self.history = []
            return info

    def flush_loop(self):
        while not self.stop_ev.wait(1.0):
            with self.lock:
                if self.session:
                    try:
                        self.session["f"].flush()
                    except OSError:
                        pass

    def _session_info_locked(self):
        s = self.session
        if not s:
            return {"active": False}
        return {"active": True, "name": s["name"], "dir": s["dir"],
                "started": s["started"], "elapsed": time.time() - s["started"],
                "records": s["n"], "bytes": s["bytes"],
                "labels": s["n_labels"], "notes": s["notes"]}

    # ---------------------------------------------------------- labels
    def post_label(self, body):
        event = body.get("event", "set")
        if event not in cr.LABEL_EVENTS:
            raise ValueError("event must be set|start|stop|note")
        note = body.get("note")
        if note is not None and (not isinstance(note, str) or len(note) > 500):
            raise ValueError("note must be a string <= 500 chars")
        with self.lock:
            if event == "set":
                lab = self._parse_set(body)
                lab["t"] = time.time()
                self.label = lab
                self.history.append(dict(lab, seats=list(lab["seats"])))
                del self.history[:-200]
                ev = self._write_label_locked("set", note=note, t=lab["t"])
            elif event == "stop":
                ev = self._write_label_locked("stop", note=note)
                self.label = None
                # "Not sure" is a change undo must be able to take back;
                # None = unlabelled. Never as the first entry, never twice.
                if self.history and self.history[-1] is not None:
                    self.history.append(None)
            else:
                ev = self._write_label_locked(event, note=note)
            return {"recorded": bool(self.session), "event": ev,
                    "label": self.label}

    def _parse_set(self, body):
        count = body.get("count")
        if count is not None and (isinstance(count, bool)
                                  or not isinstance(count, int)
                                  or not 0 <= count <= MAX_COUNT):
            raise ValueError(f"count must be null or 0..{MAX_COUNT}")
        walking = body.get("walking", 0)
        if isinstance(walking, bool) or not isinstance(walking, int) \
                or not 0 <= walking <= MAX_COUNT:
            raise ValueError(f"walking must be 0..{MAX_COUNT}")
        seats = body.get("seats", [])
        if not isinstance(seats, list) or len(seats) > 200 \
                or not all(isinstance(x, str) and len(x) <= 16 for x in seats):
            raise ValueError("seats must be a list of seat id strings")
        ids = {s["id"] for s in self.layout["seats"]}
        unknown = [x for x in seats if x not in ids]
        if unknown:
            raise ValueError(f"unknown seat ids {unknown}")
        return {"count": count, "walking": walking,
                "seats": sorted(set(seats), key=seats.index)}

    def undo(self):
        """Take back the last change: history[-1] is the label in force
        now (None = unlabelled after "Not sure"); the entry before it is
        restored and written, stamped now."""
        with self.lock:
            if len(self.history) < 1:
                raise RuntimeError("nothing to undo")
            self.history.pop()
            prev = self.history[-1] if self.history else None
            now = time.time()
            if prev is None:
                # back to "no label" (unlabelled): before the first label,
                # or a "Not sure" that came before the undone set
                ev = self._write_label_locked("stop", note="undo", t=now)
                self.label = None
            else:
                self.label = dict(prev, seats=list(prev["seats"]), t=now)
                ev = self._write_label_locked("set", note="undo", t=now)
            return {"recorded": bool(self.session), "event": ev,
                    "label": self.label}

    # ---------------------------------------------------------- snapshot
    @staticmethod
    def _rate(dq, now):
        while dq and dq[0] < now - RATE_WINDOW_S:
            dq.popleft()
        if not dq:
            return 0.0
        span = min(RATE_WINDOW_S, max(now - dq[0], 1e-3))
        return len(dq) / span if len(dq) > 1 else 0.0

    def make_snapshot(self, take_amp=False):
        now = time.time()
        dist, dist_len, dist_n = self.live_dist(now)
        with self.lock:
            for mac in [m for m, s in self.sources.items()
                        if now - s.last > SOURCE_IDLE_S]:
                del self.sources[mac]          # idle: forget it
            srcs = []
            for s in sorted(self.sources.values(), key=lambda s: -s.n):
                srcs.append({"mac": s.mac, "rate": round(self._rate(s.times,
                                                                    now), 1),
                             "n": s.n, "flags": s.flags, "rssi": s.rssi,
                             "csi_len": s.csi_len, "channel": s.channel,
                             "age": round(now - s.last, 1)})
            snap = {
                "now": now,
                "board": f"{self.board_ip}:{self.a.board_port}",
                "board_mac": self.board_mac, "board_moves": self.board_moves,
                "hello_sent": self.hello_sent, "hello_err": self.hello_err,
                "rate": round(self._rate(self.times, now), 1),
                "cs11": self.n_cs11, "js11": self.n_js11,
                "bad": self.n_bad, "foreign": self.n_foreign,
                "drops": self.drops, "reboots": self.reboots,
                "out_of_order": self.out_of_order,
                "last_pkt_age": (round(now - self.last_pkt, 1)
                                 if self.last_pkt else None),
                "rssi": self.rssi,
                "rssi_ema": (round(self.rssi_ema, 1)
                             if self.rssi_ema is not None else None),
                "sources": srcs[:12],
                "js": self.js,
                "js_age": round(now - self.js_t, 1) if self.js_t else None,
                "session": self._session_info_locked(),
                "label": self.label,
                "can_undo": len(self.history) > 0,
                "layout_rev": self.layout_rev,
                "write_err": self.write_err,
                "write_err_msg": self.write_err_msg,
                "dist": dist, "dist_len": dist_len, "dist_n": dist_n,
                # [host unix time, motion peak] per detect line, newest
                # last (the dashboards run on this host: same clock)
                # (third element: the line's "present", since 2026-12-07)
                "m_hist": [[round(t, 3), round(v, 2), p] for t, v, p in self.mhist
                           if now - t <= MHIST_S],
                "mr": self.mr.status(),
            }
            if take_amp:
                by_len = self.amp_acc["det"] or self.amp_acc["all"]
                if by_len:
                    ln, (tot, n) = max(by_len.items(), key=lambda kv: kv[1][1])
                    snap["amp"] = [round(float(x), 1) for x in tot / n]
                    snap["amp_n"] = n
                    snap["amp_len"] = ln
                for k in self.amp_acc:
                    self.amp_acc[k] = {}
                if "amp" in snap:
                    self.last_amp = (snap["amp"], snap["amp_n"],
                                     snap["amp_len"], now)
            elif self.last_amp and now - self.last_amp[3] < 2.0:
                # /api/state (polling clients): the latest SSE row, again
                snap["amp"], snap["amp_n"], snap["amp_len"] = \
                    self.last_amp[:3]
        return snap

    def snapshot_loop(self):
        while not self.stop_ev.wait(1.0 / SSE_HZ):
            snap = self.make_snapshot(take_amp=True)
            with self.cond:
                self.snap_id += 1
                self.snapshot = snap
                self.cond.notify_all()

    def shutdown(self):
        self.stop_ev.set()
        with self.cond:
            self.cond.notify_all()
        with self.lock:
            has = self.session is not None
        if has:
            try:
                self.stop_session()
            except (RuntimeError, OSError) as e:
                print(f"count lab: stopping the session failed: {e}",
                      file=sys.stderr, flush=True)


class Handler(http.server.BaseHTTPRequestHandler):
    lab: Lab = None
    protocol_version = "HTTP/1.1"
    server_version = "CountLab/1"

    def log_message(self, fmt, *args):  # quiet: only errors
        pass

    def _send(self, code, body, ctype="application/json"):
        if not isinstance(body, (bytes, bytearray)):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _refuse(self, code, msg):
        # the body (if any) was not read: never parse it as the next request
        self.close_connection = True
        self._send(code, {"error": msg})

    def _guard(self):
        """True when the request may proceed (see SECURITY above).

        Host must be "localhost" or an IP literal: a DNS-rebinding page
        reaches this server under ITS OWN host name. An Origin, when sent,
        must name this same host:port: another web site open in the
        labeller's browser sends its own origin."""
        host_hdr = self.headers.get("Host") or ""
        host = urllib.parse.urlsplit("//" + host_hdr).hostname or ""
        ok = host == "localhost"
        if not ok:
            try:
                ipaddress.ip_address(host)
                ok = True
            except ValueError:
                ok = False
        if not ok:
            self._refuse(403, "bad Host header (use localhost or an IP "
                              "address)")
            return False
        origin = self.headers.get("Origin")
        if origin is not None and \
                urllib.parse.urlsplit(origin).netloc != host_hdr:
            self._refuse(403, "cross-origin request refused")
            return False
        return True

    def _body(self):
        if self.headers.get_content_type() != "application/json":
            raise ValueError("Content-Type must be application/json")
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ValueError("bad Content-Length") from None
        if n < 0 or n > MAX_BODY:
            raise ValueError("bad Content-Length (0..%d)" % MAX_BODY)
        raw = self.rfile.read(n) if n else b"{}"
        obj = json.loads(raw.decode("utf-8") or "{}")
        if not isinstance(obj, dict):
            raise ValueError("body must be a JSON object")
        return obj

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if not self._guard():
            return
        try:
            if path in ("/", "/lab.html", "/index.html"):
                with open(os.path.join(HERE, "lab.html"), "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            elif path == "/api/state":
                self._send(200, self.lab.make_snapshot())
            elif path == "/api/spectrum":
                self._send(200, self.lab.spectrum())
            elif path == "/api/amp3d":
                q = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
                try:
                    since = float(q.get("since", ["0"])[0])
                except ValueError:
                    since = 0.0
                self._send(200, self.lab.amp3d_rows(since if since == since else 0.0))
            elif path == "/api/layout":
                with self.lab.lock:
                    lay = self.lab.layout
                self._send(200, lay)
            elif path == "/api/stream":
                self._sse()
            elif path == "/favicon.ico":
                self._send(204, b"", "image/x-icon")
            else:
                self._send(404, {"error": "not found"})
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _sse(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        lab = self.lab
        last = -1
        try:
            self.wfile.write(b"retry: 2000\n\n")
            self.wfile.flush()
            while not lab.stop_ev.is_set():
                with lab.cond:
                    if lab.snap_id == last:
                        lab.cond.wait(timeout=2.0)
                    sid, snap = lab.snap_id, lab.snapshot
                if sid == last:
                    self.wfile.write(b": ping\n\n")
                else:
                    last = sid
                    self.wfile.write(b"data: " + json.dumps(snap).encode()
                                     + b"\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _post(self, fn):
        try:
            body = self._body()
        except (ValueError, json.JSONDecodeError, UnicodeDecodeError) as e:
            # the body may be unread or half read: close the connection
            self._refuse(400, str(e))
            return
        try:
            self._send(200, fn(body))
        except (ValueError, json.JSONDecodeError) as e:
            self._send(400, {"error": str(e)})
        except RuntimeError as e:
            self._send(409, {"error": str(e)})
        except OSError as e:
            self._send(500, {"error": f"file error: {e}"})

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if not self._guard():
            return
        lab = self.lab
        routes = {
            "/api/session/start": lambda b: lab.start_session(
                str(b.get("notes", ""))[:2000]),
            "/api/session/stop": lambda b: lab.stop_session(),
            "/api/label": lab.post_label,
            "/api/undo": lambda b: lab.undo(),
            "/api/multiref/train": lab.mr_train,
            "/api/multiref/reset": lambda b: lab.mr_reset(),
        }
        if path in routes:
            try:
                self._post(routes[path])
            except (BrokenPipeError, ConnectionResetError):
                pass
        else:
            self._refuse(404, "not found")

    def do_PUT(self):
        if not self._guard():
            return
        if self.path.split("?", 1)[0] == "/api/layout":
            try:
                self._post(self.lab.set_layout)
            except (BrokenPipeError, ConnectionResetError):
                pass
        else:
            self._refuse(404, "not found")


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _lan_ips():
    ips = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))   # no packet is sent
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    return sorted(i for i in ips if not i.startswith("127."))


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Count lab: record the C5's CSI stream and label it.")
    ap.add_argument("--board", default=None, help="board IP or host name")
    ap.add_argument("--board-mac", default=None,
                    help="find the board by MAC (aa:bb:cc:dd:ee:ff) in the neighbour "
                         "table; follows it when DHCP moves it")
    ap.add_argument("--board-port", type=int, default=5011)
    ap.add_argument("--http-port", type=int, default=8811)
    ap.add_argument("--bind", default="127.0.0.1",
                    help="page address (default 127.0.0.1; use 0.0.0.0 to "
                         "label from a phone on a trusted network: no "
                         "password)")
    ap.add_argument("--udp-port", type=int, default=0)
    ap.add_argument("--root", default="~/ESP32C5_CSI_logs/count_lab")
    ap.add_argument("--multiref", default=None,
                    help="file for the second detector's empty-room references (D-189); none = in memory only")
    ap.add_argument("--learned", default=None, help="auto_learn's learned.json (quiet hours per board)")
    ap.add_argument("--board-index", type=int, default=None, help="this board's index in --learned")
    a = ap.parse_args(argv)
    if not a.board and not a.board_mac:
        ap.error("give --board IP, --board-mac MAC, or both")

    lab = Lab(a)
    Handler.lab = lab
    srv = Server((a.bind, a.http_port), Handler)
    for fn in (lab.hello_loop, lab.rx_loop, lab.flush_loop,
               lab.snapshot_loop):
        threading.Thread(target=fn, daemon=True).start()
    udp = lab.sock.getsockname()[1]
    print(f"count lab: board {lab.board_ip}:{a.board_port}, "
          f"UDP from port {udp}, sessions in {lab.root}", flush=True)
    print(f"  open http://localhost:{a.http_port}/", flush=True)
    if a.bind not in ("127.0.0.1", "localhost"):
        print("  WARNING: write API open to the network, no password "
              f"(--bind {a.bind})", flush=True)
        for ip in _lan_ips():
            print(f"  or   http://{ip}:{a.http_port}/  (phone on the same "
                  f"network; no password)", flush=True)

    def _term(sig, frm):
        # SIGTERM (kill, systemd, timeout) and SIGHUP (terminal closed)
        # take the same clean path as Ctrl+C: the finally below writes the
        # "stop" label and meta "stopped" and closes csi.bin
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _term)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, _term)
    try:
        srv.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        lab.shutdown()
        srv.server_close()
        print("count lab: stopped", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
