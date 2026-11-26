#!/usr/bin/env python3
"""
js11_to_log.py - turn a count-lab session folder into a log that
tools/session_score.py can score.

WHY THIS EXISTS
    session_score.py reads serial text logs ("%7.2f <line>" plus "# SEGMENT"
    markers, the session_runner.py grammar). Step 11 also sends its detect
    line to the lab PC as the 1 Hz JS11 datagram, and lab_server.py stores
    it in csi.bin next to the labels tapped on the labelling page. This
    script writes those JS11 lines as "%7.2f JSON {...}" rows and turns the
    labels into SEGMENT markers, so a labelled session is scored without
    opening the board's serial port (opening a USB-Serial-JTAG port on
    Linux resets the C5, docs/TESTING.md G23). Route (b) of T0-2 in the
    2026-11-19 hardware plan (outside the repo).

USAGE
    python3 tools/count_lab/js11_to_log.py SESSION_DIR OUT_LOG
    python3 tools/session_score.py OUT_LOG [--grace 30] [--after-calibration]

    OUT_LOG is refused if it exists (nothing is overwritten).
    Exit code 0 on success; 2 when the session cannot be read or OUT_LOG
    exists.

WHAT IT WRITES
    "# RUN tool js11_to_log.py", "# RUN source <folder name>" and comment
    lines with the counts below, then, in host-time order:
      - one "%7.2f JSON {...}" row per JS11 datagram. The first column is
        seconds since the session's "started" time (meta.json; the first
        record's time if that is missing). It is the LAB PC's receive time,
        the same clock as the labels; the board's t_ms stays inside the
        JSON;
      - "# SEGMENT <t> start|end <idx> <kind> count=<n> walking=<w>"
        around every stretch with one (count, walking) label.

    Label -> segment kind (session_score.py kinds):
        count 0                     -> empty
        count >= 1, walking >= 1    -> walk
        count >= 1, walking 0       -> still
        no label, "Not sure", or a null count -> no segment (not scored;
                                       count_train.py skips them too)
    A new "set" with the same count and walking (e.g. only the seats
    changed) continues the segment. The count wins over walking (the
    labelling page's rule), so count 0 is empty whatever walking says.
    The last segment ends at meta.json "stopped", or at the last record.

    An overnight empty run: tap 0 on the labelling page when the room is
    left and Stop when it is entered again; that stretch becomes one empty
    segment (the TESTING §4 1d mark). Nothing here checks that the room
    was really empty.

    Repeated JS11 datagrams: the board sends its LATEST JSON line once a
    second (step11 csi_stream.c, "detector state, 1 Hz") and keeps
    re-sending it when no new line is made (for example while CSI has
    stopped). A datagram identical to the previous one is dropped and
    counted in the header, so a stalled detector is not scored as fresh
    rows. A board t_ms that goes backwards is counted as a possible
    restart (JS11 carries no boot lines, so session_score.py cannot see
    restarts in this log).

LIMITS
    JS11 rows come at about 1 Hz (the board's JSON period is 500 ms, so
    about every other line reaches the PC), against 0.513 s on serial: one
    detect row is the smallest nonzero rate the scorer can report
    (docs/TESTING.md section 4 scoring notes). Labels carry the PC's
    receive time, so a tap that reaches the server late shifts a segment
    boundary; use session_score.py --grace to leave the start of every
    segment out (30 s at 50 Hz in TESTING §4 Phase 5).

Python 3, stdlib + csi_record.py (numpy, as the rest of count_lab).
Synthetic tests: tools/count_lab/test_count_lab.py, class TestJs11ToLog.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import csi_record as cr  # noqa: E402

TOOL_VERSION = 1


def _num(x):
    return (isinstance(x, (int, float)) and not isinstance(x, bool)
            and math.isfinite(x))


def label_key(ev):
    """(kind, count, walking) for the label in force after ev, or None when
    that stretch is unlabelled."""
    if ev is None or ev.get("event", "set") != "set":
        return None
    c = ev.get("count")
    if not _num(c) or c < 0:
        return None
    c = int(round(c))
    w = ev.get("walking", 0)
    w = int(round(w)) if _num(w) and w > 0 else 0
    if c == 0:
        return ("empty", 0, 0)
    return ("walk" if w >= 1 else "still", c, w)


def label_changes(labels):
    """[(t, key)] whenever the labelled (kind, count, walking) changes.
    "start" and "note" events never change the label (csi_record.label_at)."""
    out, cur = [], None
    for ev in labels:
        e = ev.get("event", "set")
        if e not in ("set", "stop"):
            continue
        key = label_key(ev) if e == "set" else None
        if key != cur:
            out.append((float(ev["t"]), key))
            cur = key
    return out


def convert(session_dir):
    """-> (lines, stats). lines are the output log's lines without "\\n"."""
    meta = {}
    try:
        meta = cr.load_meta(session_dir)
    except (OSError, ValueError):
        meta = {}
    rows, stats = [], {"js11": 0, "cs11": 0, "repeats": 0, "t_ms_back": 0,
                       "non_detect": 0, "segments": {}}
    prev_obj = prev_tms = None
    first_t = last_t = None
    for host_t, kind, _hdr, payload in cr.iter_records(session_dir):
        first_t = host_t if first_t is None else first_t
        last_t = host_t
        if kind == "CS11":
            stats["cs11"] += 1
            continue
        if kind != "JS11":
            continue
        if payload == prev_obj:
            stats["repeats"] += 1
            continue
        prev_obj = payload
        tms = payload.get("t_ms")
        if _num(tms):
            if prev_tms is not None and tms < prev_tms:
                stats["t_ms_back"] += 1
            prev_tms = tms
        if payload.get("state") != "detect":
            stats["non_detect"] += 1
        stats["js11"] += 1
        rows.append((host_t, "JSON " + json.dumps(payload, separators=(",", ":"))))

    # t0 never after the first record: session_score.py's time column has
    # no sign, so a negative time would not be read.
    started = meta.get("started")
    cands = [x for x in (float(started) if _num(started) else None, first_t)
             if x is not None]
    t0 = min(cands) if cands else 0.0
    stopped = meta.get("stopped")
    t_end = float(stopped) if _num(stopped) else last_t
    if t_end is None:
        t_end = t0

    # Markers as (t, order, text): at equal t an end (0) comes before a
    # start (1), and both before a row (2), so a row stamped exactly at a
    # label change belongs to the new segment.
    events = [(t, 2, text) for t, text in rows]
    idx, open_seg = 0, None
    for t, key in label_changes(cr.load_labels(session_dir)):
        if open_seg is not None:
            events.append((t, 0, ("end", open_seg)))
            open_seg = None
        if key is not None:
            idx += 1
            open_seg = (idx, key)
            events.append((t, 1, ("start", open_seg)))
            stats["segments"][key[0]] = stats["segments"].get(key[0], 0) + 1
    if open_seg is not None:           # close at "stopped" or the last row
        events.append((max([e[0] for e in events] + [t_end]), 3, ("end", open_seg)))
    events.sort(key=lambda e: (e[0], e[1]))

    out = ["# RUN tool js11_to_log.py v%d" % TOOL_VERSION,
           "# RUN source %s" % os.path.basename(os.path.normpath(session_dir)),
           "# js11_to_log: first column = seconds since the session start "
           "(lab PC receive time, the labels' clock)",
           "# js11_to_log: %d JS11 rows (%d not 'detect'), %d repeated JS11 "
           "datagrams dropped, %d CS11 records ignored" % (
               stats["js11"], stats["non_detect"], stats["repeats"], stats["cs11"]),
           "# js11_to_log: board t_ms went backwards %d time(s) (a possible "
           "restart; JS11 carries no boot lines)" % stats["t_ms_back"],
           "# js11_to_log: segments %s" % (
               ", ".join("%s %d" % kv for kv in sorted(stats["segments"].items())) or "none")]
    for t, order, item in events:
        rel = t - t0
        if order == 2:
            out.append("%7.2f %s" % (rel, item))
        else:
            se, (i, (k, c, w)) = item
            out.append("# SEGMENT %.2f %s %d %s count=%d walking=%d" % (rel, se, i, k, c, w))
    return out, stats


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Write a count-lab session's JS11 detect lines and labels "
                    "as a log for tools/session_score.py.")
    ap.add_argument("session", help="count-lab session folder (holds csi.bin)")
    ap.add_argument("out", help="output log (refused if it exists)")
    a = ap.parse_args(argv)
    if not os.path.isfile(os.path.join(a.session, "csi.bin")):
        print("js11_to_log: no csi.bin in %s" % a.session, file=sys.stderr)
        return 2
    if os.path.exists(a.out):
        print("js11_to_log: %s exists; nothing written" % a.out, file=sys.stderr)
        return 2
    lines, st = convert(a.session)
    with open(a.out, "x", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print("js11_to_log: %d JS11 rows, %d repeats dropped, segments: %s -> %s" % (
        st["js11"], st["repeats"],
        ", ".join("%s %d" % kv for kv in sorted(st["segments"].items())) or "none",
        a.out))
    if not st["js11"]:
        print("js11_to_log: WARNING no JS11 rows: was CSI_JSON_PERIOD_MS 0, "
              "or did the board never get a HELLO?", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
