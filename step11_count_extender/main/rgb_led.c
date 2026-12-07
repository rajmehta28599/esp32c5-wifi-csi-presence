/*
 * rgb_led.c - WS2812 on CONFIG_CSI_RGB_LED_GPIO over RMT (D-186). See rgb_led.h.
 * Compiled only with CONFIG_CSI_RGB_LED_GPIO >= 0 (CMakeLists.txt).
 */
#include "rgb_led.h"
#include <stdbool.h>
#include "driver/rmt_tx.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

static const char *TAG = "rgb_led";

#define RES_HZ       10000000            /* 0.1 us per tick                        */
#define TICK_MS      50
#define NODATA_US    3000000             /* no rgb_led_show for 3 s -> magenta     */

static rmt_channel_handle_t s_chan;
static rmt_encoder_handle_t s_enc;
static volatile uint8_t  s_mode;         /* written by the pipeline task only      */
static volatile int64_t  s_mode_t;
static volatile int64_t  s_id_until;     /* written by the control task only       */
static volatile int      s_id_n;

void rgb_led_show(uint8_t mode)
{
    s_mode = mode;
    s_mode_t = esp_timer_get_time();
}

int rgb_led_identify(int flashes, int seconds)
{
    if (flashes < 0 || flashes > 9 || seconds < 0 || seconds > 300) return -1;
    s_id_n = flashes;
    s_id_until = flashes > 0 ? esp_timer_get_time() + (int64_t)seconds * 1000000 : 0;
    ESP_LOGW(TAG, "identify: %d flash%s for %d s", flashes, flashes == 1 ? "" : "es", seconds);
    return 0;
}

static void put(uint8_t r, uint8_t g, uint8_t b)
{
    static uint8_t last[3] = {1, 1, 1};          /* force the first write          */
    uint8_t grb[3] = {g, r, b};
    if (grb[0] == last[0] && grb[1] == last[1] && grb[2] == last[2]) return;
    rmt_transmit_config_t tc = {.loop_count = 0};
    if (rmt_transmit(s_chan, s_enc, grb, sizeof(grb), &tc) == ESP_OK &&
        rmt_tx_wait_all_done(s_chan, 100) == ESP_OK) {
        last[0] = grb[0]; last[1] = grb[1]; last[2] = grb[2];
    }
}

static void led_task(void *arg)
{
    (void)arg;
    const uint8_t B = CONFIG_CSI_RGB_LED_BRIGHTNESS;
    uint32_t tick = 0;
    for (;;) {
        int64_t now = esp_timer_get_time();
        uint32_t ms = tick * TICK_MS;
        if (s_id_until && now < s_id_until) {
            /* N flashes of 200 ms on / 200 ms off, then 1.2 s dark, repeated */
            uint32_t cyc = (uint32_t)s_id_n * 400u + 1200u, p = ms % cyc;
            bool on = p < (uint32_t)s_id_n * 400u && (p % 400u) < 200u;
            if (on) put(B, B, B); else put(0, 0, 0);
        } else if (s_mode == 0 || now - s_mode_t > NODATA_US) {
            if (ms % 2000u < 1000u) put(B, 0, B); else put(0, 0, 0);
        } else {
            switch (s_mode) {
            case RGB_CAL:    if (ms % 1000u < 500u) put(B, B * 2 / 3, 0); else put(0, 0, 0); break;
            case RGB_EMPTY:  put(0, B / 3 ? B / 3 : 1, 0); break;
            case RGB_MOTION: put(B, 0, 0); break;
            case RGB_STILL:  put(0, 0, B); break;
            default:         put(0, 0, 0); break;
            }
        }
        tick++;
        vTaskDelay(pdMS_TO_TICKS(TICK_MS));
    }
}

void rgb_led_init(void)
{
    rmt_tx_channel_config_t cc = {
        .gpio_num = CONFIG_CSI_RGB_LED_GPIO,
        .clk_src = RMT_CLK_SRC_DEFAULT,
        .resolution_hz = RES_HZ,
        .mem_block_symbols = 48,
        .trans_queue_depth = 2,
    };
    rmt_bytes_encoder_config_t ec = {
        /* WS2812: 0 = 0.3 us high, 0.9 us low; 1 = 0.9 us high, 0.3 us low */
        .bit0 = {.level0 = 1, .duration0 = 3, .level1 = 0, .duration1 = 9},
        .bit1 = {.level0 = 1, .duration0 = 9, .level1 = 0, .duration1 = 3},
        .flags.msb_first = 1,
    };
    if (rmt_new_tx_channel(&cc, &s_chan) != ESP_OK || rmt_new_bytes_encoder(&ec, &s_enc) != ESP_OK ||
        rmt_enable(s_chan) != ESP_OK) {
        ESP_LOGE(TAG, "no RMT channel for the RGB LED on GPIO %d: LED off", CONFIG_CSI_RGB_LED_GPIO);
        return;
    }
    if (xTaskCreate(led_task, "rgb_led", 2560, NULL, 1, NULL) != pdPASS) {
        ESP_LOGE(TAG, "no memory for the LED task: LED off");
        return;
    }
    ESP_LOGI(TAG, "RGB LED on GPIO %d, brightness %d of 255", CONFIG_CSI_RGB_LED_GPIO,
             CONFIG_CSI_RGB_LED_BRIGHTNESS);
}
