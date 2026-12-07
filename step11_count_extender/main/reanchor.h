/*
 * reanchor.h - Step 11: nightly re-anchor of motion_sd, LOG ONLY
 *              (CONFIG_CSI_REANCHOR_SHADOW, DECISIONS D-184).
 *
 * The stored calibration can stop fitting: on some nights the empty-room
 * median of motion_sd sat at +4.5, -2.5 or +2.3 sigma instead of about 0
 * (TESTING §5.1 rows 2026-12-03 and 2026-12-07). This module watches
 * motion_sd on the detect lines, finds three hours of quiet, clock-aligned
 * 30-minute blocks between 00:00 and 07:00 local time and, when their level
 * or spread says the calibration no longer fits, proposes an offset L and a
 * scale S so that z = (motion_sd - L) / S. main.c uses z only for shadow
 * decisions; the live "present", the LED and the stream never see it.
 *
 * The rule is candidate R4, variant V1, of the offline study of 2026-12-07
 * (replay_R4/replay.py, outside the repo):
 *   minute  key floor(unix / 60); valid with >= ceil(2/3 * 60000 / period)
 *           lines (80 at the 500 ms JSON period); med1 = median(motion_sd),
 *           mad1 = max(1.4826 * median|x - med1|, 0.02).
 *   block   30 minutes aligned to the LOCAL clock; kept with >= 24 valid
 *           minutes (one nsub: a change of nsub resets everything);
 *           s = median(mad1), r_mad = p90(mad1) / s,
 *           r_med = (p90(med1) - p10(med1)) / s,
 *           quiet = r_mad <= 1.35 && r_med <= 0.80, level = median(med1),
 *           scale = s / s_ref.
 *   run     consecutive quiet kept blocks whose last second is in local
 *           hours [0, 7); at 6 blocks, once per local date (of the block's
 *           last second): loc = median(level), sc = median(scale) of the
 *           last 6; stale = |loc| > 1 || sc < 0.75 || sc > 1.33;
 *           stale: L = clip(loc, -4, 6), S = clip(sc, 0.5, 2);
 *           not stale: L = 0, S = 1 (identity; the replay kept the value in
 *           force, which is the same on the study's logs, D-184).
 *   Median / percentiles: numpy's default linear interpolation.
 *
 * Plain C11: stdint, stdbool, string, math only (host-tested by
 * step11_count_extender/test/test_reanchor.c). Float only, except one exact
 * double multiply in ranch_round2 (once per line). Feed it once per JSON
 * line, never per packet; the per-minute work is two insertion sorts of at
 * most RANCH_MIN_CAP floats.
 */
#pragma once

#include <math.h>
#include <stdbool.h>
#include <stdint.h>

#define RANCH_MIN_CAP     168   /* lines kept per minute (JSON period >= 375 ms) */
#define RANCH_BLOCK_MIN   30    /* minutes per block                              */
#define RANCH_BLOCK_KEEP  24    /* valid minutes for a kept block                 */
#define RANCH_RUN         6     /* quiet blocks for an anchor                     */
#define RANCH_HOUR_END    7     /* local hours [0, 7)                             */
#define RANCH_EVQ         8     /* events waiting for ranch_poll                  */
#define RANCH_NO_DAY      INT32_MIN

/* event kinds (flash record type 9 "kind") */
enum {
    RANCH_EV_BLOCK   = 0,   /* a 30-min block closed (>= 1 valid minute)          */
    RANCH_EV_ANCHOR  = 1,   /* a 6-block run reached: L, S decided                */
    RANCH_EV_RESET   = 2,   /* L = 0, S = 1 and data cleared (flags: cause)       */
    RANCH_EV_RESTORE = 3,   /* L, S, date taken from NVS (main.c)                 */
};
/* flags of BLOCK / ANCHOR events */
#define RANCH_F_QUIET    0x01
#define RANCH_F_IN_WIN   0x02
#define RANCH_F_STALE    0x04
#define RANCH_F_APPLIED  0x08
#define RANCH_F_KEPT     0x10   /* block: >= RANCH_BLOCK_KEEP valid minutes */
/* flags of RESET events */
#define RANCH_R_CAL      0x01   /* a new calibration                         */
#define RANCH_R_NSUB     0x02   /* the detect line's nsub changed            */
#define RANCH_R_CLOCK    0x04   /* the clock went back more than into the previous
                                   minute: data only, L/S kept (a step back into
                                   the previous minute only drops that line) */

typedef struct {
    int32_t  utc_offset_min;    /* local = UTC + this (330 = IST)              */
    uint32_t period_ms;         /* JSON line period                            */
    float    s_ref;             /* the empty-room mad1 that means scale 1      */
} ranch_cfg_t;

typedef struct {
    uint8_t kind;               /* RANCH_EV_*                                  */
    uint8_t flags;              /* RANCH_F_* or RANCH_R_*                      */
    uint8_t n;                  /* block: valid minutes; anchor: run length    */
    int64_t block_end;          /* unix s: block end; reset/restore: now (0 = no clock) */
    float   level;              /* block: level; anchor: loc                   */
    float   scale;              /* block: scale; anchor: sc                    */
    float   r_mad, r_med;       /* block: its gates; anchor: of the last block */
    float   L, S;               /* in force after the event                    */
} ranch_ev_t;

typedef struct {
    ranch_cfg_t cfg;
    uint16_t need;              /* lines for a valid minute                    */
    float    L, S, inv_s;
    int64_t  t_anchor;          /* block end of the last anchor event, 0 none  */
    int32_t  used_day;          /* local day of the last anchor, RANCH_NO_DAY  */
    bool     have_nsub;
    uint16_t nsub;
    /* the open minute */
    bool     min_open, min_over;
    int64_t  min_key;
    uint16_t min_n;
    float    min_buf[RANCH_MIN_CAP];
    /* the open block */
    bool     blk_open;
    int64_t  blk_k0;            /* first minute key of the block               */
    uint8_t  blk_n;
    float    blk_med[RANCH_BLOCK_MIN], blk_mad[RANCH_BLOCK_MIN];
    /* the run */
    uint8_t  run_n, run_pos;
    int64_t  run_last_k0;
    float    run_level[RANCH_RUN], run_scale[RANCH_RUN];
    /* events */
    ranch_ev_t q[RANCH_EVQ];
    uint8_t  q_head, q_n;
    uint32_t q_lost;
} ranch_t;

/* Identity L/S, no data, no used date. period_ms 0 is taken as 500. */
void ranch_init(ranch_t *r, const ranch_cfg_t *cfg);

/* One detect line. unix_s <= 0 (no clock) is ignored; so is a motion_sd
 * that is not finite. nsub = the line's "nsub" (n_selected). main.c feeds
 * ranch_round2(motion_sd), the value the line prints. A line whose minute
 * is the one before the open minute (a small clock step back) is dropped. */
void ranch_feed(ranch_t *r, int64_t unix_s, float motion_sd, uint16_t nsub);

/* A new calibration: L = 0, S = 1, minute/block/run cleared. The used date
 * is kept (as the replay kept it). Queues a RESET event. */
void ranch_reset(ranch_t *r, int64_t unix_now);

/* State from NVS (main.c checks the baseline tag). Out-of-range or
 * non-finite L/S are refused (returns false, nothing changes). Queues a
 * RESTORE event on success. */
bool ranch_restore(ranch_t *r, float L, float S, int32_t used_day, int64_t t_anchor,
                   int64_t unix_now);

/* Next event, oldest first; false when none. */
bool ranch_poll(ranch_t *r, ranch_ev_t *ev);

/* z = (motion_sd - L) / S, as main.c computes it per packet. */
static inline float ranch_z(const ranch_t *r, float motion_sd)
{
    return (motion_sd - r->L) * r->inv_s;
}

/* motion_sd as the JSON line and the exported flash log print it ("%.2f"),
 * as a float: the module is fed this value, so an offline replay of the
 * exported lines sees the same numbers the board used (review 2026-12-07).
 * (float)k / 100.0f is the float nearest k/100, as strtof("k/100") is;
 * nearbyint rounds half to even, as printf does on an exact tie. The double
 * is exact ((double)x * 100.0 needs 31 bits) and runs once per line, never
 * per packet. Checked against snprintf("%.2f") + strtof on 6,000,000 floats
 * (half of them within 4 ulps of a half-hundredth), 0 differences. */
static inline float ranch_round2(float x)
{
    if (!(fabsf(x) < 100000.0f)) return x;      /* NaN, inf, huge: unchanged */
    return (float)nearbyint((double)x * 100.0) / 100.0f;
}

/* exposed for the host test */
float   ranch_percentile(float *v, int n, float q);   /* sorts v in place */
int32_t ranch_local_day(const ranch_t *r, int64_t unix_s);
int     ranch_local_hour(const ranch_t *r, int64_t unix_s);
