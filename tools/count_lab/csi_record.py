#!/usr/bin/env python3
"""
csi_record.py - read and decode a count-lab session folder.

A session folder is written by lab_server.py (same directory). Its layout
is the "contract D" of the count lab:

    meta.json     {"version":1,"board_ip":..,"started":<unix s>,"host":..,
                   "notes":..,"firmware":<or null>,"layout_file":"layout.json"}
                  (lab_server.py also appends "stopped" when the session ends)
    csi.bin       records: u32 LE record_len, f64 LE host_unix_time, then the
                  raw UDP datagram (CS11 or JS11); record_len counts the f64
                  plus the datagram
    labels.jsonl  one JSON object per labelling event:
                  {"t","count","walking","seats","event"["note"]}
    layout.json   {"version":1,"cols","rows","cell_m","seats":[...],
                   "board":{"col","row"},"ap":{"col","row"}|null}

The CS11 datagram ("contract B", little-endian, packed, 32-byte header):

    0  4s magic b"CS11"        20 b  rssi (i8)
    4  B  version (1)          21 b  noise_floor (i8)
    5  B  flags                22 B  channel
    6  H  csi_len              23 B  bb_format (rx_ctrl.cur_bb_format)
    8  I  seq (u32, wraps)     24 6s src MAC
    12 Q  t_us (board clock)   30 B  first_word_invalid
                               31 B  reserved
    32 .. csi_len raw CSI bytes (info->buf as received)

    flags bit0 = from the upstream AP BSSID, bit1 = QUEUED to the presence
    detector (the detector may still discard it later, e.g. a length other
    than its locked CSI shape: "queued", not "used"), bit2 = from a client
    of the board's own AP (extender).

    seq advances only for datagrams the board's sendto() accepted: a gap is
    a loss after the board. Frames the board itself dropped (queue full,
    rate cap, control frames) get no seq and are invisible here; the
    board's status line counts them.

The JS11 datagram is b"JS11" followed by the firmware's JSON detect line.

Amplitude decoding (decode_amplitude): a 106-byte buffer is the C5's
L-LTF, 12-bit samples in little-endian 16-bit words, 4 bytes per
subcarrier, imaginary then real, valid bytes = len & ~3 = 104, so 26
subcarriers (docs/DECISIONS.md D-41; the imag/real order is unverified and
does not affect amplitude). Every other length is int8 (imag, real) pairs,
and the first 4 bytes are skipped when first_word_invalid is set.

Python 3, stdlib + numpy. Used by lab_server.py and the count trainer.
"""

from __future__ import annotations

import bisect
import json
import os
import re
import struct
from typing import Iterator

import numpy as np

CS11_MAGIC = b"CS11"
JS11_MAGIC = b"JS11"
HELLO = b"CS11HELLO"
HEADER_FMT = "<4sBBHIQbbBB6sBB"
HEADER_SIZE = struct.calcsize(HEADER_FMT)  # 32
MAX_CSI_LEN = 768
LLTF_LEN = 106

FLAG_FROM_AP = 0x01        # frame from the upstream AP BSSID
FLAG_FED_DETECTOR = 0x02   # frame was queued to the detector (not "used")
FLAG_EXT_CLIENT = 0x04     # frame from a client of the board's own AP

REC_HDR_FMT = "<Id"        # record_len, host_unix_time
REC_HDR_SIZE = struct.calcsize(REC_HDR_FMT)  # 12

LABEL_EVENTS = ("set", "start", "stop", "note")
# Seat ids end up in labels.jsonl and in the labelling page: keep them to
# plain characters (the page also escapes them).
SEAT_ID_RE = re.compile(r"[A-Za-z0-9_.-]{1,16}")

assert HEADER_SIZE == 32


class DatagramError(ValueError):
    """A datagram that does not follow contract B / C."""


def mac_str(b: bytes) -> str:
    return ":".join(f"{x:02x}" for x in b)


def parse_cs11(dgram: bytes) -> tuple[dict, bytes]:
    """Parse a CS11 datagram -> (header dict, raw CSI bytes).

    Raises DatagramError when the datagram is short, has the wrong magic or
    version, or its csi_len does not match the bytes that follow."""
    if len(dgram) < HEADER_SIZE:
        raise DatagramError(f"short CS11 datagram ({len(dgram)} B)")
    (magic, version, flags, csi_len, seq, t_us, rssi, noise, channel,
     bb_format, mac, fwi, _reserved) = struct.unpack_from(HEADER_FMT, dgram, 0)
    if magic != CS11_MAGIC:
        raise DatagramError("bad magic")
    if version != 1:
        raise DatagramError(f"unknown version {version}")
    if csi_len > MAX_CSI_LEN:
        raise DatagramError(f"csi_len {csi_len} > {MAX_CSI_LEN}")
    if len(dgram) != HEADER_SIZE + csi_len:
        raise DatagramError(
            f"csi_len {csi_len} but {len(dgram) - HEADER_SIZE} B follow")
    hdr = {
        "version": version,
        "flags": flags,
        "from_ap": bool(flags & FLAG_FROM_AP),
        "fed_detector": bool(flags & FLAG_FED_DETECTOR),
        "ext_client": bool(flags & FLAG_EXT_CLIENT),
        "csi_len": csi_len,
        "seq": seq,
        "t_us": t_us,
        "rssi": rssi,
        "noise_floor": noise,
        "channel": channel,
        "bb_format": bb_format,
        "mac": mac_str(mac),
        "first_word_invalid": 1 if fwi else 0,
    }
    return hdr, bytes(dgram[HEADER_SIZE:])


def parse_js11(dgram: bytes) -> dict:
    """Parse a JS11 datagram -> the JSON object. Raises DatagramError."""
    if not dgram.startswith(JS11_MAGIC):
        raise DatagramError("bad magic")
    try:
        obj = json.loads(dgram[4:].decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        raise DatagramError(f"bad JS11 JSON: {e}") from None
    if not isinstance(obj, dict):
        raise DatagramError("JS11 JSON is not an object")
    return obj


def parse_datagram(dgram: bytes):
    """-> ("CS11", header, raw) or ("JS11", None, json_dict).
    Raises DatagramError for anything else."""
    if dgram.startswith(CS11_MAGIC):
        hdr, raw = parse_cs11(dgram)
        return "CS11", hdr, raw
    if dgram.startswith(JS11_MAGIC):
        return "JS11", None, parse_js11(dgram)
    raise DatagramError("unknown magic")


def decode_amplitude(raw: bytes, fwi: int) -> np.ndarray:
    """Amplitude per subcarrier (float32) of one raw CSI buffer.

    The length is len(raw). 106 B -> C5 L-LTF, 12-bit samples in 16-bit LE
    words (D-41): 26 subcarriers. Any other length -> int8 (imag, real)
    pairs, skipping the first 4 bytes when fwi is set. Returns an empty
    array when nothing is left to decode."""
    n = len(raw)
    if n == LLTF_LEN:
        valid = n & ~3
        w = np.frombuffer(raw, dtype="<u2", count=valid // 2).astype(np.int16)
        # sign-extend the low 12 bits: (int16)(w << 4) >> 4
        s = ((w << 4) >> 4).astype(np.float32)
        im = s[0::2]
        re = s[1::2]
        return np.sqrt(im * im + re * re).astype(np.float32)
    off = 4 if fwi else 0
    if n - off < 2:
        return np.zeros(0, dtype=np.float32)
    b = np.frombuffer(raw, dtype=np.int8, offset=off,
                      count=((n - off) // 2) * 2).astype(np.float32)
    im = b[0::2]
    re = b[1::2]
    return np.sqrt(im * im + re * re).astype(np.float32)


def bin_amplitude(amp: np.ndarray, nbins: int = 64) -> np.ndarray:
    """Mean of amp in nbins equal-width bins (fewer when amp is shorter)."""
    n = len(amp)
    if n == 0:
        return np.zeros(0, dtype=np.float32)
    if n <= nbins:
        return amp.astype(np.float32)
    edges = np.linspace(0, n, nbins + 1).astype(int)
    sums = np.add.reduceat(amp.astype(np.float64), edges[:-1])
    return (sums / np.diff(edges)).astype(np.float32)


def iter_records(session_dir: str, include_bad: bool = False) -> Iterator[tuple]:
    """Yield (host_t, kind, header_dict|None, payload) for every record of
    session_dir/csi.bin.

    kind "CS11": header dict (see parse_cs11), payload = raw CSI bytes.
    kind "JS11": header None, payload = the parsed JSON dict.
    A record whose datagram does not parse is skipped, or yielded as
    ("bad", None, datagram_bytes) when include_bad is true. A truncated
    last record (a session cut by a crash) ends the iteration."""
    path = os.path.join(session_dir, "csi.bin")
    with open(path, "rb") as f:
        while True:
            head = f.read(REC_HDR_SIZE)
            if len(head) < REC_HDR_SIZE:
                return
            rec_len, host_t = struct.unpack(REC_HDR_FMT, head)
            if rec_len < 8:
                return  # corrupt; cannot resynchronise safely
            body = f.read(rec_len - 8)
            if len(body) < rec_len - 8:
                return
            try:
                kind, hdr, payload = parse_datagram(body)
            except DatagramError:
                if include_bad:
                    yield host_t, "bad", None, body
                continue
            yield host_t, kind, hdr, payload


def load_meta(session_dir: str) -> dict:
    with open(os.path.join(session_dir, "meta.json"), encoding="utf-8") as f:
        return json.load(f)


def load_labels(session_dir: str) -> list[dict]:
    """All label events of the session, stably sorted by "t". A missing
    file gives []; an unreadable line is skipped."""
    path = os.path.join(session_dir, "labels.jsonl")
    out = []
    try:
        f = open(path, encoding="utf-8")
    except FileNotFoundError:
        return out
    with f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if isinstance(ev, dict) and isinstance(ev.get("t"), (int, float)):
                out.append(ev)
    out.sort(key=lambda e: e["t"])  # stable: file order among equal t
    return out


_label_cache: dict = {}


def _label_index(labels: list[dict]):
    key = (id(labels), len(labels))
    hit = _label_cache.get("k")
    if hit is not None and hit[0] == key and hit[1] is labels:
        return hit[2], hit[3]
    times, states = [], []
    cur = None
    for ev in labels:
        e = ev.get("event", "set")
        if e == "set":
            cur = ev
        elif e == "stop":
            cur = None
        else:
            continue  # "start" and "note" never change the label
        times.append(ev["t"])
        states.append(cur)
    _label_cache["k"] = (key, labels, times, states)
    return times, states


def label_at(labels: list[dict], t: float) -> dict | None:
    """The label in force at host time t: the last "set" event at or before
    t, or None when there is none or a "stop" came after it. labels must be
    sorted by "t" (load_labels does that)."""
    times, states = _label_index(labels)
    i = bisect.bisect_right(times, t)
    return states[i - 1] if i else None


# ---------------------------------------------------------------- layout
def default_layout() -> dict:
    return {"version": 1, "cols": 10, "rows": 8, "cell_m": 0.6,
            "seats": [], "board": {"col": 0, "row": 0}, "ap": None}


def validate_layout(lay) -> dict:
    """Check a layout dict against contract D; return a clean copy.
    Raises ValueError with a readable message."""
    if not isinstance(lay, dict):
        raise ValueError("layout must be an object")

    def _int(v, name, lo, hi):
        if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
            raise ValueError(f"{name} must be an integer {lo}..{hi}")
        return v

    cols = _int(lay.get("cols"), "cols", 1, 60)
    rows = _int(lay.get("rows"), "rows", 1, 60)
    cell = lay.get("cell_m")
    if isinstance(cell, bool) or not isinstance(cell, (int, float)) \
            or not 0.05 <= cell <= 20:
        raise ValueError("cell_m must be a number 0.05..20")

    def _pos(p, name):
        if not isinstance(p, dict):
            raise ValueError(f"{name} must be {{col,row}}")
        return {"col": _int(p.get("col"), f"{name}.col", 0, cols - 1),
                "row": _int(p.get("row"), f"{name}.row", 0, rows - 1)}

    seats_in = lay.get("seats", [])
    if not isinstance(seats_in, list) or len(seats_in) > 200:
        raise ValueError("seats must be a list of at most 200")
    seats, ids, cells = [], set(), set()
    for i, s in enumerate(seats_in):
        if not isinstance(s, dict):
            raise ValueError(f"seat {i} must be an object")
        sid = s.get("id")
        if not isinstance(sid, str) or not SEAT_ID_RE.fullmatch(sid):
            raise ValueError(f"seat {i}: id must be 1-16 characters from "
                             f"A-Z a-z 0-9 _ . -")
        if sid in ids:
            raise ValueError(f"duplicate seat id {sid}")
        p = _pos(s, f"seat {sid}")
        if (p["col"], p["row"]) in cells:
            raise ValueError(f"two seats in cell {p['col']},{p['row']}")
        name = s.get("name", "")
        if not isinstance(name, str) or len(name) > 64:
            raise ValueError(f"seat {sid}: name must be a string <= 64 chars")
        ids.add(sid)
        cells.add((p["col"], p["row"]))
        seats.append({"id": sid, "col": p["col"], "row": p["row"],
                      "name": name})
    board = _pos(lay.get("board"), "board")
    ap = lay.get("ap")
    ap = None if ap is None else _pos(ap, "ap")
    return {"version": 1, "cols": cols, "rows": rows, "cell_m": float(cell),
            "seats": seats, "board": board, "ap": ap}


def load_layout(path_or_session_dir: str) -> dict:
    """Load a layout from a session folder (its layout.json) or a file."""
    p = path_or_session_dir
    if os.path.isdir(p):
        p = os.path.join(p, "layout.json")
    with open(p, encoding="utf-8") as f:
        return validate_layout(json.load(f))


if __name__ == "__main__":
    import sys
    if len(sys.argv) != 2:
        print("usage: csi_record.py <session_dir>   (prints a summary)")
        sys.exit(2)
    d = sys.argv[1]
    n = {"CS11": 0, "JS11": 0, "bad": 0}
    lens: dict = {}
    t0 = t1 = None
    for t, kind, hdr, payload in iter_records(d, include_bad=True):
        n[kind] += 1
        t0 = t if t0 is None else t0
        t1 = t
        if kind == "CS11":
            lens[hdr["csi_len"]] = lens.get(hdr["csi_len"], 0) + 1
    labels = load_labels(d)
    print(f"records: {n}  csi_len histogram: {lens}")
    if t0 is not None:
        print(f"span {t1 - t0:.1f} s")
    print(f"label events: {len(labels)}  "
          f"sets: {sum(1 for e in labels if e.get('event') == 'set')}")
