"""Guided walk test (count_lab, host only).

The user walks and stands still in short interleaved blocks at each board while
other people in the room carry on. Scoring compares the user's walk blocks with
the NEIGHBOURING still blocks at the same spot, so background motion that hits
both is cancelled as far as possible. One run in a busy room is a contrast
measurement, not an accuracy.

Time base: the per-second motion store of range_dashboard (central_map.
MotionHistory: the max motion score per board per second, from detect lines
about 1 s apart). So nothing here resolves under about 1-2 s.
"""
import math

GUARD_S = 3          # seconds skipped at the start of every block (moving into position, delay)
WALK_S = 15
STILL_S = 15
MOVE_S = 12          # walking from one spot to the next: not scored
SIT_S = 30
REPEATS = 3


def schedule(n_boards=2, t0=0.0, repeats=REPEATS):
    """The block list, fixed by the server at start. Spots are named by the
    LED identify pattern (1 flash, 2 flashes), not by b1/b2, because the user
    may not know which is which."""
    out, t = [], float(t0)

    def add(kind, dur, spot, text):
        nonlocal t
        out.append({"kind": kind, "spot": spot, "t0": round(t, 3), "t1": round(t + dur, 3), "text": text})
        t += dur
    add("sit", SIT_S, None, "Sit still at your desk")
    for b in range(n_boards):
        flashes = "%d flash%s" % (b + 1, "" if b == 0 else "es")
        add("move", MOVE_S, b, "Go to the board that flashes %s (identify). Stand about 1 m from it. Do not touch it" % flashes)
        for r in range(repeats):
            add("still", STILL_S, b, "Stand still near this board (%d of %d)" % (r + 1, repeats))
            add("walk", WALK_S, b, "Walk slowly back and forth near this board (%d of %d)" % (r + 1, repeats))
        add("still", STILL_S, b, "Stand still near this board (last)")
    add("move", MOVE_S, None, "Go back to your desk")
    add("sit", SIT_S, None, "Sit still at your desk")
    return out


def _values(rows, i, t0, t1):
    """Per-second motion of board i in [t0 + GUARD_S, t1); rows = {second: [v per board]}."""
    vals, miss = [], 0
    for s in range(int(math.ceil(t0 + GUARD_S)), int(t1)):
        row = rows.get(s)
        v = row[i] if row and i < len(row) else None
        if v is None:
            miss += 1
        else:
            vals.append(float(v))
    return vals, miss


def _pct(v, q):
    if not v:
        return None
    s = sorted(v)
    k = (len(s) - 1) * q / 100.0
    lo, hi = int(math.floor(k)), int(math.ceil(k))
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def _p_greater(a, b):
    """P(a random second of a > a random second of b), ties count half (AUC)."""
    if not a or not b:
        return None
    n = 0.0
    for x in a:
        for y in b:
            n += 1.0 if x > y else (0.5 if x == y else 0.0)
    return n / (len(a) * len(b))


def score(blocks, rows, n_boards):
    """blocks = schedule(); rows = {int second: [motion per board or None]}.
    Per board: for the walk/still blocks AT that board, the per-block median /
    p90, pairs where the walk block's median exceeds both neighbouring still
    blocks' p90, P(walk second > still second), a suggested motion level, the
    reaction time (first walk second above the level, from the block start) and
    the release time (first still second back under it). Also, for each board,
    the same contrast while the user stood at the OTHER board (does it react
    to a person at the other spot?)."""
    res = {"boards": [], "guard_s": GUARD_S, "resolution_s": 1}
    for i in range(n_boards):
        out = {"board": i, "at_own_spot": None, "at_other_spot": [], "missing_s": 0}
        for spot in range(n_boards):
            bl = [b for b in blocks if b["spot"] == spot and b["kind"] in ("walk", "still")]
            per, walk_all, still_all, miss = [], [], [], 0
            for b in bl:
                v, m = _values(rows, i, b["t0"], b["t1"])
                miss += m
                per.append({"kind": b["kind"], "t0": b["t0"], "n": len(v),
                            "median": None if not v else round(_pct(v, 50), 2),
                            "p90": None if not v else round(_pct(v, 90), 2)})
                (walk_all if b["kind"] == "walk" else still_all).extend(v)
            pairs = clear = 0
            for k, p in enumerate(per):
                if p["kind"] != "walk" or p["median"] is None:
                    continue
                nb = [per[j] for j in (k - 1, k + 1) if 0 <= j < len(per) and per[j]["kind"] == "still" and per[j]["p90"] is not None]
                if not nb:
                    continue
                pairs += 1
                if all(p["median"] > q["p90"] for q in nb):
                    clear += 1
            auc = _p_greater(walk_all, still_all)
            level = None
            if walk_all and still_all:
                hi_still, lo_walk = _pct(still_all, 90), _pct(walk_all, 50)
                if lo_walk > hi_still:
                    level = round((hi_still + lo_walk) / 2.0, 1)
            react, release = [], []
            if level is not None:
                for k, b in enumerate(bl):
                    nxt = bl[k + 1] if k + 1 < len(bl) else None
                    if b["kind"] == "walk":
                        react.append(_first(rows, i, b["t0"], b["t1"], lambda v: v >= level))
                        if nxt and nxt["kind"] == "still":
                            release.append(_first(rows, i, nxt["t0"], nxt["t1"], lambda v: v < level))
            verdict = ("not enough data" if auc is None or len(walk_all) < 10 or len(still_all) < 10 else
                       "clear" if auc >= 0.9 and clear == pairs and pairs > 0 else
                       "partly" if auc >= 0.7 else "not distinguishable")
            d = {"spot": spot, "blocks": per, "pairs": pairs, "pairs_clear": clear,
                 "p_walk_above_still": None if auc is None else round(auc, 3),
                 "walk_median": None if not walk_all else round(_pct(walk_all, 50), 2),
                 "still_median": None if not still_all else round(_pct(still_all, 50), 2),
                 "still_p90": None if not still_all else round(_pct(still_all, 90), 2),
                 "suggested_level": level,
                 "react_s": react, "release_s": release, "verdict": verdict}
            out["missing_s"] += miss
            if spot == i:
                out["at_own_spot"] = d
            else:
                out["at_other_spot"].append(d)
        sits = []
        for b in blocks:
            if b["kind"] == "sit":
                v, m = _values(rows, i, b["t0"], b["t1"])
                sits.extend(v)
                out["missing_s"] += m
        out["sit_median"] = None if not sits else round(_pct(sits, 50), 2)
        out["sit_p90"] = None if not sits else round(_pct(sits, 90), 2)
        res["boards"].append(out)
    res["note"] = ("one run in a room where others may move: a contrast between your walking and your standing "
                   "still at the same spot, not an accuracy. The suggested level is fitted on this same run. "
                   "Times have about 1 s resolution (one value per second).")
    return res


def _first(rows, i, t0, t1, cond):
    """Seconds from t0 to the first second in [t0, t1) whose value meets cond (no guard), or None."""
    for s in range(int(math.ceil(t0)), int(t1)):
        row = rows.get(s)
        v = row[i] if row and i < len(row) else None
        if v is not None and cond(v):
            return s - int(math.ceil(t0))
    return None
