/*
 * cal_sched.c - Step 11: the calibration slot's arithmetic. See cal_sched.h
 *               (DECISIONS D-195). No ESP-IDF header.
 */
#include <stddef.h>
#include "cal_sched.h"

const char *cal_slot_check(int64_t at, int64_t until, int64_t every, int64_t now)
{
    if (at == 0 && until == 0) {
        return every == 0 ? NULL : "a cleared slot cannot repeat";
    }
    if (at < now - 300 || at > now + CAL_AHEAD_MAX_S || until < at + CAL_SPAN_MIN_S ||
        until > at + CAL_SPAN_MAX_S || until <= now) {
        return "times out of range";
    }
    if (every != 0) {
        if (every < CAL_EVERY_MIN_S || every > CAL_EVERY_MAX_S) {
            return "period out of range";
        }
        if (until - at >= every) {
            return "the window must be shorter than the period";
        }
    }
    return NULL;
}

bool cal_slot_advance(cal_slot_t *s, int64_t now)
{
    if (s->at == 0) {
        s->until = s->every = 0;
        return false;
    }
    if (s->every <= 0) {
        s->at = s->until = s->every = 0;
        return false;
    }
    int64_t k = 1;
    if (now >= s->until) {
        k = (now - s->until) / s->every + 1;      /* until + k * every > now */
    }
    s->at    += k * s->every;
    s->until += k * s->every;
    return true;
}
