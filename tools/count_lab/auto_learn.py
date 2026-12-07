#!/usr/bin/env python3
"""
auto_learn.py - learns from the recorded data, no labels and no user input
(2026-12-07, DECISIONS D-188). Only data after each board's latest
calibration (a BASE record with source 1 in an export, csi_flog.h) and
at most MAX_AGE_DAYS old is used. Per board, (1) which hours of the day are
quiet (found in the data, not assumed), (2) the board's own motion-score
level in those hours, (3) a per-board sensitivity that keeps the share of
quiet-hour seconds counted as motion at or below TARGET_FA, and reports
how each setting behaves in the busy hours. Re-run every 3 h by the
central system (range_dashboard.py), so it follows the boards as nights
accumulate.

THE CHECK is one-sided: the rule learned on the earlier half of the quiet
seconds must give at most 2 x TARGET_FA motion on the later half (often the
same night). It catches drift and too LOW a sensitivity; a sensitivity that
is far too high (deaf) still passes it.

WHAT IT CANNOT DO
    It controls false alarms in hours that look quiet; it does not learn
    what a person sitting still looks like (no such example exists without a
    label or a reference sensor), and "quiet" can contain a still person.
    The firmware's own decision is unchanged: the learned values set the
    host views' sensitivity only.

SOURCES
    - exported flash logs / lab_server sessions (JS11 detect lines:
      host time, m_max or motion_sd, present), e.g.
      ~/ESP32C5_CSI_logs_local/wifi_logs/<date>/b1_session
    - the central system's per-second history (central/motion_YYYY-MM-DD.jsonl)

USAGE
    python3 tools/count_lab/auto_learn.py [--central DIR] [--session NAME=DIR ...] [--out FILE]
Host-tested: test_count_lab.py, class TestAutoLearn.
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import json
import math
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import csi_record as cr  # noqa: E402

TARGET_FA = 0.005        # at most 0.5 % of quiet-hour seconds above the learned sensitivity
MARGIN = 1.25            # learned = MARGIN x the (1 - TARGET_FA) quantile
FLOOR = 5.0              # never below the firmware's own motion trigger (5 sigma)
MIN_RUN_H = 3            # quiet block: at least 3 contiguous hours
MIN_SECONDS_PER_HOUR = 600
MAX_AGE_DAYS = 7
# A fresh calibration = a type 8 BASE record exported as state "base" with
# source 1 ("calibrated now", csi_flog.h) and ok. Source 0 (a stored baseline
# accepted at boot or after a re-lock) and "ranch" lines (D-184 re-anchor
# shadow, every half hour) are NOT calibrations.


def quantile(xs, q):
    if not xs:
        return None
    s = sorted(xs)
    k = min(len(s) - 1, max(0, int(math.ceil(q * len(s))) - 1))
    return s[k]


def seconds_from_session(path, cal=None):
    """-> {int second: max motion} from a session folder's JS11 detect lines.
    cal (a list) receives the host times of calibration / "base" lines."""
    out = {}
    for host_t, kind, _hdr, payload in cr.iter_records(path):
        if kind != "JS11":
            continue
        try:
            js = json.loads(payload) if isinstance(payload, (bytes, str)) else payload
        except ValueError:
            continue
        if not isinstance(js, dict):
            continue
        if (cal is not None and js.get("state") == "base" and js.get("source") == 1 and js.get("ok")):
            cal.append(host_t)
        if js.get("state") != "detect":
            continue
        v = js.get("m_max")
        if not isinstance(v, (int, float)):
            v = js.get("motion_sd")
        if isinstance(v, (int, float)):
            s = int(host_t)
            if s not in out or v > out[s]:
                out[s] = float(v)
    return out


def seconds_from_central(central_dir, n_boards):
    """-> [ {second: max motion} per board ] from the central day files."""
    out = [dict() for _ in range(n_boards)]
    names = None
    for p in sorted(glob.glob(os.path.join(central_dir, "motion_*.jsonl"))):
        with open(p, encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if "meta" in r:
                    names = r["meta"].get("boards") or names
                    continue
                for i, v in enumerate((r.get("m") or [])[:n_boards]):
                    if isinstance(v, (int, float)):
                        s = int(r["t"])
                        if s not in out[i] or v > out[i][s]:
                            out[i][s] = float(v)
    return out, names


def learn_board(secs, tz_offset_s=None):
    """secs: {second: max motion}. -> dict with the quiet hours, levels,
    the learned sensitivity and what it does, or {"error"}."""
    if not secs:
        return {"error": "no data"}
    off = tz_offset_s if tz_offset_s is not None else (
        dt.datetime.now().astimezone().utcoffset().total_seconds())
    by_h = {h: [] for h in range(24)}
    hour = lambda s: int(((s + off) // 3600) % 24)   # noqa: E731
    for s, v in secs.items():
        by_h[hour(s)].append(v)
    p95 = {h: quantile(v, 0.95) for h, v in by_h.items() if len(v) >= MIN_SECONDS_PER_HOUR}
    if len(p95) < MIN_RUN_H:
        return {"error": "fewer than %d hours with %d seconds of data" % (MIN_RUN_H, MIN_SECONDS_PER_HOUR),
                "hours_with_data": sorted(p95)}
    # quiet block: the contiguous run of >= MIN_RUN_H covered hours (wrapping
    # at midnight) with the lowest mean p95; the longest such run among
    # equally quiet hours is kept (hours within 1.5x of the quietest hour)
    q0 = min(p95.values())
    calm = {h for h, v in p95.items() if v <= max(q0 * 1.5, q0 + 1.0)}
    best = None
    for start in range(24):
        run = []
        h = start
        while h in calm and len(run) < 24:
            run.append(h)
            h = (h + 1) % 24
        if len(run) >= MIN_RUN_H and (start - 1) % 24 not in calm or len(run) == 24:
            key = (len(run), -sum(p95[x] for x in run) / len(run))
            if best is None or key > best[0]:
                best = (key, run)
    if best is None:   # no 3 contiguous calm hours: take the 3 quietest covered contiguous hours
        cands = []
        for start in range(24):
            run = [(start + k) % 24 for k in range(MIN_RUN_H)]
            if all(x in p95 for x in run):
                cands.append((sum(p95[x] for x in run), run))
        if not cands:
            return {"error": "no %d contiguous hours with data" % MIN_RUN_H, "hours_with_data": sorted(p95)}
        best = (None, min(cands)[1])
    quiet = best[1]
    qv = [v for h in quiet for v in by_h[h]]
    # how many different nights (local dates of the block's start) carry >= 2 h of quiet-hour data
    per_night = {}
    for s_, _ in secs.items():
        if hour(s_) in quiet:
            k = int((s_ + off - quiet[0] * 3600) // 86400)
            per_night[k] = per_night.get(k, 0) + 1
    nights = sum(1 for n in per_night.values() if n >= 7200)
    busy = [x for h, xs in by_h.items() if h not in quiet for x in xs]
    level = quantile(qv, 1 - TARGET_FA)
    learned = round(max(FLOOR, MARGIN * level), 1)

    def share(xs, thr):
        return None if not xs else round(sum(1 for x in xs if x >= thr) / len(xs), 4)
    # verification on data the threshold never saw: learn on the earlier half
    # of the quiet seconds (by time), count false alarms on the later half
    qs = sorted((s, v) for s, v in secs.items() if hour(s) in quiet)
    half = len(qs) // 2
    tr, te = [v for _, v in qs[:half]], [v for _, v in qs[half:]]
    th_tr = round(max(FLOOR, MARGIN * quantile(tr, 1 - TARGET_FA)), 1) if tr else None
    held = share(te, th_tr) if te and th_tr else None
    return {
        "holdout": {"train_seconds": len(tr), "test_seconds": len(te), "threshold_from_train": th_tr,
                    "test_false_alarm": held,
                    "passed": held is not None and held <= 2 * TARGET_FA},
        "quiet_hours": [quiet[0], (quiet[-1] + 1) % 24], "nights": nights,
        "quiet_seconds": len(qv), "busy_seconds": len(busy),
        "quiet_median": round(quantile(qv, 0.5), 2), "quiet_p995": round(level, 2),
        "learned_threshold": learned,
        "quiet_motion_share_at_5": share(qv, FLOOR), "quiet_motion_share_learned": share(qv, learned),
        "busy_motion_share_at_5": share(busy, FLOOR), "busy_motion_share_learned": share(busy, learned),
        "hourly_p95": {str(h): round(v, 2) for h, v in sorted(p95.items())},
    }


def recent(secs, last_cal, now):
    """Keep the seconds after the latest calibration and within MAX_AGE_DAYS."""
    lo = max(last_cal or 0, now - MAX_AGE_DAYS * 86400)
    return {s: v for s, v in secs.items() if s > lo}


def learn(sources, names, now=None, cals=None):
    """sources: [ {second: motion} per board ] (already merged); cals: the
    latest calibration time per board or None. -> report."""
    now = now or dt.datetime.now().timestamp()
    boards = []
    for i, secs in enumerate(sources):
        last_cal = (cals or [None] * len(sources))[i] if cals and i < len(cals) else None
        secs = recent(secs, last_cal, now)
        r = learn_board(secs)
        r["since_calibration"] = last_cal
        r["name"] = names[i] if names and i < len(names) else "board %d" % (i + 1)
        r["first"] = min(secs) if secs else None
        r["last"] = max(secs) if secs else None
        boards.append(r)
    return {"learned_at": int(now), "target_false_alarm": TARGET_FA, "margin": MARGIN, "floor": FLOOR,
            "note": "unsupervised: quiet hours found in the data; controls false alarms only; a still person "
                    "is not learned; host views only, the firmware is unchanged",
            "boards": boards}


def run(central_dir, sessions, out_path, n_boards=2, names=None, now=None):
    src, cnames = seconds_from_central(central_dir, n_boards) if central_dir and os.path.isdir(central_dir) \
        else ([dict() for _ in range(n_boards)], None)
    names = names or cnames or ["board %d" % (i + 1) for i in range(n_boards)]
    cals = [None] * n_boards
    for name, path in sessions:
        if name in names:
            i = names.index(name)
        elif name.lower() in ("b1", "b2"):
            i = int(name[1]) - 1
        else:
            continue
        cal = []
        for s, v in seconds_from_session(path, cal).items():
            if s not in src[i] or v > src[i][s]:
                src[i][s] = v
        if cal:
            cals[i] = max(cals[i] or 0, max(cal))
    rep = learn(src, names, now=now, cals=cals)
    if out_path:
        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
        tmp = out_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(rep, f, indent=1)
        os.replace(tmp, out_path)
    return rep


def default_sessions(root=os.path.expanduser("~/ESP32C5_CSI_logs_local/wifi_logs")):
    out = []
    for d in sorted(glob.glob(os.path.join(root, "*"))):
        for b in ("b1", "b2"):
            p = os.path.join(d, b + "_session")
            if os.path.isdir(p):
                out.append((b, p))
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description="Learn quiet hours and per-board sensitivity from recorded data.")
    ap.add_argument("--central", default=os.path.expanduser("~/ESP32C5_CSI_logs_local/central"))
    ap.add_argument("--session", action="append", default=None, help="NAME=DIR (b1=..., b2=...); default: every wifi_logs export")
    ap.add_argument("--out", default=os.path.expanduser("~/ESP32C5_CSI_logs_local/central/learned.json"))
    a = ap.parse_args(argv)
    sess = [tuple(x.split("=", 1)) for x in a.session] if a.session else default_sessions()
    rep = run(a.central, sess, a.out)
    for b in rep["boards"]:
        if "error" in b:
            print("%s: %s" % (b["name"], b["error"]))
            continue
        print("%s: quiet hours %02d:00-%02d:00 (found), %d quiet / %d busy seconds; quiet median %.2f sigma, 99.5 %% %.2f; "
              "learned sensitivity %.1f sigma: quiet-hour motion %.2f %% (at 5 sigma %.2f %%), busy-hour motion %.1f %% (at 5 sigma %.1f %%)"
              % (b["name"], b["quiet_hours"][0], b["quiet_hours"][1], b["quiet_seconds"], b["busy_seconds"],
                 b["quiet_median"], b["quiet_p995"], b["learned_threshold"],
                 100 * b["quiet_motion_share_learned"], 100 * b["quiet_motion_share_at_5"],
                 100 * (b["busy_motion_share_learned"] or 0), 100 * (b["busy_motion_share_at_5"] or 0)))
        h = b["holdout"]
        print("   one-sided false-alarm check (catches drift / too low, not deafness): threshold %s from the earlier %d quiet seconds -> %.2f %% motion in the later %d: %s"
              % (h["threshold_from_train"], h["train_seconds"], 100 * (h["test_false_alarm"] or 0), h["test_seconds"],
                 "PASSED" if h["passed"] else "FAILED (more than %.1f %%)" % (200 * TARGET_FA)))
    print("written", a.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
