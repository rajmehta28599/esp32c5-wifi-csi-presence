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
import ref_ld2410  # noqa: E402
import ref_score  # noqa: E402
import central_map  # noqa: E402
import walk_test  # noqa: E402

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

    def test_motion_history_for_the_pir_view(self):
        lab = self.lab
        with lab.lock:
            lab._mhist_add_locked(100.0, {"state": "detect", "motion_sd": 1.0, "m_max": 7.5})
            lab._mhist_add_locked(100.5, {"state": "detect", "motion_sd": 2.0})   # no m_max
            lab._mhist_add_locked(101.0, {"state": "leave-room", "motion_sd": 9.0})  # not detect
            lab._mhist_add_locked(101.5, {"state": "detect", "m_max": None, "motion_sd": None})
        self.assertEqual(list(lab.mhist), [(100.0, 7.5, 0), (100.5, 2.0, 0)])
        with lab.lock:
            lab._mhist_add_locked(116.0, {"state": "detect", "m_max": 0.5})
        self.assertEqual(list(lab.mhist), [(116.0, 0.5, 0)])   # older than 15 s dropped
        t = time.time()
        with lab.lock:
            lab._mhist_add_locked(t, {"state": "detect", "m_max": 6.0, "present": 1})
        self.assertEqual(lab.make_snapshot()["m_hist"], [[round(t, 3), 6.0, 1]])

    def test_amp3d_rows_one_size_rate_limited_incremental(self):
        lab = self.lab
        t0 = time.time()
        with lab.lock:
            for k in range(30):                       # 50/s for 0.6 s -> <= 10/s kept
                lab._dist_add_locked(t0 + k * 0.02, 490, np.full(245, float(k), np.float32))
            lab._dist_add_locked(t0 + 0.65, 212, np.ones(106, np.float32))   # other size
        r = lab.amp3d_rows(now=t0 + 0.7)
        self.assertEqual((r["len"], r["nsub"]), (490, 245))
        ts = [row[0] for row in r["rows"]]
        self.assertTrue(all(b - a >= 0.1 - 1e-6 for a, b in zip(ts, ts[1:])))
        self.assertEqual(len(ts), 6)
        r2 = lab.amp3d_rows(since=ts[2], now=t0 + 0.7)   # only newer rows
        self.assertEqual([row[0] for row in r2["rows"]], ts[3:])
        self.assertEqual(lab.amp3d_rows(now=t0 + 30.0)["rows"], [])   # older than 20 s

    def test_spectrum_finds_a_1hz_movement(self):
        lab = self.lab
        t0 = time.time() - 20
        rng = np.random.default_rng(1)
        base = rng.uniform(20, 60, 245).astype(np.float32)
        base[:6] = 0                                    # guard tones stay out
        with lab.lock:
            for k in range(20 * 50):                    # 20 s at 50 frames/s
                t = t0 + k / 50.0
                a = base * (1 + 0.05 * np.sin(2 * np.pi * 1.0 * t)) + rng.normal(0, 0.2, 245)
                lab._dist_add_locked(t, 490, np.clip(a, 0, None).astype(np.float32))
        sp = lab.spectrum(now=t0 + 20)
        P = np.array(sp["p"]).mean(axis=0)
        f = np.array(sp["f"])
        self.assertAlmostEqual(float(f[int(np.argmax(P[1:])) + 1]), 1.0, delta=0.8)
        self.assertGreater(P[(f > 0.5) & (f < 1.6)].max() - np.median(P[f > 10]), 15)
        self.assertAlmostEqual(sp["dom_hz"], 1.0, delta=0.21)                # dominant movement frequency
        self.assertGreater(sp["dom_db"], 6)
        self.assertEqual(lab.spectrum(now=t0 + 100)["p"], [])          # nothing in the last 30 s

    def _feed(self, mod, secs=20):
        lab = self.lab
        t0 = time.time() - secs
        rng = np.random.default_rng(1)
        base = rng.uniform(20, 60, 245)
        base[:6] = 0
        with lab.lock:
            for k in range(int(secs * 50)):
                t = t0 + k / 50.0
                a = base * (1 + mod(t, k)) + rng.normal(0, 0.2, 245)
                lab._dist_add_locked(t, 490, np.clip(a, 0, None).astype(np.float32))
        return lab.spectrum(now=t0 + secs)

    def test_dominant_frequency_3hz_and_no_false_peak_from_drift(self):
        self.assertAlmostEqual(self._feed(lambda t, k: 0.05 * np.sin(2 * np.pi * 3.0 * t))["dom_hz"], 3.0, delta=0.21)

    def test_drift_or_noise_alone_gives_no_movement_frequency(self):
        self.assertIsNone(self._feed(lambda t, k: 0.05 * k / 1000.0)["dom_hz"])   # slow drift
        self.assertIsNone(self._feed(lambda t, k: 0.0)["dom_hz"])                 # noise only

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

    def test_motion_peaks_for_the_live_field(self):
        d = self._dash()
        self.labs.states[self.B1]["m_hist"] = [[99.0, 0.5], [99.5, 12.0], [100.0, 1.0]]
        d.poll_once(now=100.0)
        self.labs.states[self.B1]["m_hist"] = [[99.5, 12.0], [100.0, 1.0], [100.5, 0.8]]
        d.poll_once(now=100.6)
        b1, b2 = d.view(now=100.6)["boards"]
        self.assertEqual(len(b1["motion_hist"]), 4)            # repeats counted once
        self.assertEqual(b1["motion_now"], 12.0)               # max of the last 2 s
        self.assertEqual((b2["motion_hist"], b2["motion_now"]), ([], None))  # no m_hist
        self.assertEqual(d.view(now=102.4)["boards"][0]["motion_now"], 0.8)
        self.assertIsNone(d.view(now=102.6)["boards"][0]["motion_now"])   # nothing in 2 s
        self.labs.down.add(self.B1)                            # a down board shows no motion
        d.poll_once(now=101.0)
        self.assertIsNone(d.view(now=101.0)["boards"][0]["motion_now"])

    def test_frequency_from_the_boards_channel(self):
        d = self._dash()
        self.assertIsNone(d.live_freq())
        d.live[d.boards[0]["name"]] = {"ok": True, "err": None, "state": {"channel": 36}}
        self.assertEqual(d.live_freq(), 5180.0)
        d.live[d.boards[0]["name"]] = {"ok": True, "err": None, "state": {"channel": 6}}
        self.assertEqual(d.live_freq(), 2437.0)
        self.assertEqual(d.view()["freq_mhz"], 2437.0)

    def test_room_is_validated_and_saved(self):
        d = self._dash()
        room = {"items": [{"type": "wall", "x": 1, "z": 0.06, "w": 2, "d": 0.12, "h": 2.7, "rot": 0, "label": ""},
                          {"type": "table", "x": 2, "z": 1.5, "w": 1.4, "d": 0.7, "h": 0.75, "rot": 90, "label": "desk 1"}]}
        self.assertEqual(len(d.set_room(room)["items"]), 2)
        d2 = self._dash()                               # same config file: kept
        self.assertEqual(d2.room()["items"][1]["label"], "desk 1")
        for bad in ({"items": [{"type": "rocket"}]}, {"items": [{"type": "chair", "h": 99}]},
                    {"items": [{"type": "chair", "label": "x" * 41}]}, {"nope": 1},
                    {"items": [{"type": "chair", "x": float("nan")}]}):
            with self.assertRaises(ValueError):
                d.set_room(bad)
        self.assertEqual(len(d.room()["items"]), 2)     # a refused room changes nothing
        full = {"items": room["items"], "size": {"W": 7.2, "D": 5.1, "H": 2.7},
                "devices": {"ap": {"x": 1, "y": 2.3, "z": 0.4, "yaw": 0}, "boards": [{"x": 6, "y": 0.9, "z": 4, "yaw": -90}, None]},
                "candidates": [{"x": 3, "y": 1.0, "z": 4.8, "yaw": 0, "label": "socket by the window"}]}
        d.set_room(full)
        r = self._dash().room()                          # reloaded from the config file
        self.assertEqual(r["size"]["W"], 7.2)
        self.assertEqual(r["devices"]["boards"][0]["yaw"], -90.0)
        self.assertIsNone(r["devices"]["boards"][1])
        self.assertEqual(r["candidates"][0]["label"], "socket by the window")
        for bad in ({"items": [], "size": {"W": 0.5, "D": 3, "H": 2.5}},
                    {"items": [], "devices": {"ap": {"x": 1, "y": 9, "z": 1}}},
                    {"items": [], "candidates": [{"x": 1, "z": 1, "label": "y" * 41}]}):
            with self.assertRaises(ValueError):
                d.set_room(bad)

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

    def test_old_data_is_not_shown_as_live(self):
        d = self._dash()
        for age, ok, word in ((0.1, True, None), (16751.4, False, "for 4.7 h"), (600.0, False, "for 10 min"),
                              (30.0, False, "for 30 s"), (None, False, "yet")):
            self.labs.states[self.B1]["last_pkt_age"] = age
            d.poll_once(now=1.0)
            b1 = d.view(now=1.0)["boards"][0]
            self.assertEqual(b1["ok"], ok)
            if not ok:
                self.assertIn(word, b1["err"])
                self.assertEqual(b1["state"], {})
                self.assertIsNone(b1["ratio"])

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


def flog_d3_payload(t_ms, present, motion=0.0, sh=None, nsub=241, level=0, mr=1.0, pq=0):
    """type 6 payload (after the type byte); sh defaults to the live bit"""
    sh = present if sh is None else sh
    return (struct.pack("<IBhbHfff", t_ms, present, level, -45, nsub, motion, 0.0, 50.0)
            + struct.pack("<fB", 1.0, sh) + struct.pack("<HHHHfBBBH", 25, 0, 0, 0, mr, pq, 4, 11, 1514))


def flog_detect4(t_ms, present, ra, ra_l=0.0, ra_s=1.0, motion=0.0, nsub=241):
    return flog_rec(7, flog_d3_payload(t_ms, present, motion, nsub=nsub) + struct.pack("<ffB", ra_l, ra_s, ra))


def flog_base(t_ms, source=1, ok=1, nsub=245, nsel=241, ch=6, rate=50.1, m=(0.7621, 0.0314, 0.1676, 0.0353),
              rssi=-44, nf=-96):
    return flog_rec(8, struct.pack("<IBBHHBfffffbb", t_ms, source, ok, nsub, nsel, ch, rate, *m, rssi, nf))


def flog_ranch(t_ms, end, kind, flags, n, level, scale, r_mad=1.1, r_med=0.3, ra_l=0.0, ra_s=1.0):
    return flog_rec(9, struct.pack("<IIBBBffffff", t_ms, end, kind, flags, n, level, scale, r_mad, r_med,
                                   ra_l, ra_s))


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

    def test_detect4_base_ranch_records(self):
        # D-184 (2026-12-07): types 7, 8, 9
        u = int(self.T0 * 1e6)
        recs = [flog_base(1000, source=0, rssi=127, nf=127),
                flog_detect4(2000, 1, 0b101, 2.31, 1.53, motion=6.5),
                flog_ranch(2500, 1796250600, 0, 0x13, 30, 2.3, 1.5),
                flog_ranch(2600, 1796250600, 1, 0x0F, 6, 2.31, 1.53, ra_l=2.31, ra_s=1.53),
                flog_ranch(2700, 1796260000, 2, 0x02, 0, 0.0, 0.0),
                flog_base(3000)]
        out, err = self._export(self._dump([flog_sector(1, 9, 0, u, recs, fw="63ab345-dirty af6b9fa4")]))
        self.assertEqual(err, "")
        with open(os.path.join(out, "csi.bin"), "rb") as f:
            raw = f.read()
        # the live line's printf format: the D-181 line, then the three keys
        self.assertIn(b'"pk_rate":11,"pk_len":1514,"ra_L":2.31,"ra_S":1.53,"ra":5}', raw)
        js = [p for _, k, _, p in csi_record.iter_records(out) if k == "JS11"]
        self.assertEqual([p["state"] for p in js], ["base", "detect", "ranch", "ranch", "ranch", "base"])
        b0, d, blk, anc, rst, b1 = js
        self.assertEqual((b0["source"], b0["ok"], b0["rssi_cal"], b0["nf_cal"]), (0, 1, None, None))
        self.assertEqual((b1["source"], b1["n_selected"], b1["nsub"], b1["channel"]), (1, 241, 245, 6))
        self.assertEqual((b1["m_mean"], b1["m_std"], b1["d_mean"], b1["d_std"]), (0.7621, 0.0314, 0.1676, 0.0353))
        self.assertEqual((b1["rssi_cal"], b1["nf_cal"], b1["rate_hz"]), (-44, -96, 50.1))
        self.assertNotIn("present", b1)              # not a detect line
        self.assertEqual((d["ra"], d["ra_L"], d["ra_S"], d["present"]), (5, 2.31, 1.53, 1))
        self.assertEqual((blk["kind"], blk["quiet"], blk["in_window"], blk["kept"], blk["n"]),
                         ("block", True, True, True, 30))
        self.assertEqual((anc["kind"], anc["stale"], anc["applied"], anc["level"], anc["ra_L"]),
                         ("anchor", True, True, 2.31, 2.31))
        self.assertEqual(anc["block_end"], 1796250600)
        self.assertEqual((rst["kind"], rst["cause"], rst["ra_L"], rst["ra_S"]), ("reset", ["nsub"], 0.0, 1.0))
        meta = csi_record.load_meta(out)
        self.assertEqual(meta["source"]["records"],
                         {"detect": 1, "state": 0, "cs11": 0, "boot": 0, "base": 2, "ranch": 3})
        # worst type 7 line: the type 6 worst case + L, S at their clip limits
        big = -3.4028234663852886e38
        worst = flog_export.detect4_json(4294967295, 1, 999, -128, 65535, big, big, big,
                                         "x" * 16 + " ffffffff", big, 255, 65535, 65535, 65535,
                                         65535, big, 255, 255, 31, 16383, -4.0, 0.5, 7)
        self.assertEqual(len(worst), 529)       # main.c json_emit's buffer: 640 since D-184
        self.assertLess(len(worst), 640)

    def test_old_types_export_as_before_and_unknown_types_are_reported(self):
        # a log of types 1-6 gets no new key anywhere (meta.json included)
        u = int(self.T0 * 1e6)
        old = [flog_detect(1000, 0, 0.5, 0.25), flog_rec(6, flog_d3_payload(1500, 0)), flog_state(2000, "no_csi", -1)]
        out, err = self._export(self._dump([flog_sector(1, 3, 0, u, old)]))
        self.assertEqual(err, "")
        self.assertEqual(csi_record.load_meta(out)["source"]["records"],
                         {"detect": 2, "state": 1, "cs11": 0, "boot": 0})
        with open(os.path.join(out, "csi.bin"), "rb") as f:
            raw = f.read()
        self.assertNotIn(b"ra_L", raw)
        self.assertIn(b'"pk_len":1514}', raw)
        # a record type this exporter does not know is counted and named
        out, err = self._export(self._dump([flog_sector(1, 3, 0, u, old + [flog_rec(42, b"xyz")])]))
        self.assertIn("1 record(s) of a type this exporter does not know", err)
        self.assertEqual(csi_record.load_meta(out)["source"]["records"]["unknown"], 1)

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
            if len(w) > 3 and not getattr(self, "has_nightly", False):     # before D-195
                c.sendall(b"ERR usage: cal <at> <until>\n")
                return
            every = int(w[3]) if len(w) > 3 else 0
            self.st.update(cal_at=int(w[1]), cal_until=int(w[2]))
            if getattr(self, "has_nightly", False):
                self.st["cal_every"] = every
                c.sendall(b'OK {"cal_at":%d,"cal_until":%d,"cal_every":%d}\n' % (int(w[1]), int(w[2]), every))
            else:
                c.sendall(b'OK {"cal_at":%d,"cal_until":%d}\n' % (int(w[1]), int(w[2])))
        elif w[0] == "led":
            if getattr(self, "has_led", False):
                c.sendall(b"OK {}\n")
            else:
                c.sendall(b"ERR unknown command\n")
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

    def test_identify_flashes_the_board_number(self):
        F = board_ctl.flashes_for
        self.assertEqual((F("b1", 0), F("b2", 1), F("lab", 2), F("127.0.0.1", 0)), (1, 2, 3, 1))
        b = self._board(self.KEY, 0xAB)
        rc, out = self._run(b, "identify", "--seconds", "5")
        self.assertEqual(rc, 1)                              # old firmware
        self.assertIn("needs the D-186 image", out)
        b.has_led = True
        rc, out = self._run(b, "identify", "--seconds", "5")
        self.assertEqual(rc, 0, out)
        self.assertEqual(b.bodies[-1], "led 1 5")
        self.assertIn("flashing WHITE 1 time", out)
        rc, out = self._run(b, "identify", "--off")
        self.assertEqual((rc, b.bodies[-1]), (0, "led 0 20"))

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

    def test_nightly_calibration(self):
        # D-195: "cal <at> <until> 86400"; one board at a time; old firmware refuses
        b = self._board(self.KEY, "11" * 32)
        o, e = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(o), contextlib.redirect_stderr(e):
            rc = board_ctl.main(["calibrate", "--at", "04:00", "--nightly", "--port", str(b.port),
                                 "--key-file", self.keyfile])
        self.assertEqual(rc, 1)
        self.assertIn("needs --board", o.getvalue() + e.getvalue())
        self.assertEqual(b.bodies, [])                       # nothing sent
        self.assertEqual(self._run(b, "calibrate", "--at", "04:00", "--until", "04:00", "--nightly")[0], 1)
        self.assertEqual(b.bodies, [])                       # a whole day: refused here
        rc, text = self._run(b, "calibrate", "--at", "04:00", "--until", "06:00", "--nightly")
        self.assertEqual(rc, 1)
        self.assertIn("no nightly calibration (before D-195); nothing was changed", text)
        self.assertNotIn("cal_every", b.st)
        b.has_nightly = True
        rc, text = self._run(b, "calibrate", "--at", "04:00", "--until", "06:00", "--nightly")
        self.assertEqual(rc, 0, text)
        _, at, until, every = b.bodies[-1].split()
        self.assertEqual((time.strftime("%H:%M", time.localtime(int(at))), int(until) - int(at), every),
                         ("04:00", 7200, "86400"))
        self.assertIn(", then every night. The room must be empty then.", text)
        self.assertIn(", then every night (set on the board)", self._run(b, "status")[1])
        # a one-off booking on new firmware sends two fields and shows no repeat
        rc, text = self._run(b, "calibrate", "--at", "04:00", "--until", "06:00")
        self.assertEqual((rc, len(b.bodies[-1].split())), (0, 3))
        self.assertNotIn("every night", self._run(b, "status")[1])
        self.assertEqual(self._run(b, "calibrate", "--cancel")[0], 0)
        self.assertEqual(b.bodies[-1], "cal 0 0")
        self.assertEqual(board_ctl.repeat_text(6 * 3600), "every 6 h")

    def test_status_prints_baseline_and_reanchor(self):
        # D-184 keys; a board on older firmware does not send them
        b = self._board(self.KEY, "11" * 32)
        text = self._run(b, "status")[1]
        self.assertIn("not reported by this firmware (before D-184)", text)
        b.st.update(base_m_mean=0.7621, base_m_std=0.0314, base_d_mean=0.1676, base_d_std=0.0353,
                    base_nsel=240, ra_L=2.31, ra_S=1.53, ra_t=int(time.time()) - 3600)
        text = self._run(b, "status")[1]
        self.assertIn("baseline M 0.7621 +/- 0.0314, D 0.1676 +/- 0.0353, 240 subcarriers", text)
        self.assertIn("re-anchor shadow L +2.31 S 1.53 (log only; last anchor ", text)
        b.st.update(base_m_mean=None, base_m_std=None, base_d_mean=None, base_d_std=None, base_nsel=None,
                    ra_L=None, ra_S=None, ra_t=None)
        self.assertIn("baseline: none yet; re-anchor shadow off", self._run(b, "status")[1])
        b.st.update(base_m_mean=0.7, base_m_std=0.03, base_d_mean=0.2, base_d_std=0.1, base_nsel=8,
                    ra_L=0.0, ra_S=1.0, ra_t=0)
        self.assertIn("L +0.00 S 1.00 (log only; last anchor none yet)", self._run(b, "status")[1])
        # during a calibration the board reports its previous baseline, whole
        b.st.update(busy=1)
        self.assertIn("baseline (the previous one: calibrating now) M 0.7000 +/- 0.0300",
                      self._run(b, "status")[1])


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

    def test_pir_view(self):
        d = self._dash()
        st1, st2 = self.labs.states[self.B1], self.labs.states[self.B2]
        st1["m_hist"] = [[99.0, 0.4], [99.5, 6.2], [100.0, 1.0]]   # one line over 5 sigma
        st2["m_hist"] = [[99.5, 0.3], [100.0, 0.2]]
        d.poll_once(now=100.2)
        # the next poll repeats most lines: each is counted once
        st1["m_hist"] = [[99.5, 6.2], [100.0, 1.0], [100.5, 0.9]]
        d.poll_once(now=100.7)
        v = d.pir_view(now=100.7)
        b1, b2 = v["boards"]
        self.assertTrue(b1["motion"])
        self.assertEqual(b1["events"], [-1.2])
        self.assertEqual(b1["lines"], 4)
        self.assertEqual(b1["peak_5s"], 6.2)
        self.assertFalse(b2["motion"])
        self.assertEqual(v["room"], "motion")
        # 5 s hold: still "motion" at 104.4, not at 104.6
        self.assertTrue(d.pir_view(now=104.4)["boards"][0]["motion"])
        v = d.pir_view(now=104.6)
        self.assertFalse(v["boards"][0]["motion"])
        self.assertEqual(v["room"], "still")
        # a stale board -> its state is unknown and the room never says "still"
        st2["js_age"] = 30.0
        d.poll_once(now=105.0)
        v = d.pir_view(now=105.0)
        self.assertFalse(v["boards"][1]["fresh"])
        self.assertEqual(v["room"], "unknown")
        # ... but motion on a fresh board still shows
        st1["m_hist"] = [[105.0, 9.0]]
        d.poll_once(now=105.1)
        self.assertEqual(d.pir_view(now=105.1)["room"], "motion")
        # sensitivity: a higher threshold for board 1 hides the 9 sigma reading
        v = d.pir_view(now=105.1, thr=[10.0, None])
        self.assertFalse(v["boards"][0]["motion"])
        self.assertEqual(v["boards"][0]["threshold"], 10.0)
        self.assertEqual(v["boards"][1]["threshold"], 5.0)
        # a lab_server without m_hist (older) -> no events, no crash
        st1.pop("m_hist")
        d.poll_once(now=106.0)
        self.assertEqual(d.pir_view(now=106.0)["boards"][0]["events"], [-6.5, -1.0])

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

    def test_shadow_report_reanchor_section(self):
        # D-184: per-window shares of the live decision and the "ra" bits,
        # the identity self-check, BASE and re-anchor events
        import datetime as dt
        t0 = dt.datetime(2026, 12, 8, 2, 0).timestamp()     # 02:00 local, 2 lines/s
        recs = [flog_base(0, source=0, rssi=127, nf=127)]
        # 02:00-02:05 identity: ra bit 0 == present (present on 1 line in 10)
        for k in range(600):
            pr = 1 if k % 10 == 0 else 0
            recs.append(flog_detect4(500 * k, pr, pr | (pr << 1) | (pr << 2)))
        recs.append(flog_ranch(300000, int(t0) + 300, 1, 0x0F, 6, 2.3, 1.4, ra_l=2.3, ra_s=1.4))
        # 02:05-02:10 anchored: live present everywhere, ra bit 0/1 never, bit 2 always
        for k in range(600, 1200):
            recs.append(flog_detect4(500 * k, 1, 0b100, 2.3, 1.4))
        # 10:00-10:05 (busy window): both present
        busy0 = 8 * 3600 * 1000
        for k in range(600):
            recs.append(flog_detect4(busy0 + 500 * k, 1, 0b111, 2.3, 1.4))
        recs.append(flog_ranch(busy0 + 400000, int(t0) + 8 * 3600 + 400, 2, 0x01, 0, 0.0, 0.0))
        secs, cur = [], []
        for rr in recs:
            if sum(map(len, cur)) + len(rr) > 4096 - 64:
                secs.append(flog_sector(len(secs) + 1, 1, 0, int(t0 * 1e6), cur)); cur = []
            cur.append(rr)
        secs.append(flog_sector(len(secs) + 1, 1, 0, int(t0 * 1e6), cur))
        dump = os.path.join(self.tmp, "ra.bin")
        with open(dump, "wb") as f:
            f.write(b"".join(secs))
        out = os.path.join(self.tmp, "ras")
        with contextlib.redirect_stdout(io.StringIO()):
            flog_export.main([dump, out])
        shadow_report.BUSY_WIN[0] = presence_dashboard.parse_window("10:00-18:00")
        try:
            r = shadow_report.analyse(out, presence_dashboard.parse_window("00:00-08:00"))
        finally:
            shadow_report.BUSY_WIN[0] = None
        ra = r["reanchor"]
        self.assertEqual(r["bit0_mismatch"], 0)
        self.assertEqual((ra["identity_lines"], ra["bit0_mismatch_identity"]), (600, 0))
        e = ra["shares"]["empty"]
        self.assertEqual(e["lines"], 1200)
        self.assertAlmostEqual(e["live"], (60 + 600) / 1200, places=4)
        self.assertAlmostEqual(e["ra0"], 60 / 1200, places=4)
        self.assertAlmostEqual(e["ra1"], 60 / 1200, places=4)
        self.assertAlmostEqual(e["ra2"], 660 / 1200, places=4)
        self.assertEqual(ra["shares"]["busy"]["ra0"], 1.0)
        self.assertEqual([x["kind"] for x in ra["events"]], ["anchor", "reset"])
        self.assertEqual(ra["base"][0]["source"], 0)
        md = shadow_report.to_markdown([r], "00:00-08:00")
        self.assertIn("ra bit 0 != present on **0** of 600 lines", md)
        self.assertIn("| 00:00-08:00 (assumed empty) | 1200 | 55.0 % | 5.0 % | 5.0 % | 55.0 % |", md)
        self.assertIn("busy window (assumed occupied)", md)
        self.assertIn("stale, APPLIED in the shadow: L +2.30, S 1.40", md)
        self.assertIn("re-anchor reset", md)
        self.assertIn("BASE", md)
        self.assertNotIn("accuracy:", md.lower().replace("never an accuracy", "").replace("not an accuracy", ""))
        # the night summary skips the export-only lines (a "base" or "ranch"
        # line between detect lines must not read as a new "detect" event);
        # js11_to_log keeps them as non-detect rows, which the scorer only counts
        n = presence_dashboard.summarise_night(out, presence_dashboard.parse_window("00:00-08:00"))
        self.assertEqual([e["state"] for e in n["events"]], ["detect"])
        self.assertEqual(sum(h["detect_lines"] for h in n["hours"]), 1800)
        logp = os.path.join(self.tmp, "ras.log")
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(js11_to_log.main([out, logp]), 0)
        with open(logp) as f:
            body = f.read()
        self.assertEqual(body.count('"state":"detect"'), 1800)
        self.assertIn("1803 JS11 rows (3 not 'detect')", body)
        # a self-check failure is visible
        bad = [flog_detect4(500 * k, 1, 0, 0.0, 1.0) for k in range(10)]
        with open(os.path.join(self.tmp, "rb.bin"), "wb") as f:
            f.write(flog_sector(1, 1, 0, int(t0 * 1e6), bad))
        out2 = os.path.join(self.tmp, "rbs")
        with contextlib.redirect_stdout(io.StringIO()):
            flog_export.main([os.path.join(self.tmp, "rb.bin"), out2])
        r2 = shadow_report.analyse(out2, presence_dashboard.parse_window("00:00-08:00"))
        self.assertEqual(r2["reanchor"]["bit0_mismatch_identity"], 10)
        # a log without "ra" has no section
        old = [flog_rec(6, flog_d3_payload(500 * k, 0)) for k in range(10)]
        with open(os.path.join(self.tmp, "rc.bin"), "wb") as f:
            f.write(flog_sector(1, 1, 0, int(t0 * 1e6), old))
        out3 = os.path.join(self.tmp, "rcs")
        with contextlib.redirect_stdout(io.StringIO()):
            flog_export.main([os.path.join(self.tmp, "rc.bin"), out3])
        r3 = shadow_report.analyse(out3, presence_dashboard.parse_window("00:00-08:00"))
        self.assertIsNone(r3["reanchor"])
        self.assertNotIn("Re-anchor", shadow_report.to_markdown([r3], "00:00-08:00"))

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


# --------------------------------------------------------------------------
# D-185: LD2410C reference logger and scorer
# --------------------------------------------------------------------------
# The two report frames printed in the vendor's "HLK-LD2410C Serial
# communication protocol v1.00", section 2.3.2 (Table 14 examples).
LD_BASIC = bytes.fromhex("F4F3F2F1 0D00 02AA02510000 00003B 0000 5500 F8F7F6F5".replace(" ", ""))
LD_ENG = bytes.fromhex(("F4F3F2F1 2300 01AA031E003C00003900000808"
                        "3C2205030304030605 0000391013060608 04 0305 5500 F8F7F6F5").replace(" ", ""))


class FakePort:
    def __init__(self, device, vid=None, pid=None, serial_number=None, description=""):
        self.device, self.vid, self.pid = device, vid, pid
        self.serial_number, self.description = serial_number, description


def ld_frame(state, move_cm=0, move_e=0, still_cm=0, still_e=0, det_cm=0):
    data = bytes([2, 0xAA, state]) + move_cm.to_bytes(2, "little") + bytes([move_e]) + \
        still_cm.to_bytes(2, "little") + bytes([still_e]) + det_cm.to_bytes(2, "little") + b"\x55\x00"
    return ref_ld2410.HEADER + len(data).to_bytes(2, "little") + data + ref_ld2410.FOOTER


class TestRefLd2410(TmpDirCase):
    def test_vendor_basic_example(self):
        fr, used, bad = ref_ld2410.parse_stream(LD_BASIC)
        self.assertEqual((len(fr), used, bad), (1, len(LD_BASIC), 0))
        f = fr[0]
        # state 2 = stationary; moving 81 cm energy 0; stationary 0 cm energy 59
        # (0x3B); detection 0 cm. Reading the stationary distance as one byte
        # (as the Rust ld2410 1.0.0 crate does) would give energy 0 instead.
        self.assertEqual((f["type"], f["state"], f["move_cm"], f["move_e"],
                          f["still_cm"], f["still_e"], f["det_cm"]), (2, 2, 81, 0, 0, 59, 0))

    def test_vendor_engineering_example(self):
        self.assertEqual(len(LD_ENG), 4 + 2 + 0x23 + 4)
        fr, used, bad = ref_ld2410.parse_stream(LD_ENG)
        self.assertEqual((len(fr), bad), (1, 0))
        f = fr[0]
        self.assertEqual((f["type"], f["state"], f["move_cm"], f["move_e"], f["still_cm"],
                          f["still_e"], f["det_cm"]), (1, 3, 30, 60, 0, 57, 0))
        self.assertEqual(f["move_gates"], [0x3C, 0x22, 5, 3, 3, 4, 3, 6, 5])
        self.assertEqual(f["still_gates"], [0, 0, 0x39, 0x10, 0x13, 6, 6, 8, 4])
        self.assertEqual(f["extra"], [3, 5])

    def test_stream_split_garbage_and_resync(self):
        good = ld_frame(1, 120, 40)
        bad_tail = ld_frame(1)[:-1] + b"\x00"
        bad_len = ref_ld2410.HEADER + b"\xff\x00" + b"\x00" * 10
        stream = b"\x01\x02" + good + bad_tail + bad_len + LD_BASIC + good
        frames, buf, bad = [], b"", 0
        for i in range(0, len(stream), 7):          # 7-byte reads split every frame
            buf += stream[i:i + 7]
            fr, used, b = ref_ld2410.parse_stream(buf)
            frames += fr
            bad += b
            buf = buf[used:]
        self.assertEqual([f["state"] for f in frames], [1, 2, 1])
        self.assertGreaterEqual(bad, 2)
        self.assertEqual(ref_ld2410.parse_stream(b"\xF4\xF3")[1], 0)   # partial header kept

    def test_noise_states_and_wrong_type_rejected(self):
        d = bytearray(ld_frame(1))
        d[8] = 4                                     # background-noise state (V1.09)
        self.assertEqual(ref_ld2410.parse_stream(bytes(d))[0], [])
        d = bytearray(ld_frame(1))
        d[6] = 3                                     # unknown data type
        self.assertEqual(ref_ld2410.parse_stream(bytes(d))[0], [])

    def test_second_summary_and_aggregator(self):
        f0, f1 = ref_ld2410.decode_data(ld_frame(0)[6:-4]), ref_ld2410.decode_data(ld_frame(1, 200, 50)[6:-4])
        f2 = ref_ld2410.decode_data(ld_frame(2, still_cm=150, still_e=30, det_cm=150)[6:-4])
        s = ref_ld2410.summarise_second(100, [f1, f2, f0, f2])
        self.assertEqual((s["n"], s["p"], s["present"], s["moving"], s["still"]), (4, 0.75, 1, 0.25, 0.5))
        self.assertEqual((s["move_cm"], s["move_e"], s["still_cm"], s["still_e"]), (200, 50, 150, 30))
        self.assertEqual(ref_ld2410.summarise_second(1, [f0, f0, f1])["present"], 0)
        agg = ref_ld2410.SecondAggregator()
        self.assertEqual(agg.add(10.1, [f1]), [])
        self.assertEqual(agg.add(10.9, [f1]), [])
        out = agg.add(11.0, [f0])
        self.assertEqual((len(out), out[0]["t"], out[0]["n"]), (1, 10, 2))
        out = agg.add(13.0, [])                      # second 11 is written when 13 starts
        self.assertEqual((len(out), out[0]["t"], out[0]["present"]), (1, 11, 0))
        self.assertEqual(agg.flush(), [])            # second 13 had no frame: nothing

    def test_daily_writer(self):
        w = ref_ld2410.DailyWriter(os.path.join(self.tmp, "ref"), {"tool": "t"})
        t0 = time.mktime((2026, 12, 8, 23, 59, 59, 0, 0, -1))
        w.write({"t": int(t0), "present": 1})
        w.write({"t": int(t0) + 1, "present": 0})
        w.close()
        files = sorted(os.listdir(os.path.join(self.tmp, "ref")))
        self.assertEqual(files, ["ref_2026-12-08.jsonl", "ref_2026-12-09.jsonl"])
        with open(os.path.join(self.tmp, "ref", files[0]), encoding="utf-8") as f:
            lines = [json.loads(x) for x in f]
        self.assertIn("meta", lines[0])
        self.assertEqual(lines[1]["present"], 1)

    def test_port_safety(self):
        ports = [FakePort("/dev/ttyACM0", 0x303A, 0x1001, "D0:CF:13:E0:02:3C"),
                 FakePort("/dev/ttyUSB0", 0x10C4, 0xEA60, "0001"),
                 FakePort("/dev/ttyS0")]
        self.assertIn("Espressif", ref_ld2410.check_port("/dev/ttyACM0", ports))
        self.assertIn("not a USB", ref_ld2410.check_port("/dev/ttyS0", ports))
        self.assertIn("not a serial port", ref_ld2410.check_port("/dev/ttyUSB9", ports))
        self.assertIn("in use", ref_ld2410.check_port("/dev/ttyUSB0", ports, "1234"))
        self.assertIsNone(ref_ld2410.check_port("/dev/ttyUSB0", ports, ""))
        self.assertIn("never use", ref_ld2410.list_ports_text(ports))

    def test_cli_needs_explicit_port(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            ref_ld2410.main([])


class TestRefScore(TmpDirCase):
    START = 1_796_700_000          # an arbitrary unix second

    def _ref(self, plan, moving=1.0):
        """plan: [(seconds, present)] -> ref JSONL folder."""
        d = os.path.join(self.tmp, "ref")
        os.makedirs(d, exist_ok=True)
        t = self.START
        with open(os.path.join(d, "ref_x.jsonl"), "w", encoding="utf-8") as f:
            f.write(json.dumps({"meta": {}}) + "\n")
            for n, p in plan:
                for _ in range(n):
                    f.write(json.dumps({"t": t, "present": p, "moving": moving if p else 0.0,
                                        "still": 0.0 if moving else (1.0 if p else 0.0)}) + "\n")
                    t += 1
        return d

    def _board(self, plan, ra=None):
        """plan: [(seconds, present)] -> a session with 2 detect lines a second."""
        d = os.path.join(self.tmp, "sess")
        w = SessionWriter(d, float(self.START))
        t = self.START
        for n, p in plan:
            for _ in range(n):
                for half in (0.0, 0.5):
                    obj = {"t_ms": int((t - self.START + half) * 1000), "state": "detect",
                           "present": p, "motion_sd": 0.0, "dev_sd": 0.0}
                    if ra is not None:
                        obj["ra"] = ra(p)
                    w.js(t + half, obj)
                t += 1
        w.close()
        return d

    def test_perfect_agreement_and_guard(self):
        plan = [(600, 0), (600, 1), (600, 0)]
        r = ref_score.score(ref_score.load_board([self._board(plan)]),
                            ref_score.load_reference([self._ref(plan)]), guard=5)
        self.assertEqual(r["agreement_pct"], 100.0)
        self.assertEqual(r["seconds_guarded"], 20)            # 2 changes x 2 x 5 s
        self.assertEqual(r["counts"]["board_only"] + r["counts"]["ref_only"], 0)
        self.assertEqual(r["arrivals"], {"n": 1, "missed": 0, "delay_median_s": 0, "delay_max_s": 0})

    def test_board_lag_inside_guard_is_not_error(self):
        ref = self._ref([(600, 0), (600, 1)])
        brd = self._board([(603, 0), (597, 1)])                # 3 s late
        r = ref_score.score(ref_score.load_board([brd]), ref_score.load_reference([ref]), guard=5)
        self.assertEqual(r["agreement_pct"], 100.0)
        self.assertEqual(r["arrivals"]["delay_median_s"], 3)

    def test_stuck_board_and_still_target(self):
        ref = self._ref([(900, 0), (900, 1)], moving=0.0)       # a still person
        brd = self._board([(1800, 1)])                         # stuck on
        r = ref_score.score(ref_score.load_board([brd]), ref_score.load_reference([ref]), guard=5)
        self.assertEqual(r["board_present_when_ref_empty_pct"], 100.0)
        self.assertEqual(r["board_empty_when_ref_still_only_pct"], 0.0)
        self.assertEqual(r["ref_seconds_moving"], 0)
        w = r["windows"]
        self.assertEqual((w["board_only"], w["both"]), (3, 3))
        brd2 = self._board([(1800, 0)])                        # deaf board
        r2 = ref_score.score(ref_score.load_board([brd2]), ref_score.load_reference([ref]), guard=5)
        self.assertEqual(r2["board_empty_when_ref_still_only_pct"], 100.0)
        self.assertEqual(r2["arrivals"]["missed"], 1)

    def test_gaps_are_not_empty(self):
        ref = self._ref([(300, 0)])
        brd = self._board([(600, 1)])
        r = ref_score.score(ref_score.load_board([brd]), ref_score.load_reference([ref]), guard=5)
        self.assertEqual(r["seconds_common"], 300)              # seconds 300-599: no reference

    def test_ra_bits_and_cli(self):
        plan = [(600, 0), (600, 1)]
        brd = self._board(plan, ra=lambda p: 0b101 if p else 0b010)
        ref = self._ref(plan)
        out = io.StringIO()
        js = os.path.join(self.tmp, "r.json")
        with contextlib.redirect_stdout(out):
            rc = ref_score.main([brd, "--ref", ref, "--json", js, "--label", "b1"])
        self.assertEqual(rc, 0)
        with open(js, encoding="utf-8") as f:
            res = json.load(f)
        self.assertEqual(set(res), {"live", "ra0", "ra1", "ra2"})
        self.assertEqual(res["ra0"]["agreement_pct"], 100.0)
        self.assertEqual(res["ra1"]["agreement_pct"], 0.0)
        self.assertIn("not an accuracy", out.getvalue())
        csvp = os.path.join(self.tmp, "ref.csv")
        with open(csvp, "w", encoding="utf-8") as f:
            f.write("t,present\n" + "".join("%d,0\n" % (self.START + i) for i in range(600)))
        self.assertEqual(len(ref_score.load_reference([csvp])), 600)


class TestAutoLearn(unittest.TestCase):
    """auto_learn.py: quiet hours found in the data, a per-board sensitivity,
    and a held-out check on the later half of the quiet seconds."""

    def _secs(self, night_level, day_level, drift=0.0, days=2, seed=3):
        import random
        rng = random.Random(seed)
        out = {}
        t0 = 1_800_000_000 - 1_800_000_000 % 86400      # midnight UTC
        for d in range(days):
            for s in range(0, 86400, 5):
                h = s // 3600
                busy = 10 <= h < 19
                lvl = day_level if busy else night_level + drift * (d * 86400 + s) / 86400
                out[t0 + d * 86400 + s] = abs(rng.gauss(0, 1)) * lvl + (rng.random() < 0.3) * busy * 40
        return out

    def test_finds_the_night_and_passes_the_held_out_check(self):
        import auto_learn
        r = auto_learn.learn_board(self._secs(1.0, 10.0), tz_offset_s=0)
        self.assertEqual(r["quiet_hours"], [19, 10])
        self.assertGreaterEqual(r["learned_threshold"], auto_learn.FLOOR)
        self.assertLessEqual(r["quiet_motion_share_learned"], auto_learn.TARGET_FA)
        self.assertGreater(r["busy_motion_share_learned"], 0.3)
        self.assertTrue(r["holdout"]["passed"])

    def test_a_noisy_board_gets_a_higher_sensitivity(self):
        import auto_learn
        a = auto_learn.learn_board(self._secs(1.0, 10.0), tz_offset_s=0)
        b = auto_learn.learn_board(self._secs(4.0, 40.0), tz_offset_s=0)
        self.assertGreater(b["learned_threshold"], 2 * a["learned_threshold"])

    def test_a_drifting_board_fails_the_held_out_check(self):
        import auto_learn
        r = auto_learn.learn_board(self._secs(2.0, 40.0, drift=3.0), tz_offset_s=0)
        self.assertFalse(r["holdout"]["passed"])

    def test_only_data_after_the_latest_calibration_counts(self):
        import auto_learn
        misfit = self._secs(6.0, 40.0, days=2)            # old baseline: noisy nights
        t_cal = max(misfit) + 1
        good = {s + t_cal + 1 - min(misfit): v for s, v in self._secs(1.0, 10.0, days=2, seed=9).items()}
        both = dict(misfit); both.update(good)
        now = max(good) + 10
        new = auto_learn.learn([both], ["b"], now=now, cals=[t_cal])["boards"][0]
        old = auto_learn.learn([both], ["b"], now=now, cals=[None])["boards"][0]
        alone = auto_learn.learn([good], ["b"], now=now)["boards"][0]
        self.assertEqual(new["learned_threshold"], alone["learned_threshold"])
        self.assertGreater(old["learned_threshold"], 2 * new["learned_threshold"])
        far = auto_learn.learn([good], ["b"], now=now + 30 * 86400)["boards"][0]
        self.assertIn("error", far)                          # older than MAX_AGE_DAYS

    def test_only_a_fresh_calibration_resets_the_learner(self):
        import auto_learn
        import struct as st
        d = tempfile.mkdtemp()
        try:
            recs = [(100.0, {"state": "detect", "m_max": 9.0}),
                    (200.0, {"state": "base", "source": 1, "ok": 1}),        # calibrated now
                    (300.0, {"state": "detect", "m_max": 1.0}),
                    (400.0, {"state": "base", "source": 0, "ok": 1}),        # stored baseline at boot
                    (500.0, {"state": "ranch", "kind": 0}),                  # re-anchor block (every 30 min)
                    (600.0, {"state": "base", "source": 1, "ok": 0}),        # failed calibration
                    (700.0, {"state": "detect", "m_max": 2.0})]
            with open(os.path.join(d, "csi.bin"), "wb") as f:
                for t, o in recs:
                    body = js11(o)
                    f.write(st.pack("<Id", len(body) + 8, t) + body)
            cal = []
            secs = auto_learn.seconds_from_session(d, cal)
            self.assertEqual(cal, [200.0])
            self.assertEqual(sorted(secs), [100, 300, 700])
            self.assertEqual(sorted(auto_learn.recent(secs, max(cal), 800.0)), [300, 700])
        finally:
            shutil.rmtree(d)

    def test_too_little_data(self):
        import auto_learn
        self.assertIn("error", auto_learn.learn_board({}))
        self.assertIn("error", auto_learn.learn_board({i: 1.0 for i in range(1000)}, tz_offset_s=0))

    def test_run_reads_the_central_files_and_writes_the_report(self):
        import auto_learn
        d = tempfile.mkdtemp()
        try:
            secs = self._secs(1.0, 10.0, days=1)
            with open(os.path.join(d, "motion_x.jsonl"), "w") as f:
                f.write(json.dumps({"meta": {"boards": ["b1", "b2"]}}) + "\n")
                for s, v in secs.items():
                    f.write(json.dumps({"t": s, "m": [v, None], "p": [0, None]}) + "\n")
            out = os.path.join(d, "learned.json")
            rep = auto_learn.run(d, [], out)
            self.assertTrue(os.path.isfile(out))
            self.assertIn("learned_threshold", rep["boards"][0])
            self.assertIn("error", rep["boards"][1])
        finally:
            shutil.rmtree(d)


class TestMultiRef(unittest.TestCase):
    """multiref.py: Espressif-style wander/jitter against several learned
    empty-room references (synthetic frames, 50/s, 245 subcarriers)."""

    def setUp(self):
        import multiref
        self.m = multiref
        self._q = multiref.QUIET_S
        multiref.QUIET_S = 120               # 30 min in production; 2 min keeps the tests short
        self.ALL = (0, 0)                     # quiet hours = every hour
        self.rng = np.random.default_rng(5)
        self.A = self.rng.uniform(20, 60, 245)
        self.B = self.A * (1 + 0.08 * self.rng.standard_normal(245))     # empty room, door moved
        self.C = self.A * (1 + 0.08 * self.rng.standard_normal(245))     # someone sitting (new static pattern)

    def tearDown(self):
        self.m.QUIET_S = self._q

    def run_state(self, mr, t, secs, base, present=0, move=False):
        for k in range(int(secs * 50)):
            tt = t + k / 50.0
            mod = (0.15 * self.rng.standard_normal(245)) if move else 0.002 * self.rng.standard_normal(245)
            mr.frame(tt, 490, base * (1 + mod))
            if k % 25 == 0:
                mr.firmware(tt, present)
        return t + secs

    def test_learns_two_empty_states_and_still_detects(self):
        mr = self.m.MultiRef(learned_hours=self.ALL)
        t = self.run_state(mr, 1000.0, 200, self.A)               # 120 s quiet, then learning
        self.assertEqual(mr.status()["refs"], 1)
        self.assertFalse(mr.status()["someone"])
        t = self.run_state(mr, t, 30, self.B)                      # a second empty state: learned, not alarmed
        self.assertEqual(mr.status()["refs"], 2)
        self.assertFalse(mr.status()["someone"])
        t = self.run_state(mr, t, 10, self.A)                      # back to the first: still empty
        self.assertFalse(mr.status()["someone"])
        t = self.run_state(mr, t, 10, self.C, present=1)           # someone still (the board sees them)
        st = mr.status()
        self.assertTrue(st["someone"])
        self.assertFalse(st["move"])
        self.assertEqual(st["refs"], 2)                             # not learned while the board says present
        t = self.run_state(mr, t, 6, self.A, present=1, move=True)  # walking
        self.assertTrue(mr.status()["move"])

    def test_no_learning_outside_the_quiet_hours_or_before_120_s(self):
        mr = self.m.MultiRef(learned_hours=self.ALL)
        self.run_state(mr, 1000.0, 100, self.A)                     # < QUIET_S of firmware lines
        self.assertEqual(mr.status()["refs"], 0)
        mr0 = self.m.MultiRef()                                     # no trusted quiet hours: never by itself
        self.run_state(mr0, 1000.0, 200, self.A)
        self.assertEqual(mr0.status()["refs"], 0)
        h = time.localtime(5000.0).tm_hour
        mr2 = self.m.MultiRef(learned_hours=((h + 2) % 24, (h + 5) % 24))
        self.run_state(mr2, 5000.0, 200, self.A)
        self.assertEqual(mr2.status()["refs"], 0)
        self.assertIsNone(mr2.status()["someone"])                  # untrained: no verdict

    def test_a_board_stuck_on_present_still_learns_from_low_motion(self):
        mr = self.m.MultiRef(learned_hours=self.ALL)
        mr.motion_thr = 15.0
        t = 1000.0
        for k in range(200 * 50):
            tt = t + k / 50.0
            mr.frame(tt, 490, self.A * (1 + 0.002 * self.rng.standard_normal(245)))
            if k % 25 == 0:
                mr.firmware(tt, 1, 6.0)                            # says present, motion 6 < 15
        self.assertEqual(mr.status()["refs"], 1)
        mr.firmware(t + 201, 1, 20.0)                              # real motion: learning stops
        self.assertEqual(mr.last_present_t, t + 201)

    def test_other_frame_lengths_are_never_mixed_in(self):
        mr = self.m.MultiRef(learned_hours=self.ALL)
        short = self.rng.uniform(20, 60, 106)
        t = 1000.0
        for k in range(200 * 50):                                  # 1 in 6 frames is a 212 B frame
            tt = t + k / 50.0
            if k % 6 == 0:
                mr.frame(tt, 212, short)
            else:
                mr.frame(tt, 490, self.A * (1 + 0.002 * self.rng.standard_normal(245)))
            if k % 25 == 0:
                mr.firmware(tt, 0)
        self.assertEqual(mr.length, 490)
        self.assertEqual(mr.status()["refs"], 1)

    def test_a_busy_room_is_not_learned_as_empty(self):
        mr = self.m.MultiRef(learned_hours=self.ALL)
        t = self.run_state(mr, 1000.0, 200, self.A)
        self.assertEqual(mr.status()["refs"], 1)
        for k in range(6):                                          # 6 new static states in a few minutes
            st = self.A * (1 + 0.08 * self.rng.standard_normal(245))
            t = self.run_state(mr, t, 20, st)
        s = mr.status()
        self.assertEqual(s["churn_events"], 1)
        self.assertEqual(s["refs"], 0)                              # every reference of that hour undone
        self.assertGreater(s["paused_h"], 23)
        self.assertIsNone(s["someone"])                             # untrained again: no verdict
        t = self.run_state(mr, t, 20, self.A)
        self.assertEqual(mr.status()["refs"], 0)                    # paused: learns nothing by itself
        mr.train(30, now=t)                                         # "train now" still works
        self.run_state(mr, t, 50, self.A)
        self.assertEqual(mr.status()["refs"], 1)

    def test_train_now_and_save_load(self):
        d = tempfile.mkdtemp()
        try:
            p = os.path.join(d, "mr.json")
            mr = self.m.MultiRef(p)
            mr.train(60, now=1000.0)
            self.run_state(mr, 1000.0, 14, self.C, present=1)       # the user walks out: not learned
            self.assertEqual(mr.status()["refs"], 0)
            self.assertGreater(mr.status()["leave_left"], 0)
            self.run_state(mr, 1015.0, 70, self.A, present=1)       # room empty: learns
            self.assertEqual(mr.status()["refs"], 1)
            self.assertIsNotNone(mr.status()["thr_w"])
            mr2 = self.m.MultiRef(p)
            self.assertEqual(len(mr2.refs), 1)
            self.assertEqual(mr2.length, 490)
            self.run_state(mr2, 2000.0, 8, self.C, present=1)
            self.assertTrue(mr2.status()["someone"])
        finally:
            shutil.rmtree(d)



class TestWalkTest(unittest.TestCase):
    """Guided walk test: scored against the neighbouring still blocks."""

    def _rows(self, blocks, fn, n=2, drop=()):
        rows = {}
        for s in range(int(blocks[0]["t0"]), int(blocks[-1]["t1"]) + 1):
            b = next((x for x in blocks if x["t0"] <= s < x["t1"]), None)
            if s in drop:
                continue
            rows[s] = [fn(i, b, s) for i in range(n)]
        return rows

    def test_schedule(self):
        bl = walk_test.schedule(2, 100.0)
        self.assertEqual(sum(1 for b in bl if b["kind"] == "walk"), 6)
        for a, b in zip(bl, bl[1:]):
            self.assertEqual(a["t1"], b["t0"])
        self.assertIn("1 flash", bl[1]["text"])
        self.assertIn("2 flashes", [b for b in bl if b["kind"] == "move"][1]["text"])

    def test_busy_background_clear_walk(self):
        import random
        rnd = random.Random(1)
        bl = walk_test.schedule(2, 0.0)
        # others move all the time (background 3..30), the user's walk adds 60..120 on the board at that spot only
        def f(i, b, s):
            v = rnd.uniform(3, 30)
            if b and b["kind"] == "walk" and b["spot"] == i:
                v += rnd.uniform(60, 120)
            return v
        r = walk_test.score(bl, self._rows(bl, f), 2)
        for i in range(2):
            own = r["boards"][i]["at_own_spot"]
            self.assertEqual(own["verdict"], "clear")
            self.assertEqual((own["pairs"], own["pairs_clear"]), (3, 3))
            self.assertTrue(own["still_p90"] < own["suggested_level"] < own["walk_median"])
            self.assertTrue(all(x is not None and x <= 1 for x in own["react_s"]))
            self.assertEqual(r["boards"][i]["at_other_spot"][0]["verdict"], "not distinguishable")

    def test_busy_background_no_contrast(self):
        import random
        rnd = random.Random(2)
        bl = walk_test.schedule(2, 0.0)
        r = walk_test.score(bl, self._rows(bl, lambda i, b, s: rnd.uniform(5, 100)), 2)
        for i in range(2):
            own = r["boards"][i]["at_own_spot"]
            self.assertNotEqual(own["verdict"], "clear")
            self.assertIsNone(own["suggested_level"]) if own["verdict"] == "not distinguishable" else None

    def test_missing_seconds(self):
        bl = walk_test.schedule(2, 0.0)
        walk1 = [b for b in bl if b["kind"] == "walk" and b["spot"] == 0][0]
        drop = set(range(int(walk1["t0"]), int(walk1["t1"])))
        r = walk_test.score(bl, self._rows(bl, lambda i, b, s: 50.0 if (b and b["kind"] == "walk" and b["spot"] == i) else 2.0, drop=drop), 2)
        own = r["boards"][0]["at_own_spot"]
        self.assertGreater(r["boards"][0]["missing_s"], 0)
        self.assertEqual(own["pairs"], 2)                  # the empty walk block is not a pair
        self.assertEqual(walk_test.score(bl, {}, 2)["boards"][0]["at_own_spot"]["verdict"], "not enough data")

    def test_server_clock_and_save(self):
        tmp = tempfile.mkdtemp()
        try:
            d = range_dashboard.Dashboard([("b1", "http://x1"), ("b2", "http://x2")],
                                          os.path.join(tmp, "c.json"), {}, fetch=lambda *a, **k: {})
            self.assertEqual(d.walk_status(1000.0)["state"], "idle")
            st = d.walk_start(1000.0)
            self.assertEqual(st["state"], "ready")
            with self.assertRaises(ValueError):
                d.walk_start(1001.0)
            bl = d.walk["blocks"]
            for s in range(int(bl[0]["t0"]), int(bl[-1]["t1"]) + 1):
                b = next((x for x in bl if x["t0"] <= s < x["t1"]), None)
                for i in range(2):
                    d.mhist.add(i, s + 0.5, 80.0 if (b and b["kind"] == "walk" and b["spot"] == i) else 2.0)
            self.assertEqual(d.walk_status(bl[3]["t0"] + 1)["state"], "running")
            done = d.walk_status(bl[-1]["t1"] + 3, out_dir=tmp)
            self.assertEqual(done["state"], "done")
            self.assertEqual(done["result"]["boards"][1]["at_own_spot"]["verdict"], "clear")
            self.assertTrue(os.path.exists(done["file"]))
        finally:
            shutil.rmtree(tmp)

if __name__ == "__main__":
    unittest.main()


class TestCentralMap(TmpDirCase):
    LAYOUT = {"version": 1, "cols": 16, "rows": 10, "cell_m": 0.3, "seats": [],
              "board": {"col": 2, "row": 5}, "ap": {"col": 8, "row": 5}}

    def _geom(self):
        return central_map.geometry(self.LAYOUT, [{"col": 2, "row": 5}, {"col": 13, "row": 5}])

    def test_activation_scale(self):
        A = central_map.activation
        self.assertEqual((A(None, 8), A(4, 8), A(0, 8)), (0.0, 0.0, 0.0))
        self.assertAlmostEqual(A(8, 8), 0.5)
        self.assertEqual(A(16, 8), 1.0)

    def test_cloud_follows_the_active_link(self):
        g = self._geom()
        ap_x, b1_x, b2_x = g["ap"][0], g["boards"][0][0], g["boards"][1][0]
        c1 = central_map.cloud_grid(g, [30.0, 1.0], [8, 8], 1.0)
        c2 = central_map.cloud_grid(g, [1.0, 30.0], [8, 8], 1.0)
        cb = central_map.cloud_grid(g, [30.0, 30.0], [8, 8], 1.0)
        self.assertLess(c1["peak"][0], ap_x)          # board 1's side
        self.assertGreater(c2["peak"][0], ap_x)       # board 2's side
        self.assertLess(abs(cb["peak"][0] - ap_x), 0.6)   # both: near the AP
        c0 = central_map.cloud_grid(g, [1.0, 1.0], [8, 8], 1.0)
        self.assertEqual((max(c0["vals"]), c0["peak"]), (0, None))
        self.assertTrue(b1_x < ap_x < b2_x)

    def test_device_geometry_unchanged_without_room_values(self):
        lay = {"cols": 10, "rows": 8, "cell_m": 0.6, "ap": {"col": 5, "row": 2}}
        cells = [{"col": 3, "row": 2}, {"col": 7, "row": 2}]
        g0, g1 = central_map.geometry(lay, cells), central_map.device_geometry(lay, cells, None)
        for k in ("W", "D", "ap", "boards"):
            self.assertEqual(g0[k], g1[k])
        self.assertFalse(g1["from_room"])
        self.assertEqual(g1["from"], {"ap": "cell", "boards": ["cell", "cell"]})
        room = {"size": {"W": 7.5, "D": 5.0, "H": 2.8},
                "devices": {"ap": {"x": 1.0, "y": 2.2, "z": 0.5, "yaw": 90}, "boards": [None, {"x": 6.0, "y": 1.1, "z": 4.0, "yaw": 180}]}}
        g2 = central_map.device_geometry(lay, cells, room)
        self.assertEqual((g2["W"], g2["D"], g2["ap"]), (7.5, 5.0, (1.0, 2.2, 0.5)))
        self.assertEqual(g2["boards"], [g0["boards"][0], (6.0, 1.1, 4.0)])
        self.assertEqual(g2["from"]["boards"], ["cell", "room"])
        self.assertEqual(g2["yaw"]["boards"], [None, 180.0])

    def test_placement_scores_candidates(self):
        room = {"size": {"W": 6.0, "D": 4.0, "H": 2.7}, "items": [
                    {"type": "chair", "x": 3.0, "z": 3.0, "w": 0.5, "d": 0.5, "h": 0.9, "rot": 0, "label": ""},
                    {"type": "chair", "x": 3.5, "z": 3.0, "w": 0.5, "d": 0.5, "h": 0.9, "rot": 0, "label": ""}],
                "devices": {"ap": {"x": 0.3, "y": 2.0, "z": 3.0, "yaw": 0}, "boards": []}}
        geom = {"W": 6.0, "D": 4.0, "ap": (0.3, 2.0, 3.0), "boards": [(0.3, 0.8, 0.3), (0.8, 0.8, 0.3)]}
        self.assertEqual(central_map.placement(geom, room, 0.124)["error"], "not enough input")
        room["candidates"] = [{"x": 5.7, "y": 0.9, "z": 3.0, "yaw": 0, "label": "behind the chairs"},
                              {"x": 0.3, "y": 0.8, "z": 0.3, "yaw": 0, "label": "corner"}]
        r = central_map.placement(geom, room, 0.124)
        self.assertEqual(r["targets"]["seats"], 2)
        self.assertEqual(r["best"]["wide"]["label"], "behind the chairs")
        self.assertEqual(r["current"]["wide"]["seats"]["covered"], 0.0)
        top = [c for c in r["candidates"] if c["label"] == "behind the chairs"][0]
        self.assertEqual(top["wide"]["seats"]["covered"], 1.0)
        self.assertFalse(r["ranking_flips"])                      # same spot first under both widths

    def test_fast_rise_slow_fall(self):
        h = central_map.MotionHistory(1)
        for s in range(100, 120):
            h.add(0, s, 1.0)                   # quiet
        h.add(0, 120, 32.0)                    # one strong second (thr 8 -> activation 1)
        for s in range(121, 126):
            h.add(0, s, 1.0)
        self.assertAlmostEqual(central_map.smoothed(h, 120, [8])[0], 1.0)        # shows in the same second
        u = [central_map.smoothed(h, s, [8])[0] for s in range(120, 126)]
        self.assertTrue(all(a > b for a, b in zip(u, u[1:])))                   # falls steadily, no jump
        self.assertAlmostEqual(u[3], 2 ** (-3 / central_map.HALF_S), places=3)
        self.assertEqual(central_map.smoothed(h, 119, [8])[0], 0.0)

    def test_history_smoothing_hysteresis_states_and_disk(self):
        rec = os.path.join(self.tmp, "central")
        h = central_map.MotionHistory(2, rec)
        g = self._geom()
        for s in range(1000, 1010):                    # board 1 moving 1000-1009
            h.add(0, s + 0.2, 40.0, True)
            h.add(1, s + 0.2, 0.5, False)
        for s in range(1010, 1030):                    # then quiet; board 1 still "present"
            h.add(0, s + 0.2, 1.0, s < 1015)
            h.add(1, s + 0.2, 0.5, False)
        c = central_map.stable_cloud(h, g, 1009, [8, 8])
        self.assertEqual(c["states"], ["moving", "empty"])
        self.assertIsNotNone(c["peak"])
        # one quiet second does not drop it at once (smoothing)
        self.assertGreater(central_map.stable_cloud(h, g, 1010, [8, 8])["A"], 0.35)
        later = central_map.stable_cloud(h, g, 1013, [8, 8])
        self.assertEqual(later["states"][0], "still")
        gone = central_map.stable_cloud(h, g, 1025, [8, 8])
        self.assertEqual((gone["peak"], gone["states"][0]), (None, "empty"))
        # a board with no lines at all -> None, not "empty"
        self.assertEqual(central_map.stable_cloud(h, g, 2000, [8, 8])["states"], [None, None])
        # per-minute timeline and the day file, reloaded after a "restart"
        tl = h.timeline(960, 1080, 60)
        self.assertEqual([r[1][0] for r in tl], [40.0, 1.0])
        self.assertEqual(h.flush(1030, ["b1", "b2"]), 28)   # seconds 1000-1027
        h2 = central_map.MotionHistory(2, rec)
        self.assertEqual(h2.load(1030), 28)
        self.assertEqual(h2.at(1005)[0], 40.0)
        self.assertEqual(central_map.stable_cloud(h2, g, 1013, [8, 8])["states"][0], "still")


class TestSignalField(TmpDirCase):
    """D-193: the signal field (central_map.link_sensitivity / field_static /
    field_live, range_dashboard /api/field). A model; these check its
    geometry, its guards and its four answers, not an accuracy."""
    LAM = 299.792458 / 2412.0
    G = {"W": 6.0, "D": 4.8, "ap": (3.0, 2.4, 1.0), "boards": [(0.6, 0.8, 3.0), (5.4, 0.8, 3.0)]}

    def test_sensitivity_is_symmetric_bounded_and_falls_with_distance(self):
        q = central_map.link_sensitivity
        a, b = self.G["ap"], self.G["boards"][0]
        for p in ((1.8, 1.0, 2.0), (5.8, 1.0, 0.2), (0.0, 0.0, 4.8), a, b):
            v = q(a, b, p, self.LAM)
            self.assertTrue(0.0 <= v <= 1.0, (p, v))
            self.assertAlmostEqual(v, q(b, a, p, self.LAM))     # transmitter and receiver swap
        mid = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2, (a[2] + b[2]) / 2)
        self.assertGreater(q(a, b, mid, self.LAM), 0.99)        # on the direct path
        self.assertLess(q(a, b, (5.8, 1.0, 0.2), self.LAM), 0.2)   # far corner
        near, far = q(a, b, (0.6, 0.8, 3.8), self.LAM), q(a, b, (0.6, 0.8, 4.6), self.LAM)
        self.assertGreater(near, far)                            # beside the board > further out
        # guards: AP on the board, zero wavelength, zero noticed ratio -> 0, never NaN
        self.assertEqual(q(a, a, mid, self.LAM), 0.0)
        self.assertEqual(q(a, b, mid, 0.0), 0.0)
        self.assertEqual(q(a, b, mid, self.LAM, r0=0.0), 0.0)

    def test_static_field_shapes_and_missing_positions(self):
        st = central_map.field_static(self.G, self.LAM)
        n = st["nx"] * st["nz"]
        self.assertEqual((st["nx"], st["nz"]), (24, 19))
        for L in st["links"]:
            self.assertEqual((len(L["vol"]), len(L["col"])), (n * len(st["ys"]), n))
            self.assertTrue(all(0 <= v <= 100 for v in L["vol"]))
        json.dumps(st, allow_nan=False)
        g = dict(self.G, boards=[self.G["boards"][0], None])
        self.assertIsNone(central_map.field_static(g, self.LAM)["links"][1])
        self.assertEqual(central_map.field_static(dict(self.G, ap=None), self.LAM)["links"], [None, None])
        g = dict(self.G, boards=[self.G["ap"], self.G["boards"][1]])   # AP and board at one spot
        self.assertIsNone(central_map.field_static(g, self.LAM)["links"][0])
        self.assertNotEqual(st["key"], central_map.field_static(g, self.LAM)["key"])

    def test_four_answers(self):
        st = central_map.field_static(self.G, self.LAM)
        L = central_map.field_live
        self.assertEqual(L(st, [None, None])["mode"], "no live data")
        self.assertEqual(L(st, [0.1, 0.2])["mode"], "no movement")
        one = L(st, [0.9, 0.05])
        self.assertEqual((one["mode"], one["busy"]), ("one link", [0]))
        self.assertLess(one["peak"][0], self.G["ap"][0])          # board 1's side
        k = max(range(len(one["post"])), key=one["post"].__getitem__)
        self.assertGreater(st["links"][0]["col"][k], 0.9)         # link 1 sees it ...
        self.assertLess(st["links"][1]["col"][k], 0.5)            # ... link 2 hardly
        two = L(st, [0.05, 0.9])
        self.assertGreater(two["peak"][0], self.G["ap"][0])       # board 2's side
        both = L(st, [0.9, 0.9])
        self.assertEqual((both["mode"], both["busy"]), ("several links", [0, 1]))
        self.assertLess(abs(both["peak"][0] - self.G["ap"][0]), 1.0)   # where the links meet
        for r in (one, two, both):
            self.assertTrue(0 < r["area_share"] <= 1 and r["area_m2"] > 0)
            json.dumps(r, allow_nan=False)
        # a board without live data is left out, not read as quiet
        self.assertEqual(L(st, [0.9, None])["mode"], "one link")
        self.assertEqual(L(central_map.field_static(dict(self.G, ap=None), self.LAM), [0.9, 0.9])["mode"],
                         "no live data")

    def test_dashboard_endpoint(self):
        labs = FakeLabs()
        d = range_dashboard.Dashboard([("board 1", "http://b1"), ("board 2", "http://b2")],
                                      os.path.join(self.tmp, "cfg.json"), {}, fetch=labs)
        self.assertEqual(d.field(now=1000.0)["mode"], "no live data")   # nothing placed, no data
        d.set_room({"items": [], "size": {"W": 6.0, "D": 4.8, "H": 2.8},
                    "devices": {"ap": {"x": 3.0, "y": 2.4, "z": 1.0, "yaw": 0},
                                "boards": [{"x": 0.6, "y": 0.8, "z": 3.0, "yaw": 0},
                                           {"x": 5.4, "y": 0.8, "z": 3.0, "yaw": 0}]}})
        for s in range(995, 1001):
            d.mhist.add(0, s + 0.5, 40.0)
            d.mhist.add(1, s + 0.5, 1.0)
        f = d.field(t=1000, thrs=[8.0, 8.0], now=1000.5)
        self.assertEqual((f["mode"], f["busy"], f["live"], f["from_room"]), ("one link", [0], True, True))
        self.assertIn("static", f)
        self.assertNotIn("static", d.field(t=1000, thrs=[8.0, 8.0], with_static=False, now=1000.5))
        self.assertEqual(d.field(t=1000, thrs=[8.0, 8.0], now=1000.5)["key"], f["key"])
        json.dumps(f, allow_nan=False)
        self.assertEqual(d.field(t=1100, thrs=[8.0, 8.0], now=1100.0)["mode"], "no live data")   # stale
