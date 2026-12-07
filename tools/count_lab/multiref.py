#!/usr/bin/env python3
"""
multiref.py - a second, laptop-side detector after the structure of
Espressif's esp-radar (2026-12-07, DECISIONS D-189), fed with every AP frame
lab_server.py receives, so it never touches the boards.

WHAT IS TAKEN FROM ESPRESSIF (read in step09_espressif_sensing/managed_components/
espressif__esp-radar/src/esp_radar.c, v0.3.x, 2026-12-07)
    - two numbers per window: "jitter" (how fast the signal changes: movement)
      and "wander" (how far the signal is from the empty room: someone there);
    - the empty room is kept as up to 10 reference vectors (CSI_WANDER_NUM 10);
      wander = the SMALLEST distance to any of them (csi_detection_compute_wander);
      a training window becomes a new reference only when it differs from the
      existing ones (csi_training_collect_sample, CSI_WANDER_THRESHOLD);
    - "move" = jitter above its level in at least 2 of the last 5 windows
      (console_test predict_buff_size 5, predict_outliers_number 2).
WHAT IS NOT (Espressif's esp_radar_motion_dec is a prebuilt library without
source): the per-window vector here is the mean amplitude profile of the
window, standardised over the subcarriers; distances are 1 - Pearson
correlation; jitter = 1 - median correlation of consecutive frames in the
window; the thresholds are learned from the quiet windows (99.5th percentile
x THR_MARGIN), not Espressif's.

LEARNING WITHOUT LABELS (the user asked for a system that learns by itself)
    A window may teach the empty room by itself only when auto_learn's quiet
    hours for this board rest on MIN_NIGHTS nights, and (a) for the last QUIET_S
    seconds the board's motion stayed below auto_learn's sensitivity for it
    (or, without one, the firmware said "not present"), (b) its jitter is low, and (c) the
    hour is one of auto_learn's quiet hours for this board (if known); or
    during a "train now" period (after LEAVE_S seconds to leave the room). Multiple
    references let the empty room have several states (door, AC, the slow
    drift that left board 2's single baseline out of fit) without a
    recalibration. It cannot learn a person sitting still, and a still person
    in a "quiet" hour would be learned as empty: that is the risk of every
    unsupervised rule here. Not validated; not an accuracy.

Plain numpy, host-tested (test_count_lab.py, class TestMultiRef).
"""
from __future__ import annotations

import collections
import json
import os
import time

import numpy as np

WIN_S = 1.0              # one decision window
MIN_FRAMES = 10          # fewer frames in a window: no decision
MAX_REFS = 10            # Espressif CSI_WANDER_NUM
QUIET_S = 1800           # motion below the learned sensitivity this long (30 min) before a window may teach
MIN_NIGHTS = 3           # auto-teach only once auto_learn's quiet hours rest on 3 nights
LEAVE_S = 15             # "train now": time to leave the room before training starts
REF_MAX_AGE_S = 14 * 86400   # a reference not matched for 14 days is dropped
CHURN_N, CHURN_S = 3, 3600   # more than 3 new references within an hour while learning by itself:
CHURN_BLOCK_S = 86400        #   the room was not empty -> undo that hour's references, pause 24 h
# (a replay of board 2's 2026-11-27..30 recording without the 3-night gate filled all 10
#  references within one occupied Monday-afternoon hour: D-189)
NEW_REF_FACTOR = 3.0     # new reference: wander > 3 x the median quiet wander (after MIN_STATS quiet windows)
THR_MARGIN = 1.5         # thresholds = 1.5 x the 99.5th percentile of quiet windows
STATS_N = 6 * 3600       # quiet windows kept for the thresholds (6 h of quiet)
MIN_STATS = 30           # quiet windows needed before thresholds exist (a 60 s "train now" gives ~60)
MOVE_K, MOVE_N = 2, 5    # move: 2 of the last 5 windows
SOMEONE_N = 5            # someone: mean wander of the last 5 windows


def _std_rows(X):
    X = X - X.mean(axis=-1, keepdims=True)
    n = np.sqrt((X * X).sum(axis=-1, keepdims=True))
    return X / np.where(n > 1e-9, n, 1.0)


class MultiRef:
    def __init__(self, path=None, learned_hours=None):
        self.path = path
        self.learned_hours = learned_hours      # (start_h, end_h); None = no automatic teaching
        self.motion_thr = None                  # auto_learn's sensitivity (sigma) or None = use "present"
        self.reset()
        if path and os.path.isfile(path):
            try:
                self._load()
            except (OSError, ValueError, KeyError):
                self.reset()

    # ------------------------------------------------------------ state
    def reset(self):
        self.length = None                       # frame length (csi_len) the refs belong to
        self.len_count = collections.Counter()
        self.mask = None                         # subcarriers used (mean amplitude > 1)
        self.refs = []                           # [{"v": unit vector, "t": added, "used": last match}]
        self.q_w = collections.deque(maxlen=STATS_N)
        self.q_j = collections.deque(maxlen=STATS_N)
        self.win = []                            # (t, amp) of the open window
        self.win_t0 = None
        self.last_present_t = None               # last time the firmware said present (None = never seen)
        self.seen_js_t = None
        self.hist = collections.deque(maxlen=max(MOVE_N, SOMEONE_N))
        self.train_until = 0.0
        self.train_from = 0.0
        self.auto_adds = collections.deque()     # times of self-taught references
        self.blocked_until = 0.0
        self.churn_events = 0
        self.out = {}
        self.n_windows = 0
        self.saved_t = 0.0
        self.was_training = False
        self.cand = None

    def _thr(self, q):
        if len(q) < MIN_STATS:
            return None
        return float(THR_MARGIN * np.percentile(np.fromiter(q, float), 99.5))

    # ------------------------------------------------------------ inputs
    def firmware(self, t, present, motion=None):
        """A detect line from the board (present 0/1, motion peak in sigma).
        When auto_learn has a sensitivity for this board (motion_thr), the
        room counts as busy when the motion reaches it, NOT when the board
        says present: a board whose calibration no longer fits says present
        all the time (board 2, 2026-12-07) and would never learn."""
        if self.seen_js_t is None:
            self.seen_js_t = t
        busy = (motion is not None and motion >= self.motion_thr) if self.motion_thr else bool(present)
        if busy:
            self.last_present_t = t

    def train(self, seconds, now=None):
        """The user says the room is empty for the next `seconds`."""
        now = time.time() if now is None else now
        self.train_from = now + LEAVE_S
        self.train_until = self.train_from + max(0.0, min(600.0, float(seconds)))

    def frame(self, t, csi_len, amp):
        """One AP frame (host time, frame length, amplitude per subcarrier).
        Only the main frame length is used: it is chosen once 200 frames
        have arrived (the most common one); the AP also sends other frame
        types (212 B, about 15 % on 2026-11-20) that must never be mixed in."""
        if self.length is None:
            self.len_count[csi_len] += 1
            if sum(self.len_count.values()) < 200:
                return
            self.length = self.len_count.most_common(1)[0][0]
            self.win, self.win_t0 = [], None
        if csi_len != self.length:
            return                               # another frame type; refs stay with the main one
        if self.win_t0 is None:
            self.win_t0 = t
        if t - self.win_t0 >= WIN_S:
            self._close(t)
            self.win_t0 = t
        self.win.append(np.asarray(amp, dtype=np.float64))

    # ------------------------------------------------------------ window
    def _quiet_hour(self, t):
        if not self.learned_hours:
            return False                         # no trusted quiet hours: only "train now" teaches
        a, b = self.learned_hours
        h = time.localtime(t).tm_hour
        return (a <= h < b) if a < b else (h >= a or h < b)

    def _close(self, t):
        W, self.win = self.win, []
        if len(W) < MIN_FRAMES:
            return
        A = np.stack(W)
        if self.mask is None or len(self.mask) != A.shape[1]:
            self.mask = A.mean(axis=0) > 1.0
        A = A[:, self.mask]
        if A.shape[1] < 8:
            return
        self.n_windows += 1
        F = _std_rows(A)
        jitter = float(1.0 - np.median((F[1:] * F[:-1]).sum(axis=1)))
        prof = _std_rows(A.mean(axis=0))
        wander = (float(min(1.0 - float(prof @ r["v"]) for r in self.refs)) if self.refs else None)
        if self.refs:
            k = int(np.argmin([1.0 - float(prof @ r["v"]) for r in self.refs]))
            self.refs[k]["used"] = t

        thr_w, thr_j = self._thr(self.q_w), self._thr(self.q_j)
        fw_quiet = (self.seen_js_t is not None and t - self.seen_js_t >= QUIET_S and
                    (self.last_present_t is None or t - self.last_present_t >= QUIET_S))
        jit_ok = thr_j is None or jitter <= thr_j
        t0 = self.win_t0 if self.win_t0 is not None else t      # the whole window must lie in the period
        training = self.train_from <= t0 and t <= self.train_until + 0.5
        leaving = t0 < self.train_from
        auto_ok = t >= self.blocked_until
        teach = training or (auto_ok and not leaving and fw_quiet and jit_ok and self._quiet_hour(t))
        self.refs = [r for r in self.refs if t - r["used"] <= REF_MAX_AGE_S]
        added = False
        if teach:
            med_w = float(np.median(np.fromiter(self.q_w, float))) if len(self.q_w) >= MIN_STATS else None
            new_lvl = NEW_REF_FACTOR * max(med_w or 0.0, 1e-6)
            if not self.refs or (med_w is not None and wander > new_lvl):
                # a new empty state must hold for 2 windows in a row (a window that
                # straddles a change is a mixture and must not become a reference)
                if not self.refs or (self.cand is not None and 1.0 - float(prof @ self.cand) <= new_lvl):
                    self._add_ref(prof, t)
                    added = True
                    wander = 0.0
                    self.cand = None
                    if not training:
                        self.auto_adds.append(t)
                        while self.auto_adds and t - self.auto_adds[0] > CHURN_S:
                            self.auto_adds.popleft()
                        if len(self.auto_adds) > CHURN_N:          # not an empty room: undo, pause
                            self.refs = [r for r in self.refs if r["t"] < t - CHURN_S]
                            self.auto_adds.clear()
                            self.blocked_until = t + CHURN_BLOCK_S
                            self.churn_events += 1
                else:
                    self.cand = prof
            else:
                self.cand = None
            self.q_j.append(jitter)
            # the wander level is learned only from windows that matched a known
            # empty state: a candidate or a just-added reference is a change of
            # state, not background noise (it would raise the level and blind it)
            if wander is not None and not added and self.cand is None:
                self.q_w.append(wander)
            if added or len(self.q_w) == MIN_STATS or (self.path and t - self.saved_t > 600):
                try:
                    self.save()
                    self.saved_t = t
                except OSError:
                    pass
        if self.was_training and not training and self.path:      # a "train now" just ended: keep it
            try:
                self.save()
                self.saved_t = t
            except OSError:
                pass
        self.was_training = training
        self.hist.append((jitter, wander))
        js = [j for j, _ in list(self.hist)[-MOVE_N:]]
        ws = [w for _, w in list(self.hist)[-SOMEONE_N:] if w is not None]
        move = thr_j is not None and sum(1 for j in js if j > thr_j) >= MOVE_K
        someone = None
        if thr_w is not None and ws:
            someone = bool(move or float(np.mean(ws)) > thr_w)
        self.out = {"t": round(t, 2), "jitter": round(jitter, 6),
                    "wander": None if wander is None else round(wander, 6),
                    "thr_j": None if thr_j is None else round(thr_j, 6),
                    "thr_w": None if thr_w is None else round(thr_w, 6),
                    "move": bool(move), "someone": someone, "refs": len(self.refs),
                    "learning": bool(teach), "training": bool(training),
                    "train_left": max(0, round(self.train_until - t)) if training else 0,
                    "leave_left": max(0, round(self.train_from - t)) if leaving else 0,
                    "auto": bool(self.learned_hours),
                    "paused_h": round((self.blocked_until - t) / 3600, 1) if t < self.blocked_until else 0,
                    "churn_events": self.churn_events,
                    "quiet_windows": len(self.q_w), "len": self.length}

    def _add_ref(self, v, t):
        if len(self.refs) >= MAX_REFS:            # replace the one matched least recently
            k = min(range(len(self.refs)), key=lambda i: self.refs[i]["used"])
            self.refs.pop(k)
        self.refs.append({"v": v, "t": t, "used": t})

    # ------------------------------------------------------------ disk
    def save(self):
        if not self.path:
            return
        d = {"version": 1, "len": self.length, "mask": [bool(x) for x in self.mask] if self.mask is not None else None,
             "refs": [{"v": [round(float(x), 6) for x in r["v"]], "t": r["t"], "used": r["used"]} for r in self.refs],
             "q_w": [round(x, 6) for x in list(self.q_w)[-3600:]], "q_j": [round(x, 6) for x in list(self.q_j)[-3600:]]}
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f)
        os.replace(tmp, self.path)

    def _load(self):
        with open(self.path, encoding="utf-8") as f:
            d = json.load(f)
        self.length = d["len"]
        self.mask = np.array(d["mask"], dtype=bool) if d.get("mask") is not None else None
        self.refs = [{"v": np.array(r["v"], dtype=np.float64), "t": r["t"], "used": r["used"]} for r in d["refs"]]
        self.q_w.extend(d.get("q_w") or [])
        self.q_j.extend(d.get("q_j") or [])

    def status(self):
        return dict(self.out) if self.out else {"refs": len(self.refs), "someone": None, "move": False,
                                                 "quiet_windows": len(self.q_w), "len": self.length}
