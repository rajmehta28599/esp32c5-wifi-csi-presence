"""Host tests for tools/count_lab (synthetic sessions only).

    python3 -m unittest tools/count_lab/test_count_lab.py -v     (repo root)

count_train.py and csi_record.py decoding (the first classes), then
lab_server.py (labels / undo / layout / seq accounting / HTTP guards /
SIGTERM) and one short end-to-end run: fake_board.py -> lab_server.Lab ->
session folder -> count_train.Session.

Every session here is synthetic: amplitude variance is made to grow with the
labelled count. Passing says the tools parse, label, evaluate and
round-trip correctly; it says nothing about counting people in a real room.
"""

import contextlib
import io
import hashlib
import hmac
import json
import math
import os
import argparse
import http.client
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request

import numpy as np

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import count_train as ct  # noqa: E402
import csi_record  # noqa: E402
import fake_board  # noqa: E402
import lab_server  # noqa: E402
import range_map  # noqa: E402
import range_dashboard  # noqa: E402
import flog_export  # noqa: E402
import flog_fetch  # noqa: E402
import presence_dashboard  # noqa: E402
import shadow_report  # noqa: E402
import board_ctl  # noqa: E402

HDR = struct.Struct("<4sBBHIQbbBB6sBB")
AP_MAC = bytes.fromhex("aabbccddeeff")
NSUB = 26


# ---------------------------------------------------------------------------
# Synthetic session writer (contract B / C / D)
# ---------------------------------------------------------------------------

def cs11(flags, seq, t_us, rssi, raw, fwi=0, mac=AP_MAC):
    return HDR.pack(b"CS11", 1, flags, len(raw), seq & 0xFFFFFFFF, t_us,
                    rssi, -95, 36, 0, mac, fwi, 0) + raw


def js11(obj):
    return b"JS11" + json.dumps(obj).encode("utf-8")


def lltf_raw(iq_im, iq_re):
    """106-byte C5 L-LTF buffer: per subcarrier two LE 16-bit words holding
    sign-extended 12-bit imag then real (D-41), plus 2 trailing bytes."""
    b = bytearray()
    for i, r in zip(iq_im, iq_re):
        b += struct.pack("<hh", int(i), int(r))
    b += b"\x00\x00"
    assert len(b) == 106
    return bytes(b)


def record(host_t, dgram):
    return struct.pack("<Id", 8 + len(dgram), host_t) + dgram


class SessionWriter:
    def __init__(self, path, start):
        os.makedirs(path, exist_ok=True)
        self.path = path
        self.start = start
        self.f = open(os.path.join(path, "csi.bin"), "wb")
        self.labels = []
        self.seq = 0

    def frame(self, host_t, t_us, rssi, raw, flags=1, fwi=0):
        self.f.write(record(host_t, cs11(flags, self.seq, t_us, rssi, raw,
                                         fwi)))
        self.seq += 1

    def js(self, host_t, obj):
        self.f.write(record(host_t, js11(obj)))

    def raw_record(self, host_t, dgram):
        self.f.write(record(host_t, dgram))

    def label(self, t, event, count=None, walking=0, seats=(), note=None):
        e = {"t": t, "count": count, "walking": walking,
             "seats": list(seats), "event": event}
        if note is not None:
            e["note"] = note
        self.labels.append(e)

    def close(self, write_labels=True):
        self.f.close()
        if write_labels:
            with open(os.path.join(self.path, "labels.jsonl"), "w",
                      encoding="utf-8") as f:
                for e in self.labels:
                    f.write(json.dumps(e) + "\n")
        meta = {"version": 1, "board_ip": "192.0.2.10",
                "started": self.start, "host": "test", "notes": "synthetic",
                "firmware": None, "layout_file": "layout.json"}
        with open(os.path.join(self.path, "meta.json"), "w",
                  encoding="utf-8") as f:
            json.dump(meta, f)
        layout = {"version": 1, "cols": 6, "rows": 4, "cell_m": 0.6,
                  "seats": [{"id": "S1", "col": 1, "row": 1, "name": "a"},
                            {"id": "S2", "col": 3, "row": 1, "name": "b"},
                            {"id": "S3", "col": 1, "row": 3, "name": "c"}],
                  "board": {"col": 0, "row": 0}, "ap": None}
        with open(os.path.join(self.path, "layout.json"), "w",
                  encoding="utf-8") as f:
            json.dump(layout, f)


def make_synthetic(path, start, segments, seed, rate=25.0, gain=1.0,
                   stop=True, with_labels=True, extender_frames=True,
                   reboot_at=None):
    """segments: list of (count, seconds). Amplitude of subcarrier k at
    frame n = gain * h0[k] * (1 + sigma(count) * slow noise + 0.005 noise),
    sigma = 0.01 + 0.035 * count. A per-frame AGC wobble (+-3 %) multiplies
    every subcarrier. Returns the segment boundaries (host time)."""
    rng = np.random.default_rng(seed)
    w = SessionWriter(path, start)
    k = np.arange(NSUB)
    h0 = 280.0 + 90.0 * np.sin(k / 3.0 + seed)
    t = start + 0.25
    bounds = []
    w.label(start, "start")
    n_total = 0
    board_us = 5_000_000
    for si, (count, dur) in enumerate(segments):
        walking = 1 if count >= 2 else 0
        w.label(t, "set", count=count, walking=walking,
                seats=["S%d" % (j + 1) for j in range(min(count, 3))])
        bounds.append(t)
        if si == 0:
            # Same count, different seats: must NOT drop windows.
            w.label(t + dur / 2.0, "set", count=count, walking=walking)
        sigma = 0.01 + 0.035 * count
        n = int(dur * rate)
        # Slow (people-like) fluctuation: stationary AR(1) per subcarrier,
        # unit variance, ~0.5 s correlation time, so a 5 s window sees the
        # same statistics whatever the segment length or packet rate.
        a = math.exp(-1.0 / (0.5 * rate))
        e = rng.normal(0, 1, (n, NSUB)) * math.sqrt(1.0 - a * a)
        slow = np.empty((n, NSUB))
        slow[0] = rng.normal(0, 1, NSUB)
        for i in range(1, n):
            slow[i] = a * slow[i - 1] + e[i]
        for i in range(n):
            if reboot_at is not None and n_total == reboot_at:
                board_us = 1_000_000  # board restarted: t_us steps back
            agc = gain * (1.0 + 0.03 * rng.uniform(-1, 1))
            amp = agc * h0 * (1.0 + sigma * slow[i] +
                              0.005 * rng.normal(0, 1, NSUB))
            ph = rng.uniform(0, 2 * np.pi, NSUB)
            im = np.clip(np.rint(amp * np.sin(ph)), -2047, 2047)
            re = np.clip(np.rint(amp * np.cos(ph)), -2047, 2047)
            host = t + rng.uniform(0, 0.004)
            # RSSI and the JS11 values carry no count information: the
            # count signal is only in the amplitude variance.
            w.frame(host, board_us, -50 + int(rng.integers(-2, 3)),
                    lltf_raw(im, re))
            if extender_frames and i % 10 == 0:
                # Extender client (flags bit2), wildly different amplitude:
                # must be ignored by --source ap.
                junk = np.full(NSUB, 1500.0)
                w.frame(host + 0.001, board_us + 1000, -30,
                        lltf_raw(junk, junk), flags=4)
            if i % int(rate) == 0:
                obj = {"t_ms": board_us // 1000, "state": "detect",
                       "present": 1,
                       "motion_sd": round(2.0 + float(rng.normal(0, 0.5)),
                                          2),
                       "dev_sd": round(0.5 + float(rng.normal(0, 0.1)), 2)}
                if i == 0 and si == 0:
                    obj = {"t_ms": board_us // 1000, "state": "calibrating"}
                w.js(host + 0.002, obj)
            t += 1.0 / rate
            board_us += int(1e6 / rate)
            n_total += 1
    if stop:
        w.label(t, "stop")
    w.close(write_labels=with_labels)
    return bounds, t


def run_cli(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = ct.main(argv)
    return rc, out.getvalue(), err.getvalue()


# ---------------------------------------------------------------------------

class TmpDirCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="count_lab_test_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


class TestParsing(TmpDirCase):
    def test_lltf_session_and_ap_filter(self):
        p = os.path.join(self.tmp, "2026-11-01_100000")
        make_synthetic(p, 1_800_000_000.0, [(1, 4.0)], seed=1)
        # A corrupt datagram must not stop parsing.
        with open(os.path.join(p, "csi.bin"), "ab") as f:
            f.write(record(1_800_000_010.0, b"XXXXgarbage"))
        frames, js, stats = ct.read_frames(p)
        n_ap = int(4.0 * 25)
        n_ext = len(range(0, n_ap, 10))
        self.assertEqual(stats["cs11"], n_ap + n_ext)
        self.assertEqual(sum(1 for f in frames if f["flags"] & 1), n_ap)
        self.assertEqual(len(js), 4)
        self.assertTrue(all(len(f["raw"]) == 106 for f in frames))

        s_ap = ct.Session(p, source="ap")
        self.assertEqual(s_ap.stats["used"], n_ap)
        self.assertEqual((s_ap.csi_len, s_ap.nsub), (106, 26))
        self.assertEqual(s_ap.amp.shape, (n_ap, 26))
        self.assertLess(float(s_ap.amp.max()), 1000.0)  # no extender junk
        s_all = ct.Session(p, source="all")
        self.assertEqual(s_all.stats["used"], n_ap + n_ext)
        # JS11: the calibrating line has no motion_sd -> NaN, others finite.
        self.assertEqual(int(np.sum(np.isfinite(s_ap.js_m))), 3)
        self.assertEqual(s_ap.date, "2026-11-01")

    def test_lltf_decode_values(self):
        im = np.array([3, -4, 2047, -2048] + [0] * 22)
        re = np.array([4, 3, 0, 0] + [1] * 22)
        a = csi_record.decode_amplitude(lltf_raw(im, re), 0)
        self.assertEqual(len(a), 26)
        np.testing.assert_allclose(a[:4], [5, 5, 2047, 2048], rtol=1e-6)

    def test_int8_decode_values(self):
        pairs = np.array([[3, 4], [-6, 8], [0, -1], [5, 12]], dtype=np.int8)
        a = csi_record.decode_amplitude(pairs.tobytes(), 0)
        np.testing.assert_allclose(a, [5, 10, 1, 13], rtol=1e-6)

    def test_lock_to_modal_shape(self):
        p = os.path.join(self.tmp, "2026-11-01_110000")
        w = SessionWriter(p, 1_800_000_000.0)
        for i in range(30):
            raw = lltf_raw(np.full(26, 100), np.zeros(26))
            w.frame(1_800_000_000.0 + i * 0.05, 1000 + i * 50000, -50, raw)
        for i in range(5):  # minority int8 HT frames
            w.frame(1_800_000_000.0 + i * 0.05 + 0.01, 2000 + i * 50000, -50,
                    bytes(128))
        w.close(write_labels=False)
        s = ct.Session(p, source="ap")
        self.assertEqual((s.csi_len, s.nsub, s.stats["used"]), (106, 26, 30))
        self.assertEqual(s.labels, [])

    def test_align_times_reboot(self):
        host = np.arange(10) * 0.1 + 1000.0
        t_us = np.array([5e6 + i * 1e5 for i in range(5)] +
                        [1e6 + i * 1e5 for i in range(5)])
        out = ct.align_times(host, t_us)
        np.testing.assert_allclose(out, host, atol=1e-6)


class TestLabelling(TmpDirCase):
    def _session_with_labels(self, events):
        p = os.path.join(self.tmp, "2026-11-02_090000")
        w = SessionWriter(p, 1000.0)
        for i in range(int(80 * 20)):
            t = 1000.0 + i * 0.05
            w.frame(t, int(i * 50000), -50,
                    lltf_raw(np.full(26, 100 + (i % 7)), np.zeros(26)))
        w.labels = events
        w.close()
        return ct.Session(p, source="ap")

    def test_window_labels(self):
        ev = [
            {"t": 1000.0, "event": "start", "count": None, "walking": 0,
             "seats": []},
            {"t": 1010.0, "event": "set", "count": 1, "walking": 0,
             "seats": ["S1"]},
            {"t": 1015.5, "event": "set", "count": 1, "walking": 1,
             "seats": []},                                   # same count
            {"t": 1020.5, "event": "set", "count": 2, "walking": 1,
             "seats": ["S1"]},
            {"t": 1027.0, "event": "note", "note": "door", "count": None,
             "walking": 0, "seats": []},
            {"t": 1030.5, "event": "stop", "count": None, "walking": 0,
             "seats": []},
            {"t": 1040.0, "event": "set", "count": 0, "walking": 0,
             "seats": []},
            {"t": 1050.0, "event": "set", "count": None, "walking": 0,
             "seats": []},
        ]
        s = self._session_with_labels(ev)
        wl = s.window_label
        self.assertEqual(wl(1000.0, 1005.0)[2], "unlabelled")
        self.assertEqual(wl(1010.0, 1015.0)[:2], (1, 0))   # set at t0 counts
        self.assertEqual(wl(1013.0, 1018.0)[0], 1)         # seats change only
        # ... and walking 0 -> 1 at 1015.5: the count stays, walking mixed
        self.assertEqual(wl(1013.0, 1018.0), (1, None, None))
        self.assertEqual(wl(1016.0, 1021.0)[2], "count changes inside window")
        self.assertEqual(wl(1015.5, 1020.5)[0], 1)         # set exactly at t1
        self.assertEqual(wl(1021.0, 1026.0)[:2], (2, 1))
        self.assertEqual(wl(1025.0, 1030.0)[0], 2)         # note is no label
        self.assertEqual(wl(1027.0, 1032.0)[2], "stop inside window")
        self.assertEqual(wl(1031.0, 1036.0)[2], "unlabelled")  # after stop
        self.assertEqual(wl(1040.0, 1045.0)[0], 0)         # set after stop
        self.assertEqual(wl(1046.0, 1051.0)[2], "count changes inside window")
        self.assertEqual(wl(1051.0, 1056.0)[2], "count null")

        rows, dropped = ct.session_windows(s, 5.0, 1.0, 5.0)
        t0s = {r["t0"] for r in rows}
        self.assertIn(1010.0, t0s)
        self.assertNotIn(1017.0, t0s)    # 2-person set at 1020.5 inside
        self.assertNotIn(1032.0, t0s)    # after stop
        self.assertGreater(dropped["unlabelled"], 0)
        self.assertGreater(dropped["count changes inside window"], 0)
        self.assertGreater(dropped["stop inside window"], 0)
        self.assertGreater(dropped["count null"], 0)
        for r in rows:
            self.assertEqual(len(r["x"]), len(ct.FEATURE_NAMES))
            # Every kept window agrees with csi_record.label_at at t0 and
            # just before t1.
            self.assertEqual(csi_record.label_at(s.labels, r["t0"])["count"],
                             r["count"])
            self.assertEqual(
                csi_record.label_at(s.labels, r["t1"] - 1e-6)["count"],
                r["count"])


class TestMetrics(unittest.TestCase):
    def test_tolerance_hand_cases(self):
        true = [0, 1, 3, 3, 4, 4, 7, 7, 8, 8, 10]
        pred = [0, 2, 3, 2, 5, 6, 6, 8, 10, 11, 8]
        # ok:  y  n  y  n  y  n  y  y  y   n   y  -> 7 / 11
        self.assertAlmostEqual(ct.tolerance_score(true, pred), 7 / 11)
        self.assertEqual(ct.tolerance_score([3], [4]), 0.0)   # 3 is exact
        self.assertEqual(ct.tolerance_score([4], [3]), 1.0)   # 4 allows +-1
        self.assertEqual(ct.tolerance_score([7], [5]), 0.0)   # 7 allows +-1
        self.assertEqual(ct.tolerance_score([8], [6]), 1.0)   # 8 allows +-2
        self.assertIsNone(ct.tolerance_score([], []))
        # With predictions capped at 3, true 4 can still pass, 5 never.
        self.assertEqual(ct.first_always_wrong(3), 5)
        self.assertEqual(ct.first_always_wrong(6), 9)

    def test_standardiser_nan_and_clip(self):
        X = np.array([[1.0, np.nan, 5.0], [3.0, np.nan, 5.0]])
        st = ct.Standardiser().fit(X)
        Z = st.transform(np.array([[2.0, 7.0, 1e6]]))
        self.assertEqual(Z[0, 0], 0.0)          # mean
        self.assertEqual(Z[0, 1], 0.0)          # all-NaN column -> 0
        self.assertEqual(Z[0, 2], ct.Z_CLIP)    # constant column, clipped

    def test_metrics_hand_case(self):
        yt = [0, 0, 0, 0, 1, 1, 2]
        yp = [0, 0, 0, 1, 1, 0, 2]
        m = ct.metrics(yt, yp, yt, [0, 1, 2, 3])
        self.assertAlmostEqual(m["accuracy"], 5 / 7)
        self.assertAlmostEqual(m["balanced_accuracy"], (0.75 + 0.5 + 1) / 3)
        self.assertAlmostEqual(m["mae"], 2 / 7)
        self.assertIsNone(m["recall"]["3"])
        self.assertEqual(m["confusion"][0], [3, 1, 0, 0])
        self.assertEqual(m["confusion"][1], [1, 1, 0, 0])
        self.assertEqual(m["confusion"][2], [0, 0, 1, 0])
        empty = ct.metrics([], [], [], [0, 1])
        self.assertIsNone(empty["accuracy"])


SEG_ORDERS = [
    [(0, 40), (1, 40), (2, 40), (3, 40)],
    [(3, 40), (1, 40), (0, 40), (2, 40)],
    [(2, 40), (0, 40), (3, 40), (1, 40)],
    [(1, 40), (3, 40), (2, 40), (0, 40), (4, 30)],   # 4 -> class 3+
]


class TestTrainEvaluate(TmpDirCase):
    @classmethod
    def setUpClass(cls):
        cls.root = tempfile.mkdtemp(prefix="count_lab_train_")
        names = ["2026-11-01_100000", "2026-11-01_150000",
                 "2026-11-02_100000", "2026-11-02_150000"]
        gains = [1.0, 0.6, 1.35, 0.8]   # per-session AGC level
        cls.dirs = []
        for i, (nm, segs, g) in enumerate(zip(names, SEG_ORDERS, gains)):
            d = os.path.join(cls.root, nm)
            make_synthetic(d, 1_800_000_000.0 + i * 20000, segs, seed=10 + i,
                           gain=g)
            cls.dirs.append(d)
        cls.out = os.path.join(cls.root, "report")
        cls.model = os.path.join(cls.root, "model.json")
        cls.rc, cls.stdout, cls.stderr = run_cli(
            cls.dirs + ["--out", cls.out, "--save-model", cls.model])
        with open(os.path.join(cls.out, "report.json"),
                  encoding="utf-8") as f:
            cls.rep = json.load(f)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root, ignore_errors=True)

    def test_cli_ok_and_report_written(self):
        self.assertEqual(self.rc, 0, self.stderr)
        self.assertTrue(os.path.isfile(os.path.join(self.out, "report.md")))
        warn = "trained on 4 sessions, 2 days; not a product accuracy " \
               "until scored on unseen days"
        self.assertEqual(self.rep["warning"], warn)
        self.assertIn(warn, self.stdout)
        with open(os.path.join(self.out, "report.md"), encoding="utf-8") as f:
            md = f.read()
        self.assertIn(warn, md)
        self.assertIn("majority", md)
        self.assertIn("In-sample fit", md)

    def test_loso_and_lodo_ran(self):
        ev = self.rep["evaluations"]
        lo = ev["leave_one_session_out"]
        self.assertEqual(len(lo["folds"]), 4)
        self.assertEqual([f["held_out"] for f in lo["folds"]],
                         [os.path.basename(d) for d in self.dirs])
        ld = ev["leave_one_day_out"]
        self.assertEqual(len(ld["folds"]), 2)
        self.assertEqual(ld["groups"], ["2026-11-01", "2026-11-02"])
        for f in lo["folds"]:
            self.assertEqual(f["n_train"] + f["n_test"],
                             self.rep["n_windows"])
        # The 4-person segment is class 3+ and scored with the raw count.
        s4 = self.rep["sessions"][3]
        self.assertIn("3+", s4["class_windows"])
        self.assertEqual(self.rep["max_count_labelled"], 4)
        self.assertIn("labelled with more than 3 people",
                      self.rep["above_max_class"])
        self.assertIn("NOTE: ", self.stdout)

    def test_model_beats_baseline_on_easy_data(self):
        lo = self.rep["evaluations"]["leave_one_session_out"]
        base = lo["pooled"]["majority"]
        for kind in ("logreg", "centroid"):
            m = lo["pooled"][kind]
            self.assertGreater(m["balanced_accuracy"],
                               base["balanced_accuracy"] + 0.3, kind)
            self.assertGreater(m["accuracy"], base["accuracy"] + 0.3, kind)
            self.assertEqual(lo["vs_baseline"][kind]["verdict"],
                             "beats baseline (accuracy and balanced "
                             "accuracy)")
        self.assertLess(base["balanced_accuracy"], 0.5)

    def test_no_nan_in_report_json(self):
        with open(os.path.join(self.out, "report.json"),
                  encoding="utf-8") as f:
            txt = f.read()
        self.assertNotIn("NaN", txt)
        self.assertNotIn("Infinity", txt)

    def test_save_predict_roundtrip(self):
        doc = ct.load_model(self.model)
        for key in ("feature_mean", "feature_std", "classes", "window",
                    "hop", "source", "version", "model", "feature_names",
                    "min_rate", "max_class"):
            self.assertIn(key, doc)
        self.assertEqual(doc["kind"], "logreg")
        # In-memory model trained the same way must give the same answers.
        args = ct._parse(self.dirs)
        sessions = [ct.Session(d, "ap") for d in self.dirs]
        ds, _ = ct.build_dataset(sessions, 5.0, 1.0, 5.0, 3)
        st, m = ct.train_final(ds, [0, 1, 2, 3], args, "logreg")
        target = self.dirs[2]
        sess, rows = ct.predict_session(doc, target)
        rows_l = [r for r in rows if r["count"] is not None]
        Xl = np.array([r["x"] for r in ct.session_windows(
            sess, 5.0, 1.0, 5.0, labelled_only=False)[0]])
        mem_pred = ct.predict_model(m, st.transform(Xl))[0]
        self.assertEqual([r["pred"] for r in rows], mem_pred.tolist())
        # CLI --predict prints the same per-window predictions.
        rc, out, err = run_cli(["--predict", self.model, target])
        self.assertEqual(rc, 0, err)
        lines = [ln for ln in out.splitlines()
                 if ln and not ln.startswith("#")]
        self.assertTrue(lines[0].startswith("t_start\tt_rel_s\tpred\tp_0"))
        cli_pred = [ln.split("\t")[2] for ln in lines[1:]]
        self.assertEqual(cli_pred,
                         [ct.class_name(r["pred"], 3) for r in rows])
        self.assertIn("scored on this session's labels", out)
        self.assertGreater(len(rows_l), 0)

    def test_predict_without_labels(self):
        d = os.path.join(self.tmp, "2026-11-03_100000")
        make_synthetic(d, 1_800_100_000.0, [(2, 20)], seed=99,
                       with_labels=False)
        self.assertFalse(os.path.exists(os.path.join(d, "labels.jsonl")))
        rc, out, err = run_cli(["--predict", self.model, d])
        self.assertEqual(rc, 0, err)
        self.assertIn("no labels in this session", out)
        lines = [ln for ln in out.splitlines()
                 if ln and not ln.startswith("#")]
        self.assertEqual(len(lines) - 1, 20 - 5 + 1)   # windows of 5 s, hop 1
        self.assertTrue(all(ln.endswith("\t-") for ln in lines[1:]))

    def test_predict_other_packet_rate(self):
        # Trained at 25 frames/s; a 50 frames/s session must still be read
        # (differences and bands use a uniform grid, z-scores are clipped).
        d = os.path.join(self.tmp, "2026-11-03_120000")
        make_synthetic(d, 1_800_100_000.0, [(0, 20), (1, 20), (2, 20),
                                            (3, 20)], seed=77, rate=50.0)
        doc = ct.load_model(self.model)
        _, rows = ct.predict_session(doc, d)
        lab = [r for r in rows if r["count"] is not None]
        acc = np.mean([r["pred"] == min(r["count"], 3) for r in lab])
        self.assertGreater(acc, 0.8)

    def test_saved_centroid_and_ordinal(self):
        for kind in ("centroid", "ordinal"):
            mp = os.path.join(self.tmp, kind + ".json")
            rc, out, err = run_cli(self.dirs[:2] + [
                "--out", os.path.join(self.tmp, "r_" + kind),
                "--save-model", mp, "--model", kind])
            self.assertEqual(rc, 0, err)
            rc, out, err = run_cli(["--predict", mp, self.dirs[3]])
            self.assertEqual(rc, 0, err)
            self.assertIn("scored on this session's labels", out)


class TestSingleSessionAndErrors(TmpDirCase):
    def test_single_session_no_heldout(self):
        d = os.path.join(self.tmp, "2026-11-04_100000")
        make_synthetic(d, 1_800_200_000.0, [(0, 20), (1, 20)], seed=5,
                       reboot_at=300)
        out = os.path.join(self.tmp, "rep")
        rc, so, se = run_cli([d, "--out", out])
        self.assertEqual(rc, 0, se)
        with open(os.path.join(out, "report.json"), encoding="utf-8") as f:
            rep = json.load(f)
        lo = rep["evaluations"]["leave_one_session_out"]
        self.assertIn("no held-out evaluation possible", lo["skipped"])
        self.assertIn("skipped", rep["evaluations"]["leave_one_day_out"])
        self.assertIn("in_sample", rep)
        self.assertEqual(rep["warning"], "trained on 1 sessions, 1 days; not "
                         "a product accuracy until scored on unseen days")
        self.assertIn("not run", so)

    def test_root_folder_expands(self):
        for i in range(2):
            make_synthetic(os.path.join(self.tmp, "2026-11-05_10000%d" % i),
                           1_800_300_000.0 + i * 1000, [(0, 12), (2, 12)],
                           seed=30 + i)
        out = os.path.join(self.tmp, "rep")
        rc, so, se = run_cli([self.tmp, "--out", out])
        self.assertEqual(rc, 0, se)
        with open(os.path.join(out, "report.json"), encoding="utf-8") as f:
            rep = json.load(f)
        self.assertEqual(len(rep["sessions"]), 2)

    def test_no_labelled_windows_is_an_error(self):
        d = os.path.join(self.tmp, "2026-11-06_100000")
        make_synthetic(d, 1_800_400_000.0, [(1, 10)], seed=7,
                       with_labels=False)
        rc, so, se = run_cli([d, "--out", os.path.join(self.tmp, "r")])
        self.assertEqual(rc, 2)
        self.assertIn("no labelled windows", se)

    def test_not_a_session(self):
        rc, so, se = run_cli([self.tmp, "--out", os.path.join(self.tmp, "r")])
        self.assertEqual(rc, 2)
        self.assertIn("not a session folder", se)


# ---------------------------------------------------------------------------
# count_train: holes in the stream, mixed walking in the report
# ---------------------------------------------------------------------------

class TestGapsAndWalking(TmpDirCase):
    def test_gap_windows_dropped(self):
        p = os.path.join(self.tmp, "2026-11-07_090000")
        w = SessionWriter(p, 1000.0)
        i = 0
        t = 1000.0
        while t < 1060.0:
            if not 1030.0 <= t < 1033.0:          # a 3 s board outage
                w.frame(t, int((t - 1000.0) * 1e6), -50,
                        lltf_raw(np.full(26, 100 + (i % 7)), np.zeros(26)))
            t += 0.02
            i += 1
        w.label(1000.0, "set", count=1)
        w.close()
        s = ct.Session(p, source="ap")
        rows0, d0 = ct.session_windows(s, 5.0, 1.0, 5.0)
        rows1, d1 = ct.session_windows(s, 5.0, 1.0, 5.0, max_gap=1.0)
        self.assertNotIn("gap in stream", d0)
        self.assertGreater(d1.get("gap in stream", 0), 0)
        for r in rows1:   # no kept window overlaps the outage
            self.assertTrue(r["t1"] <= 1031.0 or r["t0"] >= 1032.0,
                            (r["t0"], r["t1"]))
        self.assertTrue(any(1027.0 < r["t1"] <= 1035.0 and
                            r["t0"] < 1033.0 for r in rows0))

    def test_cli_max_gap_saved_and_mixed_walking_excluded(self):
        d1 = os.path.join(self.tmp, "2026-11-08_090000")
        d2 = os.path.join(self.tmp, "2026-11-08_100000")
        make_synthetic(d1, 1_800_500_000.0, [(0, 40), (2, 40)], seed=21)
        make_synthetic(d2, 1_800_510_000.0, [(2, 40), (0, 40)], seed=22)
        out = os.path.join(self.tmp, "rep")
        model = os.path.join(self.tmp, "m.json")
        rc, so, se = run_cli([d1, d2, "--out", out, "--save-model", model,
                              "--max-gap", "0.5"])
        self.assertEqual(rc, 0, se)
        with open(model, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["max_gap"], 0.5)
        with open(os.path.join(out, "report.md"), encoding="utf-8") as f:
            md = f.read()
        self.assertIn("selection bias", md)
        self.assertIn("max gap 0.5 s", md)
        with open(os.path.join(out, "report.json"), encoding="utf-8") as f:
            rep = json.load(f)
        bw = rep["evaluations"]["leave_one_session_out"]["by_walking"]
        self.assertIn("n_walking_mixed", bw["logreg"])

    def test_predict_in_sample_note(self):
        d1 = os.path.join(self.tmp, "2026-11-09_090000")
        d2 = os.path.join(self.tmp, "2026-11-09_100000")
        make_synthetic(d1, 1_800_600_000.0, [(0, 30), (2, 30)], seed=31)
        make_synthetic(d2, 1_800_610_000.0, [(2, 30), (0, 30)], seed=32)
        model = os.path.join(self.tmp, "m.json")
        rc, _, se = run_cli([d1, d2, "--out", os.path.join(self.tmp, "r"),
                             "--save-model", model])
        self.assertEqual(rc, 0, se)
        rc, so, se = run_cli(["--predict", model, d1])
        self.assertEqual(rc, 0, se)
        self.assertIn("IN-SAMPLE", so)


# ---------------------------------------------------------------------------
# lab_server.py: labels, undo, layout, seq accounting (no threads)
# ---------------------------------------------------------------------------

def make_lab(root, board_port=9, bind="127.0.0.1"):
    a = argparse.Namespace(board="127.0.0.1", board_port=board_port,
                           udp_port=0, root=root, http_port=0, bind=bind)
    return lab_server.Lab(a)


def read_jsonl(path):
    with open(path, encoding="utf-8") as f:
        return [json.loads(x) for x in f if x.strip()]


class TestLabServer(TmpDirCase):
    def setUp(self):
        super().setUp()
        self.lab = make_lab(self.tmp)

    def tearDown(self):
        try:
            self.lab.shutdown()
        finally:
            self.lab.sock.close()
        super().tearDown()

    def _set(self, count, walking=0, seats=()):
        return self.lab.post_label({"event": "set", "count": count,
                                    "walking": walking,
                                    "seats": list(seats)})

    def _events(self):
        s = self.lab.session
        return read_jsonl(os.path.join(s["dir"], "labels.jsonl"))

    def test_live_dist_one_frame_size_only(self):
        rng = np.random.default_rng(3)
        h0 = rng.uniform(30, 90, 64)

        def raw(sigma, n=64, h=h0):
            a = h[:n] * (1 + sigma * rng.standard_normal(n))
            re = np.clip(np.round(a), 0, 127).astype(np.int8)
            return np.stack([np.zeros(n, np.int8), re], 1).tobytes()
        t0 = 1000.0
        with self.lab.lock:
            for i in range(50):          # 50 quiet 128 B frames in 1 s
                full = csi_record.decode_amplitude(raw(0.01), 0)
                self.lab._dist_add_locked(t0 + i * 0.019, 128, full)
            for i in range(10):          # 10 frames of another size: ignored
                full = csi_record.decode_amplitude(raw(0.5, 20), 0)
                self.lab._dist_add_locked(t0 + 0.5 + i * 0.04, 40, full)
        d, ln, n = self.lab.live_dist(t0 + 0.95)
        self.assertEqual((ln, n), (128, 50))
        self.assertLess(d, 0.02)
        with self.lab.lock:             # old frames leave the window
            self.lab._dist_add_locked(t0 + 5, 128,
                                      csi_record.decode_amplitude(raw(0.01), 0))
        self.assertEqual(self.lab.live_dist(t0 + 5)[2], 1)
        self.assertIsNone(self.lab.live_dist(t0 + 5)[0])   # too few frames
        snap = self.lab.make_snapshot()
        self.assertIn("dist", snap)

    def test_board_found_by_mac_and_followed(self):
        NEIGH1 = ("192.168.103.36 dev wlo1 lladdr d0:cf:13:e0:02:3c STALE\n"
                  "192.168.103.99 dev wlo1  FAILED\n"
                  "fe80::1 dev wlo1 lladdr d0:cf:13:e0:02:3c router REACHABLE\n")
        self.assertEqual(lab_server.neigh_lookup("d0:cf:13:e0:02:3c", NEIGH1), "192.168.103.36")
        self.assertIsNone(lab_server.neigh_lookup("d0:cf:13:e0:02:84", NEIGH1))
        self.assertEqual(lab_server.normalise_mac("D0-CF-13-E0-02-3C"), "d0:cf:13:e0:02:3c")
        with self.assertRaises(ValueError):
            lab_server.normalise_mac("d0:cf:13")
        tables = ["", "192.168.103.28 dev wlo1 lladdr d0:cf:13:e0:02:3c REACHABLE\n"]
        sent = []
        a = argparse.Namespace(board=None, board_mac="D0:CF:13:E0:02:3C", board_port=9,
                               udp_port=0, root=os.path.join(self.tmp, "m"), http_port=0,
                               bind="127.0.0.1")
        lab = lab_server.Lab(a, neigh=lambda: tables[0] if len(sent) == 0 else tables[1],
                             broadcasts=lambda: sent.append(1) or ["127.0.0.1"])
        try:
            self.assertIsNone(lab.board_ip)
            self.assertTrue(lab._needs_resolve_locked(1000.0))
            self.assertEqual(lab.resolve_board(now=1000.0, wait_s=0), "192.168.103.28")
            self.assertEqual((lab.board_ip, lab.bcast_sent, lab.board_moves), ("192.168.103.28", 1, 0))
            # data flowing: no re-resolve; silent for 20 s: re-resolve
            lab.last_pkt = 1010.0
            self.assertFalse(lab._needs_resolve_locked(1025.0))
            self.assertTrue(lab._needs_resolve_locked(1031.0))
            # DHCP moved it: found in the table, no broadcast this time
            tables[1] = "192.168.101.120 dev wlo1 lladdr d0:cf:13:e0:02:3c DELAY\n"
            self.assertEqual(lab.resolve_board(now=1031.0, wait_s=0), "192.168.101.120")
            self.assertEqual((lab.bcast_sent, lab.board_moves), (1, 1))
            snap = lab.make_snapshot()
            self.assertEqual((snap["board_mac"], snap["board_moves"]), ("d0:cf:13:e0:02:3c", 1))
        finally:
            try:
                lab.shutdown()
            finally:
                lab.sock.close()

    def test_amp_row_never_mixes_frame_sizes(self):
        # 2026-12-01: 490 B and 212 B frames both bin to 64 values, and a
        # length check on the binned vector let them average together.
        def hdr(seq, csi_len):
            h, _ = csi_record.parse_cs11(cs11(0x03, seq, 1000 * seq, -40, bytes(csi_len)))
            return h
        with self.lab.lock:
            for i in range(10):
                self.lab._cs11_locked(1000.0 + i * 0.02, hdr(i, 128), np.full(64, 10.0))
            for i in range(3):
                self.lab._cs11_locked(1000.3 + i * 0.02, hdr(20 + i, 40), np.full(64, 100.0))
        snap = self.lab.make_snapshot(take_amp=True)
        self.assertEqual((snap["amp_len"], snap["amp_n"]), (128, 10))
        self.assertEqual(set(snap["amp"]), {10.0})
        # the accumulators restart after a row
        self.assertNotIn("amp_n", self.lab.make_snapshot(take_amp=True))

    def test_undo_after_unsure_restores_last_label(self):
        self.lab.start_session("t")
        self._set(1)
        self._set(3)
        self.lab.post_label({"event": "stop", "note": "unsure"})
        self.assertIsNone(self.lab.label)
        r = self.lab.undo()
        self.assertEqual(r["label"]["count"], 3)
        ev = self._events()[-1]
        self.assertEqual((ev["event"], ev["count"], ev.get("note")),
                         ("set", 3, "undo"))
        # once more: back to 1
        self.assertEqual(self.lab.undo()["label"]["count"], 1)

    def test_undo_set_after_unsure_returns_to_unlabelled(self):
        self.lab.start_session("t")
        self._set(1)
        self.lab.post_label({"event": "stop", "note": "unsure"})
        self._set(2)
        r = self.lab.undo()
        self.assertIsNone(r["label"])
        ev = self._events()[-1]
        self.assertEqual((ev["event"], ev.get("note")), ("stop", "undo"))
        # the label file agrees: unlabelled from that time on
        labels = csi_record.load_labels(self.lab.session["dir"])
        self.assertIsNone(csi_record.label_at(labels, ev["t"] + 1.0))

    def test_unsure_with_no_history_does_not_enable_undo(self):
        self.lab.post_label({"event": "stop", "note": "unsure"})
        self.assertFalse(self.lab.make_snapshot()["can_undo"])
        with self.assertRaises(RuntimeError):
            self.lab.undo()

    def test_undo_first_label_unlabels(self):
        self._set(2)
        self.assertIsNone(self.lab.undo()["label"])
        self.assertFalse(self.lab.make_snapshot()["can_undo"])

    def test_labels_and_label_at(self):
        self.lab.set_layout({"version": 1, "cols": 4, "rows": 3,
                             "cell_m": 0.6, "board": {"col": 0, "row": 0},
                             "ap": None, "seats": [
                                 {"id": "S1", "col": 1, "row": 0, "name": ""},
                                 {"id": "S2", "col": 2, "row": 0,
                                  "name": ""}]})
        self.lab.start_session("t")
        self._set(2, 1, ["S1"])
        t_mid = time.time()
        time.sleep(0.01)
        self._set(2, 0, ["S1", "S2"])
        self.lab.post_label({"event": "note", "note": "door"})
        info = self.lab.stop_session()
        labels = csi_record.load_labels(info["dir"])
        self.assertEqual([e["event"] for e in labels],
                         ["start", "set", "set", "note", "stop"])
        self.assertEqual(csi_record.label_at(labels, t_mid)["walking"], 1)
        self.assertIsNone(csi_record.label_at(labels, labels[-1]["t"] + 1))
        with open(os.path.join(info["dir"], "meta.json"),
                  encoding="utf-8") as f:
            self.assertIn("stopped", json.load(f))

    def test_layout_validation_and_removed_seat(self):
        good = {"version": 1, "cols": 4, "rows": 3, "cell_m": 0.6,
                "board": {"col": 0, "row": 0}, "ap": None,
                "seats": [{"id": "S1", "col": 1, "row": 0, "name": "a"},
                          {"id": "S2", "col": 2, "row": 0, "name": "b"}]}
        self.lab.set_layout(good)
        for sid in ("<s>x</s>", "", "S 1", "a" * 17, 'x"y'):
            bad = json.loads(json.dumps(good))
            bad["seats"][0]["id"] = sid
            with self.assertRaises(ValueError, msg=sid):
                self.lab.set_layout(bad)
        with self.assertRaises(ValueError):
            self._set(1, 0, ["S9"])            # unknown seat
        self.lab.start_session("t")
        self._set(1, 0, ["S1", "S2"])
        self.lab.post_label({"event": "stop", "note": "unsure"})  # None
        one = json.loads(json.dumps(good))
        one["seats"] = one["seats"][:1]
        self.lab.set_layout(one)               # history holds a None
        self.assertEqual(self.lab.undo()["label"]["seats"], ["S1"])

    def test_seq_accounting_stray_and_reboot(self):
        lab = self.lab
        sl = lab._seq_locked
        t = 50_000_000
        for k in range(100, 110):
            sl(k, t + k * 20_000)
        sl(111, t + 111 * 20_000)            # 1 lost (110)
        self.assertEqual((lab.drops, lab.reboots), (1, 0))
        sl(0, 0)                              # stray: clock "went back"
        self.assertEqual(lab.reboots, 1)
        sl(112, t + 112 * 20_000)             # continues: stray undone
        self.assertEqual((lab.drops, lab.reboots, lab.out_of_order),
                         (1, 0, 1))
        sl(112 + 100_000, t + 113 * 20_000)   # stray: big forward jump
        self.assertEqual(lab.reboots, 1)
        sl(113, t + 113 * 20_000 + 10)        # continues: undone again
        self.assertEqual((lab.drops, lab.reboots, lab.out_of_order),
                         (1, 0, 2))
        sl(0xFFFF0000, t + 114 * 20_000)      # "late" half: out of order
        sl(114, t + 114 * 20_000 + 10)
        self.assertEqual((lab.drops, lab.reboots, lab.out_of_order),
                         (1, 0, 3))
        sl(0, 300_000)                        # a real restart
        sl(1, 320_000)
        sl(2, 340_000)
        self.assertEqual((lab.drops, lab.reboots), (1, 1))

    def test_malformed_datagrams_rejected(self):
        good = cs11(3, 1, 1000, -50, b"\x01\x02" * 10)
        bad = [b"", b"CS1", b"CS11", good[:31], good[:-1], good + b"\x00",
               b"CS11" + bytes([2]) + good[5:],          # version 2
               good[:6] + struct.pack("<H", 769) + good[8:],
               good[:6] + struct.pack("<H", 0xFFFF) + good[8:],
               b"XXXX" + good[4:], b"JS11", b"JS11{bad", b"JS11[1]",
               b"JS11\xff\xfe", b"CS11HELLO"]
        for d in bad:
            with self.assertRaises(csi_record.DatagramError, msg=d[:12]):
                csi_record.parse_datagram(d)
        kind, hdr, raw = csi_record.parse_datagram(good)
        self.assertEqual((kind, hdr["seq"], len(raw)), ("CS11", 1, 20))

    def test_start_failure_leaves_no_half_session(self):
        orig = self.lab._write_meta_locked

        def boom(*a, **k):
            raise OSError("disk full (test)")
        self.lab._write_meta_locked = boom
        with self.assertRaises(OSError):
            self.lab.start_session("t")
        self.assertIsNone(self.lab.session)
        self.lab._write_meta_locked = orig
        self.lab.start_session("t2")                # works again
        self.lab._write_meta_locked = boom
        with self.assertRaises(OSError):
            self.lab.stop_session()
        self.assertIsNone(self.lab.session)          # left recording state
        self.lab._write_meta_locked = orig


# ---------------------------------------------------------------------------
# lab_server.py over HTTP: Host / Origin / Content-Type / Content-Length
# ---------------------------------------------------------------------------

class TestLabHttp(TmpDirCase):
    def setUp(self):
        super().setUp()
        self.lab = make_lab(self.tmp)
        lab_server.Handler.lab = self.lab
        self.srv = lab_server.Server(("127.0.0.1", 0), lab_server.Handler)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever,
                         kwargs={"poll_interval": 0.1}, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.lab.shutdown()
        self.lab.sock.close()
        super().tearDown()

    def req(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        h = {"Content-Type": "application/json"}
        h.update(headers or {})
        data = None if body is None else (body if isinstance(body, bytes)
                                          else json.dumps(body).encode())
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        out = r.status, json.loads(r.read() or b"null")
        c.close()
        return out

    def test_same_origin_ok(self):
        o = {"Origin": "http://127.0.0.1:%d" % self.port}
        self.assertEqual(self.req("GET", "/api/state")[0], 200)
        self.assertEqual(self.req("POST", "/api/label",
                                  {"count": 1}, o)[0], 200)
        self.assertEqual(self.req("POST", "/api/undo", {}, o)[0], 200)

    def test_cross_origin_refused(self):
        evil = {"Origin": "http://evil.example"}
        self.assertEqual(self.req("POST", "/api/session/start", {}, evil)[0],
                         403)
        self.assertIsNone(self.lab.session)
        self.assertEqual(self.req("POST", "/api/label", {"count": 1},
                                  {"Origin": "null"})[0], 403)
        self.assertEqual(self.req("GET", "/api/state", None,
                                  {"Host": "attacker.example:%d"
                                   % self.port})[0], 403)

    def test_simple_post_refused(self):
        st, j = self.req("POST", "/api/label", b'{"count":1}',
                         {"Content-Type": "text/plain"})
        self.assertEqual(st, 400)
        self.assertIn("Content-Type", j["error"])
        self.assertIsNone(self.lab.label)

    def test_negative_content_length(self):
        s = socket.create_connection(("127.0.0.1", self.port), timeout=3)
        s.sendall(b"POST /api/label HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                  b"Content-Type: application/json\r\n"
                  b"Content-Length: -1\r\n\r\n")
        t0 = time.time()
        data = b""
        while True:
            chunk = s.recv(4096)
            if not chunk:
                break                     # server closed the connection
            data += chunk
        s.close()
        self.assertLess(time.time() - t0, 2.0)
        self.assertTrue(data.startswith(b"HTTP/1.1 400"), data[:40])


# ---------------------------------------------------------------------------
# End to end: fake_board -> Lab (threads) -> session -> count_train.Session
# ---------------------------------------------------------------------------

class TestEndToEnd(TmpDirCase):
    def test_fake_board_recording(self):
        fa = argparse.Namespace(port=0, bind="127.0.0.1", rate=47.0, seed=5,
                                total=600.0, shape="lltf", other_every=10,
                                drop_every=0, truth=None, duration=0)
        fb = fake_board.FakeBoard(fa)
        fport = fb.sock.getsockname()[1]
        lab = make_lab(self.tmp, board_port=fport)
        ths = [threading.Thread(target=f, daemon=True)
               for f in (fb.rx_loop, fb.tx_loop, lab.hello_loop, lab.rx_loop,
                         lab.flush_loop)]
        for t in ths:
            t.start()
        try:
            time.sleep(1.2)                   # first JS11 arrives
            lab.start_session("e2e")
            lab.post_label({"event": "set", "count": 2, "walking": 1})
            # malformed datagrams from the board's IP are counted, not fatal
            junk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            for d in (b"CS11", b"JS11{bad", b"XXXX"):
                junk.sendto(d, ("127.0.0.1", lab.sock.getsockname()[1]))
            junk.close()
            time.sleep(2.5)
            info = lab.stop_session()
        finally:
            fb.stop.set()
            lab.shutdown()
            for t in ths:
                t.join(2.0)
            fb.sock.close()
            lab.sock.close()
        self.assertGreaterEqual(lab.n_bad, 3)
        self.assertGreater(info["records"], 50)
        with open(os.path.join(info["dir"], "meta.json"),
                  encoding="utf-8") as f:
            meta = json.load(f)
        self.assertEqual(meta["firmware"], "fake_board 00000000")
        self.assertIn("stopped", meta)
        js = [p for _, k, _, p in csi_record.iter_records(info["dir"])
              if k == "JS11"]
        self.assertTrue(js)
        self.assertEqual(list(js[0]), ["t_ms", "state", "present",
                                       "motion_sd", "dev_sd", "level",
                                       "rssi", "rate_hz", "nsub", "fw"])
        s = ct.Session(info["dir"], source="ap")
        self.assertEqual((s.csi_len, s.nsub), (106, 26))
        self.assertGreater(s.stats["used"], 50)
        self.assertEqual(s.window_label(s.t[-1] - 1.0, s.t[-1])[:2], (2, 1))


class TestSigterm(TmpDirCase):
    def test_sigterm_closes_the_session(self):
        p = socket.socket()
        p.bind(("127.0.0.1", 0))
        port = p.getsockname()[1]
        p.close()
        proc = subprocess.Popen(
            [sys.executable, os.path.join(_HERE, "lab_server.py"),
             "--board", "127.0.0.1", "--board-port", "9",
             "--http-port", str(port), "--root", self.tmp],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            url = "http://127.0.0.1:%d/api/session/start" % port
            for _ in range(50):
                try:
                    rq = urllib.request.Request(
                        url, data=b"{}", method="POST",
                        headers={"Content-Type": "application/json"})
                    info = json.loads(urllib.request.urlopen(rq,
                                                             timeout=2).read())
                    break
                except OSError:
                    time.sleep(0.1)
            else:
                self.fail("server did not start")
            time.sleep(0.3)
            proc.send_signal(signal.SIGTERM)
            proc.wait(timeout=10)
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.stdout.close()
        self.assertEqual(proc.returncode, 0)
        ev = read_jsonl(os.path.join(info["dir"], "labels.jsonl"))
        self.assertEqual(ev[-1]["event"], "stop")
        with open(os.path.join(info["dir"], "meta.json"),
                  encoding="utf-8") as f:
            self.assertIn("stopped", json.load(f))


# ---------------------------------------------------------------------------
# js11_to_log.py: session folder -> session_score.py log (2026-11-19)
# ---------------------------------------------------------------------------

import js11_to_log  # noqa: E402

SESSION_SCORE = os.path.join(_HERE, "..", "session_score.py")


def detect_obj(t_ms, present, state="detect"):
    """A Step 11 detect line as the board prints it (main.c json_emit)."""
    return {"t_ms": t_ms, "state": state, "present": present,
            "motion_sd": 1.0, "dev_sd": 1.0, "level": 10, "rssi": -50,
            "rate_hz": 47.7, "nsub": 245, "fw": "test 00000000"}


class TestJs11ToLog(TmpDirCase):
    START = 1_800_000_000.0

    def _session(self, labels, rows, stopped=None, cs11_every=0):
        """rows: [(rel_t, obj)]; labels: [(rel_t, event, count, walking,
        seats)]. Returns the session folder."""
        d = os.path.join(self.tmp, "sess")
        w = SessionWriter(d, self.START)
        for i, (rt, obj) in enumerate(rows):
            if cs11_every and i % cs11_every == 0:
                w.frame(self.START + rt, int(rt * 1e6), -50,
                        lltf_raw([1] * NSUB, [1] * NSUB))
            w.js(self.START + rt, obj)
        for (rt, ev, c, wk, seats) in labels:
            w.label(self.START + rt, ev, count=c, walking=wk, seats=seats)
        w.close()
        if stopped is not None:
            p = os.path.join(d, "meta.json")
            with open(p, encoding="utf-8") as f:
                meta = json.load(f)
            meta["stopped"] = self.START + stopped
            with open(p, "w", encoding="utf-8") as f:
                json.dump(meta, f)
        return d

    def _convert(self, d):
        out = os.path.join(self.tmp, "out.log")
        with contextlib.redirect_stdout(io.StringIO()):
            rc = js11_to_log.main([d, out])
        self.assertEqual(rc, 0)
        with open(out, encoding="utf-8") as f:
            return out, f.read().splitlines()

    @staticmethod
    def _segments(lines):
        return [ln.split(" ") for ln in lines if ln.startswith("# SEGMENT ")]

    def _truth_rows(self, n=130):
        # present = 1 from 40 s to 99 s (the walk and the still stretch)
        return [(float(t), detect_obj(1000 * t, 1 if 40 <= t < 100 else 0))
                for t in range(n)]

    def test_kinds_order_and_seat_only_change(self):
        labels = [(10.0, "start", None, 0, []),
                  (10.0, "set", 0, 0, []),
                  (40.0, "set", 1, 1, []),
                  (70.0, "set", 1, 0, ["S1"]),
                  (80.0, "set", 1, 0, ["S2"]),   # seats only: same segment
                  (85.0, "note", None, 0, []),    # never changes the label
                  (100.0, "stop", None, 0, [])]
        d = self._session(labels, self._truth_rows(), stopped=130.0, cs11_every=5)
        _, lines = self._convert(d)
        segs = self._segments(lines)
        self.assertEqual([(s[3], s[4], s[5], s[6], s[7]) for s in segs], [
            ("start", "1", "empty", "count=0", "walking=0"),
            ("end", "1", "empty", "count=0", "walking=0"),
            ("start", "2", "walk", "count=1", "walking=1"),
            ("end", "2", "walk", "count=1", "walking=1"),
            ("start", "3", "still", "count=1", "walking=0"),
            ("end", "3", "still", "count=1", "walking=0")])
        self.assertEqual([float(s[2]) for s in segs],
                         [10.0, 40.0, 40.0, 70.0, 70.0, 100.0])
        rows = [ln for ln in lines if not ln.startswith("#")]
        self.assertEqual(len(rows), 130)          # CS11 records ignored
        self.assertTrue(all(js11_to_log.cr.json.loads(r.split(" JSON ", 1)[1])
                            for r in rows))
        # a row stamped exactly at a label change follows the new start
        i40 = lines.index("# SEGMENT 40.00 start 2 walk count=1 walking=1")
        self.assertTrue(lines[i40 + 1].startswith("  40.00 JSON "))
        self.assertEqual(lines[i40 - 1], "# SEGMENT 40.00 end 1 empty count=0 walking=0")

    def test_scored_by_session_score(self):
        labels = [(10.0, "set", 0, 0, []), (40.0, "set", 1, 1, []),
                  (70.0, "set", 1, 0, []), (100.0, "set", 0, 0, []),
                  (125.0, "stop", None, 0, [])]
        d = self._session(labels, self._truth_rows(), stopped=130.0)
        out, _ = self._convert(d)
        js = os.path.join(self.tmp, "score.json")
        p = subprocess.run([sys.executable, SESSION_SCORE, out, "--grace", "0",
                            "--exit-s", "0", "--json", js],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        with open(js, encoding="utf-8") as f:
            R = json.load(f)
        self.assertTrue(R["labelled"])
        segs = {s["idx"]: s for s in R["segments"]}
        self.assertEqual([segs[i]["kind"] for i in sorted(segs)],
                         ["empty", "walk", "still", "empty"])
        # rows 10..39 empty, 40..69 walk, 70..99 still, 100..124 empty
        self.assertEqual(segs[1]["trimmed"]["detect_rows"], 30)
        self.assertEqual(segs[1]["trimmed"]["present_rows"], 0)
        self.assertEqual(segs[2]["trimmed"]["empty_rows"], 0)
        self.assertEqual(segs[3]["trimmed"]["present_fraction"], 1.0)
        self.assertEqual(segs[4]["trimmed"]["detect_rows"], 25)
        self.assertEqual(segs[4]["trimmed"]["present_rows"], 0)
        # rows outside any label (0..9, 125..129) are not scored
        self.assertEqual(sum(s["trimmed"]["detect_rows"] for s in segs.values()), 115)

    def test_repeats_restart_and_non_detect(self):
        rows = [(0.0, detect_obj(0, 0, state="calib-A")),
                (1.0, detect_obj(1000, 0)),
                (2.0, detect_obj(1000, 0)),      # re-sent stale line: dropped
                (3.0, detect_obj(1000, 0)),      # again
                (4.0, detect_obj(2000, 1)),
                (5.0, detect_obj(500, 1))]       # t_ms back: restart?
        d = self._session([(0.5, "set", 1, 0, [])], rows)
        _, lines = self._convert(d)
        self.assertEqual(sum(1 for ln in lines if not ln.startswith("#")), 4)
        head = "\n".join(ln for ln in lines if ln.startswith("# js11_to_log"))
        self.assertIn("4 JS11 rows (1 not 'detect'), 2 repeated JS11 datagrams dropped", head)
        self.assertIn("went backwards 1 time(s)", head)
        # no "stopped" in meta: the open segment ends at the last row
        self.assertEqual(self._segments(lines)[-1][2:4], ["5.00", "end"])

    def test_null_count_and_unsure_are_unlabelled(self):
        labels = [(0.0, "set", None, 1, ["S1"]),   # count null
                  (20.0, "set", 2, 1, []),
                  (40.0, "stop", None, 0, []),     # "Not sure"
                  (60.0, "set", 0, 3, [])]         # count wins: empty
        d = self._session(labels, self._truth_rows(80))
        _, lines = self._convert(d)
        segs = self._segments(lines)
        self.assertEqual([(s[2], s[3], s[5], s[6]) for s in segs], [
            ("20.00", "start", "walk", "count=2"), ("40.00", "end", "walk", "count=2"),
            ("60.00", "start", "empty", "count=0"), ("79.00", "end", "empty", "count=0")])

    def test_refuses_existing_output_and_missing_session(self):
        d = self._session([], self._truth_rows(3))
        out = os.path.join(self.tmp, "exists.log")
        with open(out, "w") as f:
            f.write("keep\n")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(js11_to_log.main([d, out]), 2)
            self.assertEqual(js11_to_log.main([self.tmp, out + "2"]), 2)
        with open(out) as f:
            self.assertEqual(f.read(), "keep\n")
        self.assertFalse(os.path.exists(out + "2"))


class TestRangeMap(TmpDirCase):
    """range_map.py on synthetic walk tests: spot A moves the CSI a lot,
    spot B as little as the still stretches. Says nothing about a room."""
    START = 1_800_000_000.0
    NS = 64

    def _session(self, plan, rate=50.0, ap=True, seed=1):
        """plan: [(seconds, label kwargs, sigma)]. 128-byte int8 CSI
        (64 subcarriers, imag 0), the last 4 tones nulled as guard tones."""
        rng = np.random.default_rng(seed)
        d = os.path.join(self.tmp, "walk")
        w = SessionWriter(d, self.START)
        h0 = rng.uniform(30, 90, self.NS)
        h0[-4:] = 0
        t = self.START
        for i, (secs, lab, sigma) in enumerate(plan):
            w.label(t, "set", **lab)
            for _ in range(int(secs * rate)):
                g = 1 + rng.uniform(-0.03, 0.03)          # AGC-like step
                amp = g * h0 * (1 + sigma * rng.standard_normal(self.NS))
                re = np.clip(np.round(amp), 0, 127).astype(np.int8)
                raw = np.stack([np.zeros(self.NS, np.int8), re], 1).tobytes()
                w.frame(t, int((t - self.START) * 1e6), -40, raw)
                t += 1 / rate
        w.label(t, "stop")
        w.close()
        lay = {"version": 1, "cols": 10, "rows": 6, "cell_m": 0.6,
               "seats": [{"id": "S1", "col": 3, "row": 2, "name": "near"},
                         {"id": "S2", "col": 8, "row": 5, "name": "R2"},
                         {"id": "S3", "col": 5, "row": 5, "name": ""}],
               "board": {"col": 0, "row": 2},
               "ap": {"col": 9, "row": 2} if ap else None}
        with open(os.path.join(d, "layout.json"), "w", encoding="utf-8") as f:
            json.dump(lay, f)
        return d

    STILL = dict(count=4, walking=0, seats=["S3"])   # seat taps ignored

    def _plan(self):
        A = dict(count=4, walking=1, seats=["S1"])
        B = dict(count=4, walking=1, seats=["S2"])
        two = dict(count=4, walking=1, seats=["S1", "S2"])
        return [(20, self.STILL, 0.01), (20, A, 0.08), (20, self.STILL, 0.01),
                (20, B, 0.01), (15, two, 0.08), (20, self.STILL, 0.01),
                (20, B, 0.01), (20, A, 0.08), (15, self.STILL, 0.01)]

    def test_spots_and_still_reference(self):
        r = range_map.analyse(self._session(self._plan()))
        a, b = r["spots"]["S1"], r["spots"]["S2"]
        self.assertEqual(a["verdict"], "clear")
        self.assertEqual(b["verdict"], "not distinguishable today")
        self.assertEqual((a["visits"], b["visits"]), (2, 2))
        self.assertGreater(a["ratio"], 4)
        self.assertNotIn("S3", r["spots"])             # still seat taps unused
        # 20 s stretch, 3 s + 1 s trimmed -> 16 windows; 2 visits
        self.assertEqual(a["windows"], 32)
        self.assertEqual(r["still"]["windows"], 16 * 3 + 11)
        self.assertEqual(r["skipped_windows"]["bad_seats"], 11)
        self.assertEqual(r["csi_len"], 128)

    def test_trim_keeps_label_change_out(self):
        # a 4 s moving stretch leaves 0 windows after trimming 3 s + 1 s
        plan = [(30, self.STILL, 0.01),
                (4, dict(count=1, walking=1, seats=["S1"]), 0.3),
                (30, self.STILL, 0.01)]
        r = range_map.analyse(self._session(plan))
        self.assertNotIn("S1", r["spots"])
        # the still windows right after the burst are trimmed too
        self.assertLess(max(d for _, d, k in r["timeline"]), 0.03)

    def test_not_enough_data(self):
        plan = [(10, self.STILL, 0.01),
                (30, dict(count=1, walking=1, seats=["S1"]), 0.08)]
        r = range_map.analyse(self._session(plan))
        self.assertEqual(r["spots"]["S1"]["verdict"], "not enough data")

    def test_one_visit_and_still_merge(self):
        A = dict(count=1, walking=1, seats=["S1"])
        plan = [(10, dict(count=4, walking=0, seats=[]), 0.01),
                (10, self.STILL, 0.01),        # seat tap while still
                (30, A, 0.08), (25, self.STILL, 0.01)]
        r = range_map.analyse(self._session(plan))
        self.assertEqual(r["spots"]["S1"]["verdict"], "one visit only")
        # 20 s of still with a seat tap inside = one stretch: 16 windows,
        # not 2 x 6; plus 21 after the moving stretch
        self.assertEqual(r["still"]["windows"], 16 + 21)

    def test_labels_from_second_board(self):
        d1 = self._session(self._plan())
        d2 = os.path.join(self.tmp, "walk2")
        os.rename(d1, d2)
        os.remove(os.path.join(d2, "labels.jsonl"))
        os.remove(os.path.join(d2, "layout.json"))
        d1 = self._session(self._plan())                # board 1: labels + layout
        alone = range_map.analyse(d2)                   # no labels of its own
        self.assertEqual((alone["spots"], alone["still"]["windows"]), ({}, 0))
        r = range_map.analyse(d2, labels_from=d1, board_at=(2, 4))
        self.assertEqual(r["spots"]["S1"]["verdict"], "clear")
        self.assertEqual(r["layout"]["board"], {"col": 2, "row": 4})
        self.assertEqual(r["labels_from"], "walk")
        with self.assertRaises(ValueError):             # off the grid
            range_map.analyse(d2, labels_from=d1, board_at=(99, 0))
        out = os.path.join(self.tmp, "b2.html")
        with contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(range_map.main([d2, out, "--board-at", "x"]), 2)
            self.assertEqual(range_map.main([d2, out, "--labels-from", self.tmp]), 2)
            self.assertEqual(range_map.main([d2, out, "--labels-from", d1,
                                             "--board-at", "2,4"]), 0)
        with open(out, encoding="utf-8") as f:
            self.assertIn("labels from walk", f.read())

    def test_fresnel_geometry(self):
        cx, cy, a, b, ang = range_map.fresnel1((0, 0), (5, 0), 2412)
        lam = 299.792458 / 2412
        self.assertAlmostEqual(a, (5 + lam / 2) / 2)
        self.assertAlmostEqual(b, math.sqrt(a * a - 6.25))
        self.assertAlmostEqual(b, 0.5 * math.sqrt(lam * 5), places=2)
        self.assertEqual((cx, cy, ang), (2.5, 0, 0))
        self.assertEqual(range_map.chan_freq(1), 2412)
        self.assertEqual(range_map.chan_freq(36), 5180)

    def test_main_html_json_and_refusals(self):
        d = self._session(self._plan())
        out, js = os.path.join(self.tmp, "m.html"), os.path.join(self.tmp, "m.json")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(range_map.main([d, out, "--json", js]), 0)
        with open(out, encoding="utf-8") as f:
            h = f.read()
        self.assertIn("<ellipse", h)                    # AP placed -> model
        self.assertIn("Not a detection range", h)
        with open(js, encoding="utf-8") as f:
            j = json.load(f)
        self.assertEqual(j["spots"]["S1"]["verdict"], "clear")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(range_map.main([d, out]), 2)          # exists
            self.assertEqual(range_map.main([self.tmp + "/none", out + "2"]), 2)
        self.assertFalse(os.path.exists(out + "2"))
        d2 = self._session(self._plan(), ap=False)
        o2 = os.path.join(self.tmp, "n.html")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(range_map.main([d2, o2]), 0)
        with open(o2, encoding="utf-8") as f:
            self.assertNotIn("<ellipse", f.read())


class FakeLabs:
    """Stands in for the lab_servers' HTTP API (no network)."""
    def __init__(self):
        self.layout = {"version": 1, "cols": 8, "rows": 5, "cell_m": 0.6,
                       "seats": [{"id": "S1", "col": 2, "row": 2, "name": ""}],
                       "board": {"col": 0, "row": 0}, "ap": None}
        self.states = {}
        self.down = set()
        self.puts = 0

    def __call__(self, url, method="GET", body=None):
        base, path = url.rsplit("/api/", 1)
        if base in self.down:
            raise OSError("connection refused")
        if path == "layout":
            if method == "PUT":
                self.layout = csi_record.validate_layout(body)
                self.puts += 1
            return json.loads(json.dumps(self.layout))
        return self.states[base]


class TestRangeDashboard(TmpDirCase):
    B1, B2 = "http://b1", "http://b2"

    def _dash(self, maps=None):
        self.labs = FakeLabs()
        for u in (self.B1, self.B2):
            self.labs.states[u] = {"rate": 50.0, "rssi": -40, "drops": 0,
                                   "reboots": 0, "dist": 0.02, "dist_len": 490,
                                   "js": {"present": 0, "state": "detect"},
                                   "session": {"active": False}}
        self.cfg = os.path.join(self.tmp, "dash", "config.json")
        return range_dashboard.Dashboard(
            [("board 1", self.B1), ("board 2", self.B2)], self.cfg,
            maps or {}, fetch=self.labs)

    def test_poll_quiet_level_ratio_and_a_down_board(self):
        d = self._dash()
        for i in range(70):
            self.labs.states[self.B1]["dist"] = 0.02 + 0.001 * (i % 5)
            d.poll_once(now=1000.0 + i)
        v = d.view(now=1069.0)
        b1 = v["boards"][0]
        self.assertTrue(v["layout_ok"])
        self.assertAlmostEqual(b1["quiet"], 0.02, places=3)
        self.labs.states[self.B1]["dist"] = 0.08     # 4x the quiet level
        d.poll_once(now=1070.0)
        self.assertGreater(d.view(now=1070.0)["boards"][0]["ratio"], 3.5)
        self.labs.down.add(self.B2)
        d.poll_once(now=1071.0)
        b2 = d.view(now=1071.0)["boards"][1]
        self.assertFalse(b2["ok"])
        self.assertIn("refused", b2["err"])
        self.assertTrue(d.view(now=1071.0)["boards"][0]["ok"])
        # quiet level needs QUIET_MIN_N samples
        self.assertIsNone(self._dash().view()["boards"][0]["quiet"])

    def test_history_window(self):
        d = self._dash()
        d.poll_once(now=0.0)
        d.poll_once(now=range_dashboard.HIST_S + 10)
        self.assertEqual(len(d.hist["board 1"]), 1)

    def test_place_ap_and_boards(self):
        d = self._dash()
        d.poll_once(now=1.0)
        d.place("ap", 7, 2)
        self.assertEqual(self.labs.layout["ap"], {"col": 7, "row": 2})
        d.place("board", 1, 3, "board 1")           # first board -> its layout
        self.assertEqual(self.labs.layout["board"], {"col": 1, "row": 3})
        d.place("board", 5, 4, "board 2")           # others -> config file
        self.assertEqual(self.labs.puts, 2)
        with open(self.cfg, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["cells"]["board 2"], {"col": 5, "row": 4})
        v = d.view()
        self.assertEqual([b["cell"] for b in v["boards"]],
                         [{"col": 1, "row": 3}, {"col": 5, "row": 4}])
        for bad in (("ap", 8, 0, None), ("board", 1, 1, "board 9"),
                    ("tv", 1, 1, None), ("ap", "1", 1, None)):
            with self.assertRaises(ValueError):
                d.place(*bad)
        # the config survives a restart
        d2 = range_dashboard.Dashboard([("board 1", self.B1), ("board 2", self.B2)],
                                       self.cfg, fetch=self.labs)
        self.assertEqual(d2.cfg["cells"]["board 2"], {"col": 5, "row": 4})

    def test_measured_maps_and_bad_arguments(self):
        js = os.path.join(self.tmp, "m.json")
        with open(js, "w", encoding="utf-8") as f:
            json.dump({"session": "x", "spots": {"S1": {
                "verdict": "clear", "above_still": 0.8, "visits": 2,
                "windows": 40}}}, f)
        d = self._dash({"board 2": js})
        v = d.view()
        self.assertTrue(v["measured"])
        self.assertEqual(v["boards"][1]["map"]["spots"]["S1"]["verdict"], "clear")
        self.assertIsNone(v["boards"][0]["map"])
        with self.assertRaises(ValueError):
            range_dashboard.Dashboard([("a", self.B1)], None, {"zz": js}, fetch=self.labs)
        with self.assertRaises(ValueError):
            range_dashboard.Dashboard([("a", self.B1), ("a", self.B2)], None, fetch=self.labs)
        with self.assertRaises(ValueError):
            range_dashboard.Dashboard([], None, fetch=self.labs)

    def test_http_page_api_and_host_guard(self):
        d = self._dash()
        d.poll_once(now=1.0)
        range_dashboard.Handler.dash = d
        srv = range_dashboard.Server(("127.0.0.1", 0), range_dashboard.Handler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            def req(method, path, body=None, headers=None):
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                c.request(method, path, body=body, headers=headers or {})
                r = c.getresponse()
                out = (r.status, r.read())
                c.close()
                return out
            st, body = req("GET", "/")
            self.assertEqual(st, 200)
            self.assertIn(b"<title>Board range map</title>", body)
            st, body = req("GET", "/api/all")
            self.assertEqual((st, len(json.loads(body)["boards"])), (200, 2))
            st, _ = req("GET", "/api/all", headers={"Host": "evil.example"})
            self.assertEqual(st, 403)
            st, _ = req("POST", "/api/place", json.dumps({"what": "ap", "col": 1, "row": 1}),
                        {"Origin": "http://evil.example", "Content-Type": "application/json"})
            self.assertEqual(st, 403)
            st, body = req("POST", "/api/place", json.dumps({"what": "ap", "col": 1, "row": 1}),
                           {"Content-Type": "application/json"})
            self.assertEqual(st, 200)
            st, _ = req("POST", "/api/place", json.dumps({"what": "ap", "col": 99, "row": 1}),
                        {"Content-Type": "application/json"})
            self.assertEqual(st, 400)
        finally:
            srv.shutdown()
            srv.server_close()


# --- flash log (Step 11 CONFIG_CSI_FLASH_LOG) -------------------------------

def flog_rec(typ, payload):
    n = 1 + len(payload)
    return bytes([n & 0xFF, n >> 8, typ]) + payload


def flog_detect(t_ms, present, motion, dev, level=10, rssi=-45, nsub=229, rate=39.7):
    return flog_rec(1, struct.pack("<IBhbHfff", t_ms, present, level, rssi, nsub,
                                   motion, dev, rate))


def flog_state(t_ms, name, rem):
    return flog_rec(2, struct.pack("<IiB", t_ms, rem, len(name)) + name.encode())


def flog_sector(seq, boot, t_us, unix_us, recs, fw="3caf978-dirty 5e8171c9", lost=0):
    import zlib
    data = b"".join(recs)
    hdr = struct.pack("<4sBBHIIQqII24s", b"CL11", 1, 64, len(data), seq, boot, t_us,
                      unix_us, zlib.crc32(data), lost, fw.encode()[:23])
    sec = hdr + data
    return sec + b"\xff" * (4096 - len(sec))


class TestFlogExport(TmpDirCase):
    T0 = 1796050000.0          # unix s of boot A's t_us 0

    def _dump(self, sectors, name="dump.bin"):
        p = os.path.join(self.tmp, name)
        with open(p, "wb") as f:
            f.write(b"".join(sectors))
        return p

    def _export(self, dump, *extra):
        out = os.path.join(self.tmp, "out%d" % len(os.listdir(self.tmp)))
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            flog_export.main([dump, out] + list(extra))
        return out, err.getvalue()

    def _ring(self):
        A, B = 0xAAAA0001, 0xBBBB0002
        ua = int(self.T0 * 1e6)
        ub = int((self.T0 + 5000) * 1e6)            # boot B 5000 s later
        cs = cs11(0x03, 7, 2_000_000, -44, bytes(range(20)))
        s3 = flog_sector(3, A, 1_000_000, ua + 1_000_000,
                         [flog_rec(4, struct.pack("<I", 1)), flog_state(1000, "leave-room", 99),
                          flog_rec(3, cs)])
        s4 = flog_sector(4, A, 3_000_000, ua + 3_000_000,
                         [flog_detect(3000, 1, 6.25, 12.5), flog_state(3500, "no_csi", -1)])
        s5 = flog_sector(5, B, 1_000_000, ub + 1_000_000,
                         [flog_rec(4, struct.pack("<I", 9)), flog_detect(2000, 0, -0.5, 0.25)])
        s6 = flog_sector(6, B, 4_000_000, ub + 4_000_000, [flog_detect(4000, 0, -0.5, 0.75)])
        # wrapped ring: index order 5, 6, 3, 4
        return self._dump([s5, s6, s3, s4]), cs

    def test_wrap_and_multi_boot_order_and_formats(self):
        dump, cs = self._ring()
        out, _ = self._export(dump)
        recs = list(csi_record.iter_records(out))
        ts = [t for t, *_ in recs]
        self.assertEqual(ts, sorted(ts))
        self.assertAlmostEqual(ts[0], self.T0 + 1.0, places=3)      # leave-room line
        js = [p for _, k, _, p in recs if k == "JS11"]
        self.assertEqual(js[0], {"t_ms": 1000, "state": "leave-room", "present": 0,
                                 "remaining_s": 99})
        self.assertEqual(js[1]["motion_sd"], 6.25)
        self.assertEqual(js[1]["fw"], "3caf978-dirty 5e8171c9")
        self.assertEqual(js[2], {"t_ms": 3500, "state": "no_csi", "present": 0})
        self.assertEqual([p["t_ms"] for p in js[3:]], [2000, 4000])  # boot B after A
        raw = [p for _, k, _, p in recs if k == "CS11"]
        self.assertEqual(raw, [bytes(range(20))])
        meta = csi_record.load_meta(out)
        self.assertEqual([b["reset"] for b in meta["source"]["boots"]], ["POWERON", "BROWNOUT"])
        self.assertEqual(meta["source"]["seq_gaps"], 0)
        # the JSON text is the firmware's printf format
        with open(os.path.join(out, "csi.bin"), "rb") as f:
            self.assertIn(b'"motion_sd":6.25,"dev_sd":12.50,"level":10,"rssi":-45,'
                          b'"rate_hz":39.7,"nsub":229,', f.read())

    def test_old_and_shadow_records_in_one_ring(self):
        u = int(self.T0 * 1e6)
        d2 = flog_rec(5, struct.pack("<IBhbHfff", 2000, 1, 120, -44, 240, 6.5, 0.25, 40.6)
                      + struct.pack("<fB", 9.75, 0b00011))
        s1 = flog_sector(1, 7, 0, u, [flog_detect(1000, 0, 0.5, 0.25)], fw="old 8bcc")
        s2 = flog_sector(2, 8, 0, u + 10_000_000, [d2], fw="new 1234")
        out, _ = self._export(self._dump([s2, s1]))
        with open(os.path.join(out, "csi.bin"), "rb") as f:
            raw = f.read()
        self.assertIn(b'"nsub":240,"fw":"new 1234","m_max":9.75,"sh":3}', raw)
        self.assertIn(b'"nsub":229,"fw":"old 8bcc"}', raw)
        js = [p for _, k, _, p in csi_record.iter_records(out) if k == "JS11"]
        self.assertEqual([p["t_ms"] for p in js], [1000, 2000])
        self.assertNotIn("sh", js[0])
        self.assertEqual(js[1]["sh"] & 1, js[1]["present"])

    def test_detect3_record_and_worst_line_length(self):
        u = int(self.T0 * 1e6)
        d3 = flog_rec(6, struct.pack("<IBhbHfff", 3000, 1, 999, -44, 240, 6.5, 0.25, 40.6)
                      + struct.pack("<fB", 9.75, 0b00001)
                      + struct.pack("<HHHHfBBBH", 20, 1, 0, 3, 41.5, 4, 4, 11, 1514))
        out, _ = self._export(self._dump([flog_sector(1, 9, 0, u, [d3], fw="3caf978-dirty 0cb212b5")]))
        with open(os.path.join(out, "csi.bin"), "rb") as f:
            raw = f.read()
        self.assertIn(b'"m_max":9.75,"sh":1,"np":20,"n_rx":1,"n_end":0,"n_inv":3,"mr_max":41.50,'
                      b'"pk_q":4,"pk_bb":4,"pk_rate":11,"pk_len":1514}', raw)
        # main.c json_emit's 512-byte buffer: the worst detect line, every
        # float at the widest %.2f / %.1f a C float can print
        big = -3.4028234663852886e38
        worst = flog_export.detect3_json(4294967295, 1, 999, -128, 65535, big, big, big,
                                         "x" * 16 + " ffffffff", big, 255, 65535, 65535, 65535,
                                         65535, big, 255, 255, 31, 16383)
        self.assertLess(len(worst), 512)
        self.assertLess(len(flog_export.detect2_json(4294967295, 1, 999, -128, 65535, big, big,
                                                     big, "x" * 25, big, 255)), 384)

    def test_crc_reject_and_erased(self):
        A = 1
        good = flog_sector(1, A, 0, int(self.T0 * 1e6), [flog_detect(1, 0, 0.0, 0.0)])
        bad = bytearray(flog_sector(2, A, 10, int(self.T0 * 1e6) + 10,
                                    [flog_detect(2, 1, 9.0, 9.0)]))
        bad[70] ^= 0xFF
        out, _ = self._export(self._dump([good, bytes(bad), b"\xff" * 4096]))
        meta = csi_record.load_meta(out)
        self.assertEqual(meta["source"]["rejected"]["crc"], 1)
        self.assertEqual(meta["source"]["rejected"]["erased"], 1)
        self.assertEqual([p["t_ms"] for _, k, _, p in csi_record.iter_records(out)
                          if k == "JS11"], [1])

    def test_unclocked_boot_refused_or_dropped(self):
        clocked = flog_sector(1, 1, 0, int(self.T0 * 1e6), [flog_detect(1, 0, 0.0, 0.0)])
        unclocked = flog_sector(2, 2, 0, 0, [flog_detect(5, 1, 9.0, 9.0)])
        dump = self._dump([clocked, unclocked])
        with self.assertRaises(SystemExit) as cm, \
                contextlib.redirect_stdout(io.StringIO()):
            flog_export.main([dump, os.path.join(self.tmp, "x")])
        self.assertIn("00000002", str(cm.exception.code))
        out, err = self._export(dump, "--drop-unclocked")
        self.assertIn("dropped 1 sector", err)
        self.assertEqual([p["t_ms"] for _, k, _, p in csi_record.iter_records(out)
                          if k == "JS11"], [1])
        # an anchor places it instead: boot 2's t_ms 5 at T0 + 100 s
        out2, _ = self._export(dump, "--anchor", "2:5:%f" % (self.T0 + 100))
        ts = [t for t, k, _, p in csi_record.iter_records(out2) if k == "JS11" and p["t_ms"] == 5]
        self.assertAlmostEqual(ts[0], self.T0 + 100, places=3)

    def test_assumed_empty_labels_and_fw_truncation(self):
        import datetime as dt
        day = dt.datetime(2026, 12, 1)
        t0 = (day - dt.timedelta(hours=2)).timestamp()        # 22:00
        recs = [flog_detect(int(h * 3600e3), 0, 0.0, 0.0) for h in range(0, 13)]
        sec = flog_sector(1, 1, 0, int(t0 * 1e6), recs, fw="x" * 30)
        out, _ = self._export(self._dump([sec]), "--empty-window", "00:00-08:00")
        labels = csi_record.load_labels(out)
        sets = [e for e in labels if e["event"] == "set"]
        self.assertEqual(sets[0]["count"], 0)
        self.assertAlmostEqual(sets[0]["t"], day.timestamp(), places=3)
        self.assertIn("ASSUMED", sets[0]["note"])
        self.assertIsNone(sets[1]["count"])
        self.assertAlmostEqual(sets[1]["t"], (day + dt.timedelta(hours=8)).timestamp(), places=3)
        # the 24-byte header field keeps 23 characters of "fw"
        fw = [p["fw"] for _, k, _, p in csi_record.iter_records(out) if k == "JS11"][0]
        self.assertEqual(fw, "x" * 23)


class FakeLogBoard:
    """A stand-in for csi_flog_dl.c, written from its protocol comment."""
    NONCE, MAC = "00112233445566778899aabbccddeeff", "d0cf13e0023c"

    def __init__(self, key, sectors, cut_after=None, greeting=None):
        self.key, self.sectors, self.cut = key, sectors, cut_after
        self.greeting = greeting or f"CL11DL 1 {self.NONCE} {self.MAC} 1520\n"
        self.requests = []
        self.ls = socket.create_server(("127.0.0.1", 0))
        self.port = self.ls.getsockname()[1]
        self.th = threading.Thread(target=self._run, daemon=True)
        self.th.start()

    def _run(self):
        while True:
            try:
                c, _ = self.ls.accept()
            except OSError:
                return
            with c, c.makefile("rb") as f:
                c.settimeout(5)
                try:
                    c.sendall(self.greeting.encode())
                    line = f.readline(200).decode()
                    self.requests.append(line)
                    if not line:
                        continue
                    _get, seq, mac = line.split()
                    if mac != flog_fetch.proof(self.key, self.NONCE, self.MAC, int(seq)):
                        c.sendall(b"DENIED\n")
                        continue
                    pick = [x for x in self.sectors if struct.unpack("<I", x[8:12])[0] >= int(seq)]
                    blob = b"".join(pick)
                    c.sendall(b"OK %d\n" % len(pick) + blob[:self.cut])
                except (OSError, ValueError):
                    pass

    def close(self):
        self.ls.close()


class FakeCtlBoard:
    """A stand-in for csi_ctl.c, written from csi_ctl.h. after_update: what
    the restarted board is: "new", "old" (rolled back) or "deaf" (no CSI)."""
    MAC = "d0cf13e0023c"

    def __init__(self, key, elf, after_update="new"):
        self.key, self.after = key.encode(), after_update
        self.image, self.bodies, self.wire, self.n = None, [], b"", 0
        self.st = {"ctl": 1, "version": "x", "elf": elf, "slot": "ota_0", "slot_size": 1310720,
                   "unconfirmed": 0, "confirm_left_s": 0, "uptime_s": 9, "reset": 1,
                   "clock": int(time.time()), "phase": "detect", "remaining_s": -1, "busy": 0, "csi": 1,
                   "present": 0, "motion_sd": 0.1, "dev_sd": 0.2, "nsub": 240, "rssi": -50,
                   "rate_hz": 42.0, "heap": 90000, "heap_min": 80000, "log_on": 1, "log_sectors": 1390,
                   "log_seq": 5, "log_lost": 0, "log_errors": 0, "cal_at": 0, "cal_until": 0,
                   "cal_last": 0, "cal_result": "none", "stack": 4000}
        self.ls = socket.create_server(("127.0.0.1", 0))
        self.port = self.ls.getsockname()[1]
        threading.Thread(target=self._run, daemon=True).start()

    def close(self):
        self.ls.close()

    def _mac(self, text):
        return hmac.new(self.key, text.encode(), hashlib.sha256)

    def _run(self):
        while True:
            try:
                c, _ = self.ls.accept()
            except OSError:
                return
            with c, c.makefile("rb") as f:
                c.settimeout(5)
                try:
                    self._serve(c, f)
                except (OSError, ValueError):
                    pass

    def _serve(self, c, f):
        self.n += 1
        nonce = "%032x" % self.n
        c.sendall(f"CL11DL 1 {nonce} {self.MAC} 1390\n".encode())
        line = f.readline(256).decode()
        if not line:
            return
        _cmd, cn, proof, body = line[:-1].split(" ", 3)
        if proof != self._mac(f"CL11CTL1|{nonce}|{cn}|{self.MAC}|{body}").hexdigest():
            c.sendall(b"DENIED\n")
            return
        self.bodies.append(body)
        w = body.split()
        if w[0] == "status":
            c.sendall(b"OK " + json.dumps(self.st).encode() + b"\n")
        elif w[0] == "confirm":
            self.st["unconfirmed"] = 0
            c.sendall(b'OK {"unconfirmed":0}\n')
        elif w[0] == "cal":
            self.st.update(cal_at=int(w[1]), cal_until=int(w[2]))
            c.sendall(b'OK {"cal_at":%d,"cal_until":%d}\n' % (int(w[1]), int(w[2])))
        elif w[0] == "fw":
            c.sendall(b"READY\n")
            self.wire = f.read(int(w[1]))
            ek = self._mac(f"CL11CTL1|enc|{nonce}|{cn}|{self.MAC}|{w[2]}").digest()
            out = bytearray()
            for i in range(0, len(self.wire), 32):
                ks = hmac.new(ek, struct.pack("<I", i // 32), hashlib.sha256).digest()
                out += bytes(x ^ y for x, y in zip(self.wire[i:i + 32], ks))
            if hashlib.sha256(out).hexdigest() != w[2]:
                c.sendall(b"ERR SHA-256 does not match\n")
                return
            self.image = bytes(out)
            c.sendall(b'OK {"slot":"ota_1"}\n')
            if self.after != "old":
                self.st.update(elf=board_ctl.image_info(self.image)["elf"], slot="ota_1", unconfirmed=1,
                               csi=int(self.after != "deaf"))


class TestBoardCtl(TmpDirCase):
    KEY = "0123456789abcdef0123456789abcdef"

    def setUp(self):
        super().setUp()
        self.keyfile = os.path.join(self.tmp, "k")
        with open(self.keyfile, "w") as f:
            f.write(self.KEY + "\n")
        os.chmod(self.keyfile, 0o600)

    def _image(self, chip=23, project=b"step11_count_extender", mark=b"CL11CTL1|", key=None, elf=0xAB):
        d = bytearray(40000)
        d[0] = 0xE9
        struct.pack_into("<H", d, 12, chip)
        struct.pack_into("<I", d, 32, 0xABCD5432)
        d[32 + 48:32 + 48 + len(project)] = project
        d[32 + 144:32 + 176] = bytes([elf]) * 32
        d[1000:1000 + len(mark)] = mark
        k = (self.KEY if key is None else key).encode()
        d[2000:2000 + len(k)] = k
        return bytes(d)

    def _run(self, board, *args):
        o, e = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(o), contextlib.redirect_stderr(e):
            rc = board_ctl.main(list(args) + ["--board", "127.0.0.1", "--port", str(board.port),
                                              "--key-file", self.keyfile])
        return rc, o.getvalue() + e.getvalue()

    def _board(self, *a, **kw):
        b = FakeCtlBoard(*a, **kw)
        self.addCleanup(b.close)
        return b

    def _upload(self, board, data, *extra):
        path = os.path.join(self.tmp, "fw.bin")
        with open(path, "wb") as f:
            f.write(data)
        return self._run(board, "upload", path, "--settle", "0", "--wait", "1", *extra)

    def test_upload_is_encrypted_checked_and_confirmed(self):
        b, img = self._board(self.KEY, "11" * 32), self._image()
        rc, text = self._upload(b, img)
        self.assertEqual(rc, 0, text)
        self.assertEqual(b.image, img)
        self.assertNotIn(self.KEY.encode(), b.wire)        # the image holds the key
        self.assertNotIn(b"step11", b.wire)
        self.assertIn("confirm", b.bodies)
        self.assertIn("confirmed", text)
        n = len(b.bodies)
        self.assertIn("already runs", self._upload(b, img)[1])
        self.assertEqual(b.bodies[n:], ["status"])

    def test_bad_new_firmware_is_never_confirmed(self):
        for after, word in (("old", "went back"), ("deaf", "no CSI")):
            b = self._board(self.KEY, "11" * 32, after)
            rc, text = self._upload(b, self._image())
            self.assertEqual(rc, 1)
            self.assertIn(word, text)
            self.assertNotIn("confirm", b.bodies)

    def test_images_that_would_lock_us_out_are_not_sent(self):
        b = self._board(self.KEY, "11" * 32)
        for img, word in ((self._image(chip=13), "chip id 13"), (self._image(project=b"other"), "project"),
                          (self._image(mark=b""), "CSI_REMOTE_CTL"), (self._image(key="x" * 32), "another key"),
                          (b"\x7fELF" + bytes(50000), "not an ESP-IDF")):
            rc, text = self._upload(b, img)
            self.assertEqual(rc, 1)
            self.assertIn(word, text)
        self.assertEqual(b.bodies, [])

    def test_wrong_key_and_calibrate(self):
        self.assertIn("refused", self._run(self._board("y" * 32, "11" * 32), "status")[1])
        b = self._board(self.KEY, "11" * 32)
        rc, text = self._run(b, "calibrate", "--at", "02:00")
        self.assertEqual(rc, 0, text)
        _, at, until = b.bodies[-1].split()
        self.assertEqual(time.strftime("%H:%M", time.localtime(int(at))), "02:00")
        self.assertTrue(0 < int(at) - time.time() <= 86400)
        self.assertEqual(int(until) - int(at), 4 * 3600)
        self.assertIn("next calibration", self._run(b, "status")[1])
        self.assertEqual(self._run(b, "calibrate", "--cancel")[0], 0)
        self.assertEqual(b.bodies[-1], "cal 0 0")
        self.assertEqual(self._run(b, "calibrate", "--at", "25:00")[0], 1)
        b.st.update(cal_result="missed", cal_last=1796000000)
        self.assertIn("WAS MISSED", self._run(b, "status")[1])


class TestFlogFetch(TmpDirCase):
    KEY = "0123456789abcdef0123456789abcdef"

    def setUp(self):
        super().setUp()
        u = int(1796050000.0 * 1e6)
        self.sectors = [flog_sector(k, 7, 1000 * k, u + 1000 * k, [flog_detect(k, 0, 0.0, 0.0)])
                        for k in range(1, 6)]
        self.keyfile = os.path.join(self.tmp, "k")
        with open(self.keyfile, "w") as f:
            f.write(self.KEY + "\n")
        os.chmod(self.keyfile, 0o600)

    def _run(self, board, *extra):
        out = os.path.join(self.tmp, "log%d.bin" % len(os.listdir(self.tmp)))
        o, e = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(o), contextlib.redirect_stderr(e):
            rc = flog_fetch.main([out, "--board", "127.0.0.1", "--port", str(board.port),
                                  "--key-file", self.keyfile] + list(extra))
        return rc, out, o.getvalue(), e.getvalue()

    def _board(self, *a, **kw):
        b = FakeLogBoard(*a, **kw)
        self.addCleanup(b.close)
        return b

    def test_download_is_byte_identical_and_exports(self):
        b = self._board(self.KEY, self.sectors)
        rc, out, text, _ = self._run(b)
        self.assertEqual(rc, 0)
        with open(out, "rb") as f:
            self.assertEqual(f.read(), b"".join(self.sectors))
        self.assertIn("5 valid", text)
        self.assertIn("seq 1..5, gaps 0", text)
        self.assertNotIn(self.KEY, b.requests[0])          # the key never travels
        with contextlib.redirect_stdout(io.StringIO()):
            flog_export.main([out, os.path.join(self.tmp, "sess")])
        self.assertEqual(self._run(b, "--from-seq", "4")[0], 0)
        rc, out, text, _ = self._run(b, "--from-seq", "4")
        self.assertIn("seq 4..5", text)

    def test_hmac_vector(self):
        # computed with: printf '%s' 'CL11DL1|<nonce>|<mac>|0' | openssl dgst -sha256 -hmac <key>
        self.assertEqual(flog_fetch.proof(self.KEY, FakeLogBoard.NONCE, FakeLogBoard.MAC, 0),
                         "20e371ef8c15598ec99be65654d28d5ed708633021d95d6358a0c2e2de57598d")

    def test_refusals_and_broken_transfers(self):
        rc, out, _, err = self._run(self._board("another key, long enough", self.sectors))
        self.assertEqual((rc, os.path.exists(out)), (1, False))
        self.assertIn("refused", err)
        rc, out, _, err = self._run(self._board(self.KEY, self.sectors, cut_after=10000))
        self.assertEqual((rc, os.path.exists(out)), (1, False))
        self.assertEqual(os.path.getsize(out + ".partial"), 10000)
        rc, _, _, err = self._run(self._board(self.KEY, self.sectors, greeting="HTTP/1.1 200 OK\n"))
        self.assertIn("not a Step 11", err)
        b = self._board(self.KEY, self.sectors)
        rc, _, _, err = self._run(b, "--board-mac", "d0:cf:13:e0:02:84")
        self.assertEqual(rc, 1)
        self.assertIn("not d0:cf:13:e0:02:84", err)
        for _ in range(100):                                # the fake board's thread
            if b.requests:
                break
            time.sleep(0.02)
        self.assertEqual(b.requests, [""])                  # no proof for the wrong board

    def test_no_download_into_a_calibration(self):
        C = flog_fetch.calibrating
        for js in (None, {"state": "detect"}, {"state": "no_csi"},
                   {"state": "leave-room", "remaining_s": 17000}):
            self.assertIsNone(C(js))
        for js in ({"state": "leave-room", "remaining_s": 120}, {"state": "warmup", "remaining_s": 3},
                   {"state": "calib-A", "remaining_s": 9}, {"state": "calib-B"}, {"state": "save"}):
            self.assertIn("calibrating", C(js))
        b = self._board(self.KEY, self.sectors)
        us = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        us.bind(("127.0.0.1", 0))
        self.addCleanup(us.close)

        def answer():
            _d, addr = us.recvfrom(200)
            us.sendto(b"CS11 not this one", addr)
            us.sendto(b'JS11{"t_ms":1,"state":"calib-B","present":0,"remaining_s":7}', addr)
        th = threading.Thread(target=answer, daemon=True)
        th.start()
        rc, out, _, err = self._run(b, "--stream-port", str(us.getsockname()[1]))
        th.join(5)
        self.assertEqual((rc, os.path.exists(out), b.requests), (1, False, []))
        self.assertIn("calib-B", err)

    def test_key_file_rules_and_no_overwrite(self):
        os.chmod(self.keyfile, 0o644)
        b = self._board(self.KEY, self.sectors)
        self.assertIn("chmod 600", self._run(b)[3])
        os.chmod(self.keyfile, 0o600)
        with open(self.keyfile, "w") as f:
            f.write("short")
        self.assertIn("shorter than 16", self._run(b)[3])
        rc = None
        with contextlib.redirect_stderr(io.StringIO()) as e:
            rc = flog_fetch.main([self.keyfile, "--board", "127.0.0.1"])
        self.assertEqual(rc, 1)
        self.assertIn("refusing to overwrite", e.getvalue())


class TestPresenceDashboard(TmpDirCase):
    B1, B2 = "http://b1", "http://b2"

    def _dash(self, **kw):
        self.labs = FakeLabs()
        for u in (self.B1, self.B2):
            self.labs.states[u] = {"rate": 50.0, "rssi": -45, "drops": 0, "js_age": 0.5,
                                   "js": {"t_ms": 1, "state": "detect", "present": 0,
                                          "motion_sd": 0.1, "dev_sd": 0.2, "nsub": 229},
                                   "session": {"active": False}}
        return presence_dashboard.Dashboard([("board 1", self.B1), ("board 2", self.B2)],
                                            fetch=self.labs, **kw)

    def test_verdicts_and_room(self):
        d = self._dash()
        d.poll_once(now=100.0)
        v = d.view(now=100.0)
        self.assertEqual(v["room"], "empty")
        self.labs.states[self.B2]["js"] = dict(self.labs.states[self.B2]["js"], present=1, t_ms=2)
        d.poll_once(now=101.0)
        self.assertEqual(d.view(now=101.0)["room"], "present")
        # calibrating board + an empty one -> unknown, never "empty"
        self.labs.states[self.B2]["js"] = {"t_ms": 3, "state": "leave-room", "present": 0,
                                           "remaining_s": 17000}
        d.poll_once(now=102.0)
        v = d.view(now=102.0)
        self.assertEqual(v["room"], "unknown")
        self.assertEqual(v["boards"][1]["live"]["verdict"], "calibrating")
        self.assertIn("17000 s left", v["boards"][1]["live"]["why"])
        # stale line -> unknown; server down -> offline, the other board still read
        self.labs.states[self.B1]["js_age"] = 30.0
        self.labs.down.add(self.B2)
        d.poll_once(now=103.0)
        v = d.view(now=103.0)
        self.assertEqual(v["boards"][0]["live"]["verdict"], "unknown")
        self.assertFalse(v["boards"][1]["live"]["ok"])
        self.assertEqual(v["boards"][1]["since"]["verdict"], "offline")
        self.assertEqual(v["room"], "unknown")

    def test_signal_quality_and_packet_loss_is_unknown(self):
        Q = presence_dashboard.Dashboard.quality_of
        self.assertEqual(Q({"np": 22, "n_rx": 0}, 50.0), ("ok", None))
        self.assertEqual(Q({"np": 22, "n_rx": 3}, 50.0)[0], "degraded")     # 14 % flagged
        self.assertEqual(Q({"np": 15, "n_rx": 0}, 50.0)[0], "degraded")     # 30/s
        self.assertEqual(Q({"np": 5, "n_rx": 0}, 50.0)[0], "poor")          # 10/s
        self.assertEqual(Q({}, 12.0)[0], "poor")                             # stream rate only
        d = self._dash()
        self.labs.states[self.B1]["js"] = dict(self.labs.states[self.B1]["js"], np=4, n_rx=0)
        d.poll_once(now=10.0)
        b1 = d.view(now=10.0)["boards"][0]["live"]
        self.assertEqual((b1["verdict"], b1["quality"]), ("unknown", "poor"))
        self.assertIn("packet loss", b1["why"])
        self.assertEqual(d.view(now=10.0)["room"], "unknown")      # never "empty" on loss

    def test_history_dedupe_and_window(self):
        d = self._dash()
        d.poll_once(now=0.0)
        d.poll_once(now=1.0)                      # same t_ms: not a new point
        self.assertEqual(len(d.hist["board 1"]), 1)
        self.labs.states[self.B1]["js"] = dict(self.labs.states[self.B1]["js"], t_ms=9)
        d.poll_once(now=presence_dashboard.HIST_S + 5)
        self.assertEqual(len(d.hist["board 1"]), 1)  # the old point aged out

    def test_waterfall_one_size_and_normalised(self):
        rows = [(float(i), 490, [10.0 * (1 + 0.1 * (k % 2)) * (2 if i % 2 else 1)
                                 for k in range(8)]) for i in range(6)]
        rows.append((6.0, 212, [99.0] * 8))
        wf = presence_dashboard.Dashboard.waterfall(rows)
        self.assertEqual(wf["csi_len"], 490)
        self.assertEqual(wf["skipped_other_len"], 1)
        self.assertEqual(len(wf["rows"]), 6)
        # a whole-row gain change (AGC) leaves no trace after normalisation
        for _, r in wf["rows"]:
            for x in r:
                self.assertAlmostEqual(x, 1.0, places=3)

    def test_night_summary_window_share(self):
        import datetime as dt
        day = dt.datetime(2026, 12, 1)
        t0 = (day - dt.timedelta(hours=1)).timestamp()           # 23:00
        recs = [flog_state(0, "leave-room", 100)]
        for i in range(1, 8 * 60):                               # one line a minute
            recs.append(flog_detect(i * 60000, 1 if i % 10 == 0 else 0, 0.0, 0.0))
        secs, cur = [], []
        for r in recs:
            if sum(map(len, cur)) + len(r) > 4096 - 64:
                secs.append(flog_sector(len(secs) + 1, 1, 0, int(t0 * 1e6), cur))
                cur = []
            cur.append(r)
        secs.append(flog_sector(len(secs) + 1, 1, 0, int(t0 * 1e6), cur))
        dump = os.path.join(self.tmp, "n.bin")
        with open(dump, "wb") as f:
            f.write(b"".join(secs))
        out = os.path.join(self.tmp, "night")
        with contextlib.redirect_stdout(io.StringIO()):
            flog_export.main([dump, out])
        n = presence_dashboard.summarise_night(out, presence_dashboard.parse_window("00:00-08:00"))
        inside = [i for i in range(1, 480) if t0 + i * 60 >= day.timestamp()]
        expect = sum(1 for i in inside if i % 10 == 0) / len(inside)
        self.assertAlmostEqual(n["window_present_share"], round(expect, 4), places=4)
        self.assertEqual(n["hours"][0]["detect_share"] < 1, True)   # the leave-room line
        self.assertIsNone(n["shadow"])                 # no "sh" key in old records
        self.assertFalse(any(h["no_log"] for h in n["hours"]))
        d = self._dash(nights={"board 1": out}, empty_window="00:00-08:00")
        self.assertIsNotNone(d.view()["boards"][0]["night"])
        with self.assertRaises(ValueError):
            self._dash(nights={"board 9": out})

    def test_night_summary_shadow_shares(self):
        import datetime as dt
        t0 = dt.datetime(2026, 12, 2, 1, 0).timestamp()
        recs = []
        for i in range(100):                    # 01:00 + i s, all inside 00:00-08:00
            sh = 0b00011 if i < 10 else (0b00001 if i < 20 else 0)   # N=1: 20 %, N=2: 10 %
            recs.append(flog_rec(5, struct.pack("<IBhbHfff", 1000 * i, sh & 1, 0, -45, 229,
                                                0.0, 0.0, 40.0) + struct.pack("<fB", 1.0, sh)))
        secs, cur = [], []
        for rr in recs:
            if sum(map(len, cur)) + len(rr) > 4096 - 64:
                secs.append(flog_sector(len(secs) + 1, 1, 0, int(t0 * 1e6), cur)); cur = []
            cur.append(rr)
        secs.append(flog_sector(len(secs) + 1, 1, 0, int(t0 * 1e6), cur))
        dump = os.path.join(self.tmp, "s.bin")
        with open(dump, "wb") as f:
            f.write(b"".join(secs))
        out = os.path.join(self.tmp, "sess")
        with contextlib.redirect_stdout(io.StringIO()):
            flog_export.main([dump, out])
        n = presence_dashboard.summarise_night(out, presence_dashboard.parse_window("00:00-08:00"))
        by = {r["n"]: r for r in n["shadow"]}
        self.assertEqual(by[1]["in_window"], 0.2)
        self.assertEqual(by[1]["in_window"], n["window_present_share"])
        self.assertEqual(by[2]["in_window"], 0.1)
        self.assertEqual(by[8]["in_window"], 0.0)
        self.assertIsNone(by[1]["outside"])

    def test_shadow_report_numbers(self):
        import datetime as dt
        t0 = dt.datetime(2026, 12, 2, 7, 59, 0).timestamp()   # 07:59:00, 2 lines/s
        sh_lines = []                       # (sh bits, m_max)
        sh_lines += [(0, 1.0)] * 20                           # 07:59:00-07:59:10 quiet
        sh_lines += [(0b00001, 6.0)] * 2 + [(0, 1.0)] * 10     # blip: N=1 only
        sh_lines += [(0b00011, 6.5)] * 3 + [(0, 1.0)] * 85     # blip: N=1 and N=2
        # 08:00:00 onwards (outside 00:00-08:00): an arrival, N=8 never
        sh_lines += [(0b00001, 7.0), (0b00011, 7.0), (0b00111, 7.0), (0b00111, 7.0),
                     (0b01111, 7.0)] + [(0b01111, 7.0)] * 20 + [(0, 1.0)] * 10
        recs = [flog_rec(5, struct.pack("<IBhbHfff", 500 * k, b & 1, 0, -45, 229, 0.0, 0.0, 40.0)
                         + struct.pack("<fB", m, b)) for k, (b, m) in enumerate(sh_lines)]
        secs, cur = [], []
        for rr in recs:
            if sum(map(len, cur)) + len(rr) > 4096 - 64:
                secs.append(flog_sector(len(secs) + 1, 1, 0, int(t0 * 1e6), cur)); cur = []
            cur.append(rr)
        secs.append(flog_sector(len(secs) + 1, 1, 0, int(t0 * 1e6), cur))
        dump = os.path.join(self.tmp, "r.bin")
        with open(dump, "wb") as f:
            f.write(b"".join(secs))
        out = os.path.join(self.tmp, "rs")
        with contextlib.redirect_stdout(io.StringIO()):
            flog_export.main([dump, out])
        r = shadow_report.analyse(out, presence_dashboard.parse_window("00:00-08:00"))
        self.assertEqual(r["bit0_mismatch"], 0)
        self.assertEqual((r["onsets_in_window"], r["onsets_with_m_max_over_trigger"]), (2, 2))
        by = {p["n"]: p for p in r["per_n"]}
        self.assertEqual(by[1]["in_window_episodes"], 2)
        self.assertEqual(by[2]["in_window_episodes"], 1)
        self.assertEqual(by[3]["in_window_episodes"], 0)
        self.assertEqual(by[1]["outside_live_episodes"], 1)
        self.assertEqual(by[1]["onset_delay_s_median"], 0.0)
        self.assertEqual(by[2]["onset_delay_s_median"], 0.5)
        self.assertEqual(by[3]["onset_delay_s_median"], 1.0)
        self.assertEqual(by[5]["onset_delay_s_median"], 2.0)
        self.assertEqual(by[8]["outside_missed_episodes"], 1)
        self.assertAlmostEqual(by[1]["in_window_present"], 5 / 120, places=4)
        md = shadow_report.to_markdown([r], "00:00-08:00")
        self.assertIn("bit 0 != present: 0", md)
        # a session without shadow bits is reported, not crashed on
        old = os.path.join(self.tmp, "old")
        with open(os.path.join(self.tmp, "o.bin"), "wb") as f:
            f.write(flog_sector(1, 1, 0, int(t0 * 1e6), [flog_detect(1, 0, 0.0, 0.0)]))
        with contextlib.redirect_stdout(io.StringIO()):
            flog_export.main([os.path.join(self.tmp, "o.bin"), old])
        self.assertIn("error", shadow_report.analyse(old, None))

    def test_night_summary_marks_hours_with_no_log(self):
        import datetime as dt
        t0 = dt.datetime(2026, 12, 1, 20, 0).timestamp()
        s1 = flog_sector(1, 1, 0, int(t0 * 1e6), [flog_detect(1000, 1, 0.0, 0.0)])
        s2 = flog_sector(2, 2, 0, int((t0 + 4 * 3600) * 1e6), [flog_detect(1000, 1, 0.0, 0.0)])
        dump = os.path.join(self.tmp, "g.bin")
        with open(dump, "wb") as f:
            f.write(s1 + s2)
        out = os.path.join(self.tmp, "gs")
        with contextlib.redirect_stdout(io.StringIO()):
            flog_export.main([dump, out])
        n = presence_dashboard.summarise_night(out)
        self.assertEqual([h["no_log"] for h in n["hours"]], [False, True, True, True, False])
        self.assertEqual([h["hour"][-5:] for h in n["hours"]], ["20:00", "21:00", "22:00", "23:00", "00:00"])

    def test_shadow_report_packet_diagnostics(self):
        import datetime as dt
        t0 = dt.datetime(2026, 12, 3, 2, 0, 0).timestamp()          # inside 00:00-08:00
        lines = [(0, 1.0, 0, 20, 0)] * 10 + [(1, 40.0, 4, 20, 2)] + [(0, 1.0, 0, 20, 0)] * 10 \
            + [(1, 12.0, 0, 20, 0)] + [(0, 1.0, 0, 20, 1)] * 10
        recs = [flog_rec(6, struct.pack("<IBhbHfff", 500 * k, sh, 0, -45, 229, 0.0, 0.0, 40.0)
                         + struct.pack("<fB", 1.0, sh)
                         + struct.pack("<HHHHfBBBH", np_, 0, 0, ninv, mr, pq, 4, 11, 1514))
                for k, (sh, mr, pq, np_, ninv) in enumerate(lines)]
        dump = os.path.join(self.tmp, "d.bin")
        with open(dump, "wb") as f:
            f.write(flog_sector(1, 1, 0, int(t0 * 1e6), recs))
        out = os.path.join(self.tmp, "ds")
        with contextlib.redirect_stdout(io.StringIO()):
            flog_export.main([dump, out])
        r = shadow_report.analyse(out, presence_dashboard.parse_window("00:00-08:00"))
        dg = r["diag"]
        self.assertEqual((dg["onset_peaks"], dg["onset_peaks_flagged"]), (2, 1))
        self.assertEqual(dg["in_window"]["np"], 20 * len(lines))
        self.assertEqual(dg["in_window"]["n_inv"], 2 + 10)
        self.assertIn("flagged in **1**", shadow_report.to_markdown([r], "00:00-08:00"))

    def test_occupancy_windows(self):
        import datetime as dt
        t0 = dt.datetime(2026, 12, 4, 7, 50).timestamp()          # 07:50-08:10 at 2 Hz
        recs = []
        for k in range(2400):
            t = 500 * k
            sec = k / 2
            if sec < 600:
                pr = 1 if k % 20 == 0 else 0                        # 5 % blips: empty
            else:
                pr = 1 if k % 5 else 0                              # 80 %: occupied
            recs.append(flog_detect(t, pr, 0.0, 0.0))
        secs, cur = [], []
        for rr in recs:
            if sum(map(len, cur)) + len(rr) > 4096 - 64:
                secs.append(flog_sector(len(secs) + 1, 1, 0, int(t0 * 1e6), cur)); cur = []
            cur.append(rr)
        secs.append(flog_sector(len(secs) + 1, 1, 0, int(t0 * 1e6), cur))
        dump = os.path.join(self.tmp, "o.bin")
        with open(dump, "wb") as f:
            f.write(b"".join(secs))
        out = os.path.join(self.tmp, "os")
        with contextlib.redirect_stdout(io.StringIO()):
            flog_export.main([dump, out])
        oc = shadow_report.occupancy(out, presence_dashboard.parse_window("00:00-08:00"),
                                     presence_dashboard.parse_window("08:00-09:00"))
        self.assertEqual(oc["empty"], {"windows": 2, "called_occupied": 0})
        self.assertEqual(oc["busy"], {"windows": 2, "called_occupied": 2})

    def test_stuck_board_and_calibration_that_does_not_fit(self):
        # 2026-12-03: board 1 was "present" for 8 h on a stale calibration and
        # the report called it 0.13 false alarms per hour
        import datetime as dt
        t0 = dt.datetime(2026, 12, 5, 1, 0).timestamp()
        def session(name, present, motion):
            recs = [flog_detect(500 * k, present, motion, 0.0) for k in range(3600)]
            secs, cur = [], []
            for rr in recs:
                if sum(map(len, cur)) + len(rr) > 4096 - 64:
                    secs.append(flog_sector(len(secs) + 1, 1, 0, int(t0 * 1e6), cur)); cur = []
                cur.append(rr)
            secs.append(flog_sector(len(secs) + 1, 1, 0, int(t0 * 1e6), cur))
            dump, out = os.path.join(self.tmp, name + ".bin"), os.path.join(self.tmp, name)
            with open(dump, "wb") as f:
                f.write(b"".join(secs))
            with contextlib.redirect_stdout(io.StringIO()):
                flog_export.main([dump, out])
            return out
        win = presence_dashboard.parse_window("00:00-08:00")
        stuck, deaf, good = (session("stuck", 1, 4.5), session("deaf", 0, -2.6),
                             session("good", 0, -0.1))
        fa = shadow_report.false_alarms(stuck, win)
        self.assertEqual((fa["stuck"], fa["baseline_fits"], fa["present_share"]), (True, False, 1.0))
        md = shadow_report.to_markdown([shadow_report.analyse(stuck, win)], "00:00-08:00")
        self.assertIn("STUCK ON", md)
        self.assertIn("Too high", md)
        md = shadow_report.to_markdown([shadow_report.analyse(deaf, win)], "00:00-08:00")
        self.assertIn("a quiet night here proves little", md)
        self.assertNotIn("STUCK ON", md)
        md = shadow_report.to_markdown([shadow_report.analyse(good, win)], "00:00-08:00")
        self.assertNotIn("DOES NOT FIT", md)

    def test_report_says_which_night_it_scored(self):
        # 2026-12-04: no power overnight, so the ring still held the night
        # before and the report scored it again without a word
        import datetime as dt
        def part(day, hour, boot, seq0, n):
            t0 = int(dt.datetime(2026, 12, day, hour, 0).timestamp() * 1e6)
            secs, cur = [], []
            for k in range(n):
                rr = flog_detect(500 * k, 0, 0.0, 0.0)
                if sum(map(len, cur)) + len(rr) > 4096 - 64:
                    secs.append(flog_sector(seq0 + len(secs), boot, 0, t0, cur)); cur = []
                cur.append(rr)
            secs.append(flog_sector(seq0 + len(secs), boot, 0, t0, cur))
            return secs
        def report(name, secs):
            dump, out = os.path.join(self.tmp, name + ".bin"), os.path.join(self.tmp, name)
            with open(dump, "wb") as f:
                f.write(b"".join(secs))
            with contextlib.redirect_stdout(io.StringIO()):
                flog_export.main([dump, out])
            win = presence_dashboard.parse_window("00:00-08:00")
            r = shadow_report.analyse(out, win)
            return r["coverage"], shadow_report.to_markdown([r], "00:00-08:00")
        night3 = part(3, 1, 1, 1, 7200)                       # 01:00-02:00 on the 3rd
        cov, md = report("lost", night3 + part(4, 10, 2, 1000, 1200))    # then 10:00 on the 4th
        self.assertEqual([s["from"] for s in cov["spans"]], ["2026-12-03 01:00"])
        self.assertEqual(cov["spans"][0]["hours"], 1.0)
        self.assertEqual(cov["newest_window"], "2026-12-04 00:00 - 2026-12-04 08:00")
        self.assertEqual(cov["newest_share"], 0.0)
        self.assertIn("THE NEWEST NIGHT IS NOT IN THIS LOG", md)
        full = part(4, 0, 2, 1000, 8 * 7200)                  # the whole night of the 4th
        cov, md = report("kept", night3 + full)
        self.assertEqual(len(cov["spans"]), 2)
        self.assertGreater(cov["newest_share"], 0.99)
        self.assertNotIn("NOT IN THIS LOG", md)
        self.assertIn("pool all the spans", md)

    def test_false_alarms_per_hour_and_calibration_night(self):
        import datetime as dt
        t0 = dt.datetime(2026, 12, 5, 0, 30).timestamp()
        recs = [flog_state(0, "leave-room", 10), flog_state(1000, "warmup", 5),
                flog_state(6000, "calib-A", 15), flog_state(21000, "calib-B", 15)]
        # one hour at 2 Hz from 01:00, three blips of 3 lines (1.5 s) each
        base = 30 * 60 * 1000
        for k in range(7200):
            pr = 1 if k in (100, 101, 102, 2000, 2001, 2002, 5000, 5001, 5002) else 0
            recs.append(flog_detect(base + 500 * k, pr, 0.0, 0.0))
        secs, cur = [], []
        for rr in recs:
            if sum(map(len, cur)) + len(rr) > 4096 - 64:
                secs.append(flog_sector(len(secs) + 1, 1, 0, int(t0 * 1e6), cur)); cur = []
            cur.append(rr)
        secs.append(flog_sector(len(secs) + 1, 1, 0, int(t0 * 1e6), cur))
        dump = os.path.join(self.tmp, "fa.bin")
        with open(dump, "wb") as f:
            f.write(b"".join(secs))
        out = os.path.join(self.tmp, "fas")
        with contextlib.redirect_stdout(io.StringIO()):
            flog_export.main([dump, out])
        fa = shadow_report.false_alarms(out, presence_dashboard.parse_window("00:00-08:00"))
        self.assertEqual((fa["episodes"], fa["hours"], fa["per_hour"]), (3, 1.0, 3.0))
        self.assertEqual(fa["longest_s"], 1.5)
        self.assertEqual(fa["calibrated"], ["2026-12-05 00:30"])
        self.assertIs(fa["same_night"], True)

    def test_http_guard(self):
        d = self._dash()
        presence_dashboard.Handler.dash = d
        srv = presence_dashboard.Server(("127.0.0.1", 0), presence_dashboard.Handler)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            port = srv.server_address[1]
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c.request("GET", "/api/all")
            r = c.getresponse()
            self.assertEqual(r.status, 200)
            self.assertIn("boards", json.loads(r.read()))
            c.request("GET", "/api/all", headers={"Host": "evil.example"})
            r = c.getresponse(); r.read()
            self.assertEqual(r.status, 403)
            c.request("GET", "/")
            r = c.getresponse()
            self.assertIn(b"Presence dashboard", r.read())
            c.close()
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
