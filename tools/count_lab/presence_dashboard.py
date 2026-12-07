#!/usr/bin/env python3
"""
presence_dashboard.py - one live page for every Step 11 board: is anyone
there, what the detector is measuring, the CSI itself, link health, and how
the boards behaved overnight (from their flash logs).

WHY THIS EXISTS
    The user asked (2026-12-01) for a sensing dashboard like the ones in
    WiFi-sensing videos (e.g. RuView's), for this project. This page shows
    only what this firmware measures. It has no pose, no "through walls"
    imaging, no people count and no vitals: none of those exist here, and
    docs/COMPARISON.md explains why the videos' claims are not evidence.

WHAT IT SHOWS
    - Room verdict: PRESENT if any live board says present, EMPTY if every
      live board says empty, else UNKNOWN (calibrating, no CSI, offline).
      It is the detector's output, not a measured accuracy.
    - Per board (from its lab_server.py /api/state, polled at 1 Hz): state
      (detect / leave-room countdown / calibration / no_csi), present and
      since when, motion_sd and dev_sd against the firmware's thresholds,
      CSI/s, RSSI, stream drops, baseline subcarriers (nsub), uptime, and
      whether lab_server is recording a session.
    - 10 min timelines of motion_sd and dev_sd (one chart each, one axis
      each, asinh scale) with the presence band.
    - CSI waterfall: the last 2 min of lab_server's 64-bin amplitude rows
      (one frame size per row), each row divided by its own median (the
      firmware's AGC normalisation) and then by the per-bin mean of the
      shown window: >1 = more signal than usual in that bin, <1 = less.
    - Overnight: per board, hourly share of "present" detect lines from a
      flog_export.py session (--night NAME=DIR), the calibration time, and
      the share inside an assumed-empty window (--empty-window). That share
      is "how often it said present while the user believes the room was
      empty", one night, same-night calibration: NOT an accuracy.

USAGE
    python3 tools/count_lab/lab_server.py --board IP1 --http-port 8811 &
    python3 tools/count_lab/lab_server.py --board IP2 --http-port 8812 \\
        --root ~/ESP32C5_CSI_logs/count_lab_b2 &
    python3 tools/count_lab/presence_dashboard.py \\
        --board "board 1=http://127.0.0.1:8811" \\
        --board "board 2=http://127.0.0.1:8812" \\
        [--night "board 1=DIR1" --night "board 2=DIR2"] \\
        [--empty-window 00:00-08:00] [--http-port 8830]
    then open http://localhost:8830/ . Listens on 127.0.0.1 only.

Python 3 stdlib (+ csi_record for --night). Tests: test_count_lab.py,
class TestPresenceDashboard.
"""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import http.server
import json
import os
import socketserver
import sys
import threading
import time
import urllib.parse
import urllib.request

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import csi_record as cr  # noqa: E402

POLL_S = 1.0
HIST_S = 600.0            # motion/deviation history per board
AMP_S = 120.0             # waterfall rows kept per board
STALE_S = 5.0             # a JS11 older than this = unknown
# Signal quality (2026-12-02, after the RuView blog's advice to show a
# poor-signal state and "unknown" during packet loss rather than "no
# motion"). Starting points, not measured limits: the boards calibrated at
# ~45 packets/s; below POOR_PPS the detector's statistics no longer match
# its calibration. FLAG_SHARE: share of frames with rx_state != 0 (D-181),
# 1-2 % on 2026-12-02.
POOR_PPS = 20.0
DEGRADED_PPS = 35.0
FLAG_SHARE = 0.05
# Step 11 firmware defaults (Kconfig CSI_MOTION_SIGMA_X100 500,
# CSI_MOTION_RELEASE_X100 250, CSI_STATIC_SIGMA_X100 500,
# CSI_STATIC_SUSTAIN_MS 4000, CSI_PRESENCE_HOLD_MS 5000; the office build
# sdkconfig of 2026-11-30 has these values). Shown as reference lines only.
THRESHOLDS = {"motion": 5.0, "release": 2.5, "static": 5.0,
              "static_sustain_s": 4.0, "hold_s": 5.0}
SHADOW_N = (1, 2, 3, 5, 8)   # main.c SH_N: "sh" bit i = debounce SHADOW_N[i]
STATE_KEYS = ("rate", "rssi", "rssi_ema", "drops", "reboots", "bad",
              "last_pkt_age", "js_age")
# PIR view (/pir): the board's own motion trigger, held like a PIR output.
# motion = a detect line's peak (m_max) >= THRESHOLDS["motion"] within the
# last PIR_HOLD_S; still people do not show, as with a PIR.
PIR_HOLD_S = 5.0
PIR_STRIP_S = 120.0


def http_fetch(url, timeout=1.5):
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def parse_window(text):
    """'HH:MM-HH:MM' -> ((h, m), (h, m)); raises ValueError."""
    a, b = text.split("-")
    ha, ma = (int(x) for x in a.split(":"))
    hb, mb = (int(x) for x in b.split(":"))
    for h, m in ((ha, ma), (hb, mb)):
        if not (0 <= h < 24 and 0 <= m < 60):
            raise ValueError("bad time in %r" % text)
    return (ha, ma), (hb, mb)


def in_window(t, win):
    if win is None:
        return False
    (ha, ma), (hb, mb) = win
    lt = time.localtime(t)
    x = lt.tm_hour * 60 + lt.tm_min
    a, b = ha * 60 + ma, hb * 60 + mb
    return a <= x < b if a < b else (x >= a or x < b)


def local_hour_floor(t):
    """Start of the local hour holding t (IST is UTC+5:30, so a UTC floor
    would put hour boundaries at :30)."""
    lt = time.localtime(t)
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, lt.tm_hour, 0, 0, 0, 0, -1))


def summarise_night(session_dir, win=None):
    """A flog_export.py (or lab_server.py) session -> hourly present shares,
    calibration events and the share inside the assumed-empty window."""
    hours = collections.OrderedDict()
    cal = []
    prev = None
    win_n = win_p = 0
    first_t = last_t = None
    # shadow debounce bits (CSI_MOTION_SHADOW): per N, [lines, present] in
    # and outside the window
    sh_in = [[0, 0] for _ in SHADOW_N]
    sh_out = [[0, 0] for _ in SHADOW_N]
    for t, kind, _h, p in cr.iter_records(session_dir):
        if kind != "JS11" or p.get("state") in ("base", "ranch"):
            # "base" / "ranch" (D-184) exist only in flog_export.py output;
            # between two detect lines they would read as a new "detect" event
            continue
        first_t = t if first_t is None else first_t
        last_t = t
        st = p.get("state")
        if st != prev and st in ("warmup", "detect", "leave-room", "no_csi"):
            cal.append({"t": t, "state": st, "nsub": p.get("nsub")})
        prev = st
        hk = time.strftime("%Y-%m-%d %H:00", time.localtime(t))
        h = hours.setdefault(hk, {"t": local_hour_floor(t), "lines": 0, "detect": 0,
                                   "present": 0})
        h["lines"] += 1
        if st == "detect":
            h["detect"] += 1
            h["present"] += 1 if p.get("present") else 0
            inside = in_window(t, win)
            if inside:
                win_n += 1
                win_p += 1 if p.get("present") else 0
            sh = p.get("sh")
            if isinstance(sh, int):
                acc = sh_in if inside else sh_out
                for i in range(len(SHADOW_N)):
                    acc[i][0] += 1
                    acc[i][1] += (sh >> i) & 1
    # hours with no line at all between the first and the last (board off,
    # 2026-12-02: a night lost to a power cut showed as nothing at all)
    if first_t is not None:
        t = local_hour_floor(first_t)
        while t <= last_t:
            hk = time.strftime("%Y-%m-%d %H:00", time.localtime(t))
            hours.setdefault(hk, {"t": t, "lines": 0, "detect": 0, "present": 0})
            t = local_hour_floor(t + 3600 + 1)
        hours = collections.OrderedDict(sorted(hours.items(), key=lambda kv: kv[1]["t"]))
    out = []
    for k, h in hours.items():
        out.append({"hour": k, "t": h["t"], "no_log": h["lines"] == 0,
                    "detect_share": round(h["detect"] / h["lines"], 3) if h["lines"] else 0,
                    "present_share": (round(h["present"] / h["detect"], 4)
                                      if h["detect"] else None),
                    "detect_lines": h["detect"]})
    meta = {}
    try:
        meta = cr.load_meta(session_dir)
    except (OSError, ValueError):
        pass
    return {"dir": os.path.abspath(session_dir), "hours": out,
            "events": [e for e in cal if e["state"] in ("warmup", "detect")][:20],
            "first_t": first_t, "last_t": last_t,
            "window_detect_lines": win_n,
            "window_present_share": round(win_p / win_n, 4) if win_n else None,
            "shadow": [{"n": n,
                        "in_window": round(sh_in[i][1] / sh_in[i][0], 4) if sh_in[i][0] else None,
                        "in_lines": sh_in[i][0],
                        "outside": round(sh_out[i][1] / sh_out[i][0], 4) if sh_out[i][0] else None,
                        "out_lines": sh_out[i][0]}
                       for i, n in enumerate(SHADOW_N)] if (sh_in[0][0] or sh_out[0][0]) else None,
            "source": (meta.get("source") or {}).get("dump"),
            "firmware": meta.get("firmware")}


class Dashboard:
    def __init__(self, boards, nights=None, empty_window=None, fetch=http_fetch):
        if not boards:
            raise ValueError("at least one --board NAME=URL")
        names = [b[0] for b in boards]
        if len(set(names)) != len(names):
            raise ValueError("board names must be unique")
        self.boards = [{"name": n, "url": u.rstrip("/")} for n, u in boards]
        self.fetch = fetch
        self.win_text = empty_window or None
        win = parse_window(empty_window) if empty_window else None
        self.nights = {}
        for name, d in (nights or {}).items():
            if name not in names:
                raise ValueError("--night for unknown board %r" % name)
            self.nights[name] = summarise_night(d, win)
        self.lock = threading.Lock()
        self.stop_ev = threading.Event()
        self.live = {n: {"ok": False, "err": "not polled yet"} for n in names}
        self.hist = {n: collections.deque() for n in names}
        self.amp = {n: collections.deque() for n in names}
        self.last_tms = {n: None for n in names}
        self.last_amp_key = {n: None for n in names}
        self.since = {n: None for n in names}          # (verdict, t)
        self.pir = {}                                  # name -> recent motion peaks

    @staticmethod
    def quality_of(js, stream_rate):
        """("ok" | "degraded" | "poor", reason). Packets/s from the board's
        own count when it logs one (D-181 "np" per 500 ms line), else the
        stream rate lab_server measures."""
        np_ = js.get("np") if isinstance(js.get("np"), int) else None
        pps = np_ * 2.0 if np_ is not None else stream_rate
        if pps is None:
            return "ok", None
        if pps < POOR_PPS:
            return "poor", "packet loss: %.0f packets/s" % pps
        flagged = (js.get("n_rx") or 0) / np_ if np_ else 0.0
        if pps < DEGRADED_PPS:
            return "degraded", "low packet rate: %.0f/s" % pps
        if flagged > FLAG_SHARE:
            return "degraded", "%.0f %% frames flagged bad" % (100 * flagged)
        return "ok", None

    @staticmethod
    def verdict_of(js, js_age):
        if not js or js_age is None or js_age > STALE_S:
            return "unknown", "no fresh detector line"
        st = js.get("state")
        if st == "detect":
            return ("present" if js.get("present") else "empty"), None
        if st == "no_csi":
            return "unknown", "no usable CSI"
        rem = js.get("remaining_s")
        return "calibrating", (st + (" %d s left" % rem if rem else ""))

    def poll_once(self, now=None):
        now = time.time() if now is None else now
        for b in self.boards:
            n = b["name"]
            try:
                st = self.fetch(b["url"] + "/api/state")
            except Exception as e:  # one board's server down must not stop the rest
                with self.lock:
                    self.live[n] = {"ok": False, "err": str(e)[:200], "t": now}
                    self._set_since_locked(n, "offline", now)
                continue
            js = st.get("js") or {}
            self._pir_add(n, now, st)
            verdict, why = self.verdict_of(js, st.get("js_age"))
            qual, qwhy = self.quality_of(js, st.get("rate"))
            if qual == "poor" and verdict in ("present", "empty"):
                verdict, why = "unknown", qwhy     # never "empty" on packet loss
            live = {"ok": True, "err": None, "t": now, "quality": qual, "quality_why": qwhy,
                    "state": {k: st.get(k) for k in STATE_KEYS},
                    "js": js, "verdict": verdict, "why": why,
                    "recording": bool((st.get("session") or {}).get("active")),
                    "session": (st.get("session") or {}).get("name")}
            with self.lock:
                self.live[n] = live
                self._set_since_locked(n, verdict, now)
                tms = js.get("t_ms")
                if tms is not None and tms != self.last_tms[n] and verdict != "unknown":
                    self.last_tms[n] = tms
                    self.hist[n].append((now, js.get("state"), js.get("present"),
                                         js.get("motion_sd"), js.get("dev_sd")))
                h = self.hist[n]
                while h and now - h[0][0] > HIST_S:
                    h.popleft()
                amp = st.get("amp")
                key = (st.get("amp_n"), st.get("amp_len"), tuple(amp or ())[:4])
                if amp and key != self.last_amp_key[n]:
                    self.last_amp_key[n] = key
                    self.amp[n].append((now, st.get("amp_len"), amp))
                a = self.amp[n]
                while a and now - a[0][0] > AMP_S:
                    a.popleft()

    def _pir_add(self, n, now, st):
        """Record the motion peaks of lab_server's m_hist (every detect line
        of the last 15 s, [host time, peak]) once each."""
        mh = st.get("m_hist")
        if not isinstance(mh, list):
            return
        with self.lock:
            seen = self.pir.setdefault(n, {"t": collections.deque(), "last": None})
            q = seen["t"]
            newest = q[-1][0] if q else -1e18
            for row in mh:
                t, v = row[0], row[1]
                if t > newest:
                    q.append((t, v))
                    newest = t
            while q and now - q[0][0] > PIR_STRIP_S:
                q.popleft()

    def pir_view(self, now=None, thr=None):
        """thr: optional list of per-board thresholds in sigma (the page's
        sensitivity sliders; host side only, the board is not changed)."""
        now = time.time() if now is None else now
        dflt = THRESHOLDS["motion"]
        out = []
        with self.lock:
            for i, b in enumerate(self.boards):
                n = b["name"]
                t_i = thr[i] if thr and i < len(thr) and thr[i] is not None else dflt
                live = self.live[n]
                js_age = (live.get("state") or {}).get("js_age") if live.get("ok") else None
                fresh = js_age is not None and js_age <= STALE_S
                q = list((self.pir.get(n) or {}).get("t", ()))
                hits = [t for t, v in q if v >= t_i]
                last = max(hits) if hits else None
                recent = [v for t, v in q if now - t <= PIR_HOLD_S]
                stt = live.get("state") or {}
                out.append({"name": n, "fresh": fresh, "threshold": t_i,
                            "rssi": stt.get("rssi") if live.get("ok") else None,
                            "rssi_avg": stt.get("rssi_ema") if live.get("ok") else None,
                            "motion": bool(fresh and last is not None and now - last <= PIR_HOLD_S),
                            "last_motion_age": None if last is None else round(now - last, 1),
                            "peak_5s": max(recent) if recent else None,
                            "events": [round(t - now, 1) for t in hits],
                            "lines": len(q)})
        fresh = [o for o in out if o["fresh"]]
        room = ("motion" if any(o["motion"] for o in fresh) else
                "still" if fresh and len(fresh) == len(out) else "unknown")
        return {"now": now, "room": room, "boards": out, "threshold": dflt,
                "hold_s": PIR_HOLD_S, "strip_s": PIR_STRIP_S}

    def _set_since_locked(self, n, verdict, now):
        if self.since[n] is None or self.since[n][0] != verdict:
            self.since[n] = (verdict, now)

    def poll_loop(self):
        while not self.stop_ev.is_set():
            self.poll_once()
            self.stop_ev.wait(POLL_S)

    @staticmethod
    def waterfall(rows):
        """Rows of one frame size (the most common in the window): each row
        / its median, then / the per-bin mean of the window."""
        if not rows:
            return {"rows": [], "csi_len": None}
        lens = collections.Counter(r[1] for r in rows)
        ln = lens.most_common(1)[0][0]
        sel = [(t, a) for t, l, a in rows if l == ln]
        width = min(len(a) for _, a in sel)
        norm = []
        for t, a in sel:
            a = a[:width]
            s = sorted(a)
            med = s[len(s) // 2] or 1.0
            norm.append((t, [x / med for x in a]))
        mean = [sum(r[1][k] for r in norm) / len(norm) for k in range(width)]
        out = [[round(t, 2), [round(v / m, 3) if m else 1.0 for v, m in zip(r, mean)]]
               for t, r in norm]
        return {"rows": out, "csi_len": ln, "bins": width,
                "skipped_other_len": len(rows) - len(sel)}

    def view(self, now=None):
        now = time.time() if now is None else now
        with self.lock:
            out = []
            for b in self.boards:
                n = b["name"]
                v, t0 = self.since[n] or (None, None)
                recent = [x for x in self.hist[n] if now - x[0] <= 300 and x[1] == "detect"]
                occ = (sum(1 for x in recent if x[2]) / len(recent)) if len(recent) >= 120 else None
                out.append({
                    "occ5": None if occ is None else round(occ, 3),
                    "name": n, "url": b["url"], "live": self.live[n],
                    "since": {"verdict": v, "t": t0},
                    "hist": [[round(t - now, 1), st, p, m, d]
                             for t, st, p, m, d in self.hist[n]],
                    "waterfall": self.waterfall(list(self.amp[n])),
                    "night": self.nights.get(n)})
            verdicts = [o["live"].get("verdict") for o in out if o["live"].get("ok")]
            if any(x == "present" for x in verdicts):
                room = "present"
            elif verdicts and all(x == "empty" for x in verdicts):
                room = "empty"
            else:
                room = "unknown"
            occs = [o["occ5"] for o in out if o["occ5"] is not None]
            room_occ = (None if not occs else
                        "occupied" if any(x >= 0.5 for x in occs) else "empty")
            return {"now": now, "room": room, "room_occ": room_occ, "boards": out,
                    "thresholds": THRESHOLDS, "empty_window": self.win_text}


PAGE = os.path.join(_HERE, "presence_dashboard.html")
PIR_PAGE = os.path.join(_HERE, "pir_view.html")


class Handler(http.server.BaseHTTPRequestHandler):
    dash: Dashboard = None
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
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

    def _guard(self):
        """Local page only: Host must be localhost / 127.0.0.1 (DNS
        rebinding), and an Origin, when sent, must be that same host."""
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        if host not in ("127.0.0.1", "localhost"):
            self._send(403, {"error": "host not allowed"})
            return False
        origin = self.headers.get("Origin")
        if origin and origin.split("://", 1)[-1] != self.headers.get("Host"):
            self._send(403, {"error": "origin not allowed"})
            return False
        return True

    def do_GET(self):
        if not self._guard():
            return
        p = self.path.split("?", 1)[0]
        if p == "/":
            with open(PAGE, "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        elif p == "/api/all":
            self._send(200, self.dash.view())
        elif p == "/pir":
            with open(PIR_PAGE, "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        elif p == "/api/pir":
            q = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
            thr = None
            if q.get("thr"):
                thr = []
                for x in q["thr"][0].split(",")[:16]:
                    try:
                        v = float(x)
                        thr.append(min(max(v, 1.0), 500.0) if v == v else None)
                    except ValueError:
                        thr.append(None)
            self._send(200, self.dash.pir_view(thr=thr))
        else:
            self._send(404, {"error": "not found"})


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _pairs(items, what):
    out = []
    for it in items or []:
        if "=" not in it:
            raise SystemExit("%s needs NAME=VALUE, got %r" % (what, it))
        k, v = it.split("=", 1)
        out.append((k.strip(), v.strip()))
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--board", action="append", required=True,
                    help='"NAME=http://127.0.0.1:PORT" of a lab_server.py')
    ap.add_argument("--night", action="append", default=[],
                    help='"NAME=SESSION_DIR" from flog_export.py')
    ap.add_argument("--empty-window", default="",
                    help="HH:MM-HH:MM the user assumes empty (for --night)")
    ap.add_argument("--http-port", type=int, default=8830)
    a = ap.parse_args(argv)
    dash = Dashboard(_pairs(a.board, "--board"), dict(_pairs(a.night, "--night")),
                     a.empty_window or None)
    Handler.dash = dash
    threading.Thread(target=dash.poll_loop, daemon=True).start()
    srv = Server(("127.0.0.1", a.http_port), Handler)
    print("presence dashboard: http://localhost:%d/" % a.http_port, flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        dash.stop_ev.set()
        srv.server_close()


if __name__ == "__main__":
    main()
