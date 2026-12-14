#!/usr/bin/env python3
"""
central_map.py - the central system's data and map (2026-12-07): every
board's motion score per second (24 h in memory, a JSONL file per day on
disk) and the 3D "motion cloud" computed from it for any second, live or
past. Used by range_dashboard.py (/api/cloud, /api/timeline, /central).

THE MODEL (an estimate; no person position is measured)
    One router and N boards = N links. For each floor cell (person's centre
    at PERSON_H), link i's sensitivity s_i = exp(-excess path / width), the
    excess path = |AP-p| + |p-board| - |AP-board| (0 on the straight line).
    Link activation u_i on a log scale: half the sensitivity threshold -> 0,
    the threshold -> 0.5, twice it -> 1. Fit of the cell = product over
    links of (u_i s_i + (1 - u_i)(1 - s_i)): high where the active links
    are sensitive and the quiet ones are not. Shown = max(u) * fit / max fit.
    With two links sharing one AP it can only say near link 1, near link 2,
    both (where they meet, at the AP) or neither. Not validated.

STABLE VIEW: the cloud uses each board's activation held over the last
SMOOTH_S (6) seconds with a fast rise and slow fall (half-life HALF_S 1.5 s), the best-fit peak appears at A >= 0.5 and stays until A
< 0.35 (or 5 s without a >= 0.5), and each board has a state: moving,
still (present without motion; posture is NOT measured), empty.

SIGNAL FIELD (D-193, field_static / field_live, /api/field): a second,
physically motivated model in 3D, after RuView's Gaussian-splat signal
field (github.com/ruvnet/RuView, MIT; only the idea, no code). See
field_static's docstring. Like the cloud it is NOT validated: no position
has been labelled; the walk test (D-191) is the way to score both models.

No ESP-IDF, plain Python, host-tested
(test_count_lab.py, classes TestCentralMap, TestSignalField).
"""
from __future__ import annotations

import collections
import datetime as dt
import json
import math
import os

AP_H = 2.4          # assumed AP height (m)
BOARD_H = 0.8       # assumed board height (m)
PERSON_H = 1.0      # assumed height of a person's centre (m)
GRID_M = 0.25       # cloud cell size (m)
KEEP_S = 24 * 3600  # history kept in memory
SMOOTH_S = 6        # cloud: look-back window (s)
HALF_S = 1.5        # fast rise, slow fall: a second's activation counts x 2^(-age/HALF_S)
PEAK_ON, PEAK_OFF, PEAK_HOLD_S = 0.5, 0.35, 5   # peak hysteresis


def activation(m, thr):
    """Motion score m (sigma) -> 0..1 on a log scale around thr."""
    if m is None or m <= 0 or not thr or thr <= 0:
        return 0.0
    return max(0.0, min(1.0, math.log(m / (thr / 2.0)) / math.log(4.0)))


def geometry(layout, board_cells):
    """Layout + board cells -> {"W", "D", "ap": (x, y, z) | None,
    "boards": [(x, y, z) | None]} in metres."""
    cm = float(layout["cell_m"])

    def pos(c, h):
        return ((c["col"] + 0.5) * cm, h, (c["row"] + 0.5) * cm)

    ap = layout.get("ap")
    return {"W": layout["cols"] * cm, "D": layout["rows"] * cm,
            "ap": pos(ap, AP_H) if ap else None,
            "boards": [pos(c, BOARD_H) if c else None for c in board_cells]}


def device_geometry(layout, board_cells, room=None):
    """geometry() with the user's room-editor values where they exist: room
    size (W, D), device positions (x, z, height y) and angles (yaw, degrees,
    0 = +x, clockwise seen from above). Without them it returns exactly
    geometry()'s values. Adds "yaw" ({"ap", "boards"}), "from" ({"ap", "boards"}:
    "room" = entered by the user, "cell" = floor-plan cell + assumed height,
    None = not placed) and "from_room" (anything entered)."""
    g = geometry(layout, board_cells)
    room = room or {}
    dv = room.get("devices") or {}
    sz = room.get("size")
    if sz:
        g["W"], g["D"] = float(sz["W"]), float(sz["D"])
    ap = dv.get("ap")
    fr = {"ap": "room" if ap else ("cell" if g["ap"] else None), "boards": []}
    yaw = {"ap": float(ap["yaw"]) if ap else None, "boards": []}
    if ap:
        g["ap"] = (float(ap["x"]), float(ap["y"]), float(ap["z"]))
    bl = dv.get("boards") or []
    for i in range(len(g["boards"])):
        d = bl[i] if i < len(bl) else None
        if d:
            g["boards"][i] = (float(d["x"]), float(d["y"]), float(d["z"]))
        fr["boards"].append("room" if d else ("cell" if g["boards"][i] else None))
        yaw["boards"].append(float(d["yaw"]) if d else None)
    g["from"], g["yaw"] = fr, yaw
    g["from_room"] = bool(sz or ap or any(bl))
    return g


# ---------------------------------------------------------------- placement
SEAT_H = 0.9         # assumed height of a seated person's torso centre (m)
WALK_STEP = 0.5      # walkway sample spacing (m)
WIDE_M = 1.0         # the cloud's default zone width: excess path <= 1 m


def _inside(it, x, z, pad=0.0):
    a = -math.radians(it["rot"])
    dx, dz = x - it["x"], z - it["z"]
    u = dx * math.cos(a) - dz * math.sin(a)
    v = dx * math.sin(a) + dz * math.cos(a)
    return abs(u) <= it["w"] / 2 + pad and abs(v) <= it["d"] / 2 + pad


def placement_targets(room, W, D):
    """Where people are assumed to be: the centres of drawn chairs and sofas
    (seated, SEAT_H) and a WALK_STEP grid of free floor (standing, PERSON_H)."""
    items = room.get("items") or []
    seats = [(it["x"], SEAT_H, it["z"]) for it in items if it["type"] in ("chair", "sofa")]
    walk = []
    n_x, n_z = int(W / WALK_STEP), int(D / WALK_STEP)
    for i in range(n_x):
        for j in range(n_z):
            x, z = (i + 0.5) * W / n_x, (j + 0.5) * D / n_z
            if not any(_inside(it, x, z, 0.15) for it in items if it["type"] not in ("door", "window")):
                walk.append((x, PERSON_H, z))
    return seats, walk


def _cover(a, b, pts, limit):
    """Boolean per point: the excess path of AP a -> point -> board b <= limit."""
    if not pts or a is None or b is None:
        return [False] * len(pts)
    ab = math.dist(a, b)
    return [math.dist(a, p) + math.dist(p, b) - ab <= limit for p in pts]


def _shares(geom, seats, walk, limit):
    links = [(geom["ap"], b) for b in geom["boards"]]
    cs = [_cover(a, b, seats, limit) for a, b in links]
    cw = [_cover(a, b, walk, limit) for a, b in links]

    def sh(cov, n):
        if not n:
            return None
        anyc = sum(1 for k in range(n) if any(c[k] for c in cov))
        both = sum(1 for k in range(n) if sum(1 for c in cov if c[k]) >= 2)
        return {"covered": round(anyc / n, 3), "overlap": round(both / n, 3),
                "per_board": [round(sum(c) / n, 3) for c in cov]}
    return {"seats": sh(cs, len(seats)), "walk": sh(cw, len(walk))}


def placement(geom, room, lam):
    """Score the user's candidate board spots against the current placement.
    Coverage = share of drawn seats / free floor whose excess path over a
    link is within (strict) the first Fresnel zone, lam / 2, or (wide) WIDE_M,
    the cloud's default width. A MODEL: it ignores walls, furniture and the
    antenna pattern (orientation is stored, not scored); not validated."""
    need = []
    if not room.get("size"):
        need.append("the real room size (room editor: Room size)")
    if not (room.get("devices") or {}).get("ap"):
        need.append("the router's position and height (room editor: place the AP)")
    if not room.get("candidates"):
        need.append("at least one candidate spot where a board could go (near a socket)")
    if need:
        return {"error": "not enough input", "need": need}
    seats, walk = placement_targets(room, geom["W"], geom["D"])
    limits = {"strict": lam / 2.0, "wide": WIDE_M}
    cur = {k: _shares(geom, seats, walk, v) for k, v in limits.items()}
    rows = []
    for c in room["candidates"]:
        for i in range(len(geom["boards"])):
            g = dict(geom)
            g["boards"] = list(geom["boards"])
            g["boards"][i] = (c["x"], c["y"], c["z"])
            sc = {k: _shares(g, seats, walk, v) for k, v in limits.items()}
            rows.append({"label": c.get("label") or "", "x": c["x"], "y": c["y"], "z": c["z"],
                         "for_board": i + 1, **sc})

    def key(r, k):
        s, w = r[k]["seats"], r[k]["walk"]
        return ((s["covered"] if s else 0.0), (w["covered"] if w else 0.0), -((s or w or {}).get("overlap") or 0.0))
    best = {k: max(rows, key=lambda r: key(r, k)) for k in limits}
    return {"targets": {"seats": len(seats), "walk": len(walk)}, "limits_m": {k: round(v, 3) for k, v in limits.items()},
            "current": cur, "candidates": rows,
            "best": {k: {"label": v["label"], "for_board": v["for_board"], "x": v["x"], "z": v["z"]} for k, v in best.items()},
            # the two zone widths pick a different SPOT (which board to move there may differ either way)
            "ranking_flips": (best["strict"]["x"], best["strict"]["z"]) != (best["wide"]["x"], best["wide"]["z"]),
            "note": "model estimate: Fresnel geometry only (no walls, furniture or antenna pattern; orientation not scored); "
                    "seats = drawn chairs/sofas, walk = free floor every 0.5 m. Moving a board voids its calibration, "
                    "learned sensitivity and second-detector references: recalibrate with the room empty afterwards."}


def cloud_grid(geom, motions, thrs, width=1.0, grid=GRID_M):
    """-> {"nx", "nz", "cell", "W", "D", "vals": [0..100 per cell, x-major],
    "act": [u per board], "A": max u, "peak": [x, z] | None}."""
    W, D = geom["W"], geom["D"]
    nx, nz = max(1, round(W / grid)), max(1, round(D / grid))
    act = [activation(m, thrs[i] if i < len(thrs) else 5.0) for i, m in enumerate(motions)]
    links = [(geom["ap"], b, act[i]) for i, b in enumerate(geom["boards"])
             if b is not None and geom["ap"] is not None and i < len(act)]
    A = max((u for _, _, u in links), default=0.0)
    out = {"nx": nx, "nz": nz, "cell": min(W / nx, D / nz), "W": W, "D": D,
           "vals": [], "act": [round(u, 3) for u in act], "A": round(A, 3), "peak": None}
    if not links or A <= 0.0:
        out["vals"] = [0] * (nx * nz)
        return out
    width = max(0.05, float(width))
    fits, best, mx = [], None, 0.0
    for ix in range(nx):
        for iz in range(nz):
            p = ((ix + 0.5) * W / nx, PERSON_H, (iz + 0.5) * D / nz)
            f = 1.0
            for a, b, u in links:
                ex = math.dist(a, p) + math.dist(p, b) - math.dist(a, b)
                s = math.exp(-ex / width)
                f *= u * s + (1.0 - u) * (1.0 - s)
            fits.append(f)
            if f > mx:
                mx, best = f, [round(p[0], 3), round(p[2], 3)]
    out["vals"] = [int(round(100 * A * f / mx)) if mx > 0 else 0 for f in fits]
    out["peak"] = best if A > 0.5 else None
    return out


def smoothed(hist, t, thrs, span=SMOOTH_S, half=HALF_S):
    """Per board: fast rise, slow fall (peak hold with decay): the largest
    of activation(second) x 2^(-age/half) over (t - span, t]. A new movement
    shows in the same second; it fades with a half-life of `half` seconds
    instead of flickering. -> [u or None] (None = no line in the window)"""
    out = []
    for i in range(hist.n):
        best, seen = 0.0, False
        for age in range(span):
            row = hist.sec.get(int(t) - age)
            v = row[i] if row else None
            if v is not None:
                seen = True
                best = max(best, activation(v, thrs[i] if i < len(thrs) else 5.0) * 2.0 ** (-age / half))
        out.append(best if seen else None)
    return out


def states(hist, t, us, thrs):
    """Per board: "moving" (smoothed activation >= 0.5), "still" (the board
    said present in the last 3 s but is not moving), "empty", or None (no
    lines). Still = the firmware's static branch or its hold; posture is not
    measured."""
    out = []
    for i, u in enumerate(us):
        if u is None:
            out.append(None)
            continue
        pres = any((hist.pres.get(int(t) - a) or [None] * hist.n)[i] for a in range(3))
        out.append("moving" if u >= 0.5 else "still" if pres else "empty")
    return out


def stable_cloud(hist, geom, t, thrs, width=1.0):
    """cloud_grid from the smoothed activations, plus a peak with
    hysteresis (on at A >= PEAK_ON, kept while A >= PEAK_OFF if it was on
    within PEAK_HOLD_S) and the per-board states."""
    us = smoothed(hist, t, thrs)
    # cloud_grid takes motion scores: invert the activation at each board's threshold
    ms = [None if u is None else (thrs[i] / 2.0) * 4.0 ** u if u > 0 else 0.0
          for i, u in enumerate(us)]
    c = cloud_grid(geom, ms, thrs, width)
    A = c["A"]
    was_on = any(max((x or 0) for x in smoothed(hist, t - k, thrs)) >= PEAK_ON
                 for k in range(1, PEAK_HOLD_S + 1)) if A >= PEAK_OFF else False
    if not (A >= PEAK_ON or (A >= PEAK_OFF and was_on)):
        c["peak"] = None
    elif c["peak"] is None and c["vals"]:
        k = max(range(len(c["vals"])), key=c["vals"].__getitem__)
        ix, iz = divmod(k, c["nz"])
        c["peak"] = [round((ix + 0.5) * c["W"] / c["nx"], 3), round((iz + 0.5) * c["D"] / c["nz"], 3)]
    c["states"] = states(hist, t, us, thrs)
    c["smoothed"] = [None if u is None else round(u, 3) for u in us]
    return c


# ---------------------------------------------------------------- signal field (D-193)
# Every constant below is ASSUMED (not measured in this room) and is a parameter.
FIELD_GRID = 0.25                 # floor cell (m)
FIELD_YS = (0.15, 0.45, 0.75, 1.05, 1.35, 1.65, 1.95)   # heights of the 3D volume (m)
BODY_YS = (0.3, 0.75, 1.05, 1.35, 1.65)   # assumed heights sampled on a standing person (m)
RCS_M2 = 0.5                      # assumed radar cross-section of a person at 2.4 GHz (m^2)
R0 = 0.15                         # assumed: smallest reflected/direct amplitude ratio a board notices
FALSE_RATE = 0.02                 # assumed: chance that a link fires with nobody near it
MIN_D = 0.15                      # distances below this are clamped (near-field; no 1/0)
MOVING_U = 0.5                    # activation that counts as "this link sees movement"


def link_sensitivity(a, b, p, lam, rcs=RCS_M2, r0=R0):
    """Chance (0..1) that a moving person at p changes link a->b enough to
    be seen. Two physical effects, both standard:
      reflection: the bistatic radar equation gives the reflected-to-direct
        amplitude ratio  r = sqrt(rcs / 4 pi) * L / (d1 * d2)  (L = |ab|,
        d1 = |ap|, d2 = |pb|): high near either end, low far away;
      blocking/diffraction: a body inside the first Fresnel zones changes
        the direct path itself; weight exp(-excess / lam), excess =
        d1 + d2 - L (the first zone ends at lam / 2).
    seen = 1 - exp(-((r + blocking) / r0)^2). Walls, furniture and the
    antenna patterns are ignored. -> float in [0, 1]."""
    L = math.dist(a, b)
    if not (L > MIN_D) or not (lam > 0) or not (r0 > 0):
        return 0.0
    d1, d2 = max(math.dist(a, p), MIN_D), max(math.dist(p, b), MIN_D)
    refl = math.sqrt(max(rcs, 0.0) / (4.0 * math.pi)) * L / (d1 * d2)
    block = math.exp(-max(0.0, d1 + d2 - L) / lam)
    x = (refl + block) / r0
    return 0.0 if x != x else 1.0 - math.exp(-min(x * x, 50.0))


def field_key(geom, lam, rcs=RCS_M2, r0=R0):
    """Changes whenever anything field_static depends on changes."""
    r = lambda v: None if v is None else [round(float(c), 3) for c in v]  # noqa: E731
    return json.dumps([round(geom["W"], 3), round(geom["D"], 3), r(geom["ap"]),
                       [r(b) for b in geom["boards"]], round(lam, 5), rcs, r0])


def field_static(geom, lam, rcs=RCS_M2, r0=R0, grid=FIELD_GRID):
    """What each link can sense, independent of live data.
    -> {"key", "W", "D", "nx", "nz", "ys", "lam", "rcs", "r0",
        "links": [{"board": i, "vol": [0..100 per (ix, iz, iy), x-major,
                   then z, then height], "col": [0..1 per floor cell: the
                   highest over BODY_YS]} | None per board]}
    A board (or the AP) without a position gives None."""
    W, D = float(geom["W"]), float(geom["D"])
    nx, nz = max(1, round(W / grid)), max(1, round(D / grid))
    out = {"key": field_key(geom, lam, rcs, r0), "W": W, "D": D, "nx": nx, "nz": nz,
           "ys": list(FIELD_YS), "lam": lam, "rcs": rcs, "r0": r0, "links": []}
    a = geom.get("ap")
    for i, b in enumerate(geom.get("boards") or []):
        if a is None or b is None or not (math.dist(a, b) > MIN_D):
            out["links"].append(None)
            continue
        vol, col = [], []
        for ix in range(nx):
            x = (ix + 0.5) * W / nx
            for iz in range(nz):
                z = (iz + 0.5) * D / nz
                vol.extend(int(round(100 * link_sensitivity(a, b, (x, y, z), lam, rcs, r0))) for y in FIELD_YS)
                col.append(round(max(link_sensitivity(a, b, (x, y, z), lam, rcs, r0) for y in BODY_YS), 4))
        out["links"].append({"board": i, "vol": vol, "col": col})
    return out


def field_live(static, us, eps=FALSE_RATE):
    """Where one moving person could be, given each link's activation u
    (0..1, None = no live data): per floor cell
        fit = prod_i [u_i q_i + (1 - u_i)(1 - q_i)],  q_i = eps + (1 - eps) col_i
    shown as 0..100 of the best cell. Links without data or position are
    left out. mode: "no live data" | "no movement" | "one link" (near that
    link) | "several links" (more than one link busy: one person near the AP
    where the links meet, or several people, or a busy room; the position is
    NOT resolvable). area_m2 / area_share: floor where fit >= half the best
    (the honest size of "where"). -> dict, every number finite."""
    links = [(L, us[L["board"]]) for L in static["links"]
             if L is not None and L["board"] < len(us) and us[L["board"]] is not None]
    n = static["nx"] * static["nz"]
    out = {"post": [0] * n, "mode": "no live data", "busy": [], "area_m2": None,
           "area_share": None, "peak": None}
    if not links:
        return out
    busy = [L["board"] for L, u in links if u >= MOVING_U]
    out["busy"] = busy
    if not busy:
        out["mode"] = "no movement"
        return out
    out["mode"] = "one link" if len(busy) == 1 else "several links"
    fit = []
    for k in range(n):
        f = 1.0
        for L, u in links:
            q = eps + (1.0 - eps) * L["col"][k]
            f *= u * q + (1.0 - u) * (1.0 - q)
        fit.append(f)
    mx = max(fit)
    if not (mx > 0):
        return out
    out["post"] = [int(round(100 * f / mx)) for f in fit]
    cell = (static["W"] / static["nx"]) * (static["D"] / static["nz"])
    hi = sum(1 for f in fit if f >= 0.5 * mx)
    out["area_m2"] = round(hi * cell, 2)
    out["area_share"] = round(hi / n, 3)
    k = max(range(n), key=fit.__getitem__)
    ix, iz = divmod(k, static["nz"])
    out["peak"] = [round((ix + 0.5) * static["W"] / static["nx"], 3),
                   round((iz + 0.5) * static["D"] / static["nz"], 3)]
    return out


class MotionHistory:
    """Per second, per board: the highest motion score of that second.
    Thread safety is the caller's (range_dashboard holds its lock)."""

    def __init__(self, n_boards, rec_dir=None, keep_s=KEEP_S):
        self.n = n_boards
        self.keep_s = keep_s
        self.sec = collections.OrderedDict()     # int second -> [max or None per board]
        self.pres = {}                           # int second -> [present any, per board]
        self.rec_dir = rec_dir
        self.written = 0                         # newest second on disk
        if rec_dir:
            os.makedirs(rec_dir, exist_ok=True)

    def add(self, i, t, v, present=None):
        s = int(t)
        if present is not None:
            pr = self.pres.setdefault(s, [None] * self.n)
            pr[i] = bool(pr[i]) or bool(present)
        row = self.sec.get(s)
        if row is None:
            if self.sec and s < next(reversed(self.sec)):
                # an older second arriving late: insert keeping order
                self.sec[s] = [None] * self.n
                self.sec = collections.OrderedDict(sorted(self.sec.items()))
            else:
                self.sec[s] = [None] * self.n
            row = self.sec[s]
        if row[i] is None or v > row[i]:
            row[i] = float(v)

    def prune(self, now):
        while self.sec and next(iter(self.sec)) < now - self.keep_s:
            s, _ = self.sec.popitem(last=False)
            self.pres.pop(s, None)

    def at(self, t, span=2):
        """Max per board over the seconds (t - span, t]; None = no line."""
        out = [None] * self.n
        for s in range(int(t) - span + 1, int(t) + 1):
            row = self.sec.get(s)
            if not row:
                continue
            for i, v in enumerate(row):
                if v is not None and (out[i] is None or v > out[i]):
                    out[i] = v
        return out

    def timeline(self, t0, t1, step=60):
        """[[start, [max per board or None]], ...] for each step in [t0, t1)."""
        bins = collections.OrderedDict()
        for s in range(int(t0) - int(t0) % step, int(t1), step):
            bins[s] = [None] * self.n
        for s, row in self.sec.items():
            if s < t0 or s >= t1:
                continue
            b = bins.get(s - s % step)
            if b is None:
                continue
            for i, v in enumerate(row):
                if v is not None and (b[i] is None or v > b[i]):
                    b[i] = v
        return [[k, [None if v is None else round(v, 1) for v in vals]] for k, vals in bins.items()]

    # ------------------------------------------------------------ disk
    def _path(self, s):
        return os.path.join(self.rec_dir, "motion_%s.jsonl"
                            % dt.datetime.fromtimestamp(s).strftime("%Y-%m-%d"))

    def flush(self, now, names, settle_s=3):
        """Append every complete second (older than settle_s) not yet written."""
        if not self.rec_dir:
            return 0
        lines = {}
        for s, row in self.sec.items():
            if s <= self.written or s > now - settle_s:
                continue
            lines.setdefault(self._path(s), []).append(
                json.dumps({"t": s, "m": [None if v is None else round(v, 2) for v in row],
                            "p": [None if v is None else int(v) for v in self.pres.get(s, [None] * self.n)]}))
            self.written = s
        for p, ls in lines.items():
            new = not os.path.exists(p)
            with open(p, "a", encoding="utf-8") as f:
                if new:
                    f.write(json.dumps({"meta": {"boards": names, "unit": "max motion_sd per second"}}) + "\n")
                f.write("\n".join(ls) + "\n")
        return sum(len(x) for x in lines.values())

    def load(self, now):
        """Read the last keep_s back from the day files (after a restart)."""
        if not self.rec_dir:
            return 0
        n = 0
        for d in (1, 0):
            p = self._path(now - d * 86400)
            if not os.path.exists(p):
                continue
            with open(p, encoding="utf-8") as f:
                for line in f:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if "t" not in r or r["t"] < now - self.keep_s:
                        continue
                    ps = r.get("p") or [None] * self.n
                    for i, v in enumerate((r.get("m") or [])[:self.n]):
                        if isinstance(v, (int, float)):
                            self.add(i, r["t"], v, ps[i] if i < len(ps) else None)
                    self.written = max(self.written, int(r["t"]))
                    n += 1
        return n
