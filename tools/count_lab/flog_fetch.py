#!/usr/bin/env python3
"""flog_fetch.py - download a Step 11 board's flash log over Wi-Fi.

The board keeps a ring of 4 KB sectors in its own flash (CONFIG_CSI_FLASH_LOG)
and serves it on tcp/5012 when its firmware was built with a
CSI_FLASH_LOG_DL_KEY (protocol: step11_count_extender/main/csi_flog_dl.c,
DECISIONS D-182). So the log can be read without unplugging the board.

    python3 tools/count_lab/flog_fetch.py --board-mac d0:cf:13:e0:02:3c OUT.bin
    python3 tools/count_lab/flog_export.py OUT.bin SESSION_DIR

The key is read from a file only you can read (default
~/.config/esp32c5_csi/flog.key); it is never sent and never a command-line
argument. The board sends a random nonce, this tool answers with an
HMAC-SHA256 over it. The log itself is NOT encrypted on the network.

OUT.bin holds the sectors as the board stored them, the same bytes as an
`esptool read-flash` of the partition without its empty sectors, so
flog_export.py reads either. OUT.bin.json records when the download ran: it
adds Wi-Fi traffic, so treat the board's readings in those seconds with care.
A download that breaks off leaves OUT.bin.partial and exits 1. It refuses to
start while the board calibrates or is within 5 min of it.

Python 3 stdlib (+ lab_server's MAC lookup for --board-mac).
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import socket
import stat
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import flog_export  # noqa: E402

SECTOR = 4096
KEY_FILE = "~/.config/esp32c5_csi/flog.key"
KEY_MIN = 16
MAX_SECTORS = 65536
CAL_MARGIN_S = 300         # a full download took 51 s on 2026-12-03
GREETING = re.compile(r"CL11DL 1 ([0-9a-f]{32}) ([0-9a-f]{12}) (\d{1,6})")


class FetchError(Exception):
    pass


def load_key(path):
    path = os.path.expanduser(path)
    try:
        mode = os.stat(path).st_mode
    except OSError as e:
        raise FetchError(f"no key file {path} ({e.strerror}). It must hold the board's "
                         "CSI_FLASH_LOG_DL_KEY") from None
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise FetchError(f"{path} can be read by other users: chmod 600 it")
    with open(path, encoding="ascii") as f:
        key = f.read().strip()
    if len(key) < KEY_MIN:
        raise FetchError(f"the key in {path} is shorter than {KEY_MIN} characters")
    return key


def proof(key, nonce, mac, from_seq):
    msg = f"CL11DL1|{nonce}|{mac}|{from_seq}".encode()
    return hmac.new(key.encode(), msg, hashlib.sha256).hexdigest()


def _line(f, what):
    raw = f.readline(200)
    if not raw.endswith(b"\n"):
        raise FetchError(f"the connection ended while waiting for {what}")
    return raw[:-1].decode("ascii", "replace")


def fetch(host, port, key, from_seq=0, want_mac=None, timeout=20.0, progress=None):
    """-> (data, info). Raises FetchError; err.partial holds what arrived of
    a transfer that broke off."""
    try:
        s = socket.create_connection((host, port), timeout=timeout)
    except OSError as e:
        raise FetchError(f"{host}:{port} does not answer ({e}). Is the board on this network, "
                         "and was its firmware built with a download key?") from None
    with s, s.makefile("rb") as f:
        t0 = time.time()
        try:
            m = GREETING.fullmatch(_line(f, "the greeting"))
            if not m:
                raise FetchError("that is not a Step 11 log download port")
            nonce, mac, nsec = m.group(1), m.group(2), int(m.group(3))
            if want_mac and mac != want_mac.replace(":", "").lower():
                raise FetchError(f"{host} is board {mac}, not {want_mac}")
            s.sendall(f"GET {from_seq} {proof(key, nonce, mac, from_seq)}\n".encode())
            ans = _line(f, "the answer")
        except OSError as e:
            raise FetchError(f"the connection broke off ({e})") from None
        if ans == "DENIED":
            raise FetchError("the board refused: the key file does not hold its key")
        m = re.fullmatch(r"OK (\d{1,6})", ans)
        if not m or int(m.group(1)) > min(nsec, MAX_SECTORS):
            raise FetchError(f"unexpected answer {ans!r}")
        want, data = int(m.group(1)) * SECTOR, bytearray()
        while len(data) < want:
            try:
                part = f.read(min(SECTOR, want - len(data)))
            except OSError:
                part = b""
            if not part:
                e = FetchError(f"the transfer broke off after {len(data)} of {want} bytes")
                e.partial = bytes(data)
                raise e
            data += part
            if progress:
                progress(len(data), want)
    return bytes(data), {"board_mac": mac, "host": host, "ring_sectors": nsec,
                         "from_seq": from_seq, "started": t0, "ended": time.time()}


def board_state(host, port=5011, timeout=3.0):
    """The board's detector state from one JS11 line (csi_stream.h), or None
    when it does not stream. Borrows the stream for a moment: a running
    lab_server takes it back with its next HELLO."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(0.5)
        end = time.time() + timeout
        try:
            s.connect((host, port))
            s.send(b'CS11HELLO{"session": ""}')
            while time.time() < end:
                try:
                    d = s.recv(4096)
                except socket.timeout:
                    continue
                if d[:4] == b"JS11":
                    return json.loads(d[4:])
        except (OSError, ValueError):
            pass
    return None


def calibrating(js):
    """Why a download now would end up in the calibration, or None."""
    st = (js or {}).get("state")
    if st in (None, "detect", "no_csi", "settle", "lock"):
        return None
    left = js.get("remaining_s")
    if st == "leave-room" and isinstance(left, int) and left > CAL_MARGIN_S:
        return None                         # hours or minutes to go
    return f"the board is calibrating ({st})" + (f", {left} s left" if left else "")


def find_board(mac):
    import lab_server as ls
    mac = ls.normalise_mac(mac)
    ip = ls.neigh_lookup(mac, ls.ip_neigh_text())
    if ip is None:             # one broadcast HELLO so the board answers (lab_server.py)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            for b in ls.local_broadcasts():
                try:
                    s.sendto(b'CS11HELLO{"session": ""}', (b, 5011))
                except OSError:
                    pass
            time.sleep(1.5)
        ip = ls.neigh_lookup(mac, ls.ip_neigh_text())
    if ip is None:
        raise FetchError(f"board {mac} not found on this network")
    return ip, mac


def main(argv=None):
    ap = argparse.ArgumentParser(description="Download a Step 11 board's flash log over Wi-Fi.")
    ap.add_argument("out", help="file to write (must not exist)")
    ap.add_argument("--board", help="board IP")
    ap.add_argument("--board-mac", help="find the board by MAC")
    ap.add_argument("--port", type=int, default=5012)
    ap.add_argument("--key-file", default=KEY_FILE)
    ap.add_argument("--from-seq", type=int, default=0, help="only sectors from this seq on")
    ap.add_argument("--stream-port", type=int, default=5011,
                    help="the board's UDP stream, asked for its state first")
    a = ap.parse_args(argv)
    if not a.board and not a.board_mac:
        ap.error("give --board or --board-mac")
    if not 0 <= a.from_seq < 2 ** 32:
        ap.error("--from-seq is out of range")
    try:
        if os.path.exists(a.out):
            raise FetchError(f"refusing to overwrite {a.out}")
        key = load_key(a.key_file)
        host, mac = a.board, a.board_mac
        if not host:
            host, mac = find_board(a.board_mac)
        js = board_state(host, a.stream_port)
        why = calibrating(js)
        if why:
            raise FetchError(f"{why}: the download's traffic would go into the calibration. "
                             "Try again when it detects")
        if js is None:
            print("note: the board's state is unknown (no stream answer)", file=sys.stderr)
        tty = sys.stderr.isatty()
        data, info = fetch(host, a.port, key, a.from_seq, mac,
                           progress=(lambda n, w: print(f"\r{100 * n // w} %", end="",
                                                        file=sys.stderr)) if tty else None)
        if tty:
            print(file=sys.stderr)
    except FetchError as e:
        part = getattr(e, "partial", None)
        if part:
            with open(a.out + ".partial", "wb") as f:
                f.write(part)
            print(f"kept {len(part)} bytes in {a.out}.partial", file=sys.stderr)
        print(f"error: {e}", file=sys.stderr)
        return 1
    with open(a.out, "wb") as f:
        f.write(data)
    sectors, bad = flog_export.read_sectors(data)
    seqs = sorted(s["seq"] for s in sectors)
    info.update(sectors=len(data) // SECTOR, valid=len(sectors), rejected=bad,
                seq_first=seqs[0] if seqs else None, seq_last=seqs[-1] if seqs else None,
                seq_gaps=sum(1 for x, y in zip(seqs, seqs[1:]) if y != x + 1))
    with open(a.out + ".json", "w", encoding="utf-8") as f:
        json.dump(info, f, indent=1)
    dt = info["ended"] - info["started"]
    print(f"board {info['board_mac']} at {host}: {info['sectors']} sectors in {dt:.1f} s "
          f"({len(data) / max(dt, 1e-6) / 1024:.0f} KB/s), {info['valid']} valid, rejected {bad}, "
          f"seq {info['seq_first']}..{info['seq_last']}, gaps {info['seq_gaps']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
