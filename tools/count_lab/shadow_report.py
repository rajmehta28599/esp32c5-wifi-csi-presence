#!/usr/bin/env python3
"""shadow_report.py - what each motion debounce N would have done, from a
night's Step 11 log with CSI_MOTION_SHADOW (DECISIONS D-180).

Input: session folders written by flog_export.py (or lab_server.py), whose
detect lines carry "sh" (bit i = the shadow presence for N = 1, 2, 3, 5, 8;
bit 0 is the live rule) and "m_max" (largest motion_sd since the previous
line).

    python3 tools/count_lab/shadow_report.py SESSION [SESSION ...] \\
        [--empty-window 00:00-08:00] [--json OUT.json]

Per session it reports:
  1. Self-check: lines where bit 0 != "present" (must be 0; anything else
     means the shadow does not mirror the live rule and the rest is void).
  2. The D-180 explanation: at each live "present" onset inside the window,
     did m_max reach the motion trigger (5 sigma) in the lines up to it?
  3. Per N, inside the window (the user ASSUMES it was empty): share of
     present lines and number of present episodes ("blips").
  4. Per N, outside the window (unlabelled; an occupied office by day):
     share of present lines, the delay from each live onset to the first
     line where N is present, and the live episodes N never reported.
  5. With the D-184 re-anchor shadow ("ra" on the detect lines): per window
     (the assumed-empty one, the --busy-window, the rest) the present share
     of the live decision and of ra bit 0 (re-anchored motion + the live
     static branch), bit 1 (re-anchored motion only) and bit 2 (raw motion
     only, the control); the self-check "bit 0 == present while L = 0 and
     S = 1"; and the BASE records and re-anchor anchor / reset / restore
     events of the log.
The lines are 2 Hz samples, so delays are to the nearest line (~0.5 s), and
the shadow shares are approximate (the slow EMA's freeze follows the live
decision; D-180). None of this is an accuracy: no session is labelled.
"""
from __future__ import annotations

import argparse
import json
import time
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import csi_record as cr  # noqa: E402
from presence_dashboard import SHADOW_N, in_window, parse_window  # noqa: E402

THR_MOTION = 5.0
BUSY_WIN = [None]         # set by main() from --busy-window


def episodes(flags):
    """[(start index, end index exclusive)] of runs of True."""
    out, start = [], None
    for i, f in enumerate(flags):
        if f and start is None:
            start = i
        elif not f and start is not None:
            out.append((start, i))
            start = None
    if start is not None:
        out.append((start, len(flags)))
    return out


def pct(v, q):
    if not v:
        return None
    v = sorted(v)
    return v[min(len(v) - 1, int(q * (len(v) - 1) + 0.5))]


STUCK_S = 600.0           # a "present" this long in an assumed-empty window
# motion_sd is in standard deviations of the calibration's own empty room, so
# its median in an empty room is near 0 while the calibration still fits
# (-0.09 / -0.02 on the calibration night, +4.5 / -2.6 on 2026-12-03 after
# both boards had been re-plugged elsewhere). 1.0 is a starting point.
FIT_SIGMA = 1.0
NIGHT_GAP_S = 4 * 3600    # in-window lines further apart than this: another night
OCC_WINDOW_S = 300        # occupancy decided per 5-min window
OCC_SHARE = 0.5           # occupied if "present" in >= half the window's lines
OCC_MIN_LINES = 200       # a window needs this many detect lines (2 Hz: 400 max)


def occupancy(session, empty_win, busy_win=None):
    """Room occupancy per 5-min window: OCCUPIED if present in >= OCC_SHARE
    of the window's detect lines (2026-12-02; on the 1 Dec logs it called 0
    of 129 assumed-empty night windows and 189 of 191 office-hour windows
    occupied, same-night calibration). Scored against windows the user
    ASSUMES empty / occupied; not an accuracy."""
    wins = {}
    for t, kind, _h, p in cr.iter_records(session):
        if kind == "JS11" and p.get("state") == "detect":
            w = wins.setdefault(int(t // OCC_WINDOW_S), [0, 0])
            w[0] += 1
            w[1] += 1 if p.get("present") else 0
    out = {"window_s": OCC_WINDOW_S, "share": OCC_SHARE}
    for name, win in (("empty", empty_win), ("busy", busy_win)):
        if win is None:
            continue
        ws = [v for k, v in wins.items() if v[0] >= OCC_MIN_LINES
              and in_window(k * OCC_WINDOW_S, win) and in_window((k + 1) * OCC_WINDOW_S - 1, win)]
        occ = sum(1 for n, pr in ws if pr / n >= OCC_SHARE)
        out[name] = {"windows": len(ws), "called_occupied": occ}
    return out


def false_alarms(session, win):
    """RuView blog's metrics (2026-12-02): false alarms per hour in a window
    the user ASSUMES empty, the longest one, present seconds; and where the
    baseline came from (the last calibration in this log before the
    window), so a night scored on its own calibration is visible."""
    lines, mo, dv = [], [], []
    cal_t = None
    prev = None
    for t, kind, _h, p in cr.iter_records(session):
        if kind != "JS11":
            continue
        st = p.get("state")
        if st in ("warmup", "calib-A", "calib-B") and prev not in ("warmup", "calib-A", "calib-B"):
            cal_t = t                      # a calibration starts here
        prev = st
        if st == "detect" and in_window(t, win):
            lines.append((t, bool(p.get("present")), cal_t))
            mo.append(p.get("motion_sd") or 0.0)
            dv.append(p.get("dev_sd") or 0.0)
    if not lines:
        return None
    eps, start = [], None
    for i, (t, pr, _c) in enumerate(lines):
        if pr and start is None:
            start = t
        gap = i + 1 < len(lines) and lines[i + 1][0] - t > 5
        if start is not None and (not pr or gap or i + 1 == len(lines)):
            eps.append(t - start if pr else lines[i][0] - start)
            start = None
    # real time covered (a gap over 5 s is not counted), not lines x 0.5 s
    total_s = present_s = 0.0
    for (t, pr, _c), (t2, _p2, _c2) in zip(lines, lines[1:]):
        if t2 - t <= 5:
            total_s += t2 - t
            present_s += (t2 - t) if pr else 0.0
    hours = total_s / 3600
    longest = max(eps) if eps else 0.0
    cals = sorted({c for _, _, c in lines if c})
    first_t = lines[0][0]
    return {"hours": round(hours, 2), "episodes": len(eps),
            "per_hour": round(len(eps) / hours, 2) if hours else None,
            "longest_s": round(longest, 1),
            "present_s": round(present_s),
            "present_share": round(present_s / total_s, 4) if total_s else None,
            # one alarm lasting hours is few "per hour" (2026-12-03, board 1:
            # 0.13 per hour, stuck on for 8 h), so say it
            "stuck": longest >= STUCK_S,
            "motion_med": round(pct(mo, 0.5), 2), "dev_med": round(pct(dv, 0.5), 2),
            "baseline_fits": abs(pct(mo, 0.5)) <= FIT_SIGMA,
            "calibrated": [time.strftime("%Y-%m-%d %H:%M", time.localtime(c)) for c in cals],
            "same_night": (None if not cals else
                           all(abs(first_t - c) < 16 * 3600 for c in cals))}


def window_coverage(session, win):
    """Which nights the window's figures come from, and whether the newest
    one is there at all. The ring holds ~18 h of POWERED time, so after a
    night without power it still holds the night before: on 2026-12-04 the
    report scored 2026-12-03 a second time and did not say so."""
    if win is None:
        return None
    spans, last = [], None                 # [start, end, seconds covered]
    for t, kind, _h, p in cr.iter_records(session):
        if kind != "JS11":
            continue
        last = t if last is None else max(last, t)
        if p.get("state") != "detect" or not in_window(t, win):
            continue
        if spans and 0 <= t - spans[-1][1] <= NIGHT_GAP_S:
            dt = t - spans[-1][1]
            spans[-1][2] += dt if dt <= 5 else 0.0
            spans[-1][1] = t
        else:
            spans.append([t, t, 0.0])
    if last is None:
        return None
    # the newest window that began at least 10 min before the log ends
    (ha, ma), (hb, mb) = win
    lt = time.localtime(last)
    for back in range(3):
        a = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday - back, ha, ma, 0, 0, 0, -1))
        if a <= last - 600:
            break
    over = 0 if (ha, ma) < (hb, mb) else 1
    b = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday - back + over, hb, mb, 0, 0, 0, -1))
    got = sum(s[2] for s in spans if s[0] >= a and s[1] < b)
    f = lambda t, k: time.strftime(k, time.localtime(t))
    return {"spans": [{"from": f(s[0], "%Y-%m-%d %H:%M"), "to": f(s[1], "%Y-%m-%d %H:%M"),
                       "hours": round(s[2] / 3600, 2)} for s in spans],
            "newest_window": f(a, "%Y-%m-%d %H:%M") + " - " + f(b, "%Y-%m-%d %H:%M"),
            "newest_share": round(got / (min(b, last) - a), 3)}


RA_BITS = (("ra0", "re-anchored motion + static (bit 0)"), ("ra1", "re-anchored motion only (bit 1)"),
           ("ra2", "raw motion only (bit 2, control)"))


def reanchor(session, win, busy_win=None):
    """D-184: present shares of the live decision and the three "ra" bits
    per window, the identity self-check, and the BASE / RANCH events.
    None when no detect line carries an integer "ra" (older firmware, or
    CSI_REANCHOR_SHADOW off: the keys are null)."""
    acc = {}                          # window name -> [lines, live, ra0, ra1, ra2]
    mism = ident = 0
    base, events = [], []
    seen = False
    f = lambda t: time.strftime("%Y-%m-%d %H:%M", time.localtime(t))
    for t, kind, _h, p in cr.iter_records(session):
        if kind != "JS11":
            continue
        st = p.get("state")
        if st == "base":
            base.append({"t": f(t), **{k: p.get(k) for k in ("source", "ok", "n_selected", "nsub", "channel",
                                                            "rate_hz", "m_mean", "m_std", "d_mean", "d_std",
                                                            "rssi_cal", "nf_cal")}})
            continue
        if st == "ranch":
            if p.get("kind") != "block":
                e = {"t": f(t), "kind": p.get("kind"), "L": p.get("ra_L"), "S": p.get("ra_S")}
                if p.get("kind") == "anchor":
                    e.update(block_end=f(p.get("block_end") or 0), loc=p.get("level"), sc=p.get("scale"),
                             stale=p.get("stale"), applied=p.get("applied"), n=p.get("n"))
                else:
                    e["cause"] = p.get("cause")
                events.append(e)
            continue
        if st != "detect" or not isinstance(p.get("ra"), int):
            continue
        seen = True
        ra, live = p["ra"], 1 if p.get("present") else 0
        if p.get("ra_L") == 0 and p.get("ra_S") == 1:
            ident += 1
            mism += (ra & 1) != live
        if in_window(t, win):
            name = "empty"
        elif busy_win is not None and in_window(t, busy_win):
            name = "busy"
        else:
            name = "other"
        a = acc.setdefault(name, [0, 0, 0, 0, 0])
        a[0] += 1
        a[1] += live
        for i in range(3):
            a[2 + i] += (ra >> i) & 1
    if not seen and not base and not events:
        return None
    shares = {}
    for name, a in acc.items():
        shares[name] = {"lines": a[0], "live": round(a[1] / a[0], 4),
                        **{k: round(a[2 + i] / a[0], 4) for i, (k, _) in enumerate(RA_BITS)}}
    return {"lines": sum(a[0] for a in acc.values()), "identity_lines": ident,
            "bit0_mismatch_identity": mism, "shares": shares, "base": base, "events": events}


def analyse(session, win):
    rows = []
    for t, kind, _h, p in cr.iter_records(session):
        if kind == "JS11" and p.get("state") == "detect" and isinstance(p.get("sh"), int):
            rows.append((t, p))
    res = {"session": os.path.abspath(session), "lines": len(rows)}
    res["occupancy"] = occupancy(session, win, BUSY_WIN[0])
    res["false_alarms"] = false_alarms(session, win)
    res["coverage"] = window_coverage(session, win)
    res["reanchor"] = reanchor(session, win, BUSY_WIN[0])
    if not rows:
        res["error"] = "no detect lines with \"sh\" (log not from a CSI_MOTION_SHADOW build)"
        return res
    res["bit0_mismatch"] = sum(1 for _, p in rows if (p["sh"] & 1) != (p.get("present") or 0))
    inside = [in_window(t, win) for t, _ in rows]
    # 2. m_max at live onsets inside the window (lines since the previous one)
    live = [bool(p["sh"] & 1) for _, p in rows]
    onsets_in = [s for s, _ in episodes(live) if inside[s]]
    reached = 0
    for s in onsets_in:
        k = s
        while k > 0 and k > s - 4 and not live[k - 1]:
            k -= 1
        mm = max((rows[j][1].get("m_max") or -1e9) for j in range(k, s + 1))
        reached += mm >= THR_MOTION
    res["onsets_in_window"] = len(onsets_in)
    res["onsets_with_m_max_over_trigger"] = reached
    # D-181 packet diagnostics (lines with "np")
    if any(isinstance(p.get("np"), int) for _, p in rows):
        def tot(idx):
            out = {"np": 0, "n_rx": 0, "n_end": 0, "n_inv": 0, "n_any_line": 0}
            for j in idx:
                p = rows[j][1]
                if not isinstance(p.get("np"), int):
                    continue
                for k in ("np", "n_rx", "n_end", "n_inv"):
                    out[k] += p[k]
            return out
        din = tot([j for j in range(len(rows)) if inside[j]])
        dout = tot([j for j in range(len(rows)) if not inside[j]])
        peaks = []
        for s_ in onsets_in:
            k = s_
            while k > 0 and k > s_ - 4 and not live[k - 1]:
                k -= 1
            best = max(range(k, s_ + 1), key=lambda j: rows[j][1].get("mr_max") or -1e9)
            p = rows[best][1]
            peaks.append({"mr_max": p.get("mr_max"), "pk_q": p.get("pk_q"), "pk_bb": p.get("pk_bb"),
                          "pk_rate": p.get("pk_rate"), "pk_len": p.get("pk_len")})
        flagged = sum(1 for x in peaks if x["pk_q"])
        mrs = sorted(x["mr_max"] for x in peaks if isinstance(x["mr_max"], (int, float)))
        res["diag"] = {"in_window": din, "outside": dout,
                       "onset_peaks": len(peaks), "onset_peaks_flagged": flagged,
                       "onset_peak_mr_median": None if not mrs else round(pct(mrs, 0.5), 2),
                       "onset_peak_mr_p90": None if not mrs else round(pct(mrs, 0.9), 2),
                       "onset_peak_list": peaks[:200]}
    per_n = []
    live_eps_out = [(s, e) for s, e in episodes(live) if not inside[s]]
    for i, n in enumerate(SHADOW_N):
        bit = [bool(p["sh"] >> i & 1) for _, p in rows]
        idx_in = [j for j in range(len(rows)) if inside[j]]
        idx_out = [j for j in range(len(rows)) if not inside[j]]
        eps_in = [ep for ep in episodes(bit) if inside[ep[0]]]
        delays, missed = [], 0
        for s, e in live_eps_out:
            hit = next((j for j in range(s, e) if bit[j]), None)
            if hit is None:
                missed += 1
            else:
                delays.append(rows[hit][0] - rows[s][0])
        per_n.append({
            "n": n,
            "in_window_lines": len(idx_in),
            "in_window_present": round(sum(bit[j] for j in idx_in) / len(idx_in), 4) if idx_in else None,
            "in_window_episodes": len(eps_in),
            "outside_lines": len(idx_out),
            "outside_present": round(sum(bit[j] for j in idx_out) / len(idx_out), 4) if idx_out else None,
            "outside_live_episodes": len(live_eps_out),
            "outside_missed_episodes": missed,
            "onset_delay_s_median": None if not delays else round(pct(delays, 0.5), 2),
            "onset_delay_s_p90": None if not delays else round(pct(delays, 0.9), 2),
        })
    res["per_n"] = per_n
    return res


def reanchor_markdown(ra, window):
    if not ra:
        return []
    f = lambda v: "-" if v is None else f"{v * 100:.1f} %"
    out = ["", "**Re-anchor shadow (D-184, log only)**: present share per window; "
           "never an accuracy (nothing is labelled).",
           f"- self-check: ra bit 0 != present on **{ra['bit0_mismatch_identity']}** of "
           f"{ra['identity_lines']} lines with L = 0, S = 1 (must be 0: the firmware is "
           f"meant to re-sync bit 0 with the live state when L/S return to 0/1)"]
    names = {"empty": f"{window} (assumed empty)", "busy": "busy window (assumed occupied)",
             "other": "rest of the log"}
    if ra["shares"]:
        out += ["", "| window | lines | live present | " + " | ".join(t for _, t in RA_BITS) + " |",
                "|---|---|---|---|---|---|"]
        for k in ("empty", "busy", "other"):
            sh = ra["shares"].get(k)
            if sh:
                out.append(f"| {names[k]} | {sh['lines']} | {f(sh['live'])} | "
                           + " | ".join(f(sh[b]) for b, _ in RA_BITS) + " |")
    for b in ra["base"]:
        src = "calibrated" if b["source"] == 1 else "stored, accepted"
        rf = "" if b["rssi_cal"] is None else f", phase B rssi {b['rssi_cal']}, noise floor {b['nf_cal']}"
        out.append(f"- BASE {b['t']} ({src}{'' if b['ok'] else ', NOT OK'}): {b['n_selected']}/{b['nsub']} "
                   f"subcarriers, ch {b['channel']}, {b['rate_hz']} Hz, M {b['m_mean']} +/- {b['m_std']}, "
                   f"D {b['d_mean']} +/- {b['d_std']}{rf}")
    for e in ra["events"]:
        if e["kind"] == "anchor":
            out.append(f"- re-anchor {e['t']}: blocks to {e['block_end']}, loc {e['loc']:+.2f}, sc {e['sc']:.2f}, "
                       f"{'stale, APPLIED in the shadow' if e['applied'] else 'fits, identity'}: "
                       f"L {e['L']:+.2f}, S {e['S']:.2f}")
        else:
            why = ", ".join(e.get("cause") or []) or "-"
            out.append(f"- re-anchor {e['kind']} {e['t']} ({why}): L {e['L']:+.2f}, S {e['S']:.2f}")
    if not ra["base"] and not ra["events"]:
        out.append("- no BASE record and no re-anchor event in this log")
    return out


def to_markdown(results, window):
    out = []
    for r in results:
        out.append(f"## {r['session']}")
        cov = r.get("coverage")
        if cov:
            out.append("- **scored**: " + ("; ".join(f"{x['from']} to {x['to']} ({x['hours']} h)"
                                                      for x in cov["spans"]) or "nothing")
                       + f"; the newest window is {cov['newest_window']}")
            if cov["newest_share"] < 0.5:
                out.append(f"- **THE NEWEST NIGHT IS NOT IN THIS LOG**: only "
                           f"{100 * cov['newest_share']:.0f} % of {cov['newest_window']} was recorded. "
                           "Any figures below come from an older night.")
            if len(cov["spans"]) > 1:
                out.append("- the figures below pool all the spans above")
        fa = r.get("false_alarms")
        if fa:
            cal = ", ".join(fa["calibrated"]) or "not in this log"
            same = {True: "**yes: scored on its own calibration night**", False: "no (another night)",
                    None: "unknown (calibration not in this log)"}[fa["same_night"]]
            if not fa["baseline_fits"]:
                out.append(f"- **THE CALIBRATION DOES NOT FIT**: median motion in {window} is "
                           f"{fa['motion_med']:+.2f} sigma (should be within {FIT_SIGMA:g} of 0). "
                           + ("Too high: false alarms, can stick on." if fa["motion_med"] > 0 else
                              "Too low: less sensitive, so a quiet night here proves little.")
                           + " Every other number below describes a board out of calibration.")
            if fa["stuck"]:
                out.append(f"- **STUCK ON**: one \"present\" lasted {fa['longest_s'] / 3600:.1f} h; "
                           "ignore the per-hour figure")
            out.append(f"- **false alarms** in {window} (assumed empty): present "
                       f"**{100 * fa['present_share']:.1f} %** of the time; {fa['episodes']} alarms in "
                       f"{fa['hours']} h = {fa['per_hour']} per hour, longest {fa['longest_s']} s; "
                       f"median motion {fa['motion_med']:+.2f}, deviation {fa['dev_med']:+.2f} sigma; "
                       f"calibration {cal}; same night: {same}")
        oc = r.get("occupancy") or {}
        if "empty" in oc:
            e = oc["empty"]
            line = (f"- **occupancy** (5-min windows, present >= {int(oc['share'] * 100)} %): "
                    f"{e['called_occupied']} of {e['windows']} windows in {window} called occupied (should be 0)")
            if "busy" in oc:
                b = oc["busy"]
                line += f"; {b['called_occupied']} of {b['windows']} busy-window windows called occupied (should be all)"
            out.append(line)
        if "error" in r:
            out.append(r["error"] + "\n")
            continue
        out.append(f"- detect lines with shadow bits: {r['lines']}; "
                   f"**bit 0 != present: {r['bit0_mismatch']}** (must be 0)")
        out.append(f"- live onsets in {window}: {r['onsets_in_window']}, of which "
                   f"{r['onsets_with_m_max_over_trigger']} had m_max >= {THR_MOTION} before them")
        dg = r.get("diag")
        if dg:
            def rate(d, k):
                return "-" if not d["np"] else f"{100 * d[k] / d['np']:.2f} %"
            w = dg["in_window"]
            out.append(f"- packets in {window}: {w['np']}; flagged rx_state {rate(w, 'n_rx')}, "
                       f"rxend {rate(w, 'n_end')}, estimate invalid {rate(w, 'n_inv')}")
            out.append(f"- blip onsets: {dg['onset_peaks']}; the peak raw packet was flagged in "
                       f"**{dg['onset_peaks_flagged']}**; raw peak median {dg['onset_peak_mr_median']} sigma, "
                       f"p90 {dg['onset_peak_mr_p90']} (one packet needs ~33 sigma raw to move the "
                       "smoothed value 5 sigma)")
        out.extend(reanchor_markdown(r.get("reanchor"), window))
        out.append("")
        out.append(f"| N | present in {window} (assumed empty) | episodes there | present outside | "
                   "live episodes outside | missed by N | onset delay median / p90 (s) |")
        out.append("|---|---|---|---|---|---|---|")
        for p in r["per_n"]:
            f = lambda v: "-" if v is None else f"{v * 100:.1f} %"
            d = "-" if p["onset_delay_s_median"] is None else \
                f"{p['onset_delay_s_median']} / {p['onset_delay_s_p90']}"
            out.append(f"| {p['n']}{' (live)' if p['n'] == 1 else ''} | {f(p['in_window_present'])} | "
                       f"{p['in_window_episodes']} | {f(p['outside_present'])} | "
                       f"{p['outside_live_episodes']} | {p['outside_missed_episodes']} | {d} |")
        out.append("")
    out.append("Not an accuracy: the window is assumed empty and nothing is labelled; "
               "2 Hz lines, shares approximate (D-180).")
    return "\n".join(out)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("sessions", nargs="+")
    ap.add_argument("--empty-window", default="00:00-08:00")
    ap.add_argument("--json", default="")
    ap.add_argument("--busy-window", default="",
                    help="HH:MM-HH:MM the user ASSUMES occupied, e.g. 10:00-18:00")
    a = ap.parse_args(argv)
    win = parse_window(a.empty_window)
    BUSY_WIN[0] = parse_window(a.busy_window) if a.busy_window else None
    results = [analyse(s, win) for s in a.sessions]
    print(to_markdown(results, a.empty_window))
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump(results, f, indent=1)
    return 1 if any(r.get("bit0_mismatch") for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
