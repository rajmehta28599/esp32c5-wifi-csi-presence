#!/usr/bin/env python3
"""
range_dashboard.py - one page for every board: where each board and the AP
are, each link's model sensing zone, each board's live disturbance, and
(once walk tests exist) every board's measured disturbance map.

WHY THIS EXISTS
    The user asked (2026-11-20) for all boards' range maps on one
    dashboard, today two boards, later more. Each board keeps its own
    lab_server.py (it records that board's CSI); this page only reads them.

WHAT IT SHOWS (and what it is not)
    - The floor grid, the spots and the AP from the FIRST board's layout
      (lab_server /api/layout), so the dashboard's spots are the seat ids in
      that board's labels.jsonl. Board 1's cell is that layout's "board";
      every other board's cell is kept in this dashboard's config file.
    - Per placed board: the AP-board line and the first Fresnel zone of
      that direct path (a MODEL; reflections make other places sensitive,
      through walls too).
    - Per board, live: lab_server's "dist" (range_map.window_dist over the
      last second of the AP's frames of one size) and its ratio to that
      board's own quiet level (10th percentile of the last 10 min, after 60
      samples). It shows WHICH link is disturbed now, not where, and it is
      not presence.
    - Measured layer: a range_map.py --json result per board (--map
      NAME=FILE), drawn per spot as one dot per board. Until one exists the
      page says "model + live, not measured yet".

USAGE
    python3 tools/count_lab/range_dashboard.py \\
        --board "board 1=http://127.0.0.1:8811" \\
        --board "board 2=http://127.0.0.1:8812" [--map "board 1=map1.json"] \\
        [--http-port 8820] [--freq-mhz 2412] [--config FILE]
    then open http://localhost:8820/ . A third board = one more --board.
    Listens on 127.0.0.1 only.

Python 3 + numpy (range_map's results are plain JSON). Synthetic tests:
test_count_lab.py, class TestRangeDashboard.
"""

from __future__ import annotations

import argparse
import collections
import http.server
import json
import os
import socketserver
import sys
import threading
import time
import urllib.request

import numpy as np

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import csi_record as cr  # noqa: E402

POLL_S = 0.5
HIST_S = 600.0          # dist history kept per board
QUIET_MIN_N = 60        # samples before a quiet level is given
SPARK_S = 120.0
STATE_KEYS = ("rate", "rssi", "rssi_ema", "drops", "reboots", "bad",
              "last_pkt_age", "dist", "dist_len", "dist_n")


def http_fetch(url, method="GET", body=None, timeout=1.5):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, method=method, data=data,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def summarise_map(path):
    """range_map.py --json file -> {spot: verdict info}."""
    with open(path, encoding="utf-8") as f:
        j = json.load(f)
    return {"session": j.get("session"), "labels_from": j.get("labels_from"),
            "spots": {k: {"verdict": v.get("verdict"),
                          "above_still": v.get("above_still"),
                          "visits": v.get("visits"), "windows": v.get("windows")}
                      for k, v in (j.get("spots") or {}).items()}}


class Dashboard:
    def __init__(self, boards, config_path, maps=None, freq_mhz=2412.0,
                 fetch=http_fetch, demo=False):
        if not boards:
            raise ValueError("at least one --board NAME=URL")
        names = [b[0] for b in boards]
        if len(set(names)) != len(names):
            raise ValueError("board names must be unique")
        self.boards = [{"name": n, "url": u.rstrip("/")} for n, u in boards]
        self.config_path = config_path
        self.freq_mhz = float(freq_mhz)
        self.fetch = fetch
        self.demo = bool(demo)    # synthetic preview: the page says so
        self.lock = threading.Lock()
        self.stop_ev = threading.Event()
        self.cfg = {"version": 1, "cells": {}}
        if config_path and os.path.isfile(config_path):
            with open(config_path, encoding="utf-8") as f:
                c = json.load(f)
            if isinstance(c.get("cells"), dict):
                self.cfg["cells"] = c["cells"]
        self.maps = {}
        for name, path in (maps or {}).items():
            if name not in names:
                raise ValueError("--map for unknown board %r" % name)
            self.maps[name] = summarise_map(path)
        self.live = {n: {"ok": False, "err": "not polled yet", "state": {}}
                     for n in names}
        self.hist = {n: collections.deque() for n in names}
        self.layout = cr.default_layout()
        self.layout_ok = False

    # ------------------------------------------------------------ polling
    def poll_once(self, now=None):
        now = time.time() if now is None else now
        for b in self.boards:
            try:
                st = self.fetch(b["url"] + "/api/state")
                sub = {k: st.get(k) for k in STATE_KEYS}
                js = st.get("js") or {}
                sub["present"] = js.get("present")
                sub["js_state"] = js.get("state")
                sub["recording"] = bool((st.get("session") or {}).get("active"))
                live = {"ok": True, "err": None, "state": sub, "t": now}
            except Exception as e:  # a board's server down must not stop the rest
                live = {"ok": False, "err": str(e)[:200], "state": {}, "t": now}
            with self.lock:
                self.live[b["name"]] = live
                h = self.hist[b["name"]]
                d = live["state"].get("dist")
                if live["ok"] and isinstance(d, (int, float)):
                    h.append((now, float(d)))
                while h and now - h[0][0] > HIST_S:
                    h.popleft()
        try:
            lay = cr.validate_layout(self.fetch(self.boards[0]["url"] + "/api/layout"))
            with self.lock:
                self.layout, self.layout_ok = lay, True
        except Exception:
            with self.lock:
                self.layout_ok = False

    def poll_loop(self):
        while not self.stop_ev.is_set():
            self.poll_once()
            self.stop_ev.wait(POLL_S)

    # ------------------------------------------------------------ placement
    def cell_of(self, name):
        if name == self.boards[0]["name"]:
            return self.layout.get("board") if self.layout_ok else None
        return self.cfg["cells"].get(name)

    def place(self, what, col, row, name=None):
        """what: "ap" or "board". The AP and the first board go into the
        first board's lab_server layout; other boards into the config."""
        if not (isinstance(col, int) and isinstance(row, int)):
            raise ValueError("col and row must be integers")
        lay = cr.validate_layout(self.fetch(self.boards[0]["url"] + "/api/layout"))
        if not (0 <= col < lay["cols"] and 0 <= row < lay["rows"]):
            raise ValueError("cell %d,%d is off the %dx%d grid"
                             % (col, row, lay["cols"], lay["rows"]))
        if what == "ap":
            lay["ap"] = {"col": col, "row": row}
        elif what == "board":
            if name not in [b["name"] for b in self.boards]:
                raise ValueError("unknown board %r" % name)
            if name != self.boards[0]["name"]:
                with self.lock:
                    self.cfg["cells"][name] = {"col": col, "row": row}
                    self._save_cfg_locked()
                return {"placed": name, "col": col, "row": row}
            lay["board"] = {"col": col, "row": row}
        else:
            raise ValueError("what must be ap or board")
        new = cr.validate_layout(self.fetch(self.boards[0]["url"] + "/api/layout",
                                            "PUT", lay))
        with self.lock:
            self.layout, self.layout_ok = new, True
        return {"placed": what if what == "ap" else name, "col": col, "row": row}

    def _save_cfg_locked(self):
        if not self.config_path:
            return
        os.makedirs(os.path.dirname(os.path.abspath(self.config_path)), exist_ok=True)
        tmp = self.config_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.cfg, f, indent=1)
        os.replace(tmp, self.config_path)

    # ------------------------------------------------------------ view
    def view(self, now=None):
        now = time.time() if now is None else now
        with self.lock:
            out = []
            for b in self.boards:
                n = b["name"]
                h = self.hist[n]
                vals = np.array([d for _, d in h]) if h else np.zeros(0)
                quiet = float(np.percentile(vals, 10)) if len(vals) >= QUIET_MIN_N else None
                st = self.live[n]["state"]
                d = st.get("dist")
                ratio = (d / quiet) if (quiet and isinstance(d, (int, float))) else None
                spark = [[round(t - now, 1), round(v, 5)] for t, v in h if now - t <= SPARK_S]
                out.append({"name": n, "url": b["url"], "ok": self.live[n]["ok"],
                            "err": self.live[n]["err"], "state": st,
                            "cell": self.cell_of(n), "quiet": quiet,
                            "ratio": None if ratio is None else round(ratio, 2),
                            "spark": spark, "map": self.maps.get(n)})
            return {"now": now, "boards": out, "layout": self.layout,
                    "layout_ok": self.layout_ok, "freq_mhz": self.freq_mhz,
                    "measured": bool(self.maps), "demo": self.demo}


# ---------------------------------------------------------------- HTTP
PAGE = os.path.join(_HERE, "range_dashboard.html")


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
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._guard():
            return
        if self.path.split("?", 1)[0] != "/api/place":
            self._send(404, {"error": "not found"})
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n > 4096:
                raise ValueError("body too large")
            b = json.loads(self.rfile.read(n) or b"{}")
            r = self.dash.place(b.get("what"), b.get("col"), b.get("row"), b.get("name"))
            self._send(200, r)
        except ValueError as e:
            self._send(400, {"error": str(e)})
        except Exception as e:
            self._send(502, {"error": "lab_server: %s" % str(e)[:200]})


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _pairs(items, what):
    out = []
    for it in items or []:
        if "=" not in it:
            raise SystemExit("%s must be NAME=VALUE: %r" % (what, it))
        k, v = it.split("=", 1)
        out.append((k.strip(), v.strip()))
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description="One dashboard for every board's "
                                             "placement, model zone, live "
                                             "disturbance and measured map.")
    ap.add_argument("--board", action="append", required=True,
                    help="NAME=URL of that board's lab_server (repeat; the "
                         "first board's layout is the floor plan)")
    ap.add_argument("--map", action="append", help="NAME=range_map JSON")
    ap.add_argument("--http-port", type=int, default=8820)
    ap.add_argument("--freq-mhz", type=float, default=2412.0,
                    help="channel centre for the Fresnel model (2412 = ch 1)")
    ap.add_argument("--config", default="~/ESP32C5_CSI_logs/range_dashboard/config.json")
    a = ap.parse_args(argv)
    dash = Dashboard(_pairs(a.board, "--board"), os.path.expanduser(a.config),
                     dict(_pairs(a.map, "--map")), a.freq_mhz)
    threading.Thread(target=dash.poll_loop, daemon=True).start()
    Handler.dash = dash
    srv = Server(("127.0.0.1", a.http_port), Handler)
    print("range dashboard: %d board(s); open http://localhost:%d/"
          % (len(dash.boards), a.http_port), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        dash.stop_ev.set()
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
