#!/usr/bin/env python3
"""
range_map.py - a measured disturbance map from a count-lab walk test.

WHY THIS EXISTS
    One AP-to-C5 link has no "range circle" and does not tell where a
    person is. How much a moving person at a given spot changes the CSI
    depends on the room, the walls, the AP and board placement and the
    people around, so it has to be measured. This script reads a walk-test
    session recorded with lab_server.py and draws, on the room layout, how
    much the CSI moved while one person moved at each spot, against the
    stretches when that person was still.

    It is a disturbance map for ONE placement on ONE day. It is not a
    detection range, not an accuracy and not a position estimate.

WALK-TEST PROTOCOL (on the labelling page)
    Layout tab: make the grid cover this room and the neighbouring rooms
    (columns, rows, cell size), place the board and the AP, and add a seat
    at every spot to test (any seat can be a spot; name it e.g. "R2 door").
    Save the layout, then Start recording. Everyone else sits still.

      walker STILL : Walking = 0. Seat taps are ignored. These stretches are
                     the reference (what "nobody moving here" looks like).
      walker MOVING: Walking = 1 and tap ONLY the spot where the walker is
                     (one seat). Every spot: the same movement (for
                     example step in place and swing the arms) for 30-60 s.

    Alternate still and moving, and visit every spot 2-3 times in a
    different order. A moving stretch with 0 or 2+ seats tapped is not
    used (counted in the output). "Not sure" stretches are not used.

WHAT IT COMPUTES
    CSI from the AP only (CS11 flag from_ap), the most common csi_len.
    Each packet's amplitude is divided by its own mean (removes the AGC
    gain step); subcarriers below 5 % of the strongest mean are dropped
    (guard and null tones). Per 1 s window: the mean over subcarriers of
    the standard deviation over time of that normalised amplitude ("dist").
    A window is used only when it lies wholly inside one label stretch,
    TRIM_START s after the label change and TRIM_END s before the next.

    Per spot: number of windows and visits, median dist, median dist /
    median still dist, and the fraction of its windows above the 95th
    percentile of the still windows ("above_still"). Display bands (not a
    validated threshold): above_still >= 0.5 "clear", >= 0.2 "weak",
    below "not distinguishable today"; fewer than MIN_WIN windows or
    fewer than MIN_STILL still windows -> "not enough data"; a spot moved
    at in only one stretch -> "one visit only" (one visit cannot separate
    the spot from whatever else happened then). Consecutive labels with the
    same state (a seat tapped while everyone is still) are one stretch.

    When the layout has the AP, the first Fresnel zone of the direct
    AP-to-board path is drawn as a dashed ellipse (geometry only, a model:
    reflections make places off that line sensitive too, through walls
    included; the measured spots are what counts).

USAGE
    python3 tools/count_lab/range_map.py SESSION_DIR OUT.html [--json OUT.json]
        [--labels-from OTHER_SESSION --board-at COL,ROW]
    Two boards: each has its own lab_server.py (own --http-port, --root),
    labels are tapped on board 1's page only; board 2's map takes board 1's
    labels and layout with --labels-from and its own cell with --board-at.
    The labels' times must fall inside board 2's recording (same PC clock).
    Outputs are refused if they exist. Exit 0 ok, 2 when the session cannot
    be read or an output exists.

Python 3 + numpy + csi_record.py. Synthetic tests: test_count_lab.py,
class TestRangeMap.
"""

from __future__ import annotations

import argparse
import html
import json
import math
import os
import sys

import numpy as np

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import csi_record as cr  # noqa: E402

TOOL_VERSION = 1
WIN_S = 1.0          # window length
MIN_PKTS = 10        # packets needed in a window
TRIM_START = 3.0     # s dropped after every label change
TRIM_END = 1.0       # s dropped before the next label change
MIN_WIN = 10         # windows a spot needs for a verdict
MIN_STILL = 20       # still windows needed for any verdict
MIN_VISITS = 2       # separate moving stretches a spot needs for a verdict
BAND_CLEAR = 0.5
BAND_WEAK = 0.2


def _state(ev):
    """('still', None) | ('moving', seat_id) | ('bad_seats', None) | None"""
    if ev is None or ev.get("event", "set") != "set":
        return None
    w = ev.get("walking", 0)
    w = w if isinstance(w, (int, float)) and not isinstance(w, bool) else 0
    if w <= 0:
        return ("still", None)
    seats = ev.get("seats") or []
    if len(seats) != 1:
        return ("bad_seats", None)
    return ("moving", str(seats[0]))


def stretches(labels, t_end):
    """[(t_start, t_stop, state)] for every label stretch (state may be None)."""
    pts = []
    for ev in labels:
        e = ev.get("event", "set")
        if e in ("set", "stop"):
            pts.append((float(ev["t"]), _state(ev) if e == "set" else None))
    out = []
    for i, (t, st) in enumerate(pts):
        t2 = pts[i + 1][0] if i + 1 < len(pts) else t_end
        if t2 <= t:
            continue
        if out and out[-1][2] == st:     # e.g. a seat tapped while still:
            out[-1] = (out[-1][0], t2, st)   # same state, one stretch
        else:
            out.append((t, t2, st))
    return out


def window_dist(amps):
    """amps: (n_packets, n_sub) -> disturbance of one window, or None."""
    a = np.asarray(amps, dtype=np.float64)
    if a.shape[0] < MIN_PKTS or a.shape[1] == 0:
        return None
    m = a.mean(axis=1, keepdims=True)
    ok = m[:, 0] > 0
    a = a[ok] / m[ok]
    if a.shape[0] < MIN_PKTS:
        return None
    mean_k = a.mean(axis=0)
    keep = mean_k > 0.05 * mean_k.max()
    if not keep.any():
        return None
    return float(a[:, keep].std(axis=0).mean())


def analyse(session_dir, labels_from=None, board_at=None):
    """labels_from: take labels.jsonl and layout.json from this session
    instead (a second board recorded by its own lab_server.py at the same
    time; both use the lab PC clock). board_at: (col, row) of this board
    on that layout."""
    pk_t, pk_amp, lens = [], [], {}
    for host_t, kind, hdr, raw in cr.iter_records(session_dir):
        if kind != "CS11" or not hdr["from_ap"]:
            continue
        lens[hdr["csi_len"]] = lens.get(hdr["csi_len"], 0) + 1
        pk_t.append(host_t)
        pk_amp.append((hdr["csi_len"], cr.decode_amplitude(raw, hdr["first_word_invalid"])))
    if not pk_t:
        raise ValueError("no CS11 frames from the AP in this session")
    main_len = max(lens, key=lens.get)
    t = np.array([x for x, (ln, _) in zip(pk_t, pk_amp) if ln == main_len])
    A = np.array([a for (ln, a) in pk_amp if ln == main_len])
    meta = {}
    try:
        meta = cr.load_meta(session_dir)
    except (OSError, ValueError):
        pass
    stopped = meta.get("stopped")
    t_end = float(stopped) if isinstance(stopped, (int, float)) else float(t[-1])
    lab_dir = labels_from or session_dir
    labels = cr.load_labels(lab_dir)

    still, spots, timeline = [], {}, []
    skipped = {"bad_seats": 0, "unlabelled": 0}
    for (a, b, st) in stretches(labels, t_end):
        lo, hi = a + TRIM_START, b - TRIM_END
        # 1 ms slack: host times are floats
        n = int(math.floor((hi - lo) / WIN_S + 1e-3)) if hi > lo else 0
        for k in range(n):
            w0 = lo + k * WIN_S
            i0, i1 = np.searchsorted(t, [w0, w0 + WIN_S])
            d = window_dist(A[i0:i1])
            if d is None:
                continue
            kind = st[0] if st else "unlabelled"
            timeline.append((w0 + WIN_S / 2, d, kind))
            if kind == "still":
                still.append(d)
            elif kind == "moving":
                s = spots.setdefault(st[1], {"d": [], "visits": set()})
                s["d"].append(d)
                s["visits"].add(round(a, 3))
            else:
                skipped[kind if kind in skipped else "unlabelled"] += 1

    still_med = float(np.median(still)) if still else None
    still_p95 = float(np.percentile(still, 95)) if still else None
    res = {}
    for sid, s in spots.items():
        d = np.array(s["d"])
        r = {"windows": int(len(d)), "visits": len(s["visits"]),
             "median": float(np.median(d))}
        if still_med:
            r["ratio"] = r["median"] / still_med
            r["above_still"] = float((d > still_p95).mean())
        if len(still) < MIN_STILL or len(d) < MIN_WIN:
            r["verdict"] = "not enough data"
        elif r["visits"] < MIN_VISITS:
            r["verdict"] = "one visit only"
        elif r["above_still"] >= BAND_CLEAR:
            r["verdict"] = "clear"
        elif r["above_still"] >= BAND_WEAK:
            r["verdict"] = "weak"
        else:
            r["verdict"] = "not distinguishable today"
        res[sid] = r
    try:
        layout = cr.load_layout(lab_dir)
    except (OSError, ValueError):
        layout = cr.default_layout()
    if board_at is not None:
        layout = cr.validate_layout(dict(layout, board={"col": board_at[0],
                                                        "row": board_at[1]}))
    return {"tool": "range_map.py v%d" % TOOL_VERSION,
            "session": os.path.basename(os.path.normpath(session_dir)),
            "csi_len": int(main_len), "packets": int(len(t)),
            "still": {"windows": len(still), "median": still_med, "p95": still_p95},
            "labels_from": (os.path.basename(os.path.normpath(labels_from))
                            if labels_from else None),
            "spots": res, "skipped_windows": skipped,
            "layout": layout, "timeline": timeline}


def _channel(session_dir):
    for _t, kind, hdr, _p in cr.iter_records(session_dir):
        if kind == "CS11" and hdr["from_ap"]:
            return hdr["channel"]
    return None


def fresnel1(ap_xy, bd_xy, freq_mhz):
    """(cx, cy, a, b, angle_deg) of the first Fresnel zone ellipse."""
    lam = 299.792458 / freq_mhz          # metres
    (x1, y1), (x2, y2) = ap_xy, bd_xy
    d = math.hypot(x2 - x1, y2 - y1)
    a = (d + lam / 2) / 2
    b = math.sqrt(max(a * a - (d / 2) ** 2, 0.0))
    return ((x1 + x2) / 2, (y1 + y2) / 2, a, b,
            math.degrees(math.atan2(y2 - y1, x2 - x1)))


def chan_freq(ch):
    if ch is None:
        return None
    if 1 <= ch <= 13:
        return 2407 + 5 * ch
    if ch == 14:
        return 2484
    if 32 <= ch <= 177:
        return 5000 + 5 * ch
    return None


COLORS = {"clear": "#c0392b", "weak": "#e67e22", "one visit only": "#b7950b",
          "not distinguishable today": "#2e86c1", "not enough data": "#888"}


def render_html(r, channel):
    lay = r["layout"]
    cm, cols, rows = lay["cell_m"], lay["cols"], lay["rows"]
    S = max(24, min(64, int(720 / max(cols, rows))))   # px per cell
    W, H = cols * S, rows * S

    def xy(p):
        return ((p["col"] + 0.5) * S, (p["row"] + 0.5) * S)

    g = ['<svg viewBox="0 0 %d %d" width="100%%" style="max-width:%dpx" '
         'xmlns="http://www.w3.org/2000/svg" role="img">' % (W, H, W)]
    g.append('<rect width="%d" height="%d" fill="var(--grid-bg)"/>' % (W, H))
    for c in range(cols + 1):
        g.append('<line x1="%d" y1="0" x2="%d" y2="%d" class="gl"/>' % (c * S, c * S, H))
    for rr in range(rows + 1):
        g.append('<line x1="0" y1="%d" x2="%d" y2="%d" class="gl"/>' % (rr * S, W, rr * S))
    freq = chan_freq(channel)
    note_f = "No AP in the layout: no Fresnel model drawn"
    if lay.get("ap") and freq:
        ax, ay = xy(lay["ap"])
        bx, by = xy(lay["board"])
        cx, cy, a, b, ang = fresnel1((ax / S * cm, ay / S * cm),
                                     (bx / S * cm, by / S * cm), freq)
        k = S / cm
        g.append('<ellipse cx="%.1f" cy="%.1f" rx="%.1f" ry="%.1f" '
                 'transform="rotate(%.1f %.1f %.1f)" class="fz"/>'
                 % (cx * k, cy * k, a * k, max(b * k, 1), ang, cx * k, cy * k))
        g.append('<line x1="%.1f" y1="%.1f" x2="%.1f" y2="%.1f" class="los"/>'
                 % (ax, ay, bx, by))
        note_f = ("Dashed ellipse = first Fresnel zone of the direct AP-board "
                  "path at %d MHz (model, not measured; half-width %.2f m)" % (freq, b))
    for s in lay["seats"]:
        x, y = xy(s)
        sp = r["spots"].get(s["id"])
        col = COLORS[sp["verdict"]] if sp else "none"
        rad = S * 0.38
        g.append('<circle cx="%.1f" cy="%.1f" r="%.1f" fill="%s" class="%s"/>'
                 % (x, y, rad, col, "spot" if sp else "spot empty"))
        lab = s["id"] + ("\n%.0f%%" % (100 * sp.get("above_still", 0)) if sp else "")
        for i, ln in enumerate(lab.split("\n")):
            g.append('<text x="%.1f" y="%.1f" class="t%s">%s</text>'
                     % (x, y - 4 + i * 11 if sp else y + 3, "" if sp else " tm",
                        html.escape(ln)))
    for key, sym in (("board", "C5"), ("ap", "AP")):
        p = lay.get(key)
        if p:
            x, y = xy(p)
            g.append('<rect x="%.1f" y="%.1f" width="%d" height="%d" rx="4" class="dev"/>'
                     % (x - S * 0.4, y - S * 0.3, int(S * 0.8), int(S * 0.6)))
            g.append('<text x="%.1f" y="%.1f" class="td">%s</text>' % (x, y + 4, sym))
    g.append("</svg>")

    # timeline
    tl = r["timeline"]
    tsvg = ""
    if tl:
        t0, t1 = tl[0][0], tl[-1][0]
        dmax = max(d for _, d, _ in tl) or 1
        TW, TH = 900, 140
        pts, bars = [], []
        for t, d, kind in tl:
            x = (t - t0) / max(t1 - t0, 1) * TW
            y = TH - d / dmax * (TH - 10)
            pts.append("%.1f,%.1f" % (x, y))
            bars.append('<rect x="%.1f" y="%d" width="2" height="6" class="k-%s"/>'
                        % (x, TH, kind.replace("_", "-")))
        if r["still"]["p95"]:
            yp = TH - r["still"]["p95"] / dmax * (TH - 10)
            bars.append('<line x1="0" x2="%d" y1="%.1f" y2="%.1f" class="p95"/>' % (TW, yp, yp))
        tsvg = ('<svg viewBox="0 0 %d %d" width="100%%" xmlns="http://www.w3.org/2000/svg">'
                '<polyline points="%s" class="tl"/>%s</svg>'
                % (TW, TH + 8, " ".join(pts), "".join(bars)))

    names = {s["id"]: s.get("name", "") for s in lay["seats"]}
    rows_h = []
    for sid, sp in sorted(r["spots"].items(),
                          key=lambda kv: -kv[1].get("above_still", 0)):
        rows_h.append(
            "<tr><td>%s</td><td>%s</td><td>%d</td><td>%d</td><td>%.4f</td>"
            "<td>%s</td><td>%s</td><td><span class='dot' style='background:%s'></span>%s</td></tr>"
            % (html.escape(sid), html.escape(names.get(sid, "")), sp["visits"],
               sp["windows"], sp["median"],
               "%.2f" % sp["ratio"] if "ratio" in sp else "-",
               "%.0f %%" % (100 * sp["above_still"]) if "above_still" in sp else "-",
               COLORS[sp["verdict"]], sp["verdict"]))
    st = r["still"]
    return """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Disturbance map</title>
<style>
:root{--bg:#fff;--fg:#1d2330;--mut:#5d6675;--line:#d8dce3;--grid-bg:#f6f7f9;--dev:#1d2330}
@media (prefers-color-scheme:dark){:root{--bg:#12151b;--fg:#e6e9ef;--mut:#9aa3b2;--line:#2c323d;--grid-bg:#191d25;--dev:#e6e9ef}}
body{background:var(--bg);color:var(--fg);font:15px/1.45 system-ui,sans-serif;margin:0;padding:16px;max-width:980px}
h1{font-size:20px;margin:0 0 4px}.m{color:var(--mut);font-size:13px}
.gl{stroke:var(--line);stroke-width:1}.fz{fill:none;stroke:#8e44ad;stroke-dasharray:6 4;stroke-width:2}
.los{stroke:#8e44ad;stroke-width:1;opacity:.5}.spot{stroke:var(--fg);stroke-width:1;opacity:.9}
.spot.empty{stroke:var(--mut);stroke-dasharray:3 3}
text{font-size:10px;text-anchor:middle;fill:#fff;font-weight:600}.tm{fill:var(--mut)}
.dev{fill:var(--dev)}.td{fill:var(--bg);font-size:11px;font-weight:700}
table{border-collapse:collapse;width:100%%;font-size:13px;margin-top:8px}td,th{border-bottom:1px solid var(--line);padding:4px 6px;text-align:left}
.dot{display:inline-block;width:10px;height:10px;border-radius:50%%;margin-right:6px;vertical-align:middle}
.tl{fill:none;stroke:var(--fg);stroke-width:1}.p95{stroke:#c0392b;stroke-dasharray:4 3}
.k-still{fill:#2e86c1}.k-moving{fill:#c0392b}.k-bad-seats,.k-unlabelled{fill:#888}
.wrap{overflow-x:auto}
</style></head><body>
<h1>Disturbance map</h1>
<p class="m">%s · session %s%s · %d packets of %d B from the AP · channel %s</p>
<p class="m"><b>What this is:</b> how much the CSI moved while one person moved at each spot, against the stretches when they were still. One placement, one day. Not a detection range, not an accuracy, not a position.</p>
<div class="wrap">%s</div>
<p class="m">Colour = share of the spot's 1 s windows above the 95th percentile of the still windows
(<span class="dot" style="background:%s"></span>clear &ge; %d %%, <span class="dot" style="background:%s"></span>weak &ge; %d %%,
<span class="dot" style="background:%s"></span>not distinguishable today, <span class="dot" style="background:%s"></span>one visit only, <span class="dot" style="background:%s"></span>not enough data; display bands, not a validated threshold; a verdict needs 2+ visits). Dashed outline = spot not tested. %s.</p>
<h2 style="font-size:16px">Spots</h2>
<table><tr><th>spot</th><th>name</th><th>visits</th><th>1 s windows</th><th>median dist</th><th>&times; still</th><th>above still p95</th><th>verdict</th></tr>%s</table>
<p class="m">Still reference: %d windows, median %s, 95th percentile %s. Windows not used: %d with 0 or 2+ seats tapped while walking, %d unlabelled.</p>
<h2 style="font-size:16px">Timeline</h2>
<p class="m">Disturbance per 1 s window (line); strip: blue still, red moving, grey not used; dashed red = still p95.</p>
<div class="wrap">%s</div>
</body></html>""" % (
        r["tool"], html.escape(r["session"]),
        (" · labels from %s" % html.escape(r["labels_from"])) if r.get("labels_from") else "",
        r["packets"], r["csi_len"],
        channel if channel is not None else "?", "".join(g),
        COLORS["clear"], int(BAND_CLEAR * 100), COLORS["weak"], int(BAND_WEAK * 100),
        COLORS["not distinguishable today"], COLORS["one visit only"],
        COLORS["not enough data"], note_f,
        "".join(rows_h) or "<tr><td colspan=8>no spot had a moving stretch</td></tr>",
        st["windows"], "%.4f" % st["median"] if st["median"] else "-",
        "%.4f" % st["p95"] if st["p95"] else "-",
        r["skipped_windows"]["bad_seats"], r["skipped_windows"]["unlabelled"], tsvg)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Measured disturbance map from a "
                                             "count-lab walk-test session.")
    ap.add_argument("session")
    ap.add_argument("out_html")
    ap.add_argument("--json")
    ap.add_argument("--labels-from", metavar="SESSION_DIR",
                    help="use this session's labels and layout (a second "
                         "board recorded at the same time by its own lab_server)")
    ap.add_argument("--board-at", metavar="COL,ROW",
                    help="this board's cell on the layout (with --labels-from)")
    a = ap.parse_args(argv)
    board_at = None
    if a.board_at:
        try:
            board_at = tuple(int(x) for x in a.board_at.split(","))
            assert len(board_at) == 2
        except (ValueError, AssertionError):
            print("range_map: --board-at needs COL,ROW", file=sys.stderr)
            return 2
    if a.labels_from and not os.path.isfile(os.path.join(a.labels_from, "labels.jsonl")):
        print("range_map: no labels.jsonl in %s" % a.labels_from, file=sys.stderr)
        return 2
    if not os.path.isfile(os.path.join(a.session, "csi.bin")):
        print("range_map: no csi.bin in %s" % a.session, file=sys.stderr)
        return 2
    for p in (a.out_html, a.json):
        if p and os.path.exists(p):
            print("range_map: %s exists; nothing written" % p, file=sys.stderr)
            return 2
    try:
        r = analyse(a.session, a.labels_from, board_at)
    except ValueError as e:
        print("range_map: %s" % e, file=sys.stderr)
        return 2
    ch = _channel(a.session)
    with open(a.out_html, "x", encoding="utf-8") as f:
        f.write(render_html(r, ch))
    if a.json:
        out = dict(r, channel=ch)
        out.pop("timeline")
        with open(a.json, "x", encoding="utf-8") as f:
            json.dump(out, f, indent=1)
    print("range_map: still %d windows; %s -> %s" % (
        r["still"]["windows"],
        ", ".join("%s %s" % (k, v["verdict"]) for k, v in sorted(r["spots"].items()))
        or "no spots", a.out_html))
    return 0


if __name__ == "__main__":
    sys.exit(main())
