#!/usr/bin/env python3
"""People-count trainer for the ESP32-C5 CSI counting lab (experimental).

Reads lab-server session folders (contract D: meta.json, csi.bin,
labels.jsonl, layout.json), cuts the CSI stream into windows, labels each
window with the count the user marked, and trains / evaluates small numpy
models that guess the number of people (classes 0, 1, 2, 3+ by default).

    python3 tools/count_lab/count_train.py SESSION_DIR [SESSION_DIR ...]
        [--window 5] [--hop 1] [--source ap|all] [--max-class 3]
        [--max-gap 1] [--out REPORT_DIR] [--save-model model.json] [--model logreg]
    python3 tools/count_lab/count_train.py --predict model.json SESSION_DIR

A SESSION_DIR without csi.bin whose sub-folders hold sessions (e.g. the
count_lab root) is expanded to those sub-folders.

Evaluation is leave-one-SESSION-out and, when the sessions span two or more
dates, leave-one-DAY-out. Windows are never split at random: adjacent windows
overlap and share people, so a random split leaks. Every result is printed
next to a majority-class baseline; a model that does not beat it is reported
as such. Nothing here is a product accuracy until it is scored on days the
model never saw.

stdlib + numpy only. Session records are read through csi_record.py (same
folder).
"""

import argparse
import bisect
import datetime
import json
import math
import os
import re
import sys

import numpy as np

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import csi_record  # noqa: E402  (tools/count_lab/csi_record.py)

MODEL_VERSION = 1
REPORT_VERSION = 1
DEFAULT_ROOT = os.path.join(os.path.expanduser("~"), "ESP32C5_CSI_logs",
                            "count_lab")

FLAG_UPSTREAM_AP = 0x01

# Spectral bands (Hz) of the subcarrier-mean amplitude.
BANDS = ((0.1, 0.5), (0.5, 2.0), (2.0, 5.0))
RESAMPLE_HZ = 20.0  # uniform grid for the FFT; Nyquist 10 Hz > 5 Hz band edge
N_EIG = 3

FEATURE_NAMES = [
    "log_std_sess",     # mean over subcarriers of temporal std, amp / session median
    "log_std_frame",    # same, amp / per-frame mean (AGC-invariant)
    "log_diff_sess",    # mean |first difference| on the 20 Hz grid, amp / session median
    "log_diff_frame",   # same, amp / per-frame mean
    "log_band_0p1_0p5",
    "log_band_0p5_2",
    "log_band_2_5",
    "eig_frac1",        # top eigenvalue fractions of the subcarrier covariance
    "eig_frac2",
    "eig_frac3",
    "rate_hz",
    "rssi_mean",
    "rssi_std",
    "js_motion_sd",     # mean of the firmware's JSON motion_sd (JS11), if any
    "js_dev_sd",        # mean of the firmware's JSON dev_sd (JS11), if any
]

MODEL_KINDS = ("majority", "centroid", "logreg", "ordinal")

# ds["walking"] value of a window in which the walking count changed: such
# windows are left out of both by_walking buckets.
WALKING_MIXED = -1

WARNING_FMT = ("trained on {n} sessions, {m} days; not a product accuracy "
               "until scored on unseen days")


class CountLabError(Exception):
    """A user-facing error (bad input, missing data, bad csi_record)."""


# ---------------------------------------------------------------------------
# csi_record adapter: the only place that knows csi_record's header keys
# ---------------------------------------------------------------------------

_HDR_KEYS = {
    "flags": ("flags",),
    "rssi": ("rssi",),
    "t_us": ("t_us",),
    "fwi": ("first_word_invalid", "fwi"),
    "csi_len": ("csi_len",),
}


def _hget(header, name, required=True):
    for key in _HDR_KEYS[name]:
        if key in header:
            return header[key]
    if required:
        raise CountLabError(
            "csi_record.iter_records header has no %r field (tried %s); its "
            "keys are %s. count_train.py's adapter (_HDR_KEYS) must be "
            "updated to match csi_record.py." %
            (name, list(_HDR_KEYS[name]), sorted(header)))
    return None


def _csi_bytes(header, payload):
    if not isinstance(payload, (bytes, bytearray, memoryview)):
        raise CountLabError("csi_record gave a CS11 payload of type %s, "
                            "expected bytes" % type(payload).__name__)
    raw = bytes(payload)
    n = _hget(header, "csi_len", required=False)
    # Accept a module that hands back the whole datagram instead of the CSI.
    if raw[:4] == b"CS11" and n is not None and len(raw) == 32 + int(n):
        raw = raw[32:]
    return raw


def read_frames(session_dir):
    """Adapter over csi_record.iter_records.

    Returns (frames, js, stats): frames = list of dicts with host_t, flags,
    rssi, t_us, fwi, raw (CSI bytes); js = list of (host_t, dict).
    """
    frames, js = [], []
    stats = {"cs11": 0, "js11": 0, "bad": 0}
    try:  # the lab's csi_record skips unparseable records unless asked
        records = csi_record.iter_records(session_dir, include_bad=True)
    except TypeError:
        records = csi_record.iter_records(session_dir)
    for rec in records:
        host_t, kind, header, payload = rec
        if kind == "CS11":
            if not isinstance(header, dict):
                raise CountLabError("csi_record gave a CS11 record without "
                                    "a header dict")
            stats["cs11"] += 1
            frames.append({
                "host_t": float(host_t),
                "flags": int(_hget(header, "flags")),
                "rssi": float(_hget(header, "rssi")),
                "t_us": int(_hget(header, "t_us")),
                "fwi": int(_hget(header, "fwi")),
                "raw": _csi_bytes(header, payload),
            })
        elif kind == "JS11":
            stats["js11"] += 1
            if isinstance(payload, dict) and host_t is not None:
                js.append((float(host_t), payload))
        else:
            stats["bad"] += 1
    return frames, js, stats


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------

_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})_\d{6}")


def session_date(session_dir, meta, first_t=None):
    m = _DATE_RE.match(os.path.basename(os.path.normpath(session_dir)))
    if m:
        return m.group(1)
    started = meta.get("started") if isinstance(meta, dict) else None
    for t in (started, first_t):
        if isinstance(t, (int, float)) and math.isfinite(t):
            return datetime.datetime.fromtimestamp(t).strftime("%Y-%m-%d")
    return "unknown"


def align_times(host_t, t_us):
    """Board timestamps mapped onto host time.

    Labels are in host time, so windows are cut in host time; t_us gives
    cleaner spacing inside a window than UDP arrival times. The stream is
    split where t_us steps back (board reboot / wrap) or disagrees with the
    host clock by > 2 s; each piece gets offset = median(host - board).
    """
    ht = np.asarray(host_t, dtype=np.float64)
    tu = np.asarray(t_us, dtype=np.float64) * 1e-6
    out = ht.copy()
    n = len(ht)
    if n < 2:
        return out
    d_tu = np.diff(tu)
    d_ht = np.diff(ht)
    brk = np.where((d_tu < 0) | (np.abs(d_tu - d_ht) > 2.0))[0] + 1
    edges = np.concatenate(([0], brk, [n]))
    for a, b in zip(edges[:-1], edges[1:]):
        if b - a < 2:
            continue
        off = np.median(ht[a:b] - tu[a:b])
        out[a:b] = tu[a:b] + off
    return out


def _load_labels_safe(session_dir):
    try:
        labels = csi_record.load_labels(session_dir)
    except (OSError, ValueError):
        return []
    out = []
    for e in labels or []:
        if not isinstance(e, dict):
            continue
        t = e.get("t")
        if isinstance(t, (int, float)) and math.isfinite(t):
            out.append(e)
    out.sort(key=lambda e: e["t"])
    return out


def _load_meta_safe(session_dir):
    try:
        meta = csi_record.load_meta(session_dir)
    except (OSError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


def _num(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    v = float(v)
    return v if math.isfinite(v) else None


class Session:
    """One session folder decoded into arrays."""

    def __init__(self, path, source="ap"):
        if source not in ("ap", "all"):
            raise CountLabError("source must be 'ap' or 'all'")
        if not os.path.isfile(os.path.join(path, "csi.bin")):
            raise CountLabError("%s: no csi.bin" % path)
        self.path = os.path.abspath(path)
        self.name = os.path.basename(os.path.normpath(path))
        self.source = source
        self.meta = _load_meta_safe(path)
        self.labels = _load_labels_safe(path)
        self._label_t = [e["t"] for e in self.labels]

        frames, js, stats = read_frames(path)
        self.stats = dict(stats)
        if source == "ap":
            frames = [f for f in frames if f["flags"] & FLAG_UPSTREAM_AP]
        self.stats["selected"] = len(frames)

        # Decode, then lock to the most common (csi_len, decoded length):
        # different frame types give incompatible subcarrier sets.
        dec = []
        for f in frames:
            a = np.asarray(csi_record.decode_amplitude(f["raw"], f["fwi"]),
                           dtype=np.float32).ravel()
            dec.append(a)
        shapes = {}
        for f, a in zip(frames, dec):
            k = (len(f["raw"]), len(a))
            shapes[k] = shapes.get(k, 0) + 1
        self.shape_counts = {"%d B -> %d sc" % k: v
                             for k, v in sorted(shapes.items())}
        if shapes:
            lock = max(shapes.items(), key=lambda kv: (kv[1], kv[0]))[0]
        else:
            lock = (0, 0)
        self.csi_len, self.nsub = lock
        keep = [i for i, (f, a) in enumerate(zip(frames, dec))
                if (len(f["raw"]), len(a)) == lock and len(a) > 0]
        self.stats["used"] = len(keep)

        if keep:
            host_t = np.array([frames[i]["host_t"] for i in keep])
            t_us = np.array([frames[i]["t_us"] for i in keep],
                            dtype=np.float64)
            order = np.argsort(host_t, kind="stable")
            host_t, t_us = host_t[order], t_us[order]
            t = align_times(host_t, t_us)
            order2 = np.argsort(t, kind="stable")
            idx = [keep[i] for i in order[order2]]
            self.t = t[order2]
            self.amp = np.vstack([dec[i] for i in idx]).astype(np.float32)
            self.rssi = np.array([frames[i]["rssi"] for i in idx],
                                 dtype=np.float64)
            med = np.median(self.amp, axis=0).astype(np.float64)
            floor = max(1e-6, 1e-3 * float(np.median(med)) if med.size else 1e-6)
            self.amp_median = np.maximum(med, floor)
        else:
            self.t = np.zeros(0)
            self.amp = np.zeros((0, 0), dtype=np.float32)
            self.rssi = np.zeros(0)
            self.amp_median = np.zeros(0)

        js_t, js_m, js_d = [], [], []
        self.firmware = None
        for t, d in js:
            js_t.append(t)
            js_m.append(_num(d.get("motion_sd")))
            js_d.append(_num(d.get("dev_sd")))
        jt = np.array(js_t, dtype=np.float64)
        o = np.argsort(jt, kind="stable")
        self.js_t = jt[o]
        self.js_m = np.array([np.nan if v is None else v for v in js_m],
                             dtype=np.float64)[o] if js_m else np.zeros(0)
        self.js_d = np.array([np.nan if v is None else v for v in js_d],
                             dtype=np.float64)[o] if js_d else np.zeros(0)

        first = float(self.t[0]) if len(self.t) else None
        self.date = session_date(path, self.meta, first)

    # -- labelling (contract D) --------------------------------------------

    def window_label(self, t0, t1):
        """(count, walking, reason). count None = window dropped, reason why.

        Label in force at t0 = last "set" at or before t0, unless a "stop"
        came after it. Dropped when that count is null, or when a "stop" or a
        "set" with a different count falls inside (t0, t1). A "set" inside
        that keeps the count but changes the walking number leaves the count
        label valid and returns walking None (mixed).
        """
        labels = self.labels
        i = bisect.bisect_right(self._label_t, t0)
        cur = None
        for e in labels[:i]:
            ev = e.get("event", "set")  # as csi_record.label_at
            if ev == "set":
                cur = e
            elif ev == "stop":
                cur = None
        if cur is None:
            return None, None, "unlabelled"
        c = cur.get("count")
        if isinstance(c, bool) or not isinstance(c, (int, float)) or \
                not math.isfinite(c) or c < 0:
            return None, None, "count null"
        c = int(round(c))

        def _walk(e):
            w = e.get("walking")
            return int(w) if isinstance(w, (int, float)) and \
                not isinstance(w, bool) and math.isfinite(w) else 0

        w = _walk(cur)
        mixed = False
        j = bisect.bisect_left(self._label_t, t1)
        for e in labels[i:j]:
            if e["t"] <= t0:
                continue
            ev = e.get("event", "set")
            if ev == "stop":
                return None, None, "stop inside window"
            if ev == "set":
                c2 = e.get("count")
                if isinstance(c2, bool) or not isinstance(c2, (int, float)) \
                        or int(round(c2)) != c:
                    return None, None, "count changes inside window"
                if _walk(e) != w:
                    mixed = True
        return c, (None if mixed else w), None


def expand_session_dirs(paths):
    out = []
    for p in paths:
        if os.path.isfile(os.path.join(p, "csi.bin")):
            out.append(p)
            continue
        if os.path.isdir(p):
            subs = sorted(os.path.join(p, d) for d in os.listdir(p)
                          if os.path.isfile(os.path.join(p, d, "csi.bin")))
            if subs:
                out.extend(subs)
                continue
        raise CountLabError("%s: not a session folder (no csi.bin) and no "
                            "session sub-folders" % p)
    return out


# ---------------------------------------------------------------------------
# Features
# ---------------------------------------------------------------------------

def _log(x):
    return math.log10(x + 1e-6)


def window_features(sess, i0, i1, t0, t1):
    """Feature vector (len(FEATURE_NAMES)) for frames [i0, i1)."""
    window = t1 - t0
    A = sess.amp[i0:i1].astype(np.float64)
    tt = sess.t[i0:i1]
    n = A.shape[0]
    f = np.full(len(FEATURE_NAMES), np.nan)
    An = A / sess.amp_median
    fm = A.mean(axis=1, keepdims=True)
    Af = A / np.maximum(fm, 1e-9)

    f[0] = _log(float(np.mean(np.std(An, axis=0))))
    f[1] = _log(float(np.mean(np.std(Af, axis=0))))

    # First differences and band energies are taken on a uniform
    # RESAMPLE_HZ grid (linear interpolation), so they do not depend on the
    # packet rate (a raw per-frame difference shrinks as the rate grows).
    N = int(round(window * RESAMPLE_HZ))
    if n >= 4 and N >= 8:
        grid = t0 + np.arange(N) / RESAMPLE_HZ
        for col, M in ((2, An), (3, Af)):
            d = 0.0
            for k in range(M.shape[1]):
                d += float(np.mean(np.abs(np.diff(np.interp(grid, tt,
                                                            M[:, k])))))
            f[col] = _log(d / M.shape[1])
        # Band energies of the subcarrier-mean (session-normalised)
        # amplitude, Hann-windowed.
        y = np.interp(grid, tt, An.mean(axis=1))
        y = y - y.mean()
        win = np.hanning(N)
        P = np.abs(np.fft.rfft(y * win)) ** 2 / float(np.sum(win * win))
        fr = np.fft.rfftfreq(N, 1.0 / RESAMPLE_HZ)
        for k, (lo, hi) in enumerate(BANDS):
            f[4 + k] = math.log10(float(np.sum(P[(fr >= lo) & (fr < hi)]))
                                  + 1e-12)

    if n >= 3 and A.shape[1] >= 2:
        X = Af - Af.mean(axis=0)
        C = X.T @ X / (n - 1)
        ev = np.linalg.eigvalsh(C)[::-1]
        tot = float(np.sum(np.clip(ev, 0, None)))
        if tot > 0:
            for k in range(min(N_EIG, len(ev))):
                f[7 + k] = max(0.0, float(ev[k])) / tot

    f[10] = n / window
    r = sess.rssi[i0:i1]
    f[11] = float(np.mean(r))
    f[12] = float(np.std(r))

    if len(sess.js_t):
        j0 = int(np.searchsorted(sess.js_t, t0, "left"))
        j1 = int(np.searchsorted(sess.js_t, t1, "left"))
        if j1 > j0:
            for col, arr in ((13, sess.js_m), (14, sess.js_d)):
                v = arr[j0:j1]
                v = v[np.isfinite(v)]
                if v.size:
                    f[col] = float(np.mean(v))
    return f


def session_windows(sess, window, hop, min_rate, labelled_only=True,
                    max_gap=None):
    """Cut a session into windows.

    Returns (rows, dropped): rows = list of dicts (t0, t1, x, count,
    walking); dropped = {reason: n}. With labelled_only=False every window
    with enough frames is returned (count None where unlabelled).

    max_gap (s): a window with a hole in the stream longer than this
    (board outage, Wi-Fi drop, reboot; edges of the window included) is
    dropped as "gap in stream": a hole looks like a quieter, emptier room.
    None = no check (models saved before this option).
    """
    rows, dropped = [], {}
    if len(sess.t) == 0 or window <= 0 or hop <= 0:
        return rows, dropped
    start = math.floor(float(sess.t[0]))
    end = float(sess.t[-1])
    min_frames = max(3, int(math.ceil(min_rate * window)))
    k = 0
    while True:
        t0 = start + k * hop
        t1 = t0 + window
        if t1 > end + 1e-9:
            break
        k += 1
        count, walking, reason = sess.window_label(t0, t1)
        if count is None and labelled_only:
            dropped[reason] = dropped.get(reason, 0) + 1
            continue
        i0 = int(np.searchsorted(sess.t, t0, "left"))
        i1 = int(np.searchsorted(sess.t, t1, "left"))
        if i1 - i0 < min_frames:
            dropped["too few frames"] = dropped.get("too few frames", 0) + 1
            continue
        if max_gap is not None:
            tt = sess.t[i0:i1]
            hole = float(np.max(np.diff(np.concatenate(([t0], tt, [t1])))))
            if hole > max_gap:
                dropped["gap in stream"] = dropped.get("gap in stream", 0) + 1
                continue
        rows.append({"t0": t0, "t1": t1,
                     "x": window_features(sess, i0, i1, t0, t1),
                     "count": count, "walking": walking,
                     "label_reason": reason})
    return rows, dropped


def label_segments(counts):
    """Number of contiguous runs per count value (independent-ish samples)."""
    segs = {}
    prev = object()
    for c in counts:
        if c != prev:
            segs[c] = segs.get(c, 0) + 1
            prev = c
    return segs


def build_dataset(sessions, window, hop, min_rate, max_class, max_gap=None):
    X, y_raw, walk, grp, t0s = [], [], [], [], []
    info = []
    for gi, s in enumerate(sessions):
        rows, dropped = session_windows(s, window, hop, min_rate, True,
                                        max_gap=max_gap)
        cls = {}
        for r in rows:
            X.append(r["x"])
            y_raw.append(r["count"])
            walk.append(WALKING_MIXED if r["walking"] is None
                        else r["walking"])
            grp.append(gi)
            t0s.append(r["t0"])
            c = min(r["count"], max_class)
            cls[c] = cls.get(c, 0) + 1
        info.append({
            "name": s.name, "path": s.path, "date": s.date,
            "records": s.stats, "csi_shapes": s.shape_counts,
            "csi_len": s.csi_len, "nsub": s.nsub,
            "js11_with_values": int(np.sum(np.isfinite(s.js_m)))
            if len(s.js_m) else 0,
            "windows_kept": len(rows), "windows_dropped": dropped,
            "class_windows": {class_name(k, max_class): v
                              for k, v in sorted(cls.items())},
            "label_segments": {class_name(k, max_class): v for k, v in sorted(
                label_segments([min(r["count"], max_class)
                                for r in rows]).items())},
            "label_events": len(s.labels),
        })
    F = len(FEATURE_NAMES)
    ds = {
        "X": np.array(X, dtype=np.float64).reshape(-1, F),
        "y_raw": np.array(y_raw, dtype=np.int64),
        "y": np.minimum(np.array(y_raw, dtype=np.int64), max_class),
        "walking": np.array(walk, dtype=np.int64),
        "group": np.array(grp, dtype=np.int64),
        "t0": np.array(t0s, dtype=np.float64),
    }
    return ds, info


def class_name(c, max_class):
    return "%d+" % c if c >= max_class else str(c)


# ---------------------------------------------------------------------------
# Models (numpy only)
# ---------------------------------------------------------------------------

Z_CLIP = 10.0  # standardised features are clipped to +-Z_CLIP


class Standardiser:
    """Mean/std per column from training data; NaN -> training mean.

    z-scores are clipped to +-Z_CLIP: a feature that hardly varied in
    training (e.g. packet rate) must not swamp the others on a new session.
    """

    def __init__(self, mean=None, std=None, used=None):
        self.mean = None if mean is None else np.asarray(mean, float)
        self.std = None if std is None else np.asarray(std, float)
        if used is None and self.mean is not None:
            used = [True] * len(self.mean)
        self.used = None if used is None else np.asarray(used, dtype=bool)

    def fit(self, X):
        F = X.shape[1]
        self.mean = np.zeros(F)
        self.std = np.ones(F)
        self.used = np.zeros(F, dtype=bool)  # False: no data in training
        for j in range(F):
            v = X[:, j]
            v = v[np.isfinite(v)]
            if v.size:
                self.used[j] = True
                self.mean[j] = float(np.mean(v))
                sd = float(np.std(v))
                self.std[j] = sd if sd > 1e-12 else 1.0
        return self

    def transform(self, X):
        Z = (X - self.mean) / self.std
        Z[~np.isfinite(Z)] = 0.0
        Z[:, ~self.used] = 0.0
        return np.clip(Z, -Z_CLIP, Z_CLIP)


def _balanced_weights(y, classes):
    w = np.ones(len(y))
    present = [c for c in classes if np.any(y == c)]
    for c in present:
        m = y == c
        w[m] = len(y) / (len(present) * float(np.sum(m)))
    return w


def fit_model(kind, Z, y, classes, l2=0.01, iters=2000, balance=True):
    classes = [int(c) for c in classes]
    if len(y) == 0:
        raise CountLabError("no training windows")
    vals, cnt = np.unique(y, return_counts=True)
    majority = int(vals[np.argmax(cnt)])
    if kind == "majority":
        return {"kind": "majority", "classes": classes, "class": majority}
    if kind == "centroid":
        cents = {}
        for c in classes:
            m = y == c
            if np.any(m):
                cents[str(c)] = Z[m].mean(axis=0).tolist()
        return {"kind": "centroid", "classes": classes, "centroids": cents,
                "majority": majority}
    sw = _balanced_weights(y, classes) if balance else np.ones(len(y))
    n, d = Z.shape
    if kind == "logreg":
        C = len(classes)
        Y = np.zeros((n, C))
        for k, c in enumerate(classes):
            Y[y == c, k] = 1.0
        W = np.zeros((d, C))
        b = np.zeros(C)
        # Step 1/L: the softmax cross-entropy gradient is Lipschitz with
        # L <= 0.5 * lambda_max(Z' S Z / n) + l2 (bias included).
        Zb = np.hstack([Z, np.ones((n, 1))])
        lam = float(np.linalg.eigvalsh((Zb * sw[:, None]).T @ Zb / n)[-1])
        lr = 1.0 / (0.5 * lam + l2 + 1e-12)
        for _ in range(iters):
            S = Z @ W + b
            S -= S.max(axis=1, keepdims=True)
            P = np.exp(S)
            P /= P.sum(axis=1, keepdims=True)
            G = (P - Y) * sw[:, None] / n
            gW = Z.T @ G + l2 * W
            gb = G.sum(axis=0)
            W -= lr * gW
            b -= lr * gb
        return {"kind": "logreg", "classes": classes, "W": W.tolist(),
                "b": b.tolist(), "l2": l2, "iters": iters,
                "balanced": bool(balance), "majority": majority}
    if kind == "ordinal":
        # Ridge regression on the (capped) count, prediction rounded.
        Zb = np.hstack([Z, np.ones((n, 1))])
        R = l2 * n * np.eye(d + 1)
        R[d, d] = 0.0
        A = (Zb * sw[:, None]).T @ Zb + R
        rhs = (Zb * sw[:, None]).T @ y.astype(float)
        w = np.linalg.lstsq(A, rhs, rcond=None)[0]
        return {"kind": "ordinal", "classes": classes, "w": w[:d].tolist(),
                "b": float(w[d]), "l2": l2, "balanced": bool(balance),
                "majority": majority}
    raise CountLabError("unknown model kind %r" % kind)


def predict_model(m, Z):
    """(pred classes int array, proba array or None)."""
    classes = np.array(m["classes"], dtype=np.int64)
    n = Z.shape[0]
    kind = m["kind"]
    if kind == "majority":
        return np.full(n, m["class"], dtype=np.int64), None
    if kind == "centroid":
        keys = sorted(m["centroids"], key=int)
        if not keys:
            return np.full(n, m["majority"], dtype=np.int64), None
        Cm = np.array([m["centroids"][k] for k in keys])
        d2 = ((Z[:, None, :] - Cm[None, :, :]) ** 2).sum(axis=2)
        return np.array([int(keys[i]) for i in np.argmin(d2, axis=1)],
                        dtype=np.int64), None
    if kind == "logreg":
        S = Z @ np.array(m["W"]) + np.array(m["b"])
        S -= S.max(axis=1, keepdims=True)
        P = np.exp(S)
        P /= P.sum(axis=1, keepdims=True)
        return classes[np.argmax(P, axis=1)], P
    if kind == "ordinal":
        v = Z @ np.array(m["w"]) + m["b"]
        p = np.clip(np.rint(v), classes.min(), classes.max()).astype(np.int64)
        return p, None
    raise CountLabError("unknown model kind %r" % kind)


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------

def tolerance_score(true_counts, pred_counts):
    """Density-style tolerance: exact for true 0-3, within +-1 for 4-7,
    within +-2 for 8+. Returns the fraction within tolerance (None if empty).
    """
    t = np.asarray(true_counts, dtype=np.int64)
    p = np.asarray(pred_counts, dtype=np.int64)
    if t.size == 0:
        return None
    tol = np.where(t <= 3, 0, np.where(t <= 7, 1, 2))  # as _tol()
    return float(np.mean(np.abs(p - t) <= tol))


def _tol(t):
    return 0 if t <= 3 else (1 if t <= 7 else 2)


def first_always_wrong(max_pred):
    """Smallest true count the tolerance score can never accept when the
    prediction cannot exceed max_pred."""
    t = max_pred + 1
    while t - max_pred <= _tol(t):
        t += 1
    return t


def metrics(y_true, y_pred, y_true_raw, classes):
    y_true = np.asarray(y_true, dtype=np.int64)
    y_pred = np.asarray(y_pred, dtype=np.int64)
    n = int(y_true.size)
    out = {"n": n, "accuracy": None, "balanced_accuracy": None, "mae": None,
           "tolerance": None, "recall": {}, "confusion": None}
    idx = {c: k for k, c in enumerate(classes)}
    conf = np.zeros((len(classes), len(classes)), dtype=np.int64)
    for a, b in zip(y_true, y_pred):
        conf[idx[int(a)], idx[int(b)]] += 1
    out["confusion"] = conf.tolist()
    if n == 0:
        return out
    out["accuracy"] = float(np.mean(y_true == y_pred))
    rec = []
    for c in classes:
        m = y_true == c
        if np.any(m):
            r = float(np.mean(y_pred[m] == c))
            out["recall"][str(c)] = r
            rec.append(r)
        else:
            out["recall"][str(c)] = None
    out["balanced_accuracy"] = float(np.mean(rec)) if rec else None
    out["mae"] = float(np.mean(np.abs(y_true - y_pred)))
    out["tolerance"] = tolerance_score(y_true_raw, y_pred)
    return out


# ---------------------------------------------------------------------------
# Evaluation
# ---------------------------------------------------------------------------

def _fit_predict_all(Xtr, ytr, Xte, classes, args):
    st = Standardiser().fit(Xtr)
    Ztr, Zte = st.transform(Xtr), st.transform(Xte)
    preds = {}
    for kind in MODEL_KINDS:
        m = fit_model(kind, Ztr, ytr, classes, l2=args.l2, iters=args.iters,
                      balance=not args.no_balance)
        preds[kind] = predict_model(m, Zte)[0]
    return preds


def _compare(model_m, base_m):
    out = {}
    for key in ("accuracy", "balanced_accuracy", "tolerance"):
        a, b = model_m.get(key), base_m.get(key)
        out[key] = None if a is None or b is None else a - b
    a, b = model_m.get("mae"), base_m.get("mae")
    out["mae"] = None if a is None or b is None else a - b
    beats = [out["accuracy"], out["balanced_accuracy"]]
    if any(v is None for v in beats):
        out["verdict"] = "undefined"
    elif all(v > 0 for v in beats):
        out["verdict"] = "beats baseline (accuracy and balanced accuracy)"
    elif any(v > 0 for v in beats):
        out["verdict"] = ("beats baseline on %s only" %
                          ("accuracy" if beats[0] > 0 else
                           "balanced accuracy"))
    else:
        out["verdict"] = "does NOT beat the majority-class baseline"
    return out


def evaluate_groups(ds, group_of_window, group_names, classes, args):
    """Leave-one-group-out. group_of_window: int array, one per window."""
    folds = []
    pooled_true, pooled_raw, pooled_walk = [], [], []
    pooled = {k: [] for k in MODEL_KINDS}
    for g, gname in enumerate(group_names):
        te = group_of_window == g
        tr = ~te
        if not np.any(te) or not np.any(tr):
            continue
        preds = _fit_predict_all(ds["X"][tr], ds["y"][tr], ds["X"][te],
                                 classes, args)
        yt, yr = ds["y"][te], ds["y_raw"][te]
        fold = {"held_out": gname, "n_test": int(np.sum(te)),
                "n_train": int(np.sum(tr)),
                "train_classes": sorted(int(c) for c in
                                        np.unique(ds["y"][tr])),
                "test_classes": sorted(int(c) for c in np.unique(yt)),
                "models": {}}
        for kind in MODEL_KINDS:
            fold["models"][kind] = metrics(yt, preds[kind], yr, classes)
            pooled[kind].append(preds[kind])
        pooled_true.append(yt)
        pooled_raw.append(yr)
        pooled_walk.append(ds["walking"][te])
        folds.append(fold)
    if not folds:
        return None
    yt = np.concatenate(pooled_true)
    yr = np.concatenate(pooled_raw)
    wk = np.concatenate(pooled_walk)
    res = {"groups": list(group_names), "folds": folds, "pooled": {},
           "vs_baseline": {}, "by_walking": {}}
    for kind in MODEL_KINDS:
        p = np.concatenate(pooled[kind])
        res["pooled"][kind] = metrics(yt, p, yr, classes)
        res["by_walking"][kind] = {
            "nobody_walking": metrics(yt[wk == 0], p[wk == 0], yr[wk == 0],
                                      classes)["accuracy"],
            "someone_walking": metrics(yt[wk > 0], p[wk > 0], yr[wk > 0],
                                       classes)["accuracy"],
            "n_nobody_walking": int(np.sum(wk == 0)),
            "n_someone_walking": int(np.sum(wk > 0)),
            # walking changed inside the window: in neither bucket
            "n_walking_mixed": int(np.sum(wk == WALKING_MIXED)),
        }
    for kind in MODEL_KINDS:
        if kind != "majority":
            res["vs_baseline"][kind] = _compare(res["pooled"][kind],
                                                res["pooled"]["majority"])
    return res


def in_sample(ds, classes, args):
    preds = _fit_predict_all(ds["X"], ds["y"], ds["X"], classes, args)
    return {k: metrics(ds["y"], preds[k], ds["y_raw"], classes)
            for k in MODEL_KINDS}


def train_final(ds, classes, args, kind):
    st = Standardiser().fit(ds["X"])
    m = fit_model(kind, st.transform(ds["X"]), ds["y"], classes,
                  l2=args.l2, iters=args.iters, balance=not args.no_balance)
    return st, m


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def _jsonable(o):
    if isinstance(o, dict):
        return {str(k): _jsonable(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_jsonable(v) for v in o]
    if isinstance(o, np.ndarray):
        return [_jsonable(v) for v in o.tolist()]
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, (np.floating, float)):
        v = float(o)
        return v if math.isfinite(v) else None
    if isinstance(o, (np.bool_,)):
        return bool(o)
    return o


def _pct(v):
    return "n/a" if v is None else "%.1f %%" % (100.0 * v)


def _f(v, fmt="%.2f"):
    return "n/a" if v is None else fmt % v


def _metrics_table(lines, pooled, vs):
    lines.append("| model | windows | accuracy | balanced acc. | MAE | "
                 "tolerance | vs baseline |")
    lines.append("|---|---|---|---|---|---|---|")
    for kind in MODEL_KINDS:
        m = pooled[kind]
        verdict = "(baseline)" if kind == "majority" else \
            vs.get(kind, {}).get("verdict", "")
        lines.append("| %s | %d | %s | %s | %s | %s | %s |" % (
            kind, m["n"], _pct(m["accuracy"]), _pct(m["balanced_accuracy"]),
            _f(m["mae"]), _pct(m["tolerance"]), verdict))


def _confusion(lines, conf, classes, max_class):
    names = [class_name(c, max_class) for c in classes]
    lines.append("| true \\ predicted | " + " | ".join(names) + " |")
    lines.append("|---" * (len(names) + 1) + "|")
    for name, row in zip(names, conf):
        lines.append("| %s | %s |" % (name, " | ".join(str(v) for v in row)))


def write_report(out_dir, report):
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "report.json"), "w",
              encoding="utf-8") as f:
        json.dump(_jsonable(report), f, indent=1)
    cfg = report["config"]
    mc = cfg["max_class"]
    classes = report["classes"]
    L = []
    L.append("# People-count training report (experimental)")
    L.append("")
    L.append("**Warning: %s.**" % report["warning"])
    L.append("")
    L.append("Generated %s by tools/count_lab/count_train.py. Window %g s, "
             "hop %g s, source `%s`, classes %s, min rate %g frames/s, "
             "max gap %s." % (
                 report["generated"], cfg["window"], cfg["hop"],
                 cfg["source"],
                 ", ".join(class_name(c, mc) for c in classes),
                 cfg["min_rate"],
                 "none" if cfg.get("max_gap") is None
                 else "%g s" % cfg["max_gap"]))
    L.append("")
    L.append("Scoring: accuracy, balanced accuracy, MAE and the confusion "
             "matrix use the capped class (a true %d or more is class %s, so "
             "MAE counts true 6 predicted %s as 0 error). The tolerance score "
             "uses the raw labelled count against the prediction, which "
             "cannot exceed %d, so every window with a true count of %d or "
             "more is scored wrong there." % (
                 mc, class_name(mc, mc), class_name(mc, mc), mc,
                 first_always_wrong(mc)))
    L.append("")
    if report.get("above_max_class"):
        L.append("**%s**" % report["above_max_class"])
        L.append("")
    L.append("Evaluation never splits windows at random (adjacent windows "
             "overlap). Windows are not independent: the number of label "
             "segments (contiguous runs of one count) is a better guide to "
             "how much evidence there is than the number of windows.")
    L.append("")
    L.append("## Sessions")
    L.append("")
    L.append("| session | date | CS11 used / selected / all | CSI shape | "
             "JS11 | windows kept | dropped | windows per class | "
             "label segments |")
    L.append("|---|---|---|---|---|---|---|---|---|")
    for s in report["sessions"]:
        r = s["records"]
        L.append("| %s | %s | %d / %d / %d | %d B, %d sc | %d | %d | %s | "
                 "%s | %s |" % (
                     s["name"], s["date"], r.get("used", 0),
                     r.get("selected", 0), r.get("cs11", 0), s["csi_len"],
                     s["nsub"], r.get("js11", 0), s["windows_kept"],
                     ", ".join("%s %d" % kv for kv in
                               sorted(s["windows_dropped"].items())) or "-",
                     ", ".join("%s: %d" % kv for kv in
                               s["class_windows"].items()) or "-",
                     ", ".join("%s: %d" % kv for kv in
                               s["label_segments"].items()) or "-"))
    L.append("")
    if report.get("features_without_data"):
        L.append("Features with no data in any window (no effect): %s." %
                 ", ".join(report["features_without_data"]))
        L.append("")
    for key, title in (("leave_one_session_out", "Leave-one-session-out"),
                       ("leave_one_day_out", "Leave-one-day-out")):
        ev = report["evaluations"].get(key)
        L.append("## %s" % title)
        L.append("")
        if not ev or "skipped" in ev:
            L.append("Not run: %s." % (ev or {}).get("skipped", "no data"))
            L.append("")
            continue
        L.append("Pooled over %d folds (each fold trained without the held-"
                 "out %s):" % (len(ev["folds"]),
                               "session" if "session" in key else "day"))
        L.append("")
        _metrics_table(L, ev["pooled"], ev["vs_baseline"])
        L.append("")
        best = report.get("best_model_" + key)
        if best:
            L.append("**%s is shown because it scored best on these same "
                     "held-out folds, so its numbers below are optimistic "
                     "(selection bias).** The model fixed before looking "
                     "(`--model`, here %s) is the one whose row above is "
                     "fair to quote." % (best, cfg.get("model", "logreg")))
            L.append("")
            L.append("Confusion matrix, %s (rows true, columns predicted):"
                     % best)
            L.append("")
            _confusion(L, ev["pooled"][best]["confusion"], classes, mc)
            L.append("")
            bw = ev["by_walking"][best]
            L.append("%s accuracy with nobody walking: %s (%d windows); with "
                     "someone walking: %s (%d windows); %d windows in which "
                     "the walking number changed are in neither." % (
                         best, _pct(bw["nobody_walking"]),
                         bw["n_nobody_walking"], _pct(bw["someone_walking"]),
                         bw["n_someone_walking"],
                         bw.get("n_walking_mixed", 0)))
            L.append("")
        L.append("Per fold (accuracy: majority / centroid / logreg / "
                 "ordinal):")
        L.append("")
        L.append("| held out | test windows | train classes | test classes "
                 "| majority | centroid | logreg | ordinal |")
        L.append("|---|---|---|---|---|---|---|---|")
        for fo in ev["folds"]:
            L.append("| %s | %d | %s | %s | %s |" % (
                fo["held_out"], fo["n_test"],
                ",".join(class_name(c, mc) for c in fo["train_classes"]),
                ",".join(class_name(c, mc) for c in fo["test_classes"]),
                " | ".join(_pct(fo["models"][k]["accuracy"])
                           for k in MODEL_KINDS)))
        L.append("")
    ins = report.get("in_sample")
    if ins:
        L.append("## In-sample fit (training data: NOT an accuracy)")
        L.append("")
        L.append("Every model scored on the windows it was trained on. This "
                 "only shows whether the features separate the labels at "
                 "all; it says nothing about new sessions.")
        L.append("")
        _metrics_table(L, ins, {k: _compare(ins[k], ins["majority"])
                                for k in MODEL_KINDS if k != "majority"})
        L.append("")
    if report.get("saved_model"):
        L.append("Saved model: `%s` (%s, trained on all windows above)." % (
            report["saved_model"], report["saved_model_kind"]))
        L.append("")
    L.append("Limitations: features are window statistics of CSI amplitude "
             "and RSSI; nothing here localises people or uses the seat "
             "layout. Amplitude is normalised per session (median of the "
             "whole session), so a prediction needs the session's own data. "
             "Synthetic-data tests of this tool say nothing about real "
             "rooms.")
    L.append("")
    with open(os.path.join(out_dir, "report.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(L))


# ---------------------------------------------------------------------------
# Model file
# ---------------------------------------------------------------------------

def save_model(path, st, m, args, classes, sessions, n_windows, warning):
    doc = {
        "version": MODEL_VERSION,
        "tool": "count_train.py",
        "created": datetime.datetime.now().isoformat(timespec="seconds"),
        "warning": warning,
        "kind": m["kind"],
        "classes": classes,
        "class_names": [class_name(c, args.max_class) for c in classes],
        "max_class": args.max_class,
        "feature_names": FEATURE_NAMES,
        "feature_mean": st.mean.tolist(),
        "feature_std": st.std.tolist(),
        "feature_used": [bool(v) for v in st.used],
        "window": args.window,
        "hop": args.hop,
        "source": args.source,
        "min_rate": args.min_rate,
        "max_gap": args.max_gap,
        "model": m,
        "trained_sessions": [s.name for s in sessions],
        "trained_dates": sorted({s.date for s in sessions}),
        "n_windows": n_windows,
    }
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(_jsonable(doc), f, indent=1)


def load_model(path):
    with open(path, encoding="utf-8") as f:
        doc = json.load(f)
    if doc.get("version") != MODEL_VERSION:
        raise CountLabError("%s: model version %r, this tool reads %d" %
                            (path, doc.get("version"), MODEL_VERSION))
    if doc.get("feature_names") != FEATURE_NAMES:
        raise CountLabError("%s: feature list differs from this tool's; "
                            "retrain the model" % path)
    return doc


def predict_session(doc, session_dir):
    """Per-window predictions for one session with a saved model.

    Returns list of dicts: t0, t1, pred, proba (list or None), count
    (label in force or None).
    """
    sess = Session(session_dir, source=doc["source"])
    rows, _ = session_windows(sess, doc["window"], doc["hop"],
                              doc["min_rate"], labelled_only=False,
                              max_gap=doc.get("max_gap"))
    if not rows:
        return sess, []
    X = np.array([r["x"] for r in rows])
    st = Standardiser(doc["feature_mean"], doc["feature_std"],
                      doc.get("feature_used"))
    pred, P = predict_model(doc["model"], st.transform(X))
    out = []
    for k, r in enumerate(rows):
        out.append({"t0": r["t0"], "t1": r["t1"], "pred": int(pred[k]),
                    "proba": None if P is None else [float(v) for v in P[k]],
                    "count": r["count"], "walking": r["walking"]})
    return sess, out


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _parse(argv):
    ap = argparse.ArgumentParser(
        description="Train / evaluate / apply an experimental people-count "
                    "model on count-lab sessions.")
    ap.add_argument("sessions", nargs="*", metavar="SESSION_DIR")
    ap.add_argument("--window", type=float, default=5.0,
                    help="window length, s (default 5)")
    ap.add_argument("--hop", type=float, default=1.0,
                    help="window hop, s (default 1)")
    ap.add_argument("--source", choices=("ap", "all"), default="ap",
                    help="CS11 frames to use: 'ap' = flags bit0 (from the "
                         "upstream AP, default), 'all' = every CS11 frame")
    ap.add_argument("--max-class", type=int, default=3,
                    help="top class = this many or more (default 3: 0,1,2,3+)")
    ap.add_argument("--min-rate", type=float, default=5.0,
                    help="drop windows with fewer than this many frames/s "
                         "(default 5)")
    ap.add_argument("--max-gap", type=float, default=1.0,
                    help="drop windows with a hole in the stream longer "
                         "than this, s (default 1; a board outage looks "
                         "like an emptier room)")
    ap.add_argument("--out", metavar="REPORT_DIR",
                    help="report folder (default ~/ESP32C5_CSI_logs/"
                         "count_lab/reports/<time>)")
    ap.add_argument("--save-model", metavar="MODEL_JSON")
    ap.add_argument("--model", choices=MODEL_KINDS[1:], default="logreg",
                    help="model kind written by --save-model (default "
                         "logreg)")
    ap.add_argument("--predict", metavar="MODEL_JSON",
                    help="apply a saved model to one SESSION_DIR")
    ap.add_argument("--l2", type=float, default=0.01)
    ap.add_argument("--iters", type=int, default=2000)
    ap.add_argument("--no-balance", action="store_true",
                    help="do not weight classes by inverse frequency")
    a = ap.parse_args(argv)
    if a.window <= 0 or a.hop <= 0:
        ap.error("--window and --hop must be > 0")
    if a.max_gap <= 0:
        ap.error("--max-gap must be > 0")
    if a.max_class < 1:
        ap.error("--max-class must be >= 1")
    if not a.sessions:
        ap.error("give at least one SESSION_DIR")
    if a.predict and len(a.sessions) != 1:
        ap.error("--predict takes exactly one SESSION_DIR")
    return a


def _fmt_time(t):
    return datetime.datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M:%S")


def run_predict(a):
    doc = load_model(a.predict)
    sess, rows = predict_session(doc, a.sessions[0])
    names = doc["class_names"]
    mc = doc["max_class"]
    print("# model %s (%s, trained on %d sessions / %d days); %s" % (
        a.predict, doc["kind"], len(doc["trained_sessions"]),
        len(doc["trained_dates"]), doc["warning"]))
    print("# session %s: %d windows of %g s, hop %g s, source %s" % (
        sess.name, len(rows), doc["window"], doc["hop"], doc["source"]))
    in_sample_sess = sess.name in doc.get("trained_sessions", [])
    if in_sample_sess:
        print("# NOTE: this session was in the training set: the score "
              "below is IN-SAMPLE, not an accuracy")
    hdr = ["t_start", "t_rel_s", "pred"]
    if rows and rows[0]["proba"] is not None:
        hdr += ["p_" + n for n in names]
    hdr += ["label"]
    print("\t".join(hdr))
    t_first = float(sess.t[0]) if len(sess.t) else 0.0
    for r in rows:
        cols = [_fmt_time(r["t0"]), "%.1f" % (r["t0"] - t_first),
                class_name(r["pred"], mc)]
        if r["proba"] is not None:
            cols += ["%.3f" % p for p in r["proba"]]
        cols.append("-" if r["count"] is None else str(r["count"]))
        print("\t".join(cols))
    lab = [r for r in rows if r["count"] is not None]
    if lab:
        yt = np.array([min(r["count"], mc) for r in lab])
        yr = np.array([r["count"] for r in lab])
        yp = np.array([r["pred"] for r in lab])
        m = metrics(yt, yp, yr, doc["classes"])
        maj = doc["model"].get("majority", doc["model"].get("class"))
        mb = metrics(yt, np.full(len(yt), maj), yr, doc["classes"]) \
            if maj is not None else None
        print("# scored on this session's labels (%d windows with one count "
              "throughout%s): accuracy %s, "
              "balanced %s, MAE %s, tolerance %s; majority-class baseline "
              "(%s) accuracy %s, balanced %s" % (
                  len(lab), "; IN-SAMPLE" if in_sample_sess else "",
                  _pct(m["accuracy"]), _pct(m["balanced_accuracy"]),
                  _f(m["mae"]), _pct(m["tolerance"]),
                  "n/a" if maj is None else class_name(maj, mc),
                  _pct(mb["accuracy"]) if mb else "n/a",
                  _pct(mb["balanced_accuracy"]) if mb else "n/a"))
    elif not rows:
        print("# no window: the session is shorter than one %g s window "
              "(or has too few frames)" % doc["window"])
    elif sess.labels:
        print("# no window had one label throughout (%d windows; labels %d "
              "events): predictions only" % (len(rows), len(sess.labels)))
    else:
        print("# no labels in this session: predictions only")
    return 0


def run_train(a):
    dirs = expand_session_dirs(a.sessions)
    sessions = [Session(d, source=a.source) for d in dirs]
    classes = list(range(a.max_class + 1))
    ds, info = build_dataset(sessions, a.window, a.hop, a.min_rate,
                             a.max_class, max_gap=a.max_gap)
    used = [i for i in range(len(sessions)) if np.any(ds["group"] == i)]
    if not used:
        for s in info:
            print("%s: %d CS11 used, windows dropped %s" % (
                s["name"], s["records"].get("used", 0), s["windows_dropped"]),
                file=sys.stderr)
        raise CountLabError("no labelled windows in any session")
    # Re-index groups over sessions that have windows.
    remap = {g: k for k, g in enumerate(used)}
    grp = np.array([remap[g] for g in ds["group"]], dtype=np.int64)
    sess_used = [sessions[g] for g in used]
    dates = sorted({s.date for s in sess_used})
    warning = WARNING_FMT.format(n=len(sess_used), m=len(dates))

    report = {
        "version": REPORT_VERSION,
        "tool": "tools/count_lab/count_train.py",
        "generated": datetime.datetime.now().isoformat(timespec="seconds"),
        "warning": warning,
        "config": {"window": a.window, "hop": a.hop, "source": a.source,
                   "max_class": a.max_class, "min_rate": a.min_rate,
                   "max_gap": a.max_gap, "model": a.model,
                   "l2": a.l2, "iters": a.iters,
                   "balanced": not a.no_balance},
        "classes": classes,
        "class_names": [class_name(c, a.max_class) for c in classes],
        "features": FEATURE_NAMES,
        "features_without_data": [
            FEATURE_NAMES[j] for j in range(len(FEATURE_NAMES))
            if not np.any(np.isfinite(ds["X"][:, j]))],
        "sessions": info,
        "n_windows": int(len(ds["y"])),
        "max_count_labelled": int(ds["y_raw"].max()),
        "evaluations": {},
    }
    n_above = int(np.sum(ds["y_raw"] > a.max_class))
    if n_above:
        report["above_max_class"] = (
            "%d windows are labelled with more than %d people (up to %d); "
            "they are all class %s here. To learn larger counts, rerun with "
            "--max-class %d (needs enough windows of each count)." % (
                n_above, a.max_class, int(ds["y_raw"].max()),
                class_name(a.max_class, a.max_class),
                int(ds["y_raw"].max())))

    if len(sess_used) >= 2:
        ev = evaluate_groups(ds, grp, [s.name for s in sess_used], classes, a)
        report["evaluations"]["leave_one_session_out"] = ev or {
            "skipped": "no fold had both training and test windows"}
    else:
        report["evaluations"]["leave_one_session_out"] = {
            "skipped": "only 1 session with labelled windows: no held-out "
                       "evaluation possible (record another session)"}
    if len(dates) >= 2:
        dgrp = np.array([dates.index(sess_used[g].date) for g in grp])
        ev = evaluate_groups(ds, dgrp, dates, classes, a)
        report["evaluations"]["leave_one_day_out"] = ev or {
            "skipped": "no fold had both training and test windows"}
    else:
        report["evaluations"]["leave_one_day_out"] = {
            "skipped": "all sessions are from one date (%s)" % dates[0]}
    for key, ev in report["evaluations"].items():
        if ev and "pooled" in ev:
            cands = [k for k in MODEL_KINDS if k != "majority"]
            best = max(cands, key=lambda k: (
                ev["pooled"][k]["balanced_accuracy"] or 0.0,
                ev["pooled"][k]["accuracy"] or 0.0))
            report["best_model_" + key] = best
    report["in_sample"] = in_sample(ds, classes, a)

    if a.save_model:
        st, m = train_final(ds, classes, a, a.model)
        save_model(a.save_model, st, m, a, classes, sess_used,
                   int(len(ds["y"])), warning)
        report["saved_model"] = os.path.abspath(a.save_model)
        report["saved_model_kind"] = a.model

    out = a.out or os.path.join(
        DEFAULT_ROOT, "reports",
        datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S"))
    write_report(out, report)

    # Console summary.
    print("WARNING: " + warning)
    print("%d labelled windows from %d sessions (%s)" % (
        len(ds["y"]), len(sess_used), ", ".join(dates)))
    if report.get("above_max_class"):
        print("NOTE: " + report["above_max_class"])
    for key in ("leave_one_session_out", "leave_one_day_out"):
        ev = report["evaluations"][key]
        if "skipped" in ev:
            print("%s: not run: %s" % (key, ev["skipped"]))
            continue
        print("%s (pooled over %d folds):" % (key, len(ev["folds"])))
        for kind in MODEL_KINDS:
            m = ev["pooled"][kind]
            tag = "baseline" if kind == "majority" else \
                ev["vs_baseline"][kind]["verdict"]
            print("  %-9s acc %-8s bal %-8s MAE %-5s tol %-8s %s" % (
                kind, _pct(m["accuracy"]), _pct(m["balanced_accuracy"]),
                _f(m["mae"]), _pct(m["tolerance"]), tag))
    ins = report["in_sample"]
    print("in-sample (training data, NOT an accuracy): " + ", ".join(
        "%s %s" % (k, _pct(ins[k]["accuracy"])) for k in MODEL_KINDS))
    if a.save_model:
        print("model saved: %s" % os.path.abspath(a.save_model))
    print("report: %s" % os.path.join(os.path.abspath(out), "report.md"))
    return 0


def main(argv=None):
    a = _parse(sys.argv[1:] if argv is None else argv)
    try:
        return run_predict(a) if a.predict else run_train(a)
    except CountLabError as e:
        print("count_train: error: %s" % e, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
