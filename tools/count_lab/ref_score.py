#!/usr/bin/env python3
"""
ref_score.py - compare a Step 11 board's presence decisions with a
reference sensor, second by second (D-185).

WHAT IT GIVES
    For every second in which both the board (a flash-log export or a
    lab_server session: JS11 detect lines) and the reference
    (ref_ld2410.py JSONL, or a CSV "t,present") have a value:
      - agreement, board "present" while the reference saw no one, board
        "empty" while the reference saw someone, split by what the radar saw
        (moving / still only);
      - 5-minute windows called occupied by each (present >= 50 % of the
        window's seconds, the shadow_report.py rule) and their 2x2 table;
      - arrivals: the reference goes from no one (for at least --onset-gap s)
        to someone; how long the board took to say present (missed if it
        did not within --onset-max s);
      - the same for the D-184 shadow bits (ra bit 0, 1, 2) when the lines
        carry "ra";
      - a per-hour table (local time).
    Seconds within --guard s of a reference change are left out: both
    sensors hold their decision for a few seconds (the board 5 s,
    CONFIG_CSI_PRESENCE_HOLD_MS; the LD2410C 5 s by default, vendor v1.00
    Table 7), so the edges would count lag as error.

WHAT IT IS NOT
    Agreement with another sensor, not an accuracy: the radar has its own
    misses and false targets, a 6 m reach with factory settings and a
    different field of view from the Wi-Fi link. A disagreement says "look
    here", not which one is wrong.

USAGE
    python3 tools/count_lab/ref_score.py --ref ~/ESP32C5_CSI_logs_local/ref_ld2410 \\
        SESSION_DIR [SESSION_DIR ...] [--from "2026-12-09 10:00"] [--to ...]
        [--json OUT.json]
    --ref takes a folder (all ref_*.jsonl in it), JSONL files or CSV files.
"""

from __future__ import annotations

import argparse
import csv
import glob
import json
import os
import statistics
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import csi_record as cr  # noqa: E402

WIN_S = 300
OCC_SHARE = 0.5
DECISIONS = ("live", "ra0", "ra1", "ra2")
NAMES = {"live": "board (live)", "ra0": "re-anchor full (ra bit 0)",
         "ra1": "re-anchor motion (ra bit 1)", "ra2": "raw motion control (ra bit 2)"}


# ------------------------------------------------------------------ loading
def load_reference(paths) -> dict[int, dict]:
    """{unix second: {"present": 0/1, "moving": share, "still": share}}."""
    files = []
    for p in paths:
        p = os.path.expanduser(p)
        if os.path.isdir(p):
            files += sorted(glob.glob(os.path.join(p, "ref_*.jsonl")))
            files += sorted(glob.glob(os.path.join(p, "*.csv")))
        else:
            files.append(p)
    ref = {}
    for fp in files:
        with open(fp, encoding="utf-8") as f:
            if fp.endswith(".csv"):
                for row in csv.DictReader(f):
                    ref[int(float(row["t"]))] = {"present": int(row["present"]),
                                                 "moving": None, "still": None}
                continue
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    j = json.loads(line)
                except ValueError:
                    continue
                if "meta" in j or "t" not in j:
                    continue
                ref[int(j["t"])] = {"present": int(j["present"]),
                                    "moving": j.get("moving"), "still": j.get("still")}
    return ref


def load_board(session_dirs) -> dict[int, dict]:
    """{unix second: {"live": 0/1, "ra0".. "ra2": 0/1 or None}} from the
    detect lines; the last line in a second wins."""
    out = {}
    for d in session_dirs:
        for t, kind, _h, p in cr.iter_records(os.path.expanduser(d)):
            if kind != "JS11" or p.get("state") != "detect":
                continue
            ra = p.get("ra")
            rec = {"live": 1 if p.get("present") else 0}
            for b in range(3):
                rec["ra%d" % b] = None if not isinstance(ra, int) else (ra >> b) & 1
            out[int(t)] = rec
    return out


# ------------------------------------------------------------------ scoring
def guard_mask(ref: dict[int, dict], guard: int) -> set[int]:
    """Seconds within `guard` s of a reference change (or of a gap edge)."""
    skip = set()
    prev_t, prev_v = None, None
    for t in sorted(ref):
        v = ref[t]["present"]
        if prev_t is not None:
            if t - prev_t > 1:              # a gap: guard both of its edges
                skip.update(range(prev_t - guard + 1, prev_t + 1))
                skip.update(range(t, t + guard))
            elif v != prev_v:               # a change between t-1 and t
                skip.update(range(t - guard, t + guard))
        prev_t, prev_v = t, v
    return skip


def pct(a, b):
    return None if not b else round(100.0 * a / b, 1)


def _p(v):
    """A percentage for the report: n/a when there was nothing to divide by."""
    return "n/a" if v is None else "%s %%" % v


def score(board: dict[int, dict], ref: dict[int, dict], key: str = "live",
          guard: int = 5, t_from: float | None = None, t_to: float | None = None,
          onset_gap: int = 60, onset_max: int = 120) -> dict:
    skip = guard_mask(ref, guard)
    common = [t for t in sorted(ref) if t in board and board[t].get(key) is not None
              and (t_from is None or t >= t_from) and (t_to is None or t < t_to)]
    used = [t for t in common if t not in skip]
    c = {"both": 0, "board_only": 0, "ref_only": 0, "neither": 0}
    ref_moving_n = ref_moving_miss = ref_still_n = ref_still_miss = 0
    hours = {}
    for t in used:
        b, r = board[t][key], ref[t]["present"]
        c[("both" if b else "ref_only") if r else ("board_only" if b else "neither")] += 1
        if r:
            mv = ref[t].get("moving")
            if mv is not None and mv > 0:
                ref_moving_n += 1
                ref_moving_miss += (b == 0)
            elif mv is not None:
                ref_still_n += 1
                ref_still_miss += (b == 0)
        h = time.strftime("%m-%d %H", time.localtime(t))
        hh = hours.setdefault(h, {"n": 0, "agree": 0, "ref": 0, "board": 0})
        hh["n"] += 1
        hh["agree"] += (b == r)
        hh["ref"] += r
        hh["board"] += b
    ref_empty = c["neither"] + c["board_only"]
    ref_occ = c["both"] + c["ref_only"]
    # 5-minute windows over all common seconds (guard not applied: the
    # window rule already smooths the edges)
    wins = {}
    for t in common:
        w = wins.setdefault(t - t % WIN_S, [0, 0, 0])
        w[0] += 1
        w[1] += board[t][key]
        w[2] += ref[t]["present"]
    wc = {"both": 0, "board_only": 0, "ref_only": 0, "neither": 0, "skipped": 0}
    for n, nb, nr in wins.values():
        if n < WIN_S // 2:
            wc["skipped"] += 1
            continue
        b, r = nb / n >= OCC_SHARE, nr / n >= OCC_SHARE
        wc[("both" if b else "ref_only") if r else ("board_only" if b else "neither")] += 1
    # arrivals
    delays, missed, run_empty = [], 0, 0
    ts = sorted(ref)
    for i, t in enumerate(ts):
        if i and t - ts[i - 1] > 1:
            run_empty = 0
        if ref[t]["present"] == 0:
            run_empty += 1
            continue
        if run_empty >= onset_gap and (t_from is None or t >= t_from) and (t_to is None or t < t_to):
            d = next((s - t for s in range(t - guard, t + onset_max + 1)
                      if s in board and board[s].get(key)), None)
            if d is None:
                if any(s in board for s in range(t, t + onset_max + 1)):
                    missed += 1
            else:
                delays.append(max(d, 0))
        run_empty = 0
    return {
        "decision": key, "seconds_common": len(common), "seconds_scored": len(used),
        "seconds_guarded": len(common) - len(used),
        "hours_scored": round(len(used) / 3600, 2), "counts": c,
        "agreement_pct": pct(c["both"] + c["neither"], len(used)),
        "board_present_when_ref_empty_pct": pct(c["board_only"], ref_empty),
        "board_empty_when_ref_present_pct": pct(c["ref_only"], ref_occ),
        "board_empty_when_ref_moving_pct": pct(ref_moving_miss, ref_moving_n),
        "board_empty_when_ref_still_only_pct": pct(ref_still_miss, ref_still_n),
        "ref_seconds_moving": ref_moving_n, "ref_seconds_still_only": ref_still_n,
        "windows": wc,
        "arrivals": {"n": len(delays) + missed, "missed": missed,
                     "delay_median_s": statistics.median(delays) if delays else None,
                     "delay_max_s": max(delays) if delays else None},
        "hours": hours,
    }


# ------------------------------------------------------------------ report
def to_markdown(res: dict, label: str) -> str:
    L = ["## %s" % label]
    for key, r in res.items():
        if r is None:
            continue
        c = r["counts"]
        L.append("")
        L.append("### %s" % NAMES[key])
        if not r["seconds_scored"]:
            L.append("- no second with both a board line and a reference value")
            continue
        L.append("- seconds compared: %d (%.2f h); %d more left out within the guard of a "
                 "reference change" % (r["seconds_scored"], r["hours_scored"], r["seconds_guarded"]))
        L.append("- agreement **%s**; board present while the reference saw no one: **%s**"
                 " of %d s; board empty while the reference saw someone: **%s** of %d s"
                 % (_p(r["agreement_pct"]), _p(r["board_present_when_ref_empty_pct"]),
                    c["neither"] + c["board_only"], _p(r["board_empty_when_ref_present_pct"]),
                    c["both"] + c["ref_only"]))
        if r["ref_seconds_moving"] or r["ref_seconds_still_only"]:
            L.append("- board empty while the radar saw a moving target: %s of %d s; "
                     "only a still target: %s of %d s"
                     % (_p(r["board_empty_when_ref_moving_pct"]), r["ref_seconds_moving"],
                        _p(r["board_empty_when_ref_still_only_pct"]), r["ref_seconds_still_only"]))
        w = r["windows"]
        L.append("- 5-min windows (occupied = present >= 50 %%): both %d, board only %d, "
                 "reference only %d, neither %d (%d short windows skipped)"
                 % (w["both"], w["board_only"], w["ref_only"], w["neither"], w["skipped"]))
        a = r["arrivals"]
        L.append("- arrivals (reference: no one for >= 60 s, then someone): %d, board missed "
                 "%d within 120 s; delay median %s s, max %s s"
                 % (a["n"], a["missed"], a["delay_median_s"], a["delay_max_s"]))
        if key == "live" and r["hours"]:
            L.append("")
            L.append("| hour | seconds | agree % | reference present % | board present % |")
            L.append("|---|---|---|---|---|")
            for h, v in sorted(r["hours"].items()):
                L.append("| %s | %d | %s | %s | %s |" % (h, v["n"], _p(pct(v["agree"], v["n"])),
                                                         _p(pct(v["ref"], v["n"])),
                                                         _p(pct(v["board"], v["n"]))))
    L.append("")
    L.append("Agreement with an LD2410C radar, not an accuracy: the radar has its own misses, "
             "a 6 m reach with factory settings and a different field of view (D-185).")
    return "\n".join(L)


def _when(s):
    if s is None:
        return None
    return time.mktime(time.strptime(s, "%Y-%m-%d %H:%M"))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Board presence vs a reference sensor, per second.")
    ap.add_argument("sessions", nargs="+", help="exported or lab_server session folders (one board)")
    ap.add_argument("--ref", action="append", required=True,
                    help="ref_ld2410.py folder or file, or a CSV t,present (repeatable)")
    ap.add_argument("--label", default=None)
    ap.add_argument("--from", dest="t_from", help='local "YYYY-MM-DD HH:MM"')
    ap.add_argument("--to", dest="t_to", help='local "YYYY-MM-DD HH:MM"')
    ap.add_argument("--guard", type=int, default=5)
    ap.add_argument("--json", help="write the full result here")
    a = ap.parse_args(argv)
    ref = load_reference(a.ref)
    board = load_board(a.sessions)
    if not ref:
        print("no reference seconds found in %s" % a.ref, file=sys.stderr)
        return 2
    if not board:
        print("no detect lines in %s" % a.sessions, file=sys.stderr)
        return 2
    has_ra = any(v.get("ra0") is not None for v in board.values())
    res = {k: score(board, ref, k, a.guard, _when(a.t_from), _when(a.t_to))
           for k in DECISIONS if k == "live" or has_ra}
    print(to_markdown(res, a.label or ", ".join(a.sessions)))
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump(res, f, indent=1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
