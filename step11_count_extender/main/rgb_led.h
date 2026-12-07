/*
 * rgb_led.h - the DevKit's addressable RGB LED (WS2812) shows the detector's
 * state, and flashes a board number on request (D-186). Off by default:
 * CONFIG_CSI_RGB_LED_GPIO = -1 compiles everything below to no-ops.
 *
 *   yellow, blinking   calibrating (leave the room / measuring)
 *   green, dim         detecting, room empty
 *   red                motion (the firmware's motion branch is on)
 *   blue               present without motion (still person, or the 5 s hold)
 *   magenta, blinking  no CSI for 3 s (Wi-Fi lost, or the pipeline stopped)
 *   white flashes      "identify": N flashes, a pause, repeated (board_ctl.py identify)
 *
 * Read only: the LED follows the detector, it changes no decision. The
 * pipeline only stores a byte and a time per packet; a small task of its
 * own drives the LED over RMT.
 */
#pragma once
#include <stdint.h>
#include "sdkconfig.h"

enum { RGB_CAL = 1, RGB_EMPTY, RGB_MOTION, RGB_STILL };

#if CONFIG_CSI_RGB_LED_GPIO >= 0
void rgb_led_init(void);
void rgb_led_show(uint8_t mode);                   /* pipeline task, per packet  */
int  rgb_led_identify(int flashes, int seconds);   /* 0 ok, -1 bad arguments     */
#else
static inline void rgb_led_init(void) {}
static inline void rgb_led_show(uint8_t mode) { (void)mode; }
static inline int  rgb_led_identify(int flashes, int seconds) { (void)flashes; (void)seconds; return -2; }
#endif
