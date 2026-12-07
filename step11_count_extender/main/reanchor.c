/*
 * reanchor.c - Step 11 nightly re-anchor of motion_sd, LOG ONLY. The rule
 *              and its source: reanchor.h; DECISIONS D-184.
 *
 * No ESP-IDF header: this file compiles on the PC (test/test_reanchor.c).
 */
#include <math.h>
#include <string.h>
#include "reanchor.h"

#define GATE_MAD   1.35f
#define GATE_MED   0.80f
#define MAD_K      1.4826f
#define MAD_FLOOR  0.02f
#define STALE_LOC  1.0f
#define STALE_LO   0.75f
#define STALE_HI   1.33f
#define L_MIN     -4.0f
#define L_MAX      6.0f
#define S_MIN      0.5f
#define S_MAX      2.0f

/* floor division, also for negative a */
static int64_t fdiv(int64_t a, int64_t b)
{
    int64_t q = a / b;
    if ((a % b) != 0 && ((a < 0) != (b < 0))) q--;
    return q;
}

static float clipf(float x, float lo, float hi)
{
    return x < lo ? lo : (x > hi ? hi : x);
}

static void sort_f(float *v, int n)
{
    for (int i = 1; i < n; i++) {
        float x = v[i];
        int j = i - 1;
        while (j >= 0 && v[j] > x) { v[j + 1] = v[j]; j--; }
        v[j + 1] = x;
    }
}

/* numpy.percentile(v, q), method "linear", on a sorted v. numpy's _lerp:
 * a + (b - a) * t, and b - (b - a) * (1 - t) when t >= 0.5. */
static float pct_sorted(const float *v, int n, float q)
{
    if (n <= 0) return 0.0f;
    if (n == 1) return v[0];
    float idx = q / 100.0f * (float)(n - 1);
    int lo = (int)floorf(idx);
    if (lo < 0) lo = 0;
    if (lo >= n - 1) return v[n - 1];
    float t = idx - (float)lo;
    float a = v[lo], b = v[lo + 1], d = b - a;
    return t >= 0.5f ? b - d * (1.0f - t) : a + d * t;
}

/* numpy.median on a sorted v: the middle, or the mean of the two middles */
static float med_sorted(const float *v, int n)
{
    if (n <= 0) return 0.0f;
    return (n & 1) ? v[n / 2] : (v[n / 2 - 1] + v[n / 2]) * 0.5f;
}

float ranch_percentile(float *v, int n, float q)
{
    sort_f(v, n);
    return pct_sorted(v, n, q);
}

int32_t ranch_local_day(const ranch_t *r, int64_t unix_s)
{
    return (int32_t)fdiv(unix_s + (int64_t)r->cfg.utc_offset_min * 60, 86400);
}

int ranch_local_hour(const ranch_t *r, int64_t unix_s)
{
    int64_t l = unix_s + (int64_t)r->cfg.utc_offset_min * 60;
    return (int)((l - fdiv(l, 86400) * 86400) / 3600);
}

/* first minute key of the local-clock-aligned block holding minute key m */
static int64_t block_of(const ranch_t *r, int64_t m)
{
    int64_t off = r->cfg.utc_offset_min;
    return fdiv(m + off, RANCH_BLOCK_MIN) * RANCH_BLOCK_MIN - off;
}

static void push(ranch_t *r, const ranch_ev_t *e)
{
    if (r->q_n == RANCH_EVQ) {                 /* drop the oldest */
        r->q_head = (uint8_t)((r->q_head + 1) % RANCH_EVQ);
        r->q_n--;
        r->q_lost++;
    }
    r->q[(r->q_head + r->q_n) % RANCH_EVQ] = *e;
    r->q_n++;
}

static void set_ls(ranch_t *r, float L, float S)
{
    r->L = L;
    r->S = S;
    r->inv_s = 1.0f / S;
}

static void clear_data(ranch_t *r)
{
    r->min_open = r->min_over = false;
    r->min_n = 0;
    r->blk_open = false;
    r->blk_n = 0;
    r->run_n = r->run_pos = 0;
}

void ranch_init(ranch_t *r, const ranch_cfg_t *cfg)
{
    memset(r, 0, sizeof(*r));
    r->cfg = *cfg;
    if (r->cfg.period_ms == 0) r->cfg.period_ms = 500;
    uint32_t p = r->cfg.period_ms;
    uint32_t need = (2u * 60000u + 3u * p - 1u) / (3u * p);    /* ceil(2/3 * 60000/p) */
    r->need = (uint16_t)(need < 1 ? 1 : need);
    set_ls(r, 0.0f, 1.0f);
    r->used_day = RANCH_NO_DAY;
}

static void close_block(ranch_t *r)
{
    if (!r->blk_open) return;
    r->blk_open = false;
    int n = r->blk_n;
    r->blk_n = 0;
    if (n == 0) return;

    float med[RANCH_BLOCK_MIN], mad[RANCH_BLOCK_MIN];
    memcpy(med, r->blk_med, sizeof(float) * (size_t)n);
    memcpy(mad, r->blk_mad, sizeof(float) * (size_t)n);
    sort_f(med, n);
    sort_f(mad, n);
    float s     = med_sorted(mad, n);              /* >= MAD_FLOOR > 0 */
    float r_mad = pct_sorted(mad, n, 90.0f) / s;
    float r_med = (pct_sorted(med, n, 90.0f) - pct_sorted(med, n, 10.0f)) / s;
    float level = med_sorted(med, n);
    float scale = s / r->cfg.s_ref;
    bool  kept  = n >= RANCH_BLOCK_KEEP;
    bool  quiet = kept && r_mad <= GATE_MAD && r_med <= GATE_MED;

    int64_t k0  = r->blk_k0;
    int64_t end = (k0 + RANCH_BLOCK_MIN) * 60;
    int     h   = ranch_local_hour(r, end - 1);
    bool    in_win = h >= 0 && h < RANCH_HOUR_END;

    ranch_ev_t e = {
        .kind = RANCH_EV_BLOCK, .n = (uint8_t)n, .block_end = end,
        .flags = (uint8_t)((quiet ? RANCH_F_QUIET : 0) | (in_win ? RANCH_F_IN_WIN : 0) |
                           (kept ? RANCH_F_KEPT : 0)),
        .level = level, .scale = scale, .r_mad = r_mad, .r_med = r_med,
        .L = r->L, .S = r->S,
    };

    /* the run: consecutive quiet kept blocks inside the window */
    if (!quiet || !in_win) {
        r->run_n = 0;
        push(r, &e);
        return;
    }
    if (r->run_n > 0 && r->run_last_k0 != k0 - RANCH_BLOCK_MIN) {
        r->run_n = 0;
    }
    if (r->run_n == 0) r->run_pos = 0;
    r->run_level[r->run_pos] = level;
    r->run_scale[r->run_pos] = scale;
    r->run_pos = (uint8_t)((r->run_pos + 1) % RANCH_RUN);
    if (r->run_n < 255) r->run_n++;
    r->run_last_k0 = k0;
    push(r, &e);

    int32_t day = ranch_local_day(r, end - 1);
    if (r->run_n < RANCH_RUN || day == r->used_day) {
        return;
    }
    r->used_day = day;
    float lv[RANCH_RUN], sv[RANCH_RUN];
    memcpy(lv, r->run_level, sizeof(lv));      /* the ring holds exactly the last 6 */
    memcpy(sv, r->run_scale, sizeof(sv));
    sort_f(lv, RANCH_RUN);
    sort_f(sv, RANCH_RUN);
    float loc = med_sorted(lv, RANCH_RUN);
    float sc  = med_sorted(sv, RANCH_RUN);
    bool stale = fabsf(loc) > STALE_LOC || sc < STALE_LO || sc > STALE_HI;
    if (stale) {
        set_ls(r, clipf(loc, L_MIN, L_MAX), clipf(sc, S_MIN, S_MAX));
    } else {
        set_ls(r, 0.0f, 1.0f);
    }
    r->t_anchor = end;
    ranch_ev_t a = {
        .kind = RANCH_EV_ANCHOR, .n = r->run_n, .block_end = end,
        .flags = (uint8_t)(RANCH_F_QUIET | RANCH_F_IN_WIN |
                           (stale ? (RANCH_F_STALE | RANCH_F_APPLIED) : 0)),
        .level = loc, .scale = sc, .r_mad = r_mad, .r_med = r_med,
        .L = r->L, .S = r->S,
    };
    push(r, &a);
}

static void close_minute(ranch_t *r)
{
    if (!r->min_open) return;
    r->min_open = false;
    int n = r->min_n;
    bool valid = !r->min_over && n >= r->need;
    r->min_n = 0;
    r->min_over = false;
    if (!valid) return;

    int64_t k0 = block_of(r, r->min_key);
    if (r->blk_open && r->blk_k0 != k0) {
        close_block(r);                 /* not reached: ranch_feed closes it first */
    }
    if (!r->blk_open) {
        r->blk_open = true;
        r->blk_k0 = k0;
        r->blk_n = 0;
    }
    float *v = r->min_buf;
    sort_f(v, n);
    float med = med_sorted(v, n);
    for (int i = 0; i < n; i++) v[i] = fabsf(v[i] - med);
    sort_f(v, n);
    float mad = MAD_K * med_sorted(v, n);
    if (!(mad >= MAD_FLOOR)) mad = MAD_FLOOR;
    if (r->blk_n < RANCH_BLOCK_MIN) {
        r->blk_med[r->blk_n] = med;
        r->blk_mad[r->blk_n] = mad;
        r->blk_n++;
    }
}

void ranch_feed(ranch_t *r, int64_t unix_s, float motion_sd, uint16_t nsub)
{
    if (unix_s <= 0 || !isfinite(motion_sd)) return;
    if (r->have_nsub && nsub != r->nsub) {
        clear_data(r);
        set_ls(r, 0.0f, 1.0f);
        ranch_ev_t e = { .kind = RANCH_EV_RESET, .flags = RANCH_R_NSUB, .block_end = unix_s,
                         .L = r->L, .S = r->S };
        push(r, &e);
    }
    r->have_nsub = true;
    r->nsub = nsub;

    int64_t key = fdiv(unix_s, 60);
    /* A clock step back into the previous minute (SNTP resyncs step the
     * clock, by a fraction of a second to seconds; review 2026-12-07): the
     * line is dropped and nothing else changes, so the night's run
     * survives. Further back: the data are cleared (L/S kept). */
    if (r->min_open && key == r->min_key - 1) {
        return;
    }
    if (r->min_open && key < r->min_key) {      /* clock stepped back: data only */
        clear_data(r);
        ranch_ev_t e = { .kind = RANCH_EV_RESET, .flags = RANCH_R_CLOCK, .block_end = unix_s,
                         .L = r->L, .S = r->S };
        push(r, &e);
    }
    if (r->min_open && key != r->min_key) {
        close_minute(r);
    }
    if (r->blk_open && block_of(r, key) != r->blk_k0) {
        close_block(r);
    }
    if (!r->min_open) {
        r->min_open = true;
        r->min_key = key;
        r->min_n = 0;
        r->min_over = false;
    }
    if (r->min_n < RANCH_MIN_CAP) {
        r->min_buf[r->min_n++] = motion_sd;
    } else {
        r->min_over = true;
    }
}

void ranch_reset(ranch_t *r, int64_t unix_now)
{
    clear_data(r);
    r->have_nsub = false;
    set_ls(r, 0.0f, 1.0f);
    ranch_ev_t e = { .kind = RANCH_EV_RESET, .flags = RANCH_R_CAL,
                     .block_end = unix_now > 0 ? unix_now : 0, .L = r->L, .S = r->S };
    push(r, &e);
}

bool ranch_restore(ranch_t *r, float L, float S, int32_t used_day, int64_t t_anchor,
                   int64_t unix_now)
{
    if (!isfinite(L) || !isfinite(S) || L < L_MIN || L > L_MAX || S < S_MIN || S > S_MAX) {
        return false;
    }
    set_ls(r, L, S);
    r->used_day = used_day;
    r->t_anchor = t_anchor;
    ranch_ev_t e = { .kind = RANCH_EV_RESTORE, .block_end = unix_now > 0 ? unix_now : 0,
                     .L = r->L, .S = r->S };
    push(r, &e);
    return true;
}

bool ranch_poll(ranch_t *r, ranch_ev_t *ev)
{
    if (r->q_n == 0) return false;
    *ev = r->q[r->q_head];
    r->q_head = (uint8_t)((r->q_head + 1) % RANCH_EVQ);
    r->q_n--;
    return true;
}
