#!/usr/bin/env python3
"""flog_export.py - turn a Step 11 flash log (CONFIG_CSI_FLASH_LOG) into a
count-lab session folder.

The board keeps a ring of 4 KB "CL11" sectors in its "csilog" partition
(format: step11_count_extender/main/csi_flog.h). Read it with esptool, e.g.
for partitions_log8m.csv (csilog at 0x210000, 0x5F0000 bytes):

    esptool --port /dev/ttyACM0 [--no-stub] -b 460800 --after no-reset \\
        read-flash 0x210000 0x5F0000 csilog.bin

then:

    python3 tools/count_lab/flog_export.py csilog.bin OUT_DIR \\
        [--board-ip IP] [--notes TEXT] [--empty-window 00:00-08:00]

OUT_DIR gets csi.bin, meta.json, labels.jsonl and layout.json in the
lab_server.py format (csi_record.py reads them), so js11_to_log.py and
session_score.py work on it. JS11 lines are rebuilt from the compact DETECT
/ STATE records with the firmware's own printf formats, so they read as the
board printed them. Since D-184 (2026-12-07) record types 8 (BASE: the
baseline's numbers at a calibration or when a stored one is accepted) and 9
(RANCH: re-anchor shadow events) become JS11 lines with "state" "base" and
"ranch"; the board never prints these as JSON (only as console text), and
their keys are listed in base_json / ranch_json. Readers that keep only
"state":"detect" lines are not affected. The CS11 frames are SPARSE (one per
CSI_FLASH_LOG_CSI_PERIOD_MS, default 10 s): enough for per-subcarrier
statistics, NOT a replay of the detector and NOT input for range_map.py.

Times: each sector carries (t_us, unix_us) from the board's SNTP clock. A
boot with no clocked sector is refused (its records cannot be placed on the
wall clock) unless --anchor BOOT_ID:T_MS:UNIX_S is given.

--empty-window writes label events "count 0" at its start and "count null"
(unknown) at its end on every night the log covers. That is an ASSUMPTION
supplied by the user ("mostly empty"), stored as such in the label note and
meta.json, not an observation.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import struct
import sys
import zlib

SECTOR = 4096
HDR_FMT = "<4sBBHIIQqII24s"
HDR_SIZE = struct.calcsize(HDR_FMT)
assert HDR_SIZE == 64
DETECT_FMT = "<IBhbHfff"            # after the type byte
assert struct.calcsize(DETECT_FMT) == 22
REC_DETECT, REC_STATE, REC_CS11, REC_BOOT, REC_DETECT2, REC_DETECT3 = 1, 2, 3, 4, 5, 6
REC_DETECT4, REC_BASE, REC_RANCH = 7, 8, 9          # D-184 (2026-12-07)
BASE_FMT = "<IBBHHBfffffbb"         # after the type byte (csi_flog.h type 8)
assert struct.calcsize(BASE_FMT) == 33
RANCH_FMT = "<IIBBBffffff"          # after the type byte (csi_flog.h type 9)
assert struct.calcsize(RANCH_FMT) == 35
RANCH_KINDS = {0: "block", 1: "anchor", 2: "reset", 3: "restore"}
RESET_REASONS = {0: "UNKNOWN", 1: "POWERON", 2: "EXT", 3: "SW", 4: "PANIC",
                 5: "INT_WDT", 6: "TASK_WDT", 7: "WDT", 8: "DEEPSLEEP",
                 9: "BROWNOUT", 10: "SDIO", 11: "USB", 12: "JTAG",
                 13: "EFUSE", 14: "PWR_GLITCH", 15: "CPU_LOCKUP"}


def f32(x: float) -> float:
    """The float the board printed (it was a C float promoted to double)."""
    return struct.unpack("<f", struct.pack("<f", x))[0]


def detect_json(t_ms, present, level, rssi, nsub, motion, dev, rate, fw):
    # main.c: "{\"t_ms\":%u,\"state\":\"detect\",\"present\":%d,\"motion_sd\":%.2f,
    #          \"dev_sd\":%.2f,\"level\":%d,\"rssi\":%d,\"rate_hz\":%.1f,
    #          \"nsub\":%u,\"fw\":\"%s\"}"
    return ('{"t_ms":%u,"state":"detect","present":%d,"motion_sd":%.2f,'
            '"dev_sd":%.2f,"level":%d,"rssi":%d,"rate_hz":%.1f,"nsub":%u,'
            '"fw":"%s"}' % (t_ms, present, motion, dev, level, rssi, rate, nsub, fw))


def detect2_json(t_ms, present, level, rssi, nsub, motion, dev, rate, fw, m_max, sh):
    # main.c with CSI_MOTION_SHADOW: the detect line + ',"m_max":%.2f,"sh":%u'
    return detect_json(t_ms, present, level, rssi, nsub, motion, dev, rate, fw)[:-1] + \
        ',"m_max":%.2f,"sh":%u}' % (m_max, sh)


def detect3_json(t_ms, present, level, rssi, nsub, motion, dev, rate, fw, m_max, sh,
                 np_, n_rx, n_end, n_inv, mr_max, pk_q, pk_bb, pk_rate, pk_len):
    # main.c D-181: the D-180 line + np, n_rx, n_end, n_inv, mr_max, pk_*
    return detect2_json(t_ms, present, level, rssi, nsub, motion, dev, rate, fw, m_max, sh)[:-1] + \
        (',"np":%u,"n_rx":%u,"n_end":%u,"n_inv":%u,"mr_max":%.2f,"pk_q":%u,"pk_bb":%u,'
         '"pk_rate":%u,"pk_len":%u}' % (np_, n_rx, n_end, n_inv, mr_max, pk_q, pk_bb, pk_rate,
                                       pk_len))


def detect4_json(t_ms, present, level, rssi, nsub, motion, dev, rate, fw, m_max, sh,
                 np_, n_rx, n_end, n_inv, mr_max, pk_q, pk_bb, pk_rate, pk_len, ra_l, ra_s, ra):
    # main.c D-184: the D-181 line + ',"ra_L":%.2f,"ra_S":%.2f,"ra":%u'
    return detect3_json(t_ms, present, level, rssi, nsub, motion, dev, rate, fw, m_max, sh,
                        np_, n_rx, n_end, n_inv, mr_max, pk_q, pk_bb, pk_rate, pk_len)[:-1] + \
        ',"ra_L":%.2f,"ra_S":%.2f,"ra":%u}' % (ra_l, ra_s, ra)


def _num(x):
    """A float32 for an event line: 7 significant digits; null if not finite."""
    x = f32(x)
    return float("%.7g" % x) if x == x and abs(x) != float("inf") else None


def base_json(pl):
    """Type 8 BASE -> a JS11 line with state "base". The board never prints
    this line; it is the record's content (the console has its own text)."""
    (t_ms, source, ok, nsub, nsel, ch, rate, m_mean, m_std, d_mean, d_std,
     rssi, nf) = struct.unpack(BASE_FMT, pl[:33])
    return json.dumps({"t_ms": t_ms, "state": "base", "source": source, "ok": ok, "nsub": nsub,
                       "n_selected": nsel, "channel": ch, "rate_hz": _num(rate),
                       "m_mean": _num(m_mean), "m_std": _num(m_std), "d_mean": _num(d_mean),
                       "d_std": _num(d_std), "rssi_cal": None if rssi == 127 else rssi,
                       "nf_cal": None if nf == 127 else nf}, separators=(",", ":"))


def ranch_json(pl):
    """Type 9 RANCH -> a JS11 line with state "ranch" (D-184 re-anchor event)."""
    (t_ms, end, kind, flags, n, level, scale, r_mad, r_med, ra_l, ra_s) = struct.unpack(RANCH_FMT, pl[:35])
    d = {"t_ms": t_ms, "state": "ranch", "kind": RANCH_KINDS.get(kind, str(kind)), "flags": flags,
         "n": n, "block_end": end}
    if kind in (0, 1):
        d.update(quiet=bool(flags & 1), in_window=bool(flags & 2), stale=bool(flags & 4),
                 applied=bool(flags & 8), kept=bool(flags & 16) if kind == 0 else True,
                 level=_num(level), scale=_num(scale), r_mad=_num(r_mad), r_med=_num(r_med))
    else:
        d.update(cause=[w for b, w in ((1, "calibration"), (2, "nsub"), (4, "clock")) if flags & b])
    d.update(ra_L=_num(ra_l), ra_S=_num(ra_s))
    return json.dumps(d, separators=(",", ":"))


def state_json(t_ms, name, remaining):
    if remaining < 0:                     # main.c no_csi line
        return '{"t_ms":%u,"state":"%s","present":0}' % (t_ms, name)
    return '{"t_ms":%u,"state":"%s","present":0,"remaining_s":%d}' % (t_ms, name, remaining)


def read_sectors(blob: bytes):
    """-> (valid sectors as dicts, counts of each rejection reason)."""
    out, bad = [], {"erased": 0, "magic": 0, "crc": 0, "length": 0}
    for i in range(len(blob) // SECTOR):
        s = blob[i * SECTOR:(i + 1) * SECTOR]
        if s[:4] == b"\xff\xff\xff\xff":
            bad["erased"] += 1
            continue
        (magic, ver, hlen, dlen, seq, boot, t_us, unix_us, crc, lost,
         fw) = struct.unpack(HDR_FMT, s[:HDR_SIZE])
        if magic != b"CL11" or ver != 1 or hlen != HDR_SIZE:
            bad["magic"] += 1
            continue
        if dlen > SECTOR - HDR_SIZE:
            bad["length"] += 1
            continue
        data = s[HDR_SIZE:HDR_SIZE + dlen]
        if zlib.crc32(data) != crc:
            bad["crc"] += 1
            continue
        out.append(dict(index=i, seq=seq, boot=boot, t_us=t_us, unix_us=unix_us,
                        lost=lost, fw=fw.split(b"\0", 1)[0].decode("ascii", "replace"),
                        data=data))
    return out, bad


def iter_recs(data: bytes):
    p = 0
    while p + 2 <= len(data):
        n = data[p] | (data[p + 1] << 8)
        if n == 0 or p + 2 + n > len(data):
            raise ValueError("record overruns its sector")
        yield data[p + 2], data[p + 3:p + 2 + n]
        p += 2 + n


def boot_offsets(sectors, anchors):
    """boot_id -> unix_us - t_us, from the sectors' SNTP stamps (median)."""
    per = {}
    for s in sectors:
        if s["unix_us"] > 0:
            per.setdefault(s["boot"], []).append(s["unix_us"] - s["t_us"])
    off = {b: sorted(v)[len(v) // 2] for b, v in per.items()}
    off.update(anchors)
    return off


def parse_anchor(text: str):
    b, t_ms, unix_s = text.split(":")
    return int(b, 16), int(round(float(unix_s) * 1e6)) - int(t_ms) * 1000


def night_windows(t0: float, t1: float, window: str):
    a, b = window.split("-")
    ha, ma = map(int, a.split(":"))
    hb, mb = map(int, b.split(":"))
    day = dt.datetime.fromtimestamp(t0).date() - dt.timedelta(days=1)
    end_day = dt.datetime.fromtimestamp(t1).date() + dt.timedelta(days=1)
    while day <= end_day:
        s = dt.datetime.combine(day, dt.time(ha, ma)).timestamp()
        e_day = day if (hb, mb) > (ha, ma) else day + dt.timedelta(days=1)
        e = dt.datetime.combine(e_day, dt.time(hb, mb)).timestamp()
        if e > t0 and s < t1:
            yield max(s, t0), min(e, t1)
        day += dt.timedelta(days=1)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("dump", help="csilog partition image (esptool read-flash)")
    ap.add_argument("out", help="new session folder (must not exist)")
    ap.add_argument("--board-ip", default="")
    ap.add_argument("--notes", default="")
    ap.add_argument("--empty-window", default="",
                    help="HH:MM-HH:MM assumed empty each night (user's assumption)")
    ap.add_argument("--anchor", action="append", default=[],
                    help="BOOT_ID(hex):T_MS:UNIX_S for a boot with no SNTP time")
    ap.add_argument("--drop-unclocked", action="store_true",
                    help="leave out the sectors of boots with no time anchor")
    a = ap.parse_args(argv)

    if os.path.exists(a.out):
        sys.exit(f"refusing to overwrite {a.out}")
    with open(a.dump, "rb") as f:
        blob = f.read()
    sectors, bad = read_sectors(blob)
    if not sectors:
        sys.exit(f"no valid CL11 sector in {a.dump} ({bad})")
    sectors.sort(key=lambda s: s["seq"])
    seqs = [s["seq"] for s in sectors]
    gaps = sum(1 for x, y in zip(seqs, seqs[1:]) if y != x + 1)
    offs = boot_offsets(sectors, dict(parse_anchor(x) for x in a.anchor))
    boots = []
    for s in sectors:
        if s["boot"] not in boots:
            boots.append(s["boot"])
    unclocked = [b for b in boots if b not in offs]
    dropped = 0
    if unclocked and a.drop_unclocked:
        dropped = sum(1 for s in sectors if s["boot"] in unclocked)
        sectors = [s for s in sectors if s["boot"] not in unclocked]
        print("dropped %d sector(s) of unclocked boot(s) %s" % (
            dropped, ", ".join(f"{b:08x}" for b in unclocked)), file=sys.stderr)
        boots = [b for b in boots if b in offs]
        if not sectors:
            sys.exit("every boot is unclocked: nothing left to export")
    elif unclocked:
        sys.exit("no wall-clock anchor for boot(s) " +
                 ", ".join(f"{b:08x}" for b in unclocked) +
                 " - give --anchor BOOT:T_MS:UNIX_S (from a UDP probe before the"
                 " board was unplugged) or drop those sectors")

    # base / ranch / unknown appear only when present, so a log of types 1-6
    # exports byte for byte as before D-184 (meta.json included)
    recs, boot_info, counts = [], [], {"detect": 0, "state": 0, "cs11": 0, "boot": 0}
    for s in sectors:
        off = offs[s["boot"]]
        for typ, pl in iter_recs(s["data"]):
            if typ == REC_DETECT:
                t_ms, pres, lvl, rssi, nsub, mo, dv, rate = struct.unpack(DETECT_FMT, pl)
                js = detect_json(t_ms, pres, lvl, rssi, nsub, f32(mo), f32(dv), f32(rate), s["fw"])
                recs.append(((t_ms * 1000 + off) / 1e6, b"JS11" + js.encode()))
                counts["detect"] += 1
            elif typ == REC_DETECT2:
                t_ms, pres, lvl, rssi, nsub, mo, dv, rate = struct.unpack(DETECT_FMT, pl[:22])
                m_max, sh = struct.unpack("<fB", pl[22:27])
                js = detect2_json(t_ms, pres, lvl, rssi, nsub, f32(mo), f32(dv), f32(rate),
                                  s["fw"], f32(m_max), sh)
                recs.append(((t_ms * 1000 + off) / 1e6, b"JS11" + js.encode()))
                counts["detect"] += 1
            elif typ == REC_DETECT3:
                t_ms, pres, lvl, rssi, nsub, mo, dv, rate = struct.unpack(DETECT_FMT, pl[:22])
                m_max, sh = struct.unpack("<fB", pl[22:27])
                np_, n_rx, n_end, n_inv, mr, pq, pbb, prate, plen = struct.unpack("<HHHHfBBBH", pl[27:44])
                js = detect3_json(t_ms, pres, lvl, rssi, nsub, f32(mo), f32(dv), f32(rate), s["fw"],
                                  f32(m_max), sh, np_, n_rx, n_end, n_inv, f32(mr), pq, pbb, prate, plen)
                recs.append(((t_ms * 1000 + off) / 1e6, b"JS11" + js.encode()))
                counts["detect"] += 1
            elif typ == REC_DETECT4:
                t_ms, pres, lvl, rssi, nsub, mo, dv, rate = struct.unpack(DETECT_FMT, pl[:22])
                m_max, sh = struct.unpack("<fB", pl[22:27])
                np_, n_rx, n_end, n_inv, mr, pq, pbb, prate, plen = struct.unpack("<HHHHfBBBH", pl[27:44])
                ra_l, ra_s, ra = struct.unpack("<ffB", pl[44:53])
                js = detect4_json(t_ms, pres, lvl, rssi, nsub, f32(mo), f32(dv), f32(rate), s["fw"],
                                  f32(m_max), sh, np_, n_rx, n_end, n_inv, f32(mr), pq, pbb, prate, plen,
                                  f32(ra_l), f32(ra_s), ra)
                recs.append(((t_ms * 1000 + off) / 1e6, b"JS11" + js.encode()))
                counts["detect"] += 1
            elif typ == REC_BASE:
                t_ms = struct.unpack("<I", pl[:4])[0]
                recs.append(((t_ms * 1000 + off) / 1e6, b"JS11" + base_json(pl).encode()))
                counts["base"] = counts.get("base", 0) + 1
            elif typ == REC_RANCH:
                t_ms = struct.unpack("<I", pl[:4])[0]
                recs.append(((t_ms * 1000 + off) / 1e6, b"JS11" + ranch_json(pl).encode()))
                counts["ranch"] = counts.get("ranch", 0) + 1
            elif typ == REC_STATE:
                t_ms, rem, n = struct.unpack("<IiB", pl[:9])
                js = state_json(t_ms, pl[9:9 + n].decode("ascii", "replace"), rem)
                recs.append(((t_ms * 1000 + off) / 1e6, b"JS11" + js.encode()))
                counts["state"] += 1
            elif typ == REC_CS11:
                t_us = struct.unpack("<Q", pl[12:20])[0]
                recs.append(((t_us + off) / 1e6, pl))
                counts["cs11"] += 1
            elif typ == REC_BOOT:
                rr = struct.unpack("<I", pl[:4])[0]
                boot_info.append(dict(boot=f"{s['boot']:08x}", seq=s["seq"],
                                      reset=RESET_REASONS.get(rr, str(rr)),
                                      sector_t=(s["t_us"] + off) / 1e6))
                counts["boot"] += 1
            else:
                counts["unknown"] = counts.get("unknown", 0) + 1   # a newer firmware's record
    if counts.get("unknown"):
        print(f"warning: {counts['unknown']} record(s) of a type this exporter does not know "
              "were skipped (a newer firmware?)", file=sys.stderr)
    recs.sort(key=lambda r: r[0])
    t0, t1 = recs[0][0], recs[-1][0]

    os.makedirs(a.out)
    with open(os.path.join(a.out, "csi.bin"), "wb") as f:
        for t, d in recs:
            f.write(struct.pack("<Id", 8 + len(d), t) + d)
    labels = [{"t": t0, "count": None, "walking": 0, "seats": [], "event": "start"}]
    if a.empty_window:
        for s, e in night_windows(t0, t1, a.empty_window):
            note = f"ASSUMED empty ({a.empty_window}, user's account), not observed"
            labels.append({"t": s, "count": 0, "walking": 0, "seats": [], "event": "set", "note": note})
            labels.append({"t": e, "count": None, "walking": 0, "seats": [], "event": "set",
                           "note": "end of assumed-empty window"})
    labels.append({"t": t1, "count": None, "walking": 0, "seats": [], "event": "stop"})
    with open(os.path.join(a.out, "labels.jsonl"), "w") as f:
        for ev in sorted(labels, key=lambda e: e["t"]):
            f.write(json.dumps(ev) + "\n")
    meta = {"version": 1, "board_ip": a.board_ip, "started": t0, "stopped": t1,
            "host": "flash log export", "notes": a.notes,
            "firmware": sectors[-1]["fw"], "layout_file": "layout.json",
            "source": {"dump": os.path.abspath(a.dump), "sectors": len(sectors),
                       "rejected": bad, "seq_gaps": gaps, "boots": boot_info,
                       "dropped_unclocked_sectors": dropped,
                       "records": counts, "lost": max(s["lost"] for s in sectors),
                       "csi_sparse": True,
                       "empty_window_assumed": a.empty_window or None}}
    with open(os.path.join(a.out, "meta.json"), "w") as f:
        json.dump(meta, f, indent=1)
    with open(os.path.join(a.out, "layout.json"), "w") as f:
        json.dump({"version": 1, "cols": 10, "rows": 8, "cell_m": 0.6, "seats": [],
                   "board": {"col": 0, "row": 0}, "ap": None}, f, indent=1)

    fmt = lambda t: dt.datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M:%S")
    print(f"{len(sectors)} sectors (rejected {bad}, seq gaps {gaps}), "
          f"{len(boots)} boot(s), records {counts}, lost {meta['source']['lost']}")
    print(f"span {fmt(t0)} -> {fmt(t1)} ({(t1 - t0) / 3600:.2f} h)")
    for b in boot_info:
        print(f"  boot {b['boot']} reset {b['reset']} first sector {fmt(b['sector_t'])}")
    print(f"wrote {a.out}")


if __name__ == "__main__":
    main()
