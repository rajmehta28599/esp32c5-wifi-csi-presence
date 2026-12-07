#!/usr/bin/env python3
"""
ref_ld2410.py - log an HLK-LD2410C 24 GHz radar as a REFERENCE for the
Step 11 boards (D-185): one JSON line per second, "was a target reported".

WHY
    Nothing so far has recorded who was in the room, so no board figure is
    an accuracy (TESTING §5.1, 2026-12-07 rows). An LD2410C beside a board
    gives a second, independent opinion every second, day and night.
    ref_score.py then compares the board's flash-log export with it. The
    radar is NOT ground truth: it has its own misses and false targets, a
    different field of view, and a range of 8 gates x 0.75 m = 6 m with its
    factory settings (vendor protocol v1.00, Table 7 and section 1.2).

WIRING (vendor protocol v1.00 section 1 and 2.1; check your module's label)
    LD2410C VCC -> 5 V, GND -> GND, TX -> adapter RX, RX -> adapter TX,
    through a USB-to-TTL adapter at 3.3 V logic. The radar's serial port
    runs at 256000 baud, 8N1 (v1.00 section 2.1 and Table 7). This tool only
    LISTENS: it never sends a command, so the radar keeps its settings.

FRAME FORMAT (vendor "HLK-LD2410C Serial communication protocol v1.00",
section 2.3, Tables 9-14; little-endian)
    F4 F3 F2 F1 | u16 length of the intra-frame data | data | F8 F7 F6 F5
    data = type (0x02 basic, 0x01 engineering) | 0xAA | target data |
           0x55 | 0x00
    basic target data = state u8 (0 none, 1 moving, 2 stationary,
        3 both) | moving distance cm u16 | moving energy u8 |
        stationary distance cm u16 | stationary energy u8 |
        detection distance cm u16
    engineering mode adds: max moving gate N u8 | max stationary gate N u8
        | N+1 moving gate energies | N+1 stationary gate energies |
        M reserved bytes (v1.00 says "retain data"; a later translation of
        V1.09 calls two of them light and OUT, not checked here).
    Vendor examples (both decoded in test_count_lab.TestRefLd2410):
        F4 F3 F2 F1 0D 00 02 AA 02 51 00 00 00 00 3B 00 00 55 00 F8 F7 F6 F5
    The Rust crate ld2410 1.0.0 reads the stationary distance as one byte;
    the vendor table says two, and the vendor example only decodes with two.

OUTPUT
    OUT/ref_YYYY-MM-DD.jsonl (local date), first line {"meta": {...}}, then
    one line per second that had at least one valid frame:
      {"t": unix second, "n": frames, "p": share of frames with a target,
       "present": 1 if p >= 0.5, "moving": share with a moving target,
       "still": share with a stationary target, "move_cm", "move_e",
       "still_cm", "still_e", "det_cm" (medians / maxima over the second,
       null when no frame had that target), "bad": frames rejected}
    A second with no valid frame is simply missing (the sensor or the cable
    was off); ref_score.py treats it as "no reference", not as empty.

SAFETY
    - Refuses a port that is not a USB serial adapter, and ANY Espressif
      USB port (VID 0x303A): opening a C5's USB-Serial-JTAG port resets it
      (TESTING G23), which would also start a calibration in the occupied
      office. Pass the adapter's port explicitly; nothing is auto-picked.
    - Refuses a port another program holds (fuser), opens it exclusively,
      with DTR and RTS de-asserted, and never writes to it.

USAGE
    python3 tools/count_lab/ref_ld2410.py --list
    python3 tools/count_lab/ref_ld2410.py --port /dev/ttyUSB0 \\
        --out ~/ESP32C5_CSI_logs_local/ref_ld2410 [--note "beside board 1"]
    Then: python3 tools/count_lab/ref_score.py --ref OUT <exported sessions>
    The laptop must stay awake and attached for as long as you want labels.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import statistics
import subprocess
import sys
import time

HEADER = b"\xF4\xF3\xF2\xF1"
FOOTER = b"\xF8\xF7\xF6\xF5"
MIN_DATA = 13           # type + AA + 9 bytes of basic data + 55 00
MAX_DATA = 96           # engineering mode with 8 gates is 35 (v1.00 example)
TYPE_ENG, TYPE_BASIC = 0x01, 0x02
STATES = {0: "none", 1: "moving", 2: "still", 3: "both"}
ESPRESSIF_VID = 0x303A
BAUD = 256000
VERSION = 1


# ------------------------------------------------------------------ parsing
def decode_data(data: bytes) -> dict | None:
    """The intra-frame data (type .. 0x00) -> dict, or None if malformed."""
    if len(data) < MIN_DATA or data[1] != 0xAA or data[-2:] != b"\x55\x00":
        return None
    typ = data[0]
    if typ not in (TYPE_BASIC, TYPE_ENG):
        return None
    st = data[2]
    if st not in STATES:       # 4-6: background-noise check (V1.09), not a target report
        return None
    f = {"type": typ, "state": st,
         "move_cm": int.from_bytes(data[3:5], "little"), "move_e": data[5],
         "still_cm": int.from_bytes(data[6:8], "little"), "still_e": data[8],
         "det_cm": int.from_bytes(data[9:11], "little")}
    if typ == TYPE_ENG:
        body = data[11:-2]
        if len(body) >= 2:
            nm, ns = body[0], body[1]
            need = 2 + (nm + 1) + (ns + 1)
            if len(body) >= need:
                f["move_gates"] = list(body[2:3 + nm])
                f["still_gates"] = list(body[3 + nm:4 + nm + ns])
                f["extra"] = list(body[need:])
    elif len(data) != MIN_DATA:
        return None
    return f


def parse_stream(buf: bytes) -> tuple[list[dict], int, int]:
    """Scan buf for report frames. Returns (frames, consumed, bad): the
    bytes before `consumed` are used up; keep buf[consumed:] for the next
    read (a frame cut by the read boundary waits there). `bad` counts frame
    candidates rejected (wrong length, tail or content)."""
    frames, bad, i, n = [], 0, 0, len(buf)
    while True:
        j = buf.find(HEADER, i)
        if j < 0:
            # keep a possible partial header at the end
            return frames, max(i, n - (len(HEADER) - 1)), bad
        if j + 6 > n:
            return frames, j, bad
        ln = int.from_bytes(buf[j + 4:j + 6], "little")
        if ln < MIN_DATA or ln > MAX_DATA:
            bad += 1
            i = j + 1
            continue
        end = j + 6 + ln + len(FOOTER)
        if end > n:
            return frames, j, bad
        if buf[end - len(FOOTER):end] != FOOTER:
            bad += 1
            i = j + 1
            continue
        f = decode_data(buf[j + 6:j + 6 + ln])
        if f is None:
            bad += 1
            i = j + 1
            continue
        frames.append(f)
        i = end


# ------------------------------------------------------------------ per second
def summarise_second(t: int, frames: list[dict], bad: int = 0) -> dict:
    n = len(frames)
    mov = [f for f in frames if f["state"] in (1, 3)]
    sti = [f for f in frames if f["state"] in (2, 3)]
    tgt = [f for f in frames if f["state"] != 0]
    p = len(tgt) / n

    def med(v):
        return int(statistics.median(v)) if v else None

    return {"t": t, "n": n, "p": round(p, 3), "present": 1 if p >= 0.5 else 0,
            "moving": round(len(mov) / n, 3), "still": round(len(sti) / n, 3),
            "move_cm": med([f["move_cm"] for f in mov]),
            "move_e": max((f["move_e"] for f in mov), default=None),
            "still_cm": med([f["still_cm"] for f in sti]),
            "still_e": max((f["still_e"] for f in sti), default=None),
            "det_cm": med([f["det_cm"] for f in tgt]), "bad": bad}


class SecondAggregator:
    """Collects frames by the wall-clock second they arrived in."""

    def __init__(self):
        self.t = None
        self.frames: list[dict] = []
        self.bad = 0

    def add(self, now: float, frames: list[dict], bad: int = 0) -> list[dict]:
        sec = int(now)
        out = []
        if self.t is not None and sec != self.t:
            out += self.flush()
        if self.t is None:
            self.t = sec
        self.frames += frames
        self.bad += bad
        return out

    def flush(self) -> list[dict]:
        out = []
        if self.t is not None and self.frames:
            out.append(summarise_second(self.t, self.frames, self.bad))
        self.t, self.frames, self.bad = None, [], 0
        return out


class DailyWriter:
    """OUT/ref_YYYY-MM-DD.jsonl by local date, a meta line on each new file."""

    def __init__(self, out_dir: str, meta: dict):
        self.out_dir = out_dir
        self.meta = meta
        self.f = None
        self.day = None
        os.makedirs(out_dir, exist_ok=True)

    def write(self, rec: dict):
        day = time.strftime("%Y-%m-%d", time.localtime(rec["t"]))
        if day != self.day:
            self.close()
            path = os.path.join(self.out_dir, "ref_%s.jsonl" % day)
            new = not os.path.exists(path)
            self.f = open(path, "a", encoding="utf-8")
            self.day = day
            m = dict(self.meta, file_opened=time.time(), appended=not new)
            self.f.write(json.dumps({"meta": m}) + "\n")
        self.f.write(json.dumps(rec, separators=(",", ":")) + "\n")
        self.f.flush()

    def close(self):
        if self.f:
            self.f.close()
            self.f = None


# ------------------------------------------------------------------ port safety
def check_port(device: str, ports, holders=None) -> str | None:
    """None if `device` may be opened, else the reason it may not.
    ports: serial.tools.list_ports.comports() style objects; holders: the
    output of fuser for the device (None = not checked)."""
    info = next((p for p in ports if p.device == device), None)
    if info is None:
        return "%s is not a serial port on this computer (see --list)" % device
    if info.vid is None:
        return "%s is not a USB serial adapter" % device
    if info.vid == ESPRESSIF_VID:
        return ("%s is an Espressif USB port (an ESP32 board, serial %s): opening it "
                "resets the board (TESTING G23); refused" % (device, info.serial_number))
    if holders:
        return "%s is in use by process(es) %s" % (device, holders)
    return None


def port_holders(device: str) -> str:
    """PIDs holding `device`, or '' (fuser missing = '' too)."""
    exe = shutil.which("fuser")
    if not exe:
        return ""
    r = subprocess.run([exe, device], capture_output=True, text=True)
    return (r.stdout or "").strip()


def list_ports_text(ports) -> str:
    rows = []
    for p in ports:
        if p.vid is None:
            continue
        tag = "  ESPRESSIF BOARD - never use" if p.vid == ESPRESSIF_VID else ""
        rows.append("%-16s vid %04x pid %04x serial %s %s%s" % (
            p.device, p.vid, p.pid or 0, p.serial_number, p.description or "", tag))
    return "\n".join(rows) or "no USB serial ports"


# ------------------------------------------------------------------ main loop
def run(args) -> int:
    import serial
    from serial.tools import list_ports

    stop = []
    signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
    meta = {"tool": "ref_ld2410.py", "version": VERSION, "sensor": "HLK-LD2410C",
            "port": args.port, "baud": args.baud, "note": args.note,
            "present_rule": "share of frames with a target >= 0.5"}
    out = DailyWriter(os.path.expanduser(args.out), meta)
    agg = SecondAggregator()
    t_end = time.time() + args.duration if args.duration else None
    tot = {"frames": 0, "bad": 0, "seconds": 0, "present": 0, "opens": 0}
    last_status = time.time()
    ser = None
    try:
        while not stop and (t_end is None or time.time() < t_end):
            if ser is None:
                why = check_port(args.port, list_ports.comports(), port_holders(args.port))
                if why:
                    if tot["opens"] == 0:
                        print("refused: " + why, file=sys.stderr)
                        return 2
                    print("waiting: " + why, file=sys.stderr)
                    time.sleep(5)
                    continue
                ser = serial.Serial()
                ser.port, ser.baudrate, ser.timeout = args.port, args.baud, 0.2
                ser.exclusive = True
                ser.dtr = False
                ser.rts = False
                try:
                    ser.open()
                except (serial.SerialException, OSError) as e:
                    print("open failed: %s" % e, file=sys.stderr)
                    ser = None
                    if tot["opens"] == 0:
                        return 2
                    time.sleep(5)
                    continue
                tot["opens"] += 1
                buf = b""
                print("listening on %s at %d baud (read only) -> %s"
                      % (args.port, args.baud, out.out_dir), flush=True)
            try:
                chunk = ser.read(4096)
            except (serial.SerialException, OSError) as e:
                print("port lost: %s - retrying" % e, file=sys.stderr, flush=True)
                try:
                    ser.close()
                finally:
                    ser = None
                for r in agg.flush():
                    out.write(r)
                time.sleep(2)
                continue
            now = time.time()
            frames, used = [], 0
            if chunk:
                buf += chunk
                frames, used, bad = parse_stream(buf)
                buf = buf[used:]
                if len(buf) > 4 * MAX_DATA:        # garbage with no header
                    buf = buf[-(len(HEADER) - 1):]
                tot["frames"] += len(frames)
                tot["bad"] += bad
            else:
                bad = 0
            for r in agg.add(now, frames, bad):
                out.write(r)
                tot["seconds"] += 1
                tot["present"] += r["present"]
            if now - last_status >= args.status_s:
                last_status = now
                print("%s frames %d, bad %d, seconds %d, present %d"
                      % (time.strftime("%H:%M:%S"), tot["frames"], tot["bad"],
                         tot["seconds"], tot["present"]), flush=True)
                if tot["frames"] == 0:
                    print("  no valid frame yet: check TX/RX, 5 V and the baud rate",
                          file=sys.stderr, flush=True)
    except KeyboardInterrupt:
        pass
    finally:
        for r in agg.flush():
            out.write(r)
        out.close()
        if ser is not None:
            ser.close()
    print("stopped: frames %d, bad %d, seconds %d, present %d"
          % (tot["frames"], tot["bad"], tot["seconds"], tot["present"]))
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Log an HLK-LD2410C radar (read only) "
                                             "as a reference for the Step 11 boards.")
    ap.add_argument("--list", action="store_true", help="list USB serial ports and exit")
    ap.add_argument("--port", help="the USB-to-TTL adapter's port, e.g. /dev/ttyUSB0")
    ap.add_argument("--out", default="~/ESP32C5_CSI_logs_local/ref_ld2410")
    ap.add_argument("--baud", type=int, default=BAUD)
    ap.add_argument("--note", default="", help="where the radar is, which way it faces")
    ap.add_argument("--duration", type=float, default=0, help="stop after S seconds (0 = never)")
    ap.add_argument("--status-s", type=float, default=60.0)
    a = ap.parse_args(argv)
    if a.list:
        from serial.tools import list_ports
        print(list_ports_text(list_ports.comports()))
        return 0
    if not a.port:
        ap.error("--port is required (see --list); nothing is picked automatically")
    return run(a)


if __name__ == "__main__":
    sys.exit(main())
