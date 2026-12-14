#!/usr/bin/env python3
"""board_ctl.py - everything a Step 11 board needs, over Wi-Fi.

The boards hang on their power adapter for good; this replaces the USB cable
(firmware built with CSI_REMOTE_CTL; protocol step11_count_extender/main/
csi_ctl.h, DECISIONS D-183):

    python3 tools/count_lab/board_ctl.py status
    python3 tools/count_lab/board_ctl.py logs                    # download, export, report
    python3 tools/count_lab/board_ctl.py calibrate --at 02:00    # both boards, tonight
    python3 tools/count_lab/board_ctl.py calibrate --cancel
    python3 tools/count_lab/board_ctl.py calibrate --board b1 --at 04:00 --until 06:00 --nightly
    python3 tools/count_lab/board_ctl.py upload FIRMWARE.bin
    python3 tools/count_lab/board_ctl.py reboot --board b1

Boards are named in ~/.config/esp32c5_csi/boards, one "NAME MAC" per line;
every command takes all of them unless --board picks one (name, MAC or IP).
The key is the one flog_fetch.py uses.

upload: the image holds the Wi-Fi password and the key, so it is encrypted on
the way. It goes to one board at a time and stops at the first problem. The
tool then waits for the new firmware to join, see CSI and answer here, and
only then confirms it; without that the board goes back to the old firmware
by itself (10 min, or at its next restart).

calibrate: the board keeps detecting and calibrates once, at the given clock
time, in the room as it is then: the room must be EMPTY. The time survives a
power cut. If the board has no power at that moment it calibrates when it is
back, but never after --until (default: 4 h later); then it says "missed".
With --nightly (firmware with D-195; one board at a time, --board) the board
repeats it every day at the same time by itself, also while no laptop can
reach it: after each good calibration and after a missed night it books the
next window. --cancel ends it.

Python 3 stdlib.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import struct
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import flog_export  # noqa: E402
import flog_fetch  # noqa: E402
import shadow_report  # noqa: E402
from flog_fetch import GREETING, KEY_FILE, FetchError, _line, load_key  # noqa: E402

BOARDS_FILE = "~/.config/esp32c5_csi/boards"
LOG_ROOT = "~/ESP32C5_CSI_logs"
CHIP_ID_C5 = 23
APP_DESC_AT = 32                 # image header 24 + first segment header 8
APP_DESC_MAGIC = 0xABCD5432
PROJECT = "step11_count_extender"
CTL_MARK = b"CL11CTL1|"          # in every image that can be controlled
CHUNK = 16384


class CtlError(FetchError):
    pass


# ---- protocol ------------------------------------------------------------
def cmd_proof(key, nonce, cnonce, mac, body):
    msg = f"CL11CTL1|{nonce}|{cnonce}|{mac}|{body}".encode()
    return hmac.new(key.encode(), msg, hashlib.sha256).hexdigest()


def stream_key(key, nonce, cnonce, mac, sha_hex):
    msg = f"CL11CTL1|enc|{nonce}|{cnonce}|{mac}|{sha_hex}".encode()
    return hmac.digest(key.encode(), msg, "sha256")


def xor_stream(ek, first_block, data):
    """XOR with blocks HMAC-SHA256(ek, i as <u32>), i = first_block, ..."""
    n = len(data)
    ks = b"".join(hmac.digest(ek, struct.pack("<I", first_block + i), "sha256")
                  for i in range((n + 31) // 32))[:n]
    return (int.from_bytes(data, "little") ^ int.from_bytes(ks, "little")).to_bytes(n, "little")


def command(host, port, key, body, want_mac=None, payload=None, timeout=10.0, progress=None):
    """One command -> the board's JSON answer. Raises CtlError."""
    try:
        s = socket.create_connection((host, port), timeout=timeout)
    except OSError as e:
        raise CtlError(f"{host}:{port} does not answer ({e})") from None
    with s, s.makefile("rb") as f:
        try:
            m = GREETING.fullmatch(_line(f, "the greeting"))
            if not m:
                raise CtlError(f"{host}:{port} is not a Step 11 board")
            nonce, mac = m.group(1), m.group(2)
            if want_mac and mac != want_mac.replace(":", "").lower():
                raise CtlError(f"{host} is board {mac}, not {want_mac}")
            cnonce = secrets.token_hex(16)
            s.sendall(f"CMD {cnonce} {cmd_proof(key, nonce, cnonce, mac, body)} {body}\n".encode())
            ans = _answer(f)
            if payload is not None and ans == "READY":
                ek = stream_key(key, nonce, cnonce, mac, hashlib.sha256(payload).hexdigest())
                s.settimeout(30)
                try:
                    for o in range(0, len(payload), CHUNK):
                        s.sendall(xor_stream(ek, o // 32, payload[o:o + CHUNK]))
                        if progress:
                            progress(min(o + CHUNK, len(payload)), len(payload))
                except OSError:
                    pass                    # it stopped reading: its answer says why
                ans = _answer(f)
        except OSError as e:
            raise CtlError(f"the connection broke off ({e})") from None
    if ans == "DENIED":
        raise CtlError("the board refused: wrong key, or its firmware cannot be controlled "
                       "(built without CSI_REMOTE_CTL)")
    if ans.startswith("ERR "):
        raise CtlError(f"the board says: {ans[4:]}")
    if not ans.startswith("OK "):
        raise CtlError(f"unexpected answer {ans[:80]!r}")
    try:
        return json.loads(ans[3:])
    except ValueError:
        raise CtlError(f"unreadable answer {ans[:80]!r}") from None


def _answer(f):
    raw = f.readline(2048)
    if not raw.endswith(b"\n"):
        raise CtlError("the connection ended while waiting for the answer")
    return raw[:-1].decode("ascii", "replace")


# ---- firmware image ------------------------------------------------------
def image_info(data):
    """What the app descriptor of an ESP-IDF image says. Raises CtlError."""
    if len(data) < APP_DESC_AT + 176 or data[0] != 0xE9:
        raise CtlError("not an ESP-IDF app image")
    chip = struct.unpack_from("<H", data, 12)[0]
    d = data[APP_DESC_AT:]
    if struct.unpack_from("<I", d, 0)[0] != APP_DESC_MAGIC:
        raise CtlError("no app descriptor: is this the bootloader or a merged image?")
    text = lambda a, n: d[a:a + n].split(b"\0")[0].decode("ascii", "replace")
    return {"chip": chip, "version": text(16, 32), "project": text(48, 32),
            "time": text(96, 16) + " " + text(80, 16), "elf": d[144:176].hex()}


def check_image(data, key):
    """Refuse an image that would lock us out or cannot run. -> its info."""
    info = image_info(data)
    if info["chip"] != CHIP_ID_C5:
        raise CtlError(f"the image is for chip id {info['chip']}, not an ESP32-C5")
    if info["project"] != PROJECT:
        raise CtlError(f"the image is project {info['project']!r}, not {PROJECT}")
    if CTL_MARK not in data:
        raise CtlError("the image was built without CSI_REMOTE_CTL: it could never be updated over Wi-Fi again")
    if key.encode() not in data:
        raise CtlError("the image holds another key than the key file: it would not obey this tool")
    return info


# ---- boards --------------------------------------------------------------
def load_boards(path):
    out = {}
    try:
        with open(os.path.expanduser(path), encoding="ascii") as f:
            for line in f:
                w = line.split("#")[0].split()
                if len(w) == 2 and re.fullmatch(r"([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}", w[1]):
                    out[w[0]] = w[1].lower()
                elif w:
                    raise CtlError(f"{path}: cannot read {line.strip()!r} (one 'NAME MAC' per line)")
    except OSError:
        pass
    return out


def pick_boards(a):
    """-> [(name, host, mac or None)]"""
    known = load_boards(a.boards_file)
    if not a.board:
        if not known:
            raise CtlError(f"no boards in {a.boards_file}: one 'NAME MAC' per line, or use --board")
        want = list(known.items())
    elif a.board in known:
        want = [(a.board, known[a.board])]
    elif re.fullmatch(r"([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}", a.board):
        want = [(a.board, a.board.lower())]
    else:
        return [(a.board, a.board, None)]
    return [(n, None, mac) for n, mac in want]


def locate(host, mac):
    return host or flog_fetch.find_board(mac)[0]


def clock(t):
    return time.strftime("%a %d %b %H:%M", time.localtime(t)) if t else "-"


def describe(st, now=None):
    now = time.time() if now is None else now
    up = st["uptime_s"]
    out = [f"{st['phase']}" + (f", {st['remaining_s']} s left" if st["remaining_s"] >= 0 else "")
           + (f", present {st['present']} (motion {st['motion_sd']:+.1f}, deviation {st['dev_sd']:+.1f} sigma)"
              if st["phase"] == "detect" else "")
           + ("" if st["csi"] else ", NO CSI ARRIVING"),
           f"firmware {st['elf'][:8]} in {st['slot']}"
           + (f", NOT CONFIRMED ({st['confirm_left_s']} s left)" if st["unconfirmed"] else ", confirmed"),
           f"up {up // 3600} h {up % 3600 // 60} min, rssi {st['rssi']}, free heap {st['heap'] // 1024} KB",
           f"log {'on' if st['log_on'] else 'OFF'}, {st['log_sectors']} sectors, "
           f"lost {st['log_lost']}, errors {st['log_errors']}"]
    out.append(baseline_line(st))
    if not st["clock"]:
        out.append("NO CLOCK (SNTP has not answered)")
    elif abs(st["clock"] - now) > 30:
        out.append(f"clock is {st['clock'] - now:+.0f} s off")
    res = st["cal_result"]
    last = clock(st["cal_last"]) if st["cal_last"] else "not recorded"
    if res == "missed":                  # cal_last is still the one before
        out.append(f"THE SCHEDULED CALIBRATION WAS MISSED (no power, clock or CSI in its window); last one {last}")
    else:
        out.append(f"last calibration {last}" + (f" ({res})" if res != "none" else ""))
    every = st.get("cal_every") or 0            # D-195; older firmware: absent
    out.append(f"next calibration {clock(st['cal_at'])} (not after {clock(st['cal_until'])})"
               + (f", then {repeat_text(every)} (set on the board)" if every else "")
               if st["cal_at"] else "no calibration scheduled")
    return out


def repeat_text(every):
    return "every night" if every == 86400 else f"every {every / 3600:g} h"



def baseline_line(st):
    """D-184 status keys: the baseline of the board's last BASE record (the
    one it detects with; during a calibration still the previous one) and
    the re-anchor shadow (log only). Firmware before D-184 does not send
    them."""
    if "base_m_mean" not in st:
        return "baseline numbers: not reported by this firmware (before D-184)"
    if st["base_m_mean"] is None:
        text = "baseline: none yet"
    else:
        text = (f"baseline{' (the previous one: calibrating now)' if st.get('busy') else ''} "
                f"M {st['base_m_mean']:.4f} +/- {st['base_m_std']:.4f}, "
                f"D {st['base_d_mean']:.4f} +/- {st['base_d_std']:.4f}, {st['base_nsel']} subcarriers")
    if st.get("ra_L") is None:
        return text + "; re-anchor shadow off"
    last = clock(st["ra_t"]) if st.get("ra_t") else "none yet"
    return text + (f"; re-anchor shadow L {st['ra_L']:+.2f} S {st['ra_S']:.2f} (log only; last anchor {last})")


# ---- commands ------------------------------------------------------------
def do_status(a, key, boards):
    rc = 0
    for name, host, mac in boards:
        try:
            h = locate(host, mac)
            st = command(h, a.port, key, "status", mac)
        except FetchError as e:
            print(f"{name}: {e}")
            rc = 1
            continue
        if a.json:
            print(json.dumps({"board": name, "host": h, **st}))
        else:
            print(f"{name} ({mac or h}) at {h}")
            for line in describe(st):
                print("   " + line)
    return rc


def next_time(hhmm, now):
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", hhmm)
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise CtlError(f"{hhmm!r} is not HH:MM")
    t = dt.datetime.fromtimestamp(now).replace(hour=int(m.group(1)), minute=int(m.group(2)),
                                               second=0, microsecond=0)
    if t.timestamp() <= now:
        t += dt.timedelta(days=1)
    return int(t.timestamp())


def do_calibrate(a, key, boards):
    now = time.time()
    if a.cancel:
        body = "cal 0 0"
    else:
        if (a.at is None) == (a.in_s is None):
            raise CtlError("give --at HH:MM or --in SECONDS (or --cancel)")
        at = next_time(a.at, now) if a.at else int(now) + a.in_s
        until = next_time(a.until, at) if a.until else at + 4 * 3600
        body = f"cal {at} {until}"
        if a.nightly:
            # one board at a time: a nightly calibration on the wrong board
            # (e.g. one testing the D-184 re-anchor) cannot be undone
            if not a.board:
                raise CtlError("--nightly needs --board (one board at a time)")
            if until - at >= 86400:
                raise CtlError("--nightly needs a window shorter than a day")
            body += " 86400"
    rc = 0
    for name, host, mac in boards:
        try:
            r = command(locate(host, mac), a.port, key, body, mac)
        except FetchError as e:
            if a.nightly and "usage: cal <at> <until>" in str(e) and "<every>" not in str(e):
                e = "its firmware has no nightly calibration (before D-195); nothing was changed"
            print(f"{name}: {e}")
            rc = 1
            continue
        every = r.get("cal_every") or 0
        print(f"{name}: " + (f"calibrates {clock(r['cal_at'])}, not after {clock(r['cal_until'])}"
                             + (f", then {repeat_text(every)}" if every else "")
                             + ". The room must be empty then." if r["cal_at"] else "no calibration scheduled"))
    return rc


def do_reboot(a, key, boards):
    rc = 0
    for name, host, mac in boards:
        try:
            command(locate(host, mac), a.port, key, "reboot", mac)
            print(f"{name}: restarting")
        except FetchError as e:
            print(f"{name}: {e}")
            rc = 1
    return rc


def flashes_for(name, index):
    """b1 -> 1, b2 -> 2 (the digits in the name), else its place in the list."""
    m = re.search(r"\d+", name)
    n = int(m.group()) if m else index + 1
    return n if 1 <= n <= 9 else index % 9 + 1


def do_identify(a, key, boards):
    """Flash each board's RGB LED its number of times (D-186), one board
    after the other unless --together."""
    rc = 0
    for i, (name, host, mac) in enumerate(boards):
        n = 0 if a.off else flashes_for(name, i)
        try:
            command(locate(host, mac), a.port, key, f"led {n} {a.seconds}", mac)
        except FetchError as e:
            msg = str(e)
            if "unknown command" in msg:
                msg = "its firmware has no LED control (needs the D-186 image)"
            print(f"{name}: {msg}")
            rc = 1
            continue
        if a.off:
            print(f"{name}: LED back to the detector's colour")
            continue
        print(f"{name}: flashing WHITE {n} time{'s' if n > 1 else ''}, pause, repeat, for {a.seconds} s")
        if not a.together and i < len(boards) - 1:
            time.sleep(a.seconds)
    return rc


def wait_status(host, mac, port, key, good, limit, poll=3.0):
    """Poll status until good(st) is true. -> the last status, or None."""
    end, st = time.time() + limit, None
    while time.time() < end:
        try:
            h = host
            if mac:
                try:
                    h = locate(None, mac)      # DHCP may have moved it
                except FetchError:
                    pass
            st = command(h, port, key, "status", mac, timeout=4.0)
            if good(st):
                return st
        except FetchError:
            pass
        time.sleep(poll)
    return st


def upload_one(a, key, name, host, mac, data, info):
    h = locate(host, mac)
    st = command(h, a.port, key, "status", mac)
    old = st["elf"]
    if old == info["elf"] and not a.force:
        print(f"{name}: already runs {old[:8]}")
        return
    if len(data) > st["slot_size"]:
        raise CtlError(f"the image ({len(data)} B) does not fit the slot ({st['slot_size']} B)")
    sha = hashlib.sha256(data).hexdigest()
    print(f"{name}: sending {info['elf'][:8]} ({len(data) // 1024} KB) over {old[:8]} in {st['slot']} ...", flush=True)
    t0 = time.time()
    tty = sys.stderr.isatty()
    r = command(h, a.port, key, f"fw {len(data)} {sha}", mac, payload=data, timeout=60.0,
                progress=(lambda n, w: print(f"\r{100 * n // w} %", end="", file=sys.stderr)) if tty else None)
    print(f"{name}: written to {r['slot']} in {time.time() - t0:.1f} s, restarting", flush=True)
    if a.no_confirm:
        print(f"{name}: NOT confirming (--no-confirm): it goes back to {old[:8]} within 10 min")
        return
    time.sleep(a.settle)
    st = wait_status(h, mac, a.port, key,
                     lambda s: s["elf"] == info["elf"] and s["slot"] == r["slot"] and s["csi"]
                     and s["phase"] not in ("boot", "lock"), a.wait)
    if st is None:
        raise CtlError("the board has not come back. It returns to the old firmware by itself within 10 min; "
                       "run status then")
    if st["slot"] != r["slot"]:
        raise CtlError(f"the board went back to its old firmware ({st['elf'][:8]})")
    if not st["csi"] or st["phase"] in ("boot", "lock"):
        raise CtlError("the new firmware answers but gets no CSI: not confirmed, it will go back by itself")
    command(h if not mac else locate(None, mac), a.port, key, "confirm", mac)
    st = command(h if not mac else locate(None, mac), a.port, key, "status", mac)
    if st["unconfirmed"] or st["elf"] != info["elf"]:
        raise CtlError("the confirmation did not hold")
    print(f"{name}: runs {st['elf'][:8]} from {st['slot']}, confirmed; {st['phase']}")


def do_upload(a, key, boards):
    with open(a.image, "rb") as f:
        data = f.read()
    info = check_image(data, key)
    for name, host, mac in boards:
        try:
            upload_one(a, key, name, host, mac, data, info)
        except FetchError as e:
            print(f"{name}: {e}")
            if len(boards) > 1:
                print("stopped here; boards after this one were not touched")
            return 1
    return 0


def do_logs(a, key, boards):
    stamp = time.strftime("%Y-%m-%d_%H%M%S")
    out = os.path.join(os.path.expanduser(a.out or os.path.join(LOG_ROOT, "wifi_logs")), stamp)
    os.makedirs(out)
    rc, sessions = 0, []
    for name, host, mac in boards:
        dump = os.path.join(out, f"{name.replace(':', '')}_flog.bin")
        try:
            h = locate(host, mac)
            args = [dump, "--board", h, "--port", str(a.port), "--key-file", a.key_file,
                    "--stream-port", str(a.stream_port)]
            if mac:
                args += ["--board-mac", mac]
            if flog_fetch.main(args):
                rc = 1
                continue
            sess = dump[:-len("_flog.bin")] + "_session"
            flog_export.main([dump, sess, "--board-ip", h, "--empty-window", a.empty_window])
            sessions.append(sess)
        except (FetchError, SystemExit, ValueError) as e:
            print(f"{name}: {e}")
            rc = 1
    if sessions:
        rep = os.path.join(out, "report.md")
        win = shadow_report.parse_window(a.empty_window)
        text = shadow_report.to_markdown([shadow_report.analyse(s, win) for s in sessions], a.empty_window)
        with open(rep, "w", encoding="utf-8") as f:
            f.write(text + "\n")
        print("\n" + text)
    print(f"\nkept in {out}")
    return rc


def main(argv=None):
    ap = argparse.ArgumentParser(description="Control Step 11 boards over Wi-Fi.")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--board", help="one board: a name from the boards file, a MAC or an IP (default: all)")
    common.add_argument("--port", type=int, default=5012)
    common.add_argument("--key-file", default=KEY_FILE)
    common.add_argument("--boards-file", default=BOARDS_FILE)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("status", parents=[common], help="what each board is doing")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=do_status)
    p = sub.add_parser("logs", parents=[common], help="download the logs, export them, report on the night")
    p.add_argument("--out", help=f"parent folder (default {LOG_ROOT}/wifi_logs)")
    p.add_argument("--empty-window", default="00:00-08:00", help="HH:MM-HH:MM assumed empty")
    p.add_argument("--stream-port", type=int, default=5011)
    p.set_defaults(fn=do_logs)
    p = sub.add_parser("calibrate", parents=[common], help="calibrate once at a clock time (empty room!)")
    p.add_argument("--at", help="HH:MM, the next time the clock shows it")
    p.add_argument("--in", dest="in_s", type=int, help="seconds from now")
    p.add_argument("--until", help="HH:MM, never start after this (default: 4 h later)")
    p.add_argument("--cancel", action="store_true", help="also ends --nightly")
    p.add_argument("--nightly", action="store_true",
                   help="repeat every day at that time, kept by the board itself (D-195 firmware; needs --board)")
    p.set_defaults(fn=do_calibrate)
    p = sub.add_parser("upload", parents=[common], help="new firmware, one board after the other")
    p.add_argument("image", help="step11_count_extender.bin")
    p.add_argument("--force", action="store_true", help="also when the board already runs it")
    p.add_argument("--no-confirm", action="store_true", help="test the rollback: never confirm")
    p.add_argument("--wait", type=float, default=150.0, help="seconds for the new firmware to come up")
    p.add_argument("--settle", type=float, default=8.0, help=argparse.SUPPRESS)
    p.set_defaults(fn=do_upload)
    p = sub.add_parser("reboot", parents=[common], help="restart")
    p.set_defaults(fn=do_reboot)
    p = sub.add_parser("identify", parents=[common],
                       help="flash the RGB LED: board 1 once, board 2 twice (D-186 firmware)")
    p.add_argument("--seconds", type=int, default=20, help="per board (max 300)")
    p.add_argument("--together", action="store_true", help="all boards at once")
    p.add_argument("--off", action="store_true", help="stop flashing now")
    p.set_defaults(fn=do_identify)
    a = ap.parse_args(argv)
    try:
        return a.fn(a, load_key(a.key_file), pick_boards(a))
    except (FetchError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
