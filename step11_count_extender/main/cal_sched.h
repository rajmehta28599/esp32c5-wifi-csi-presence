/*
 * cal_sched.h - Step 11: the calibration slot's arithmetic (DECISIONS D-195),
 *               used by csi_ctl.c. No ESP-IDF header: host-tested
 *               (test/test_cal_sched.c, test/run_tests.sh).
 *
 * One slot: calibrate from <at> on, never after <until> (Unix seconds).
 * Since D-195 it may repeat: <every> > 0 seconds (86400 = nightly). A
 * repeating slot is never cleared by the board itself: after a good
 * calibration, and when its window passes without one (no power, clock or
 * CSI; or every attempt failed), it moves on to the first window that has
 * not ended yet. So the boards keep their nightly calibration while no
 * laptop can reach them. <every> = 0 is the one-off slot of D-183.
 *
 * A fixed period, not a local clock time: the board has no time zone (India
 * has no daylight saving; the laptop computes the first <at> in local time).
 */
#pragma once

#include <stdbool.h>
#include <stdint.h>

#define CAL_EVERY_MIN_S   3600            /* shortest period accepted          */
#define CAL_EVERY_MAX_S   (8 * 86400)     /* longest                           */
#define CAL_AHEAD_MAX_S   (8 * 86400)     /* <at> at most this far ahead       */
#define CAL_SPAN_MIN_S    60              /* <until> - <at>                    */
#define CAL_SPAN_MAX_S    86400

typedef struct {
    int64_t at, until;          /* 0, 0 = nothing scheduled                 */
    int64_t every;              /* 0 = once; > 0 = repeat with this period  */
} cal_slot_t;

/* Checks a new "cal <at> <until> [<every>]" at clock <now>: NULL when it is
 * acceptable, else the reason. "0 0" (and "0 0 0") clears the slot. */
const char *cal_slot_check(int64_t at, int64_t until, int64_t every, int64_t now);

/* The current window is over (a good calibration in it, or <now> >= until):
 * a one-off slot is cleared (returns false); a repeating one moves on by
 * whole periods to the first window with until > now (returns true). At
 * least one period, so a calibration early in its window does not run again
 * in the same window. An empty slot stays empty. */
bool cal_slot_advance(cal_slot_t *s, int64_t now);
