/*
 * test_reanchor.c - host test of main/reanchor.c (Step 11, D-184).
 *
 * SYNTHETIC data only: Gaussian motion_sd lines at 2 Hz with a known level
 * and spread, nights that fit, nights 2.3 sigma off, a person-like burst,
 * gaps, an nsub change, no clock; since the review of 2026-12-07 also
 * deterministic +/-d lines (exact even-count medians, the r_med gate, run
 * contiguity, the stale bounds, small clock steps back, reboots inside the
 * window) and ranch_round2 against printf. Reference percentiles were computed with
 * numpy 2026-12-07 (np.percentile, default linear method, on the float32
 * values promoted to float64) and are hard-coded here.
 *
 * It shows the C module does what reanchor.h says. It says nothing about a
 * real room. The comparison with the offline study on real logs is a
 * separate script outside the repo (TESTING §5.2 row 2026-12-07).
 *
 * Build and run: bash step11_count_extender/test/run_tests.sh
 */
#include <math.h>
#include <stdint.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "reanchor.h"

static int g_checks, g_fail;

#define CHECK(cond, ...)                                                  \
    do {                                                                  \
        g_checks++;                                                       \
        if (!(cond)) {                                                    \
            g_fail++;                                                     \
            printf("  FAIL %s:%d: %s -- ", __FILE__, __LINE__, #cond);   \
            printf(__VA_ARGS__);                                          \
            printf("\n");                                                 \
        }                                                                 \
    } while (0)
#define NEAR(a, b, tol, what)                                             \
    CHECK(fabs((double)(a) - (double)(b)) <= (double)(tol),               \
          "%s: got %.6g, want %.6g +/- %.3g", (what), (double)(a),        \
          (double)(b), (double)(tol))

/* 2026-12-03 00:00 local time at UTC+05:30 */
#define MIDNIGHT 1796236200LL
#define H(x)     ((int64_t)((x) * 3600.0))
#define NSUB     241

static uint32_t g_rng = 0x2468ace1u;
static float uni(void)
{
    g_rng ^= g_rng << 13; g_rng ^= g_rng >> 17; g_rng ^= g_rng << 5;
    return ((g_rng >> 8) + 0.5f) / 16777216.0f;
}
static float gauss(void)
{
    float u1 = uni(), u2 = uni();
    return sqrtf(-2.0f * logf(u1)) * cosf(6.2831853f * u2);
}

static ranch_t R;
static ranch_ev_t EV[512];
static int n_ev;

static void setup(int32_t off_min, uint32_t period)
{
    ranch_cfg_t c = { .utc_offset_min = off_min, .period_ms = period, .s_ref = 0.905f };
    ranch_init(&R, &c);
    n_ev = 0;
    g_rng = 0x2468ace1u;
}

static void drain(void)
{
    ranch_ev_t e;
    while (ranch_poll(&R, &e)) {
        if (n_ev < 512) EV[n_ev++] = e;
    }
}

/* 2 Hz lines from t0 (incl.) to t1 (excl.), unix seconds; level + sigma * N(0,1) */
static void feed(int64_t t0, int64_t t1, float level, float sigma, uint16_t nsub)
{
    for (int64_t h = t0 * 2; h < t1 * 2; h++) {
        ranch_feed(&R, h / 2, level + sigma * gauss(), nsub);
        drain();
    }
}

static int count_kind(int kind)
{
    int n = 0;
    for (int i = 0; i < n_ev; i++) n += EV[i].kind == kind;
    return n;
}

static const ranch_ev_t *first_kind(int kind)
{
    for (int i = 0; i < n_ev; i++) if (EV[i].kind == kind) return &EV[i];
    return NULL;
}

static const ranch_ev_t *block_ending(int64_t end)
{
    for (int i = 0; i < n_ev; i++) if (EV[i].kind == RANCH_EV_BLOCK && EV[i].block_end == end) return &EV[i];
    return NULL;
}

static void test_percentiles(void)
{
    /* numpy 2026-12-07: np.percentile(np.float32(v).astype(float), q) */
    float a[] = { 0.3f, -1.2f, 2.5f, 0.05f, 7.0f, -0.4f, 1.1f, 0.9f };
    float b[] = { 0.02f, 0.5f, 0.25f, 0.75f, 1.0f, 0.33f, 0.125f };
    float c[30];
    for (int i = 0; i < 30; i++) c[i] = (float)(i * 0.1 + 0.02);
    float t[30];
    memcpy(t, a, sizeof(a)); NEAR(ranch_percentile(t, 8, 10.0f), -0.6400000184774398, 1e-5, "A p10");
    memcpy(t, a, sizeof(a)); NEAR(ranch_percentile(t, 8, 50.0f),  0.5999999940395355, 1e-5, "A p50");
    memcpy(t, a, sizeof(a)); NEAR(ranch_percentile(t, 8, 90.0f),  3.849999999999999, 1e-5, "A p90");
    memcpy(t, b, sizeof(b)); NEAR(ranch_percentile(t, 7, 10.0f),  0.08299999982118608, 1e-6, "B p10");
    memcpy(t, b, sizeof(b)); NEAR(ranch_percentile(t, 7, 50.0f),  0.33000001311302185, 1e-6, "B p50");
    memcpy(t, b, sizeof(b)); NEAR(ranch_percentile(t, 7, 90.0f),  0.8500000000000001, 1e-6, "B p90");
    memcpy(t, c, sizeof(c)); NEAR(ranch_percentile(t, 30, 10.0f), 0.3099999934434891, 1e-5, "C p10");
    memcpy(t, c, sizeof(c)); NEAR(ranch_percentile(t, 30, 50.0f), 1.4699999690055847, 1e-5, "C p50");
    memcpy(t, c, sizeof(c)); NEAR(ranch_percentile(t, 30, 90.0f), 2.629999899864197, 1e-5, "C p90");
    float one = 4.25f;
    NEAR(ranch_percentile(&one, 1, 90.0f), 4.25, 0, "single value");
}

static void test_time_helpers(void)
{
    setup(330, 500);
    CHECK(ranch_local_hour(&R, MIDNIGHT) == 0, "hour at midnight");
    CHECK(ranch_local_hour(&R, MIDNIGHT - 1) == 23, "hour before midnight");
    CHECK(ranch_local_day(&R, MIDNIGHT) == ranch_local_day(&R, MIDNIGHT - 1) + 1, "day changes at local midnight");
    CHECK(ranch_local_hour(&R, MIDNIGHT + H(6) + 3599) == 6, "06:59:59 is hour 6");
    CHECK(R.need == 80, "need at 500 ms: %u", R.need);
    setup(330, 1000);  CHECK(R.need == 40, "need at 1000 ms: %u", R.need);
    setup(330, 375);   CHECK(R.need == 107, "need at 375 ms: %u", R.need);
    setup(330, 60000); CHECK(R.need == 1, "need at 60 s: %u", R.need);
    setup(-300, 500);
    CHECK(ranch_local_hour(&R, 0) == 19, "UTC-5 at the epoch: 19 h, got %d", ranch_local_hour(&R, 0));
    CHECK(ranch_local_day(&R, 0) == -1, "UTC-5 at the epoch: day -1");
}

static void test_fitting_night(void)
{
    setup(330, 500);
    feed(MIDNIGHT - H(2), MIDNIGHT + H(8), 0.0f, 0.905f, NSUB);
    CHECK(count_kind(RANCH_EV_ANCHOR) == 1, "one anchor, got %d", count_kind(RANCH_EV_ANCHOR));
    const ranch_ev_t *a = first_kind(RANCH_EV_ANCHOR);
    if (!a) return;
    CHECK(a->block_end == MIDNIGHT + H(3), "anchor at 03:00 (6 blocks from 00:00)");
    CHECK(a->n == 6, "run length %u", a->n);
    CHECK(!(a->flags & RANCH_F_STALE) && !(a->flags & RANCH_F_APPLIED), "fits: not stale");
    NEAR(a->level, 0.0, 0.3, "loc");
    NEAR(a->scale, 1.0, 0.15, "sc");
    CHECK(a->L == 0.0f && a->S == 1.0f, "identity after a fitting night");
    CHECK(R.t_anchor == MIDNIGHT + H(3), "t_anchor");
    const ranch_ev_t *b = block_ending(MIDNIGHT);         /* 23:30-00:00: outside the window */
    CHECK(b && (b->flags & RANCH_F_KEPT) && (b->flags & RANCH_F_QUIET) && !(b->flags & RANCH_F_IN_WIN),
          "23:30 block kept, quiet, outside the hours");
    CHECK(b && b->n == 30, "30 valid minutes");
    /* 20 blocks: 22:00 .. 07:30 ended (the 07:30-08:00 one is still open) */
    CHECK(count_kind(RANCH_EV_BLOCK) == 19, "blocks %d", count_kind(RANCH_EV_BLOCK));
    float z = ranch_z(&R, 3.0f);
    CHECK(z == 3.0f, "identity z exact: %g", (double)z);
}

static void test_offset_night_and_raw_feed(void)
{
    setup(330, 500);
    feed(MIDNIGHT, MIDNIGHT + H(8), 2.3f, 0.905f, NSUB);
    const ranch_ev_t *a = first_kind(RANCH_EV_ANCHOR);
    CHECK(a != NULL, "anchor");
    if (!a) return;
    CHECK(a->block_end == MIDNIGHT + H(3), "at 03:00");
    CHECK((a->flags & RANCH_F_STALE) && (a->flags & RANCH_F_APPLIED), "stale and applied");
    NEAR(a->L, 2.3, 0.15, "L");
    NEAR(a->S, 1.0, 0.15, "S");
    NEAR(R.L, a->L, 0, "in force");
    NEAR(ranch_z(&R, 2.3f), 0.0, 0.2, "z of the offset level");
    /* the next night, still +2.3: the module sees raw motion_sd, so it
     * anchors at +2.3 again, not at the re-anchored ~0 */
    feed(MIDNIGHT + H(8), MIDNIGHT + H(32), 2.3f, 0.905f, NSUB);
    CHECK(count_kind(RANCH_EV_ANCHOR) == 2, "second night anchors: %d", count_kind(RANCH_EV_ANCHOR));
    const ranch_ev_t *a2 = NULL;
    for (int i = 0; i < n_ev; i++) if (EV[i].kind == RANCH_EV_ANCHOR) a2 = &EV[i];
    CHECK(a2 && a2->block_end == MIDNIGHT + H(27), "second at 03:00 next day");
    CHECK(a2 && fabsf(a2->L - 2.3f) < 0.15f, "second L %g", a2 ? (double)a2->L : 0.0);
}

static void test_scale_and_clips(void)
{
    setup(330, 500);
    feed(MIDNIGHT, MIDNIGHT + H(4), 0.0f, 2.5f, NSUB);       /* sc ~ 2.8 */
    const ranch_ev_t *a = first_kind(RANCH_EV_ANCHOR);
    CHECK(a && (a->flags & RANCH_F_STALE), "wide spread is stale");
    CHECK(a && a->scale > 2.2f && a->S == 2.0f, "S clipped to 2: sc %g S %g",
          a ? (double)a->scale : 0.0, a ? (double)a->S : 0.0);
    setup(330, 500);
    feed(MIDNIGHT, MIDNIGHT + H(4), -7.0f, 0.3f, NSUB);       /* loc -7, sc ~ 0.33 */
    a = first_kind(RANCH_EV_ANCHOR);
    CHECK(a && a->L == -4.0f && a->S == 0.5f, "L clipped to -4, S to 0.5: %g %g",
          a ? (double)a->L : 0.0, a ? (double)a->S : 0.0);
    setup(330, 500);
    feed(MIDNIGHT, MIDNIGHT + H(4), 9.0f, 0.905f, NSUB);
    a = first_kind(RANCH_EV_ANCHOR);
    CHECK(a && a->L == 6.0f, "L clipped to 6");
    /* within the dead band: |loc| <= 1 and 0.75 <= sc <= 1.33 */
    setup(330, 500);
    feed(MIDNIGHT, MIDNIGHT + H(4), 0.8f, 1.1f, NSUB);
    a = first_kind(RANCH_EV_ANCHOR);
    CHECK(a && !(a->flags & RANCH_F_STALE) && a->L == 0.0f && a->S == 1.0f, "0.8 sigma off fits");
}

static void test_burst_clears_run(void)
{
    setup(330, 500);
    feed(MIDNIGHT, MIDNIGHT + H(2) + 600, 2.3f, 0.905f, NSUB);
    feed(MIDNIGHT + H(2) + 600, MIDNIGHT + H(2) + 1200, 12.0f, 4.0f, NSUB);   /* 02:10-02:20 */
    feed(MIDNIGHT + H(2) + 1200, MIDNIGHT + H(8), 2.3f, 0.905f, NSUB);
    const ranch_ev_t *b = block_ending(MIDNIGHT + H(2.5));
    CHECK(b && !(b->flags & RANCH_F_QUIET) && (b->flags & RANCH_F_KEPT), "burst block kept, not quiet");
    CHECK(count_kind(RANCH_EV_ANCHOR) == 1, "one anchor");
    const ranch_ev_t *a = first_kind(RANCH_EV_ANCHOR);
    CHECK(a && a->block_end == MIDNIGHT + H(5.5), "run restarted after the burst: anchor at 05:30, got %+.2f h",
          a ? (double)(a->block_end - MIDNIGHT) / 3600 : -99.0);
}

static void test_window_end(void)
{
    setup(330, 500);
    feed(MIDNIGHT + H(4), MIDNIGHT + H(9), 2.3f, 0.905f, NSUB);   /* blocks 04:00..06:30 = 6 */
    const ranch_ev_t *a = first_kind(RANCH_EV_ANCHOR);
    CHECK(a && a->block_end == MIDNIGHT + H(7), "last possible anchor at 07:00");
    const ranch_ev_t *b = block_ending(MIDNIGHT + H(7.5));
    CHECK(b && (b->flags & RANCH_F_QUIET) && !(b->flags & RANCH_F_IN_WIN), "07:00 block outside");
    setup(330, 500);
    feed(MIDNIGHT + H(4.5), MIDNIGHT + H(9), 2.3f, 0.905f, NSUB);  /* only 5 blocks */
    CHECK(count_kind(RANCH_EV_ANCHOR) == 0, "5 blocks never anchor");
    CHECK(R.L == 0.0f, "L untouched");
}

static void test_gap_and_short_blocks(void)
{
    setup(330, 500);
    feed(MIDNIGHT, MIDNIGHT + H(1), 2.3f, 0.905f, NSUB);
    /* nothing 01:00-01:40, then 20 minutes: the 01:30 block has 20 valid minutes */
    feed(MIDNIGHT + H(1) + 2400, MIDNIGHT + H(8), 2.3f, 0.905f, NSUB);
    CHECK(block_ending(MIDNIGHT + H(1.5)) == NULL, "empty block: no event");
    const ranch_ev_t *b = block_ending(MIDNIGHT + H(2));
    CHECK(b && b->n == 20 && !(b->flags & RANCH_F_KEPT) && !(b->flags & RANCH_F_QUIET),
          "20-minute block not kept: n %u", b ? b->n : 0);
    const ranch_ev_t *a = first_kind(RANCH_EV_ANCHOR);
    CHECK(a && a->block_end == MIDNIGHT + H(5), "anchor at 05:00 after the gap");

    /* minute validity: 79 lines no, 80 lines yes (500 ms period) */
    setup(330, 500);
    for (int m = 0; m < 30; m++) {
        int lines = m < 6 ? 79 : 80;              /* 24 valid minutes */
        for (int i = 0; i < lines; i++) {
            ranch_feed(&R, MIDNIGHT + m * 60 + (i * 60) / lines, 0.1f * (float)(i % 7), NSUB);
        }
    }
    ranch_feed(&R, MIDNIGHT + 1800, 0.0f, NSUB);   /* first line of the next block */
    drain();
    b = block_ending(MIDNIGHT + 1800);
    CHECK(b && b->n == 24 && (b->flags & RANCH_F_KEPT), "24 of 30 minutes valid: n %u", b ? b->n : 0);
    setup(330, 500);
    for (int m = 0; m < 30; m++) {
        int lines = m < 7 ? 79 : 80;              /* 23 valid minutes */
        for (int i = 0; i < lines; i++) ranch_feed(&R, MIDNIGHT + m * 60 + (i * 60) / lines, 0.0f, NSUB);
    }
    ranch_feed(&R, MIDNIGHT + 1800, 0.0f, NSUB);
    drain();
    b = block_ending(MIDNIGHT + 1800);
    CHECK(b && b->n == 23 && !(b->flags & RANCH_F_KEPT), "23 valid minutes: not kept");
}

static void test_boundaries(void)
{
    setup(330, 500);
    feed(MIDNIGHT, MIDNIGHT + 1800, 0.0f, 0.905f, NSUB);   /* last line 00:29:59.5 */
    CHECK(count_kind(RANCH_EV_BLOCK) == 0, "block still open at 00:29:59");
    ranch_feed(&R, MIDNIGHT + 1800, 0.0f, NSUB);
    drain();
    CHECK(count_kind(RANCH_EV_BLOCK) == 1 && EV[0].block_end == MIDNIGHT + 1800,
          "block closes at the first line of 00:30");
    CHECK(EV[0].n == 30, "all 30 minutes, incl. 00:29: %u", EV[0].n);
    /* MAD floor: a constant minute gives mad1 = 0.02 */
    setup(330, 500);
    feed(MIDNIGHT, MIDNIGHT + 1800, 0.5f, 0.0f, NSUB);
    ranch_feed(&R, MIDNIGHT + 1800, 0.0f, NSUB);
    drain();
    NEAR(EV[0].scale, 0.02 / 0.905, 1e-6, "floored scale");
    NEAR(EV[0].level, 0.5, 1e-6, "level");
    NEAR(EV[0].r_mad, 1.0, 1e-6, "r_mad");
    NEAR(EV[0].r_med, 0.0, 1e-6, "r_med");
    /* blocks follow the LOCAL clock: UTC+05:45 */
    setup(345, 500);
    feed(MIDNIGHT, MIDNIGHT + H(2), 0.0f, 0.905f, NSUB);
    int ok = n_ev > 0;
    for (int i = 0; i < n_ev; i++) ok &= ((EV[i].block_end + 345 * 60) % 1800) == 0;
    CHECK(ok, "UTC+05:45 blocks end at local :00 / :30");
}

static void test_no_clock_and_nan(void)
{
    setup(330, 500);
    for (int i = 0; i < 2 * 3600 * 8; i++) ranch_feed(&R, 0, 2.3f, NSUB);
    drain();
    CHECK(n_ev == 0, "no clock: no event (%d)", n_ev);
    CHECK(R.L == 0.0f && R.S == 1.0f && !R.min_open, "no clock: nothing kept");
    ranch_feed(&R, MIDNIGHT, NAN, NSUB);
    ranch_feed(&R, MIDNIGHT, INFINITY, NSUB);
    CHECK(!R.min_open, "non-finite lines ignored");
}

static void test_resets(void)
{
    setup(330, 500);
    feed(MIDNIGHT, MIDNIGHT + H(3) + 10, 2.3f, 0.905f, NSUB);
    CHECK(R.L > 2.0f, "anchored");
    int n0 = n_ev;
    ranch_feed(&R, MIDNIGHT + H(3) + 11, 2.3f, NSUB - 7);    /* new nsub */
    drain();
    CHECK(n_ev == n0 + 1 && EV[n0].kind == RANCH_EV_RESET && EV[n0].flags == RANCH_R_NSUB,
          "nsub change: one RESET event");
    CHECK(R.L == 0.0f && R.S == 1.0f && R.inv_s == 1.0f, "identity after the nsub change");
    CHECK(R.min_n == 1 && !R.blk_open && R.run_n == 0, "data cleared, the new line kept");
    /* same night: the date is used, no second anchor; next night anchors */
    feed(MIDNIGHT + H(3) + 12, MIDNIGHT + H(8), 2.3f, 0.905f, NSUB - 7);
    CHECK(count_kind(RANCH_EV_ANCHOR) == 1, "date already used (as in the replay)");
    feed(MIDNIGHT + H(8), MIDNIGHT + H(28), 2.3f, 0.905f, NSUB - 7);
    CHECK(count_kind(RANCH_EV_ANCHOR) == 2, "next night anchors");

    /* calibration */
    n0 = n_ev;
    ranch_reset(&R, MIDNIGHT + H(28) + 5);
    drain();
    CHECK(EV[n0].kind == RANCH_EV_RESET && EV[n0].flags == RANCH_R_CAL && EV[n0].L == 0.0f,
          "calibration RESET");
    CHECK(R.L == 0.0f && R.S == 1.0f && !R.min_open && !R.have_nsub, "identity, data cleared");
    CHECK(R.t_anchor == MIDNIGHT + H(27), "last anchor time kept");

    /* clock stepped back: data cleared, L/S kept */
    setup(330, 500);
    feed(MIDNIGHT, MIDNIGHT + H(3) + 10, 2.3f, 0.905f, NSUB);
    float L = R.L;
    n0 = n_ev;
    ranch_feed(&R, MIDNIGHT + H(1), 2.3f, NSUB);
    drain();
    CHECK(EV[n0].kind == RANCH_EV_RESET && EV[n0].flags == RANCH_R_CLOCK, "clock step RESET");
    CHECK(R.L == L && R.run_n == 0 && R.min_n == 1, "L kept, run cleared");
}

static void test_restore_and_queue(void)
{
    setup(330, 500);
    CHECK(!ranch_restore(&R, 7.0f, 1.0f, 5, 1, 0), "L out of range refused");
    CHECK(!ranch_restore(&R, 1.0f, 0.4f, 5, 1, 0), "S out of range refused");
    CHECK(!ranch_restore(&R, NAN, 1.0f, 5, 1, 0), "NaN refused");
    CHECK(R.L == 0.0f && R.used_day == RANCH_NO_DAY, "nothing changed");
    int32_t today = ranch_local_day(&R, MIDNIGHT + 1);
    CHECK(ranch_restore(&R, 2.0f, 1.5f, today, MIDNIGHT + H(3), MIDNIGHT + H(4)), "restore");
    drain();
    CHECK(n_ev == 1 && EV[0].kind == RANCH_EV_RESTORE && EV[0].L == 2.0f && EV[0].S == 1.5f, "RESTORE event");
    NEAR(ranch_z(&R, 5.0f), 2.0, 1e-6, "z = (5 - 2) / 1.5");
    feed(MIDNIGHT + H(4), MIDNIGHT + H(8), 0.0f, 0.905f, NSUB);
    CHECK(count_kind(RANCH_EV_ANCHOR) == 0, "restored date: no second anchor that night");
    CHECK(R.L == 2.0f, "restored L in force");

    setup(330, 500);
    for (int i = 0; i < RANCH_EVQ + 3; i++) ranch_reset(&R, i);
    CHECK(R.q_lost == 3 && R.q_n == RANCH_EVQ, "queue keeps the newest %d", RANCH_EVQ);
    ranch_ev_t e;
    CHECK(ranch_poll(&R, &e) && e.block_end == 3, "oldest kept first");
}

/* ---- added after the review of 2026-12-07 (deterministic lines) ---- */

/* 2 Hz lines alternating level + d / level - d: a minute of 120 lines has
 * median exactly (lv+d + lv-d)/2 = lv (an EVEN count: the mean of the two
 * middles) and mad1 = 1.4826 * d. */
static void feed_pm(int64_t t0, int64_t t1, float level, float d, uint16_t nsub)
{
    for (int64_t h = t0 * 2; h < t1 * 2; h++) {
        ranch_feed(&R, h / 2, (h & 1) ? level + d : level - d, nsub);
        drain();
    }
}

/* d for a wanted block scale: 1.4826 * d / 0.905 = sc */
static float d_for(float sc) { return sc * 0.905f / 1.4826f; }

static void test_even_medians(void)
{
    /* minute (n = 120) and block (n = 30) medians: 15 minutes at 1.0,
     * 15 at 1.4 -> block level 1.2 (the lower middle would give 0.9 or 1.0) */
    setup(330, 500);
    feed_pm(MIDNIGHT, MIDNIGHT + 900, 1.0f, 0.1f, NSUB);
    feed_pm(MIDNIGHT + 900, MIDNIGHT + 1800, 1.4f, 0.1f, NSUB);
    ranch_feed(&R, MIDNIGHT + 1800, 0.0f, NSUB);
    drain();
    const ranch_ev_t *b = block_ending(MIDNIGHT + 1800);
    CHECK(b && b->n == 30, "30 minutes");
    NEAR(b ? b->level : -9.0f, 1.2, 1e-5, "even-count block level = mean of the middles");
    NEAR(b ? b->scale : -9.0f, 1.4826 * 0.1 / 0.905, 1e-5, "mad1 of a +/-d minute");
    /* the 6-block run: levels 2.0 2.1 2.2 2.4 2.5 2.6 -> loc 2.3; scales
     * 1.5 1.6 1.7 1.9 2.0 2.1 -> sc 1.8 (lower middles: 2.2 / 1.7) */
    setup(330, 500);
    const float lv[6] = { 2.4f, 2.0f, 2.6f, 2.1f, 2.5f, 2.2f };
    const float sc[6] = { 1.9f, 2.1f, 1.5f, 2.0f, 1.6f, 1.7f };
    for (int k = 0; k < 6; k++) {
        feed_pm(MIDNIGHT + k * 1800, MIDNIGHT + (k + 1) * 1800, lv[k], d_for(sc[k]), NSUB);
    }
    ranch_feed(&R, MIDNIGHT + H(3), 2.3f, NSUB);
    drain();
    const ranch_ev_t *a = first_kind(RANCH_EV_ANCHOR);
    CHECK(a && a->block_end == MIDNIGHT + H(3), "anchor at 03:00");
    NEAR(a ? a->level : -9.0f, 2.3, 1e-5, "loc = mean of the 3rd and 4th level");
    NEAR(a ? a->scale : -9.0f, 1.8, 1e-4, "sc = mean of the 3rd and 4th scale");
}

/* one block of 30 minutes whose minute medians are med[m], spread d */
static const ranch_ev_t *one_block(const float *med, float d)
{
    setup(330, 500);
    for (int m = 0; m < 30; m++) feed_pm(MIDNIGHT + m * 60, MIDNIGHT + (m + 1) * 60, med[m], d, NSUB);
    ranch_feed(&R, MIDNIGHT + 1800, 0.0f, NSUB);
    drain();
    return block_ending(MIDNIGHT + 1800);
}

static void test_r_med_gate(void)
{
    /* a ramp: p90 - p10 of 30 evenly spaced medians = 23.2 steps; s = 0.905 */
    const float s = 1.4826f * d_for(1.0f);
    const float want[3] = { 0.79f, 0.81f, 1.0f };
    for (int w = 0; w < 3; w++) {
        float med[30];
        for (int m = 0; m < 30; m++) med[m] = (float)m * want[w] * s / 23.2f;
        const ranch_ev_t *b = one_block(med, d_for(1.0f));
        NEAR(b ? b->r_med : -9.0f, want[w], 1e-3, "ramp r_med");
        NEAR(b ? b->r_mad : -9.0f, 1.0, 1e-5, "ramp r_mad");
        bool quiet = b && (b->flags & RANCH_F_QUIET);
        CHECK(quiet == (want[w] <= 0.80f), "r_med %.2f: quiet %d", (double)want[w], quiet);
    }
    /* one low minute out of 30 is below p10 (index 2.9): still quiet */
    float med[30] = { 0 };
    med[17] = -5.0f;
    const ranch_ev_t *b = one_block(med, d_for(1.0f));
    NEAR(b ? b->r_med : -9.0f, 0.0, 1e-6, "one outlier minute: r_med uses p10, not the minimum");
    CHECK(b && (b->flags & RANCH_F_QUIET), "one outlier minute: quiet");
}

static void test_run_contiguity(void)
{
    /* quiet blocks 00:00-01:30, NO line 01:30-02:00 (board off: no event
     * for that block), quiet again from 02:00: the run restarts at 02:00,
     * so the anchor is at 05:00, not 03:30 */
    setup(330, 500);
    feed_pm(MIDNIGHT, MIDNIGHT + H(1.5), 2.3f, d_for(1.0f), NSUB);
    feed_pm(MIDNIGHT + H(2), MIDNIGHT + H(8), 2.3f, d_for(1.0f), NSUB);
    CHECK(block_ending(MIDNIGHT + H(2)) == NULL, "no event for the empty block");
    const ranch_ev_t *a = first_kind(RANCH_EV_ANCHOR);
    CHECK(a && a->block_end == MIDNIGHT + H(5), "run restarts after a hole: anchor at 05:00, got %+.2f h",
          a ? (double)(a->block_end - MIDNIGHT) / 3600 : -99.0);
}

static void test_stale_bounds(void)
{
    struct { float loc, sc; int stale; } c[] = {
        { 0.0f, 0.74f, 1 }, { 0.0f, 0.76f, 0 }, { 0.0f, 1.32f, 0 }, { 0.0f, 1.34f, 1 },
        { 1.01f, 1.0f, 1 }, { 0.99f, 1.0f, 0 }, { -1.01f, 1.0f, 1 }, { -0.99f, 1.0f, 0 },
    };
    for (unsigned i = 0; i < sizeof(c) / sizeof(c[0]); i++) {
        setup(330, 500);
        feed_pm(MIDNIGHT, MIDNIGHT + H(3) + 1, c[i].loc, d_for(c[i].sc), NSUB);
        const ranch_ev_t *a = first_kind(RANCH_EV_ANCHOR);
        CHECK(a != NULL, "anchor (case %u)", i);
        if (!a) continue;
        NEAR(a->level, c[i].loc, 1e-5, "loc");
        NEAR(a->scale, c[i].sc, 1e-4, "sc");
        CHECK(!!(a->flags & RANCH_F_STALE) == c[i].stale, "loc %+.2f sc %.2f: stale %d",
              (double)c[i].loc, (double)c[i].sc, c[i].stale);
        if (c[i].stale) {
            NEAR(R.L, c[i].loc, 1e-5, "L applied");
            NEAR(R.S, c[i].sc, 1e-4, "S applied");
        } else {
            CHECK(R.L == 0.0f && R.S == 1.0f, "identity");
        }
    }
}

static void test_small_clock_steps(void)
{
    /* SNTP resyncs step the clock. A step back into the previous minute
     * drops that line only: the run survives, the anchor stays at 03:00. */
    setup(330, 500);
    const float d = d_for(1.0f);
    feed_pm(MIDNIGHT, MIDNIGHT + H(2) + 1, 2.3f, d, NSUB);   /* up to 02:00:00.5 */
    ranch_feed(&R, MIDNIGHT + H(2) - 1, 2.3f, NSUB);         /* 0.7 s back, across a block edge */
    drain();
    feed_pm(MIDNIGHT + H(2) + 1, MIDNIGHT + H(2) + 1861, 2.3f, d, NSUB);   /* to 02:31:00.5 */
    ranch_feed(&R, MIDNIGHT + H(2) + 1859, 2.3f, NSUB);      /* 2 s back, across a minute edge */
    ranch_feed(&R, MIDNIGHT + H(2) + 1859, 2.3f, NSUB);
    ranch_feed(&R, MIDNIGHT + H(2) + 1860, 2.3f, NSUB);
    drain();
    feed_pm(MIDNIGHT + H(2) + 1861, MIDNIGHT + H(8), 2.3f, d, NSUB);
    CHECK(count_kind(RANCH_EV_RESET) == 0, "small steps back: no reset (%d)", count_kind(RANCH_EV_RESET));
    const ranch_ev_t *a = first_kind(RANCH_EV_ANCHOR);
    CHECK(a && a->block_end == MIDNIGHT + H(3), "anchor still at 03:00, got %+.2f h",
          a ? (double)(a->block_end - MIDNIGHT) / 3600 : -99.0);
    const ranch_ev_t *b = block_ending(MIDNIGHT + H(2.5));
    CHECK(b && b->n == 30 && (b->flags & RANCH_F_QUIET), "02:00 block intact: n %u", b ? b->n : 0);
    /* two minutes back is a real step: data cleared, as before */
    setup(330, 500);
    feed_pm(MIDNIGHT, MIDNIGHT + H(2) + 1, 2.3f, d, NSUB);
    ranch_feed(&R, MIDNIGHT + H(2) - 61, 2.3f, NSUB);
    drain();
    CHECK(count_kind(RANCH_EV_RESET) == 1 && first_kind(RANCH_EV_RESET)->flags == RANCH_R_CLOCK,
          "a step back over two minute keys: RESET (clock)");
    CHECK(R.run_n == 0 && R.min_n == 1, "run cleared");
}

static void test_reboot_in_window(void)
{
    /* the minute/block/run state is RAM only: after a reboot (fresh state,
     * L/S/date restored from NVS) the 3-hour run starts again */
    setup(330, 500);
    int32_t yesterday = ranch_local_day(&R, MIDNIGHT - 1);
    CHECK(ranch_restore(&R, 1.0f, 1.2f, yesterday, MIDNIGHT - H(21), MIDNIGHT + H(2.5)), "restore");
    feed_pm(MIDNIGHT + H(2.5), MIDNIGHT + H(8), 2.3f, d_for(1.0f), NSUB);
    const ranch_ev_t *a = first_kind(RANCH_EV_ANCHOR);
    CHECK(a && a->block_end == MIDNIGHT + H(5.5), "reboot at 02:30: anchor at 05:30, got %+.2f h",
          a ? (double)(a->block_end - MIDNIGHT) / 3600 : -99.0);
    setup(330, 500);
    feed_pm(MIDNIGHT + H(4.5), MIDNIGHT + H(8), 2.3f, d_for(1.0f), NSUB);
    CHECK(count_kind(RANCH_EV_ANCHOR) == 0, "reboot at 04:30: no anchor that night");
}

static void test_round2(void)
{
    /* ranch_round2 == strtof(snprintf("%.2f")) */
    CHECK(ranch_round2(0.125f) == 0.12f, "exact tie rounds to even: %.9g", (double)ranch_round2(0.125f));
    CHECK(ranch_round2(0.375f) == 0.38f, "exact tie rounds to even (0.38)");
    CHECK(ranch_round2(1.005f) == 1.00f, "1.005f is below the tie");
    CHECK(ranch_round2(-2.3449f) == -2.34f, "negative");
    CHECK(isnan(ranch_round2(NAN)) && ranch_round2(INFINITY) == INFINITY, "non-finite unchanged");
    uint32_t g = 0x13579bdfu;
    int bad = 0;
    char buf[64];
    for (int i = 0; i < 200000; i++) {
        g ^= g << 13; g ^= g >> 17; g ^= g << 5;
        float x = -60.0f + 300.0f * (float)(g >> 8) / 16777216.0f;
        if (i & 1) {                       /* near a half-hundredth */
            x = ((float)((int)(g % 30000u) - 6000) + 0.5f) / 100.0f;
            for (unsigned j = 0; j < (g >> 28); j++) x = nextafterf(x, (g & 0x10000u) ? INFINITY : -INFINITY);
        }
        snprintf(buf, sizeof(buf), "%.2f", (double)x);
        if (ranch_round2(x) != strtof(buf, NULL)) bad++;
    }
    CHECK(bad == 0, "ranch_round2 vs printf %%.2f: %d of 200000 differ", bad);
}

int main(void)
{
    test_percentiles();
    test_time_helpers();
    test_fitting_night();
    test_offset_night_and_raw_feed();
    test_scale_and_clips();
    test_burst_clears_run();
    test_window_end();
    test_gap_and_short_blocks();
    test_boundaries();
    test_no_clock_and_nan();
    test_resets();
    test_restore_and_queue();
    test_even_medians();
    test_r_med_gate();
    test_run_contiguity();
    test_stale_bounds();
    test_small_clock_steps();
    test_reboot_in_window();
    test_round2();
    printf("test_reanchor: %d checks, %d failures -> %s\n", g_checks, g_fail, g_fail ? "FAIL" : "PASS");
    return g_fail ? 1 : 0;
}
