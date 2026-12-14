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
import urllib.parse
import urllib.request

import numpy as np

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import csi_record as cr  # noqa: E402
import auto_learn
import central_map  # noqa: E402  (central system: motion history + 3D cloud)
import walk_test  # noqa: E402  (guided walk test)

WALK_DIR = os.path.expanduser("~/ESP32C5_CSI_logs_local/walktest")
WALK_READY_S = 8.0       # seconds between "Start" and the first block

POLL_S = 0.5
HIST_S = 600.0          # dist history kept per board
QUIET_MIN_N = 60        # samples before a quiet level is given
SPARK_S = 120.0
MOT_S = 120.0           # motion peaks kept per board (live field view)
STALE_S = 5.0           # no CSI for this long: not live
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


ROOM_TYPES = {"wall", "table", "chair", "cabinet", "door", "window", "sofa", "plant", "other"}
ROOM_MAX = 300


def validate_room(room):
    """The drawn room (walls and furniture, drawn by the user; the boards do
    not sense them). -> {"items": [{type, x, z, w, d, h, rot, label}]}, metres
    and degrees, x/z = centre on the floor plan. Raises ValueError."""
    if not isinstance(room, dict) or not isinstance(room.get("items"), list):
        raise ValueError("room must be {\"items\": [...]}")
    if len(room["items"]) > ROOM_MAX:
        raise ValueError("at most %d items" % ROOM_MAX)
    out = []
    for it in room["items"]:
        if not isinstance(it, dict) or it.get("type") not in ROOM_TYPES:
            raise ValueError("item type must be one of %s" % ", ".join(sorted(ROOM_TYPES)))
        o = {"type": it["type"]}
        for k, lo, hi in (("x", -100, 100), ("z", -100, 100), ("w", 0.02, 50), ("d", 0.02, 50),
                          ("h", 0.02, 5), ("rot", -360, 360)):
            v = it.get(k, 0 if k in ("x", "z", "rot") else 1)
            if not isinstance(v, (int, float)) or v != v or not lo <= v <= hi:
                raise ValueError("item %s out of range %s..%s" % (k, lo, hi))
            o[k] = round(float(v), 3)
        lab = it.get("label", "")
        if not isinstance(lab, str) or len(lab) > 40:
            raise ValueError("label: text up to 40 characters")
        o["label"] = lab
        out.append(o)
    res = {"items": out}
    # room size (m) entered by the user; absent = the lab page's floor plan
    sz = room.get("size")
    if sz is not None:
        if not isinstance(sz, dict):
            raise ValueError("size must be {W, D, H}")
        res["size"] = {k: _num_in(sz.get(k), k, lo, hi) for k, lo, hi in (("W", 1, 50), ("D", 1, 50), ("H", 2, 6))}
    # devices: positions and angles entered by the user (x right, z down the plan,
    # y = height above the floor, yaw degrees: 0 = +x, clockwise seen from above,
    # the same convention as an item's rot). Absent = floor-plan cell + assumed height.
    dv = room.get("devices")
    if dv is not None:
        if not isinstance(dv, dict) or not isinstance(dv.get("boards", []), list) or len(dv.get("boards", [])) > 8:
            raise ValueError("devices must be {ap, boards: [...]}")
        res["devices"] = {"ap": _device(dv.get("ap"), "ap"),
                          "boards": [_device(b, "board %d" % (i + 1)) for i, b in enumerate(dv.get("boards", []))]}
    cands = room.get("candidates")
    if cands is not None:
        if not isinstance(cands, list) or len(cands) > 40:
            raise ValueError("candidates: a list of at most 40 spots")
        res["candidates"] = []
        for c in cands:
            d = _device(c, "candidate")
            lab = c.get("label", "") if isinstance(c, dict) else ""
            if not isinstance(lab, str) or len(lab) > 40:
                raise ValueError("candidate label: text up to 40 characters")
            d["label"] = lab
            res["candidates"].append(d)
    return res


def _num_in(v, k, lo, hi):
    if not isinstance(v, (int, float)) or isinstance(v, bool) or v != v or not lo <= v <= hi:
        raise ValueError("%s out of range %s..%s" % (k, lo, hi))
    return round(float(v), 3)


def _device(d, what):
    """None or {x, y, z, yaw} in metres / degrees."""
    if d is None:
        return None
    if not isinstance(d, dict):
        raise ValueError("%s must be {x, y, z, yaw}" % what)
    return {"x": _num_in(d.get("x"), what + " x", -100, 100), "y": _num_in(d.get("y", 0.8), what + " y (height)", 0, 6),
            "z": _num_in(d.get("z"), what + " z", -100, 100), "yaw": _num_in(d.get("yaw", 0), what + " yaw", -360, 360)}


class Dashboard:
    def __init__(self, boards, config_path, maps=None, freq_mhz=2412.0,
                 fetch=http_fetch, demo=False, rec_dir=None):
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
            try:
                self.cfg["room"] = validate_room(c.get("room") or {"items": []})
            except ValueError:
                self.cfg["room"] = {"items": []}
        self.maps = {}
        for name, path in (maps or {}).items():
            if name not in names:
                raise ValueError("--map for unknown board %r" % name)
            self.maps[name] = summarise_map(path)
        self.live = {n: {"ok": False, "err": "not polled yet", "state": {}}
                     for n in names}
        self.hist = {n: collections.deque() for n in names}
        # (host time, motion peak) of every detect line, from lab_server's
        # m_hist (live field view: zone glow + motion chart)
        self.mot = {n: collections.deque() for n in names}
        self.layout = cr.default_layout()
        self.layout_ok = False
        # central system: every board's motion per second, 24 h (+ day files)
        self.mhist = central_map.MotionHistory(len(self.boards), rec_dir)
        self.walk = None          # the running / last walk test (server owns the clock)
        self.mhist.load(time.time())

    # ------------------------------------------------------------ polling
    def poll_once(self, now=None):
        now = time.time() if now is None else now
        for bi, b in enumerate(self.boards):
            mh = None
            try:
                st = self.fetch(b["url"] + "/api/state")
                sub = {k: st.get(k) for k in STATE_KEYS}
                js = st.get("js") or {}
                sub["present"] = js.get("present")
                mh = st.get("m_hist")
                sub["js_state"] = js.get("state")
                sub["mr"] = st.get("mr")            # second detector (multiref.py, D-189)
                ap_src = [s for s in (st.get("sources") or []) if s.get("flags", 0) & 1]
                sub["channel"] = ap_src[0].get("channel") if ap_src else None
                sub["recording"] = bool((st.get("session") or {}).get("active"))
                live = {"ok": True, "err": None, "state": sub, "t": now}
                # lab_server keeps answering when the board is out of reach:
                # on 2026-12-04 the page said "streaming" 4.6 h after the last
                # packet, with the laptop on another network.
                age = st.get("last_pkt_age", 0)
                if age is None or age > STALE_S:
                    ago = ("yet" if age is None else "for %d s" % age if age < 120
                           else "for %d min" % (age / 60) if age < 7200 else "for %.1f h" % (age / 3600))
                    live = {"ok": False, "state": {}, "t": now,
                            "err": "no CSI from the board %s (is this computer on the boards' Wi-Fi?)" % ago}
            except Exception as e:  # a board's server down must not stop the rest
                live = {"ok": False, "err": str(e)[:200], "state": {}, "t": now}
            with self.lock:
                self.live[b["name"]] = live
                q = self.mot[b["name"]]
                if live["ok"] and isinstance(mh, list):
                    newest = q[-1][0] if q else -1e18
                    for row in mh:
                        t, v = row[0], row[1]
                        if t > newest:
                            q.append((t, float(v)))
                            self.mhist.add(bi, t, float(v),
                                           bool(row[2]) if len(row) > 2 else None)
                            newest = t
                while q and now - q[0][0] > MOT_S:
                    q.popleft()
                h = self.hist[b["name"]]
                d = live["state"].get("dist")
                if live["ok"] and isinstance(d, (int, float)):
                    h.append((now, float(d)))
                while h and now - h[0][0] > HIST_S:
                    h.popleft()
        with self.lock:
            self.mhist.prune(now)
            try:
                self.mhist.flush(now, [b["name"] for b in self.boards])
            except OSError:
                pass                    # a full disk must not stop the live view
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

    # ------------------------------------------------------------ central map
    def live_freq(self):
        """Centre frequency (MHz) of the AP's channel as the boards report it, or None."""
        for n in self.live:
            ch = (self.live[n].get("state") or {}).get("channel")
            if isinstance(ch, int) and ch > 0:
                return float(2484 if ch == 14 else 2407 + 5 * ch if ch <= 13 else 5000 + 5 * ch)
        return None

    LEARN_EVERY_S = 3 * 3600

    def learned(self):
        """The last auto_learn report (re-run every 3 h by learn_loop), or {}."""
        with self.lock:
            return json.loads(json.dumps(getattr(self, "_learned", None) or {}))

    def learned_thresholds(self):
        rep = self.learned()
        out = []
        for i in range(len(self.boards)):
            b = (rep.get("boards") or [{}] * (i + 1))[i] if i < len(rep.get("boards") or []) else {}
            out.append(b.get("learned_threshold") if b.get("holdout", {}).get("passed") else None)
        return out

    def relearn(self):
        rd = self.mhist.rec_dir
        if not rd:
            return None
        with self.lock:
            try:
                self.mhist.flush(time.time(), [b["name"] for b in self.boards])
            except OSError:
                pass
        rep = auto_learn.run(rd, auto_learn.default_sessions(), os.path.join(rd, "learned.json"),
                             n_boards=len(self.boards), names=[b["name"] for b in self.boards])
        with self.lock:
            self._learned = rep
        return rep

    def learn_loop(self):
        while not self.stop_ev.is_set():
            try:
                self.relearn()
            except Exception as e:          # a bad file must not stop the server
                with self.lock:
                    self._learned = {"error": str(e)[:200]}
            self.stop_ev.wait(self.LEARN_EVERY_S)

    def cloud(self, t=None, thrs=None, width=1.0, now=None):
        """The 3D motion cloud for second t (default: now), from the stored
        per-second motion of every board."""
        now = time.time() if now is None else now
        t = now if t is None else t
        with self.lock:
            motions = self.mhist.at(t)
            geom = self._geom_locked()
            placed = self.layout_ok or bool(geom.get("from_room"))
        if not thrs:
            thrs = [v or 5.0 for v in self.learned_thresholds()]
        with self.lock:
            c = central_map.stable_cloud(self.mhist, geom, t, thrs, width)
        c.update({"t": int(t), "live": abs(now - t) < 3, "motions": motions,
                  "thrs": thrs, "width": width, "layout_ok": placed,
                  "names": [b["name"] for b in self.boards]})
        return c

    def field(self, t=None, thrs=None, with_static=True, now=None):
        """The signal field (D-193, central_map.field_static/field_live) for
        second t (default now): static part only when asked (it changes only
        with the geometry), live part from the same smoothed activations as
        the cloud."""
        now = time.time() if now is None else now
        t = now if t is None else t
        if not thrs:
            thrs = [v or 5.0 for v in self.learned_thresholds()]
        lam = 299.792458 / (self.live_freq() or self.freq_mhz)
        with self.lock:
            geom = self._geom_locked()
            us = central_map.smoothed(self.mhist, t, thrs)
            motions = self.mhist.at(t)
            sts = central_map.states(self.mhist, t, us, thrs)
        key = central_map.field_key(geom, lam)
        st = getattr(self, "_field_cache", None)
        if st is None or st["key"] != key:
            st = central_map.field_static(geom, lam)
            self._field_cache = st
        live = central_map.field_live(st, us)
        live.update({"t": int(t), "live": abs(now - t) < 3, "key": key, "thrs": thrs, "states": sts,
                     "us": [None if u is None else round(u, 3) for u in us], "motions": motions,
                     "from": geom.get("from"), "from_room": bool(geom.get("from_room")),
                     "names": [b["name"] for b in self.boards]})
        if with_static:
            live["static"] = st
        return live

    def timeline(self, hours=24.0, step=60, now=None):
        now = time.time() if now is None else now
        with self.lock:
            rows = self.mhist.timeline(now - hours * 3600, now, step)
        return {"now": now, "step": step, "names": [b["name"] for b in self.boards], "rows": rows}

    # ------------------------------------------------------------ placement
    def _geom_locked(self):
        return central_map.device_geometry(self.layout, [self.cell_of(b["name"]) for b in self.boards],
                                           self.cfg.get("room"))

    def placement(self, width_m=None):
        """Score the user's candidate board spots (central_map.placement)."""
        with self.lock:
            geom = self._geom_locked()
            room = json.loads(json.dumps(self.cfg.get("room") or {"items": []}))
            live = [{"rssi": (self.live[b["name"]].get("state") or {}).get("rssi_ema"),
                     "rate": (self.live[b["name"]].get("state") or {}).get("rate")} for b in self.boards]
        lam = 299.792458 / (self.live_freq() or self.freq_mhz)
        r = central_map.placement(geom, room, lam)
        r["measured_now"] = live
        return r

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

    def room(self):
        with self.lock:
            return json.loads(json.dumps(self.cfg.get("room") or {"items": []}))

    # ------------------------------------------------------------ walk test
    def walk_start(self, now=None):
        now = time.time() if now is None else now
        with self.lock:
            if self.walk and not self.walk.get("result") and not self.walk.get("cancelled") and now < self.walk["blocks"][-1]["t1"]:
                raise ValueError("a walk test is already running")
            self.walk = {"started": now, "blocks": walk_test.schedule(len(self.boards), now + WALK_READY_S),
                         "result": None, "cancelled": False, "file": None}
        return self.walk_status(now)

    def walk_cancel(self):
        with self.lock:
            if self.walk:
                self.walk["cancelled"] = True
        return self.walk_status()

    def walk_status(self, now=None, out_dir=None):
        """Where the test is now; scores and saves it once all seconds are in."""
        now = time.time() if now is None else now
        levels = self.learned_thresholds()        # takes the lock itself
        with self.lock:
            w = self.walk
            live = self.mhist.at(now)
            if not w:
                return {"state": "idle", "live": live, "names": [b["name"] for b in self.boards]}
            bl = w["blocks"]
            end = bl[-1]["t1"]
            cur = next((k for k, b in enumerate(bl) if b["t0"] <= now < b["t1"]), None)
            st = {"live": live, "names": [b["name"] for b in self.boards], "blocks": bl, "now": now,
                  "total_s": round(end - w["started"], 1), "elapsed_s": round(now - w["started"], 1)}
            if w["cancelled"]:
                st.update(state="cancelled")
                return st
            if now < bl[0]["t0"]:
                st.update(state="ready", left_s=round(bl[0]["t0"] - now, 1), next=bl[0])
                return st
            if cur is not None:
                b = bl[cur]
                st.update(state="running", block=cur, current=b, left_s=round(b["t1"] - now, 1),
                          next=bl[cur + 1] if cur + 1 < len(bl) else None)
                return st
            if now < end + 2.5:          # the last seconds still arriving from the boards
                st.update(state="scoring")
                return st
            if w["result"] is None:
                rows = {s: list(v) for s, v in self.mhist.sec.items() if bl[0]["t0"] - 1 <= s <= end + 1}
                res = walk_test.score(bl, rows, len(self.boards))
                res.update(started=w["started"], names=[b["name"] for b in self.boards],
                           learned_levels=levels)
                w["result"] = res
                d = out_dir or WALK_DIR
                try:
                    os.makedirs(d, exist_ok=True)
                    fn = os.path.join(d, "walk_%s.json" % time.strftime("%Y-%m-%d_%H%M%S", time.localtime(w["started"])))
                    with open(fn, "w", encoding="utf-8") as f:
                        json.dump({"blocks": bl, "rows": rows, "result": res}, f)
                    w["file"] = fn
                except OSError as e:
                    w["file"] = "not saved: %s" % e
            st.update(state="done", result=w["result"], file=w["file"])
            return st

    def set_room(self, room):
        r = validate_room(room)
        with self.lock:
            self.cfg["room"] = r
            self._save_cfg_locked()
        return r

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
                mot = [[round(t - now, 2), v] for t, v in self.mot[n] if now - t <= MOT_S]
                ok = self.live[n]["ok"]
                recent = [v for t, v in mot if t >= -2.0]
                out.append({"name": n, "url": b["url"], "ok": self.live[n]["ok"],
                            "err": self.live[n]["err"], "state": st,
                            "cell": self.cell_of(n), "quiet": quiet,
                            "ratio": None if ratio is None else round(ratio, 2),
                            "spark": spark, "map": self.maps.get(n),
                            "motion_hist": mot if ok else [],
                            "motion_now": (max(recent) if recent else None) if ok else None})
            g = self._geom_locked()
            return {"now": now, "boards": out, "layout": self.layout, "geom": g,
                    "layout_ok": self.layout_ok, "freq_mhz": self.live_freq() or self.freq_mhz,
                    "freq_from": "board" if self.live_freq() else "assumed (--freq-mhz)",
                    "measured": bool(self.maps), "demo": self.demo}


# ---------------------------------------------------------------- HTTP
PAGE = os.path.join(_HERE, "range_dashboard.html")
PAGE3D = os.path.join(_HERE, "field3d.html")
PAGECSI = os.path.join(_HERE, "csi3d.html")
PAGECENTRAL = os.path.join(_HERE, "central.html")
PAGEROOM = os.path.join(_HERE, "room_editor.html")
PAGEWALK = os.path.join(_HERE, "walk_test.html")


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
        elif p == "/api/amp3d":
            # pass-through to a board's lab_server (the page cannot fetch
            # another origin): ?board=<index>&since=<host time>
            q = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
            try:
                i = int(q.get("board", ["0"])[0])
                since = float(q.get("since", ["0"])[0])
                b = self.dash.boards[i]
            except (ValueError, IndexError):
                self._send(400, {"error": "board=<index>&since=<time>"})
                return
            try:
                self._send(200, self.dash.fetch(b["url"] + "/api/amp3d?since=%.3f" % (since if since == since else 0.0)))
            except Exception as e:
                self._send(502, {"error": str(e)[:200]})
        elif p in ("/api/cloud", "/api/timeline", "/api/field"):
            q = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")

            def num(k, d, lo, hi):
                try:
                    v = float(q.get(k, [d])[0])
                except (TypeError, ValueError):
                    return d
                return d if v != v else min(max(v, lo), hi)
            if p == "/api/timeline":
                self._send(200, self.dash.timeline(num("hours", 24.0, 0.1, 24.0),
                                                   int(num("step", 60, 1, 3600))))
                return
            thrs = []
            for x in (q.get("thr", [""])[0].split(",") if q.get("thr") else []):
                try:
                    v = float(x)
                    thrs.append(min(max(v, 1.0), 500.0) if v == v else 5.0)
                except ValueError:
                    thrs.append(5.0)
            t = num("t", None, 0, 1e11) if q.get("t") else None
            if p == "/api/field":
                self._send(200, self.dash.field(t, thrs or None, q.get("static", ["0"])[0] == "1"))
                return
            self._send(200, self.dash.cloud(t, thrs or None, num("w", 1.0, 0.1, 5.0)))
        elif p == "/api/placement":
            self._send(200, self.dash.placement())
        elif p == "/api/walktest":
            self._send(200, self.dash.walk_status())
        elif p == "/walk":
            with open(PAGEWALK, "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        elif p == "/api/learned":
            self._send(200, self.dash.learned())
        elif p == "/api/room":
            self._send(200, self.dash.room())
        elif p == "/room":
            with open(PAGEROOM, "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        elif p == "/api/spectrum":
            q = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
            try:
                b = self.dash.boards[int(q.get("board", ["0"])[0])]
            except (ValueError, IndexError):
                self._send(400, {"error": "board=<index>"})
                return
            try:
                self._send(200, self.dash.fetch(b["url"] + "/api/spectrum", timeout=4.0))
            except TypeError:
                self._send(200, self.dash.fetch(b["url"] + "/api/spectrum"))
            except Exception as e:
                self._send(502, {"error": str(e)[:200]})
        elif p == "/central":
            with open(PAGECENTRAL, "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        elif p == "/csi3d":
            with open(PAGECSI, "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        elif p == "/3d":
            with open(PAGE3D, "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        elif p == "/api/all":
            self._send(200, self.dash.view())
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._guard():
            return
        if self.path.split("?", 1)[0] in ("/api/multiref/train", "/api/multiref/reset"):
            q = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
            try:
                b = self.dash.boards[int(q.get("board", ["0"])[0])]
                n = int(self.headers.get("Content-Length") or 0)
                if n > 4096:
                    raise ValueError("body too large")
                body = json.loads(self.rfile.read(n) or b"{}")
                self._send(200, self.dash.fetch(b["url"] + self.path.split("?", 1)[0], method="POST", body=body))
            except (ValueError, IndexError) as e:
                self._send(400, {"error": str(e)})
            except Exception as e:
                self._send(502, {"error": "lab_server: %s" % str(e)[:200]})
            return
        if self.path.split("?", 1)[0] in ("/api/walktest/start", "/api/walktest/cancel"):
            try:
                self._send(200, self.dash.walk_start() if self.path.endswith("start") else self.dash.walk_cancel())
            except ValueError as e:
                self._send(409, {"error": str(e)})
            return
        if self.path.split("?", 1)[0] == "/api/room":
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n > 200000:
                    raise ValueError("body too large")
                self._send(200, self.dash.set_room(json.loads(self.rfile.read(n) or b"{}")))
            except ValueError as e:
                self._send(400, {"error": str(e)})
            except OSError as e:
                self._send(500, {"error": "cannot save: %s" % e})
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
    ap.add_argument("--record-dir", default="~/ESP32C5_CSI_logs_local/central",
                    help="per-second motion of every board, one JSONL per day ('' = off)")
    a = ap.parse_args(argv)
    dash = Dashboard(_pairs(a.board, "--board"), os.path.expanduser(a.config),
                     dict(_pairs(a.map, "--map")), a.freq_mhz,
                     rec_dir=os.path.expanduser(a.record_dir) if a.record_dir else None)
    threading.Thread(target=dash.poll_loop, daemon=True).start()
    threading.Thread(target=dash.learn_loop, daemon=True).start()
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
