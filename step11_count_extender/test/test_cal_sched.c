/*
 * test_cal_sched.c - host test of main/cal_sched.c (Step 11, D-195): the
 * one calibration slot, once or repeating. Pure arithmetic; it says nothing
 * about a board or a room.
 *
 * Build and run: bash step11_count_extender/test/run_tests.sh
 */
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include "cal_sched.h"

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

#define DAY   86400LL
/* Fri 2026-12-11 04:00 IST = 2026-12-10 22:30 UTC */
#define AT0   1796942400LL
#define UNT0  (AT0 + 2 * 3600)

static void test_check(void)
{
    int64_t now = AT0 - 6 * 3600;
    CHECK(cal_slot_check(0, 0, 0, now) == NULL, "clear");
    CHECK(cal_slot_check(0, 0, DAY, now) != NULL, "clear with a period");
    CHECK(cal_slot_check(AT0, UNT0, 0, now) == NULL, "one-off");
    CHECK(cal_slot_check(AT0, UNT0, DAY, now) == NULL, "nightly");
    CHECK(cal_slot_check(AT0, UNT0, CAL_EVERY_MIN_S - 1, now) != NULL, "period too short");
    CHECK(cal_slot_check(AT0, UNT0, CAL_EVERY_MAX_S + 1, now) != NULL, "period too long");
    CHECK(cal_slot_check(AT0, UNT0, -DAY, now) != NULL, "negative period");
    CHECK(cal_slot_check(AT0, AT0 + 7200, 7200, now) != NULL, "window as long as the period");
    CHECK(cal_slot_check(AT0, AT0 + 7199, 7200, now) == NULL, "window just shorter");
    /* the D-183 ranges are unchanged */
    CHECK(cal_slot_check(AT0, AT0 + 59, 0, now) != NULL, "span < 60 s");
    CHECK(cal_slot_check(AT0, AT0 + DAY + 1, 0, now) != NULL, "span > 1 day");
    CHECK(cal_slot_check(now - 301, now + 3600, 0, now) != NULL, "at in the past");
    CHECK(cal_slot_check(now - 300, now + 3600, 0, now) == NULL, "at 5 min ago");
    CHECK(cal_slot_check(now + CAL_AHEAD_MAX_S + 1, now + CAL_AHEAD_MAX_S + 3600, 0, now) != NULL, "too far");
    CHECK(cal_slot_check(now - 200, now, 0, now) != NULL, "window already over");
}

static void test_one_off(void)
{
    cal_slot_t s = { AT0, UNT0, 0 };
    CHECK(!cal_slot_advance(&s, AT0 + 300), "one-off clears");
    CHECK(s.at == 0 && s.until == 0 && s.every == 0, "cleared: %lld %lld", (long long)s.at, (long long)s.until);
    cal_slot_t e = { 0, 0, DAY };            /* "at 0" means nothing, whatever every holds */
    CHECK(!cal_slot_advance(&e, AT0) && e.at == 0 && e.until == 0 && e.every == 0, "empty stays empty");
}

static void test_nightly(void)
{
    /* good calibration at 04:05: next window tomorrow 04:00-06:00 */
    cal_slot_t s = { AT0, UNT0, DAY };
    CHECK(cal_slot_advance(&s, AT0 + 300), "repeats");
    CHECK(s.at == AT0 + DAY && s.until == UNT0 + DAY && s.every == DAY, "next night: %lld", (long long)(s.at - AT0));

    /* good calibration in the very first second of the window */
    s = (cal_slot_t){ AT0, UNT0, DAY };
    cal_slot_advance(&s, AT0);
    CHECK(s.at == AT0 + DAY, "first second -> next night");

    /* missed: noticed at 06:00:00 (now == until) and at 09:00 */
    s = (cal_slot_t){ AT0, UNT0, DAY };
    cal_slot_advance(&s, UNT0);
    CHECK(s.at == AT0 + DAY && s.until == UNT0 + DAY, "missed at until");
    s = (cal_slot_t){ AT0, UNT0, DAY };
    cal_slot_advance(&s, AT0 + 5 * 3600);
    CHECK(s.at == AT0 + DAY, "missed, seen at 09:00");

    /* board off for three days, back at 05:00 on day 3 -> today's window, still open */
    s = (cal_slot_t){ AT0, UNT0, DAY };
    int64_t back = AT0 + 3 * DAY + 3600;
    cal_slot_advance(&s, back);
    CHECK(s.at == AT0 + 3 * DAY && s.until == UNT0 + 3 * DAY, "3 days off, inside a window: %lld",
          (long long)((s.at - AT0) / DAY));
    CHECK(s.at <= back && back < s.until, "now is in the new window");
    /* back at 06:00 sharp on day 3 -> day 4 */
    s = (cal_slot_t){ AT0, UNT0, DAY };
    cal_slot_advance(&s, UNT0 + 3 * DAY);
    CHECK(s.at == AT0 + 4 * DAY, "3 days off, window just closed");

    /* the invariant over many 'now' values: until > now, at > old at, on the grid */
    int bad = 0;
    for (int64_t now = AT0 - DAY; now < AT0 + 20 * DAY; now += 997) {
        cal_slot_t t = { AT0, UNT0, DAY };
        cal_slot_advance(&t, now);
        if (!(t.until > now) || t.at <= AT0 || (t.at - AT0) % DAY != 0 || t.until - t.at != UNT0 - AT0) {
            bad++;
        }
        /* no skipped window: the one before the new one is the original
         * (which always counts as done) or had ended by now */
        if (t.at - DAY > AT0 && t.until - DAY > now) {
            bad++;
        }
    }
    CHECK(bad == 0, "invariant broken %d times", bad);

    /* an hourly slot */
    s = (cal_slot_t){ AT0, AT0 + 600, 3600 };
    cal_slot_advance(&s, AT0 + 3600 + 700);
    CHECK(s.at == AT0 + 2 * 3600, "hourly, window 1 missed: %lld", (long long)(s.at - AT0));
}

int main(void)
{
    test_check();
    test_one_off();
    test_nightly();
    printf("test_cal_sched: %d checks, %d failed\n", g_checks, g_fail);
    return g_fail ? 1 : 0;
}
