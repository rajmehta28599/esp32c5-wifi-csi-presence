/*
 * ============================================================================
 *  STEP 11 - Count lab: Step 08's detector + raw CSI streaming + extender
 * ============================================================================
 *
 *  Step 08's detector code, calibration, NVS baseline, JSON line and
 *  LED/button. Its input is filtered to the joined AP's BSSID (and, with
 *  CSI_LLTF_ONLY, excludes control frames), so it does not see exactly what
 *  Step 08 saw: recalibrate after the first flash. Plus three things for
 *  the people-counting lab:
 *
 *    1. RAW CSI OVER UDP (CSI_STREAM_ENABLE, default on). A host sends
 *       "CS11HELLO" to udp/5011 every 2 s; the board then sends it every
 *       accepted CSI frame (32-byte header + raw bytes) and, once a second,
 *       the JSON line below. No HELLO for 10 s = it stops. Format and
 *       threading: csi_stream.h. The CSI callback only copies; a separate
 *       task sends.
 *
 *    2. DETECTOR INPUT FILTER. Once the station has joined, only frames
 *       whose source MAC is the joined AP's BSSID reach the detector.
 *       Everything else (neighbours, the extender's clients) is still
 *       streamed, flagged, but never detected on. Until the BSSID is known
 *       every frame is fed, as in Step 08. With CSI_LLTF_ONLY, short
 *       control frames (sig_len 1-32: the ACKs that dump_ack_en captures)
 *       never reach the detector, so its input does not depend on whether
 *       a lab host is subscribed (every streamed datagram is ACKed). After
 *       a roam to another BSSID the detector re-locks (state "lock").
 *
 *    3. EXTENDER (CSI_EXTENDER, default OFF). The board also broadcasts an
 *       access point and NATs its clients to the upstream network, but only
 *       while the station has an IP (it starts at GOT_IP and stops after
 *       EXT_AP_DOWN_S of lost upstream). With CSI_EXTENDER_SAME_SSID it uses
 *       the SAME SSID and password - on a company network that is a rogue /
 *       "evil twin" AP; with either SSID option, get IT approval.
 *
 *  Everything Step 08's header says about what this detects still applies:
 *  it senses changes in radio propagation; a motionless person is
 *  unreliable; it cannot count people. Counting is what the lab data are
 *  for - nothing in this firmware counts.
 *
 *  JSON OUTPUT (one line every CSI_JSON_PERIOD_MS: Step 08's keys, then
 *  Step 11's "fw", "m_max", "sh" appended after the last one, on the
 *  detect line only)
 *    JSON {"t_ms":123456,"state":"detect","present":1,"motion_sd":7.4,
 *          "dev_sd":1.2,"level":148,"rssi":-46,"rate_hz":49.6,"nsub":52,
 *          "fw":"<app version, <=16 chars> <first 4 bytes of the ELF SHA-256>",
 *          "m_max":9.1,"sh":31}
 *    m_max: largest motion_sd since the previous line; sh: bits 0..4 =
 *    the presence the detector WOULD report if motion needed N = 1, 2, 3,
 *    5, 8 packets in a row (log only, D-180; bit 0 == present). Then
 *    (D-181) "np","n_rx","n_end","n_inv": packets since the previous line
 *    and how many had rx_state != 0, rxend_state != 0, channel estimate
 *    invalid; "mr_max": the largest raw (unsmoothed) M in sigma; "pk_q",
 *    "pk_bb","pk_rate","pk_len": that packet's quality bits (1 rx_state,
 *    2 rxend, 4 estimate invalid), cur_bb_format, rate, sig_len. All null
 *    unless CSI_MOTION_SHADOW. Then (D-184) "ra_L","ra_S","ra": the
 *    nightly re-anchor's offset and scale and three shadow decisions on
 *    z = (motion_sd - L) / S (bit 0 with the static branch, bit 1 motion
 *    only, bit 2 un-anchored motion only); null unless
 *    CSI_REANCHOR_SHADOW. Log only (reanchor.h).
 *
 *  STATUS LINE (every 10 s)
 *    stream: sent N dropped M subscriber ip:port|none (...) | detector fed X
 *    skipped Y (src ap A client C other O) [ctrl K ...] | heap min H ...
 * ============================================================================
 */

#include <string.h>
#include <stdio.h>
#include <stdarg.h>
#include <stdlib.h>
#include <math.h>
#include <inttypes.h>
#include <time.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"
#include "freertos/event_groups.h"
#include "esp_system.h"
#include "esp_wifi.h"
#include "esp_idf_version.h"

/* ESP-IDF v6.0 renamed the 20 MHz bandwidth enum from WIFI_BW_HT20 to
 * WIFI_BW20. This keeps the project building on both v5.5.x and v6.0.x. */
#if ESP_IDF_VERSION_MAJOR >= 6
#define CSI_WIFI_BW20 WIFI_BW20
#else
#define CSI_WIFI_BW20 WIFI_BW_HT20
#endif
#include "esp_event.h"
#include "esp_log.h"
#include "esp_mac.h"
#include "esp_netif.h"
#include "esp_timer.h"
#include "esp_app_desc.h"
#include "nvs_flash.h"
#include "nvs.h"
#include "driver/gpio.h"
#include "ping/ping_sock.h"
#include "lwip/inet.h"

#include "csi_baseline.h"
#include "csi_stream.h"
#include "csi_flog.h"
#include "csi_ctl.h"
#include "rgb_led.h"
#include "reanchor.h"

static const char *TAG = "csi-human";

#if CONFIG_CSI_EXTENDER && !(CONFIG_LWIP_IP_FORWARD && CONFIG_LWIP_IPV4_NAPT)
#error "CSI_EXTENDER needs CONFIG_LWIP_IP_FORWARD and CONFIG_LWIP_IPV4_NAPT (Kconfig selects them; re-run menuconfig)"
#endif

#define WIFI_CONNECTED_BIT BIT0
#define WIFI_FAIL_BIT      BIT1

#define TAU_FAST_S     0.5f
#define TAU_SLOW_S    60.0f
#define SIGMA_FLOOR    0.005f

/* Smoothing applied to M and D. THIS MUST BE IDENTICAL in calibration phase B
 * and in the detect path. Calibrating on the RAW metric while thresholding a
 * SMOOTHED one inflates the stored std, so every later reading looks smaller
 * than it should and the detector systematically under-triggers. */
#define METRIC_SMOOTH  0.15f
#define CSI_QUEUE_LEN 10

#define THR_MOTION   (CONFIG_CSI_MOTION_SIGMA_X100   / 100.0f)
#define THR_RELEASE  (CONFIG_CSI_MOTION_RELEASE_X100 / 100.0f)
#define THR_STATIC   (CONFIG_CSI_STATIC_SIGMA_X100   / 100.0f)

/* ------------------------------------------------------------------ */
typedef struct {
    uint16_t len;
    uint8_t  fwi;
    int8_t   rssi;
    uint8_t  channel;
    uint8_t  q;          /* D-181 quality bits Q_*, 0 = nothing flagged   */
    uint8_t  bb;         /* rx_ctrl.cur_bb_format                         */
    uint8_t  rate;       /* rx_ctrl.rate                                  */
    int8_t   nf;         /* rx_ctrl.noise_floor (D-184 BASE record only)  */
    uint16_t sig_len;    /* rx_ctrl.sig_len                               */
    int8_t   buf[CSI_MAX_CSI_BYTES];
} csi_raw_t;

/* D-181 (2026-12-02): per-frame quality bits from rx_ctrl, logged only. */
#define Q_RX_STATE   0x01   /* rx_state != 0                    */
#define Q_RXEND      0x02   /* rxend_state != 0                 */
#define Q_EST_INVAL  0x04   /* rx_channel_estimate_info_vld == 0 */

static QueueHandle_t      s_raw_q;
static EventGroupHandle_t s_wifi_events;
static int                s_retry_count = 0;
static esp_ip4_addr_t     s_gateway;
static volatile uint32_t  s_dropped = 0;
static esp_timer_handle_t s_reconnect_timer;
static bool               s_connected_once = false;
static esp_ping_handle_t  s_ping = NULL;
static esp_ip4_addr_t     s_ping_target;

static csi_baseline_t s_base;
static bool           s_have_baseline = false;

static float s_amp[CSI_MAX_SUBC];
static float s_na[CSI_MAX_SUBC];
static float s_scratch[CSI_MAX_SUBC];
static float s_fast[CSI_MAX_SUBC];
static float s_slow[CSI_MAX_SUBC];

static double s_a_mean[CSI_MAX_SUBC];
static double s_a_m2[CSI_MAX_SUBC];
static uint32_t s_a_n = 0;

static double s_m_mean, s_m_m2, s_d_mean, s_d_m2;
static uint32_t s_b_n = 0;
/* D-184: mean RSSI and noise floor over phase B, for the BASE record only */
static int32_t  s_b_rssi_sum, s_b_nf_sum;
static uint32_t s_b_rf_n;

/* ------------------------------------------------------------------ */
/*  Who sent a frame (Step 11)                                         */
/*                                                                     */
/*  s_bssid is set from WIFI_EVENT_STA_CONNECTED and deliberately NOT  */
/*  cleared on a disconnect: clearing it would feed the extender's     */
/*  clients and neighbours to the detector while the link is down.     */
/*  The table of extender clients feeds flag bit2 only. Both are       */
/*  written by the event task and read by the Wi-Fi task, under a      */
/*  spinlock (a 6-byte compare, a few dozen cycles).                   */
/* ------------------------------------------------------------------ */
static portMUX_TYPE s_mac_lock = portMUX_INITIALIZER_UNLOCKED;
static uint8_t      s_bssid[6];
static bool         s_bssid_known = false;
/* Set by the event task when the station joins a DIFFERENT BSSID than
 * before (a roam); pipeline_task clears it and re-locks. */
static volatile bool s_bssid_changed = false;

#if CONFIG_CSI_EXTENDER
#define AP_CLIENT_SLOTS 10                  /* CSI_EXTENDER_MAX_CONN <= 10 */
static uint8_t s_cli_mac[AP_CLIENT_SLOTS][6];
static int     s_cli_n = 0;
#endif

/* Counters for the status line, written by the Wi-Fi task only. */
static volatile uint32_t s_fed = 0, s_skipped = 0;
static volatile uint32_t s_src_ap = 0, s_src_client = 0, s_src_other = 0;
static uint8_t           s_last_other[6];   /* last non-AP, non-client src;
                                               under s_mac_lock          */
#if CONFIG_CSI_LLTF_ONLY
/* Control frames (sig_len 1..CS11_MIN_MPDU_LEN-1) kept from the detector.
 * What info->mac holds for an ACK (no transmitter address) is unknown on
 * this chip: the status line prints how many matched the BSSID and the
 * last source, to settle it on the first L-LTF capture. */
static volatile uint32_t s_ctrl_ctr = 0, s_ctrl_from_ap = 0;
static uint8_t           s_last_ctrl[6];    /* under s_mac_lock          */
#endif

/* Returns CS11_FLAG_FROM_AP / CS11_FLAG_CLIENT; *known = BSSID known.
 * A frame from neither is remembered in s_last_other (inside the lock, so
 * status_log never prints a torn MAC). */
static uint8_t src_class(const uint8_t *mac, bool *known)
{
    uint8_t f = 0;
    portENTER_CRITICAL(&s_mac_lock);
    *known = s_bssid_known;
    if (s_bssid_known && memcmp(mac, s_bssid, 6) == 0) {
        f |= CS11_FLAG_FROM_AP;
    }
#if CONFIG_CSI_EXTENDER
    for (int i = 0; i < s_cli_n && !f; i++) {
        if (memcmp(mac, s_cli_mac[i], 6) == 0) f |= CS11_FLAG_CLIENT;
    }
#endif
    if (!f) {
        memcpy(s_last_other, mac, 6);
    }
    portEXIT_CRITICAL(&s_mac_lock);
    return f;
}

/* ------------------------------------------------------------------ */
/*  CSI callback - minimal work, runs in the WiFi task                 */
/*  Step 11: the detector gets only the upstream AP's frames once its  */
/*  BSSID is known (and, with CSI_LLTF_ONLY, never a control frame);   */
/*  the stream gets a copy of every frame (flagged).                   */
/* ------------------------------------------------------------------ */
static void csi_rx_callback(void *ctx, wifi_csi_info_t *info)
{
    if (!info || !info->buf || info->len == 0 || info->len > CSI_MAX_CSI_BYTES) {
        return;
    }
    int64_t t_us = esp_timer_get_time();
    bool    known;
    uint8_t flags = src_class(info->mac, &known);

    if (flags & CS11_FLAG_FROM_AP)     s_src_ap++;
    else if (flags & CS11_FLAG_CLIENT) s_src_client++;
    else                               s_src_other++;

    bool ctrl = false;
#if CONFIG_CSI_LLTF_ONLY
    /* With dump_ack_en every datagram the board streams is ACKed and that
     * ACK raises a callback: feeding it would make the detector's input
     * depend on whether a host is subscribed. CS11_MIN_MPDU_LEN: csi_stream.h. */
    unsigned sig = info->rx_ctrl.sig_len;
    ctrl = sig != 0 && sig < CS11_MIN_MPDU_LEN;
    if (ctrl) {
        s_ctrl_ctr++;
        if (flags & CS11_FLAG_FROM_AP) s_ctrl_from_ap++;
        portENTER_CRITICAL(&s_mac_lock);
        memcpy(s_last_ctrl, info->mac, 6);
        portEXIT_CRITICAL(&s_mac_lock);
    }
#endif

    uint8_t q = 0;
#if CONFIG_SOC_WIFI_MAC_VERSION_NUM == 3
    /* esp_wifi_he_types.h (v6.1) :189, :224, :243 */
    if (info->rx_ctrl.rx_state)                      q |= Q_RX_STATE;
    if (info->rx_ctrl.rxend_state)                   q |= Q_RXEND;
    if (!info->rx_ctrl.rx_channel_estimate_info_vld) q |= Q_EST_INVAL;
    if (q) flags |= CS11_FLAG_RX_SUSPECT;
#endif

    if (!ctrl && (!known || (flags & CS11_FLAG_FROM_AP))) {
        csi_raw_t r;
        r.len     = info->len;
        r.fwi     = info->first_word_invalid ? 1 : 0;
        r.rssi    = info->rx_ctrl.rssi;
        r.channel = info->rx_ctrl.channel;
        r.q       = q;
        r.bb      = (uint8_t)info->rx_ctrl.cur_bb_format;
        r.rate    = (uint8_t)info->rx_ctrl.rate;
        r.nf      = (int8_t)info->rx_ctrl.noise_floor;
        r.sig_len = (uint16_t)info->rx_ctrl.sig_len;
        memcpy(r.buf, info->buf, info->len);
        if (xQueueSend(s_raw_q, &r, 0) != pdTRUE) {
            s_dropped++;
        } else {
            flags |= CS11_FLAG_FED;
            s_fed++;
        }
    } else {
        s_skipped++;
    }

    stream_offer(info, flags, t_us);
    flog_offer_csi(info, flags, t_us);   /* CSI_FLASH_LOG: 1 per period, FED only */
}

/* ------------------------------------------------------------------ */
/*  How the CSI bytes are packed                                       */
/*                                                                     */
/*  Default mode captures only HT-LTF / HE-LTF (11n / 11ax ping        */
/*  replies): int8 (imag, real) pairs, 2 bytes per subcarrier.         */
/*  'Capture L-LTF only' forces the L-LTF, which the C5 delivers as    */
/*  12-bit samples in little-endian 16-bit words: 4 bytes per          */
/*  subcarrier, 26 subcarriers in the 104 valid bytes of a 106-byte    */
/*  frame. Read as int8 pairs, those bytes give numbers of plausible   */
/*  size that mean nothing. esp-radar decodes C5 L-LTF the same way;   */
/*  lltf_bit_mode stays at its 12-bit default (see Step 05).           */
/* ------------------------------------------------------------------ */
#if CONFIG_CSI_LLTF_ONLY
#define CSI_BYTES_PER_SUBC 4
#else
#define CSI_BYTES_PER_SUBC 2
#endif

static int csi_nsub(uint16_t len, uint8_t fwi)
{
    int off   = fwi ? 4 : 0;
    int valid = (CSI_BYTES_PER_SUBC == 4) ? (len & ~3) : len;
    int n     = (valid - off) / CSI_BYTES_PER_SUBC;
    return n > 0 ? n : 0;
}

static inline float csi_amp(const int8_t *buf, int off, int k)
{
#if CONFIG_CSI_LLTF_ONLY
    const uint8_t *u = (const uint8_t *)buf + off + 4 * k;
    float im = (float)((int16_t)((uint16_t)(u[0] | (u[1] << 8)) << 4) >> 4);
    float re = (float)((int16_t)((uint16_t)(u[2] | (u[3] << 8)) << 4) >> 4);
#else
    float im = (float)buf[off + 2 * k];
    float re = (float)buf[off + 2 * k + 1];
#endif
    return sqrtf(im * im + re * re);
}

/* ------------------------------------------------------------------ */
static float median_of(const float *src, int n, float *scratch)
{
    if (n <= 0) return 0.0f;
    memcpy(scratch, src, n * sizeof(float));
    for (int i = 1; i < n; i++) {
        float v = scratch[i];
        int j = i - 1;
        while (j >= 0 && scratch[j] > v) { scratch[j + 1] = scratch[j]; j--; }
        scratch[j + 1] = v;
    }
    return (n & 1) ? scratch[n / 2] : 0.5f * (scratch[n / 2 - 1] + scratch[n / 2]);
}

/* ------------------------------------------------------------------ */
/*  NVS                                                                */
/* ------------------------------------------------------------------ */
static esp_err_t baseline_load(csi_baseline_t *b)
{
    nvs_handle_t h;
    esp_err_t err = nvs_open(CSI_NVS_NAMESPACE, NVS_READONLY, &h);
    if (err != ESP_OK) return err;
    size_t sz = sizeof(*b);
    err = nvs_get_blob(h, CSI_NVS_KEY, b, &sz);
    nvs_close(h);
    if (err != ESP_OK) return err;
    if (sz != sizeof(*b) || b->magic != CSI_BASELINE_MAGIC ||
        b->version != CSI_BASELINE_VERSION) {
        return ESP_ERR_INVALID_VERSION;
    }
    return ESP_OK;
}

static esp_err_t baseline_save(const csi_baseline_t *b)
{
    nvs_handle_t h;
    esp_err_t err = nvs_open(CSI_NVS_NAMESPACE, NVS_READWRITE, &h);
    if (err != ESP_OK) return err;
    err = nvs_set_blob(h, CSI_NVS_KEY, b, sizeof(*b));
    if (err == ESP_OK) err = nvs_commit(h);
    nvs_close(h);
    return err;
}

/* ------------------------------------------------------------------ */
/*  LED + button                                                       */
/* ------------------------------------------------------------------ */
static void led_init(void)
{
#if CONFIG_CSI_LED_GPIO >= 0
    gpio_config_t io = {
        .pin_bit_mask = 1ULL << CONFIG_CSI_LED_GPIO,
        .mode = GPIO_MODE_OUTPUT, .pull_up_en = GPIO_PULLUP_DISABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE, .intr_type = GPIO_INTR_DISABLE,
    };
    gpio_config(&io);
    ESP_LOGI(TAG, "presence LED on GPIO %d", CONFIG_CSI_LED_GPIO);
#endif
}

static void led_set(bool on)
{
#if CONFIG_CSI_LED_GPIO >= 0
#if CONFIG_CSI_LED_ACTIVE_LOW
    gpio_set_level(CONFIG_CSI_LED_GPIO, on ? 0 : 1);
#else
    gpio_set_level(CONFIG_CSI_LED_GPIO, on ? 1 : 0);
#endif
#else
    (void)on;
#endif
}

static void button_init(void)
{
#if CONFIG_CSI_BUTTON_GPIO >= 0
    gpio_config_t io = {
        .pin_bit_mask = 1ULL << CONFIG_CSI_BUTTON_GPIO,
        .mode = GPIO_MODE_INPUT, .pull_up_en = GPIO_PULLUP_ENABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE, .intr_type = GPIO_INTR_DISABLE,
    };
    gpio_config(&io);
    ESP_LOGI(TAG, "recalibrate button on GPIO %d (hold 2 s)", CONFIG_CSI_BUTTON_GPIO);
#endif
}

/* Returns true once, after the button has been held for 2 seconds. */
static bool button_held_2s(void)
{
#if CONFIG_CSI_BUTTON_GPIO >= 0
    static int64_t down_since = 0;
    static bool    fired = false;

    if (gpio_get_level(CONFIG_CSI_BUTTON_GPIO) == 0) {   /* active low */
        int64_t now = esp_timer_get_time();
        if (down_since == 0) {
            down_since = now;
        } else if (!fired && (now - down_since) > 2000000) {
            fired = true;
            return true;
        }
    } else {
        down_since = 0;
        fired = false;
    }
#endif
    return false;
}

/* ------------------------------------------------------------------ */
/*  Shape auto-lock                                                    */
/* ------------------------------------------------------------------ */
#define MAX_SHAPES 12
static uint16_t s_shape_len[MAX_SHAPES];
static uint32_t s_shape_cnt[MAX_SHAPES];
static int      s_shape_n = 0, s_observed = 0;
static uint16_t s_locked_len = 0;
static int      s_locked_nsub = 0;
static uint8_t  s_locked_fwi = 0, s_locked_ch = 0;

static void shape_observe(const csi_raw_t *r)
{
    for (int i = 0; i < s_shape_n; i++) {
        if (s_shape_len[i] == r->len) { s_shape_cnt[i]++; return; }
    }
    if (s_shape_n < MAX_SHAPES) {
        s_shape_len[s_shape_n] = r->len;
        s_shape_cnt[s_shape_n] = 1;
        s_shape_n++;
    }
}

static float shape_lock(const csi_raw_t *r)
{
    int best = 0;
    uint32_t total = 0;
    for (int i = 0; i < s_shape_n; i++) {
        if (s_shape_cnt[i] > s_shape_cnt[best]) best = i;
        total += s_shape_cnt[i];
    }
    s_locked_len  = s_shape_len[best];
    s_locked_fwi  = r->fwi;
    s_locked_ch   = r->channel;
    s_locked_nsub = csi_nsub(s_locked_len, s_locked_fwi);
    if (s_locked_nsub > CSI_MAX_SUBC) s_locked_nsub = CSI_MAX_SUBC;
    return total ? (100.0f * s_shape_cnt[best] / total) : 0.0f;
}

/* ------------------------------------------------------------------ */
/*  Main pipeline                                                      */
/* ------------------------------------------------------------------ */
typedef enum {
    PH_LOCK = 0,      /* work out the CSI shape                        */
    PH_LEAVE,         /* countdown so the user can leave the room      */
    PH_WARMUP,        /* settle the EMAs, measure the packet rate      */
    PH_A,             /* per-subcarrier noise -> sigma[k]              */
    PH_SELECT,        /* choose usable subcarriers                     */
    PH_B,             /* empty-room noise floor of M and D             */
    PH_SAVE,          /* write the baseline to NVS                     */
    PH_SETTLE,        /* warm the EMAs before detecting                */
    PH_DETECT,        /* the actual job                                */
} phase_t;

static const char *phase_name(phase_t p)
{
    switch (p) {
        case PH_LOCK:   return "lock";
        case PH_LEAVE:  return "leave-room";
        case PH_WARMUP: return "warmup";
        case PH_A:      return "calib-A";
        case PH_SELECT: return "select";
        case PH_B:      return "calib-B";
        case PH_SAVE:   return "save";
        case PH_SETTLE: return "settle";
        case PH_DETECT: return "detect";
        default:        return "?";
    }
}

/* ------------------------------------------------------------------ */
/*  JSON line (Step 11: formatted once, printed exactly as Step 08     */
/*  printed it, and handed to the stream for the 1 Hz JS11 datagram)   */
/* ------------------------------------------------------------------ */
#if CONFIG_CSI_JSON_PERIOD_MS > 0
/* "fw" on the detect line: the app version (at most 16 characters) and the
 * first 4 bytes of the ELF SHA-256, so a lab recording names the image
 * that made it. Built once; '"' and '\\' are replaced, so it is safe inside
 * a JSON string. Line buffer 640 bytes (2026-12-07, D-184; 512 on 12-02,
 * 384 on 12-01, 256 before): the worst detect line, every float at the
 * widest %.2f a float can print (43 chars), a 25-char fw and the
 * D-180/D-181 keys, is 497 characters, 529 with the D-184 keys (L and S
 * are clipped) (test: tools count_lab TestFlogExport); with |sigma| < 1e6
 * about 364. csi_stream.c CS11_JSON_MAX matches. */
static char s_fw[32];

static void fw_init(void)
{
    const esp_app_desc_t *d = esp_app_get_description();
    snprintf(s_fw, sizeof(s_fw), "%.16s %02x%02x%02x%02x", d->version,
             d->app_elf_sha256[0], d->app_elf_sha256[1],
             d->app_elf_sha256[2], d->app_elf_sha256[3]);
    for (char *c = s_fw; *c; c++) {
        if (*c == '"' || *c == '\\' || (unsigned char)*c < 0x20 || (unsigned char)*c > 0x7e) *c = '_';
    }
}

static void json_emit(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
static void json_emit(const char *fmt, ...)
{
    char line[640];
    va_list ap;
    va_start(ap, fmt);
    int n = vsnprintf(line, sizeof(line), fmt, ap);
    va_end(ap);
    if (n < 0) return;
    if (n >= (int)sizeof(line)) n = (int)sizeof(line) - 1;
    printf("JSON %s\n", line);
    stream_publish_json(line, (size_t)n);
}
#endif

/* ------------------------------------------------------------------ */
/*  Status line, every 10 s (Step 11)                                  */
/* ------------------------------------------------------------------ */
static void status_log(void)
{
    static uint32_t prev_fed = 0, prev_skipped = 0;
    stream_stats_t st;
    stream_get_stats(&st);

    char sub[24] = "none";
    if (st.have_sub) {
        const uint8_t *b = (const uint8_t *)&st.sub_ip;
        snprintf(sub, sizeof(sub), "%u.%u.%u.%u:%u", b[0], b[1], b[2], b[3], st.sub_port);
    }
    uint32_t fed = s_fed, skipped = s_skipped;
#if CONFIG_CSI_STREAM_ENABLE
    ESP_LOGI(TAG, "stream: sent %" PRIu32 " dropped %" PRIu32 " subscriber %s "
                  "(ctrl_skipped %" PRIu32 " capped %" PRIu32 " send_err %" PRIu32 " js %" PRIu32
                  " hello_refused %" PRIu32 ") "
                  "| detector fed %" PRIu32 " skipped %" PRIu32 " (src ap %" PRIu32
                  " client %" PRIu32 " other %" PRIu32 ")",
             st.sent, st.dropped, sub, st.ctrl_skipped, st.capped, st.send_err, st.js_sent,
             st.hello_refused, fed, skipped, s_src_ap, s_src_client, s_src_other);
#else
    (void)sub;
    ESP_LOGI(TAG, "stream: off | detector fed %" PRIu32 " skipped %" PRIu32 " (src ap %" PRIu32
                  " client %" PRIu32 " other %" PRIu32 ")",
             fed, skipped, s_src_ap, s_src_client, s_src_other);
#endif
    /* Not measured on silicon yet: record both in TESTING §5 on the first
     * capture before calling either adequate. stack_free 0 = the sender
     * task has not measured itself yet (it does so once a second while a
     * host is subscribed). */
    ESP_LOGI(TAG, "memory: free heap %" PRIu32 " min %" PRIu32 " | stream task stack free %" PRIu32 " B",
             esp_get_free_heap_size(), esp_get_minimum_free_heap_size(), st.stack_free);
#if CONFIG_CSI_FLASH_LOG
    flog_stats_t fl;
    flog_get_stats(&fl);
    ESP_LOGI(TAG, "flash log: %s, sector %" PRIu32 "/%" PRIu32 ", seq %" PRIu32 ", written %" PRIu32
                  ", lost %" PRIu32 ", errors %" PRIu32 ", clock %s",
             fl.on ? "on" : "OFF", fl.next_sector, fl.sectors, fl.seq, fl.written,
             fl.lost, fl.errors, fl.clock ? "set" : "not set");
#endif

    bool known;
    uint8_t b[6], o[6];
    portENTER_CRITICAL(&s_mac_lock);
    known = s_bssid_known;
    memcpy(b, s_bssid, 6);
    memcpy(o, s_last_other, 6);
#if CONFIG_CSI_LLTF_ONLY
    uint8_t c[6];
    memcpy(c, s_last_ctrl, 6);
#endif
    portEXIT_CRITICAL(&s_mac_lock);
#if CONFIG_CSI_LLTF_ONLY
    /* Settles what info->mac holds for an ACK on this chip (unknown). */
    if (s_ctrl_ctr) {
        ESP_LOGI(TAG, "ctrl frames kept from the detector %" PRIu32 " (src == BSSID %" PRIu32
                      ", last src " MACSTR ")", s_ctrl_ctr, s_ctrl_from_ap, MAC2STR(c));
    }
#endif
    /* Frames are arriving but none is from the BSSID: the detector is
     * starved. Most likely the AP sends from a MAC other than its BSSID
     * (multi-BSSID APs can). Name the culprit so the log answers it. */
    if (known && fed == prev_fed && skipped > prev_skipped) {
        ESP_LOGW(TAG, "no CSI from the AP BSSID " MACSTR " in 10 s, %" PRIu32 " frames from others "
                      "(last " MACSTR ") - the detector gets nothing",
                 MAC2STR(b), skipped - prev_skipped, MAC2STR(o));
    }
    prev_fed = fed;
    prev_skipped = skipped;
}

/* ------------------------------------------------------------------ */
/*  Baseline visibility and the nightly re-anchor shadow (D-184,       */
/*  2026-12-07). Log only: nothing here feeds "present", the LED or    */
/*  the stream.                                                        */
/*                                                                     */
/*  BASE (flash record type 8, console line): the active baseline's    */
/*  numbers, after every calibration (source 1, with the mean RSSI and */
/*  noise floor of phase B) and when a stored one is accepted (source  */
/*  0; also after a re-lock). Until now they reached only the console. */
/*                                                                     */
/*  Re-anchor (CONFIG_CSI_REANCHOR_SHADOW, reanchor.h): fed once per   */
/*  detect line with the un-anchored motion_sd as the line prints it   */
/*  (2 decimals); per packet main.c computes                           */
/*  z = (m_sigma - L) / S and three shadow decisions with the live     */
/*  thresholds and hold, logged as "ra" bits:                          */
/*    bit 0  re-anchored motion OR the live static branch (a complete  */
/*           candidate detector; equals "present" while L=0, S=1:      */
/*           ra_sync_identity when an event returns L/S to 0/1)        */
/*    bit 1  re-anchored motion only                                   */
/*    bit 2  un-anchored motion only (the study's control)             */
/*  L, S, the date used and a tag of the baseline (its exact m_mean    */
/*  and m_std) are kept in NVS namespace "csiranc", written only at an */
/*  anchor event (at most once a night), restored only for the same    */
/*  baseline. The "csi"/"baseline" blob is never touched.              */
/* ------------------------------------------------------------------ */
/* The baseline of the last BASE record, for the "status" command: one
 * calibration's numbers, never a mix (PH_SELECT already rewrites
 * s_base.n_selected while the old m/d numbers stay until PH_SAVE; review
 * 2026-12-07). */
static struct {
    bool     ok;                          /* a BASE record with m_std > 0  */
    float    m_mean, m_std, d_mean, d_std;
    unsigned nsel;
} s_base_rec;

static void base_record(unsigned source, bool ok, int rssi_cal, int nf_cal)
{
    s_base_rec.ok     = s_base.m_std > 0.0f;
    s_base_rec.m_mean = s_base.m_mean;
    s_base_rec.m_std  = s_base.m_std;
    s_base_rec.d_mean = s_base.d_mean;
    s_base_rec.d_std  = s_base.d_std;
    s_base_rec.nsel   = s_base.n_selected;
    uint32_t t_ms = (uint32_t)(esp_timer_get_time() / 1000);
    flog_base(t_ms, source, ok, s_base.nsub, s_base.n_selected, s_base.channel, s_base.rate_hz,
              s_base.m_mean, s_base.m_std, s_base.d_mean, s_base.d_std, rssi_cal, nf_cal);
    ESP_LOGI(TAG, "BASE %s%s: %u/%u subcarriers, ch %u, %.1f Hz, M %.4f +/- %.4f, D %.4f +/- %.4f, "
                  "rssi %d, noise floor %d (127 = not known)",
             source ? "calibrated" : "stored baseline accepted", ok ? "" : " (NOT OK)",
             s_base.n_selected, s_base.nsub, s_base.channel, s_base.rate_hz,
             s_base.m_mean, s_base.m_std, s_base.d_mean, s_base.d_std, rssi_cal, nf_cal);
}

#if CONFIG_CSI_REANCHOR_SHADOW
static int64_t unix_now(void)
{
    time_t t = time(NULL);
    return t > 1700000000 ? (int64_t)t : 0;     /* 0 = SNTP has not run */
}

#define RA_K 3
static ranch_t  s_ra;
static bool     s_ra_motion[RA_K], s_ra_present[RA_K];
static int64_t  s_ra_last[RA_K];

#define RANCH_NVS_NS    "csiranc"
#define RANCH_NVS_KEY   "state"
#define RANCH_NVS_MAGIC 0x31414152u      /* "RAA1" */
typedef struct {
    uint32_t magic;
    float    L, S;
    int32_t  used_day;                   /* local day number of the anchor */
    int64_t  t_anchor;                   /* unix s, block end              */
    float    tag_m_mean, tag_m_std;      /* the baseline it belongs to     */
} ranch_nvs_t;
_Static_assert(sizeof(ranch_nvs_t) == 32, "csiranc/state blob is 32 bytes");

static void ra_init(void)
{
    ranch_cfg_t c = { .utc_offset_min = CONFIG_CSI_LOCAL_UTC_OFFSET_MIN,
                      .period_ms = CONFIG_CSI_JSON_PERIOD_MS,
                      .s_ref = CONFIG_CSI_REANCHOR_S_REF_X1000 / 1000.0f };
    ranch_init(&s_ra, &c);
}

static void ra_shadow_reset(void)
{
    memset(s_ra_motion, 0, sizeof(s_ra_motion));
    memset(s_ra_present, 0, sizeof(s_ra_present));
    memset(s_ra_last, 0, sizeof(s_ra_last));
}

/* After an event set L/S back to 0/1 while detecting (a fitting anchor, an
 * nsub change): slot 0 takes the live detector's state and slot 1 slot 2's,
 * so from the next packet on bit 0 == "present" and bit 1 == bit 2 exactly,
 * as the self-check expects (review 2026-12-07). Without this the old
 * hysteresis/hold state could differ for up to the hold time, or longer while
 * motion sits between the release and trigger thresholds. Reads the live
 * variables; writes only the shadow's. */
static void ra_sync_identity(bool motion_flag, int64_t last_trigger, bool present)
{
    s_ra_motion[0]  = motion_flag;
    s_ra_last[0]    = last_trigger;
    s_ra_present[0] = present;
    s_ra_motion[1]  = s_ra_motion[2];
    s_ra_last[1]    = s_ra_last[2];
    s_ra_present[1] = s_ra_present[2];
}

/* per packet: the live rule (hysteresis, static branch, hold) on z */
static void ra_step(float m_sigma, bool static_flag, int64_t now)
{
    float z = ranch_z(&s_ra, m_sigma);
    const float in[RA_K] = { z, z, m_sigma };
    for (unsigned i = 0; i < RA_K; i++) {
        if (!s_ra_motion[i] && in[i] >= THR_MOTION)        s_ra_motion[i] = true;
        else if (s_ra_motion[i] && in[i] < THR_RELEASE)    s_ra_motion[i] = false;
        bool trig = s_ra_motion[i] || (i == 0 && static_flag);
        if (trig) s_ra_last[i] = now;
        s_ra_present[i] = trig || (s_ra_present[i] && s_ra_last[i] &&
                                   (now - s_ra_last[i]) / 1000 < CONFIG_CSI_PRESENCE_HOLD_MS);
    }
}

#if CONFIG_CSI_JSON_PERIOD_MS > 0
static unsigned ra_take(void)
{
    unsigned bits = 0;
    for (unsigned i = 0; i < RA_K; i++) bits |= s_ra_present[i] ? (1u << i) : 0u;
    return bits;
}
#endif

static void ra_store(void)
{
    ranch_nvs_t v = { .magic = RANCH_NVS_MAGIC, .L = s_ra.L, .S = s_ra.S, .used_day = s_ra.used_day,
                      .t_anchor = s_ra.t_anchor, .tag_m_mean = s_base.m_mean, .tag_m_std = s_base.m_std };
    nvs_handle_t h;
    esp_err_t e = nvs_open(RANCH_NVS_NS, NVS_READWRITE, &h);
    if (e == ESP_OK) {
        e = nvs_set_blob(h, RANCH_NVS_KEY, &v, sizeof(v));
        if (e == ESP_OK) e = nvs_commit(h);
        nvs_close(h);
    }
    if (e != ESP_OK) {
        ESP_LOGE(TAG, "re-anchor state not stored: %s", esp_err_to_name(e));
    }
}

/* every queued event -> flash record type 9 + a console line */
static void ra_events(void)
{
    static const char *const KIND[] = { "block", "ANCHOR", "reset", "restored" };
    ranch_ev_t e;
    while (ranch_poll(&s_ra, &e)) {
        uint32_t t_ms = (uint32_t)(esp_timer_get_time() / 1000);
        flog_ranch(t_ms, (uint32_t)e.block_end, e.kind, e.flags, e.n, e.level, e.scale,
                   e.r_mad, e.r_med, e.L, e.S);
        ESP_LOGI(TAG, "re-anchor %s: end %" PRId64 ", flags 0x%02x, n %u, level %.2f, scale %.2f, "
                      "r_mad %.2f, r_med %.2f -> L %.2f, S %.2f (log only)",
                 KIND[e.kind < 4 ? e.kind : 0], e.block_end, e.flags, e.n, e.level, e.scale,
                 e.r_mad, e.r_med, e.L, e.S);
        if (e.kind == RANCH_EV_ANCHOR) {
            ra_store();
        }
    }
}

/* once per boot, when the stored baseline is accepted: restore L/S if
 * they were computed on exactly this baseline; else forget them */
static void ra_load(void)
{
    ranch_nvs_t v;
    size_t sz = sizeof(v);
    nvs_handle_t h;
    if (nvs_open(RANCH_NVS_NS, NVS_READONLY, &h) != ESP_OK) {
        return;                                 /* nothing stored yet */
    }
    esp_err_t e = nvs_get_blob(h, RANCH_NVS_KEY, &v, &sz);
    nvs_close(h);
    if (e != ESP_OK) {
        return;
    }
    bool same = sz == sizeof(v) && v.magic == RANCH_NVS_MAGIC &&
                memcmp(&v.tag_m_mean, &s_base.m_mean, sizeof(float)) == 0 &&
                memcmp(&v.tag_m_std, &s_base.m_std, sizeof(float)) == 0;
    if (same && ranch_restore(&s_ra, v.L, v.S, v.used_day, v.t_anchor, unix_now())) {
        ra_events();
        return;
    }
    ESP_LOGW(TAG, "re-anchor state in NVS belongs to another baseline - erased");
    if (nvs_open(RANCH_NVS_NS, NVS_READWRITE, &h) == ESP_OK) {
        nvs_erase_key(h, RANCH_NVS_KEY);
        nvs_commit(h);
        nvs_close(h);
    }
}
#else
static inline void ra_shadow_reset(void) { }
#endif

/* ------------------------------------------------------------------ */
/*  Shadow motion debounce (CONFIG_CSI_MOTION_SHADOW, 2026-12-01)       */
/*                                                                     */
/*  Log-only. For each N in SH_N the decision the live detector would  */
/*  make if the motion flag needed N consecutive packets at or above   */
/*  THR_MOTION (same release, static branch and hold). Feeds nothing:  */
/*  LED, "present" and the stream are unchanged. N = 1 is the live     */
/*  rule, so bit 0 must always equal "present" (a built-in check).     */
/*  Why: the 2026-11-30 night's false "present" blips came from brief  */
/*  motion spikes (flash log; ~/ESP32C5_CSI_logs/2026-12-01_read).     */
/* ------------------------------------------------------------------ */
#if CONFIG_CSI_MOTION_SHADOW
static const uint8_t SH_N[] = { 1, 2, 3, 5, 8 };
#define SH_K (sizeof(SH_N) / sizeof(SH_N[0]))
static uint16_t s_sh_run;                 /* packets in a row >= THR_MOTION */
static bool     s_sh_motion[SH_K], s_sh_present[SH_K];
static int64_t  s_sh_last[SH_K];
static float    s_sh_mmax = -1e9f;        /* max m_sigma since the last JSON */
/* D-181 packet diagnostics since the last JSON line */
typedef struct {
    uint16_t np, n_rx, n_end, n_inv;   /* packets, and per quality bit     */
    float    mr;                       /* max raw (unsmoothed) M, sigma    */
    uint8_t  pk_q, pk_bb, pk_rate;     /* that packet's q, format, rate    */
    uint16_t pk_len;                   /* and sig_len                      */
} pkt_diag_t;
static pkt_diag_t s_pd = { .mr = -1e9f };

static void diag_step(const csi_raw_t *r, float raw_sigma)
{
    if (s_pd.np < 65535) s_pd.np++;
    if ((r->q & Q_RX_STATE)  && s_pd.n_rx  < 65535) s_pd.n_rx++;
    if ((r->q & Q_RXEND)     && s_pd.n_end < 65535) s_pd.n_end++;
    if ((r->q & Q_EST_INVAL) && s_pd.n_inv < 65535) s_pd.n_inv++;
    if (raw_sigma > s_pd.mr) {
        s_pd.mr = raw_sigma;
        s_pd.pk_q = r->q; s_pd.pk_bb = r->bb; s_pd.pk_rate = r->rate; s_pd.pk_len = r->sig_len;
    }
}

static void shadow_reset(void)
{
    ra_shadow_reset();
    s_sh_run = 0;
    memset(s_sh_motion, 0, sizeof(s_sh_motion));
    memset(s_sh_present, 0, sizeof(s_sh_present));
    memset(s_sh_last, 0, sizeof(s_sh_last));
}

static void shadow_step(float m_sigma, bool static_flag, int64_t now)
{
    s_sh_run = (m_sigma >= THR_MOTION) ? (s_sh_run < 60000 ? s_sh_run + 1 : s_sh_run) : 0;
    if (m_sigma > s_sh_mmax) s_sh_mmax = m_sigma;
    for (unsigned i = 0; i < SH_K; i++) {
        if (!s_sh_motion[i] && s_sh_run >= SH_N[i])          s_sh_motion[i] = true;
        else if (s_sh_motion[i] && m_sigma < THR_RELEASE)     s_sh_motion[i] = false;
        bool trig = s_sh_motion[i] || static_flag;
        if (trig) s_sh_last[i] = now;
        s_sh_present[i] = trig || (s_sh_present[i] && s_sh_last[i] &&
                                   (now - s_sh_last[i]) / 1000 < CONFIG_CSI_PRESENCE_HOLD_MS);
    }
}

#if CONFIG_CSI_JSON_PERIOD_MS > 0
/* bits 0..4 = shadow present for N = 1, 2, 3, 5, 8; resets the max */
static unsigned shadow_take(float *m_max)
{
    unsigned bits = 0;
    for (unsigned i = 0; i < SH_K; i++) bits |= s_sh_present[i] ? (1u << i) : 0u;
    *m_max = s_sh_mmax;
    s_sh_mmax = -1e9f;
    return bits;
}
#endif
#else
static inline void shadow_reset(void) { }
#endif

static void pipeline_task(void *arg)
{
    csi_raw_t r;
    phase_t   phase = PH_LOCK;
    int64_t   phase_start = esp_timer_get_time();
    uint32_t  phase_packets = 0;

    float alpha_fast = 0.1f, alpha_slow = 0.001f;
    float rate_hz    = 1000.0f / CONFIG_CSI_PING_INTERVAL_MS;
    bool  ema_init   = false;

    float live_m = 0.0f, live_d = 0.0f;
    bool  live_init = false;

    bool     motion_flag = false, present = false;
    int64_t  static_since = 0, last_trigger = 0;
    int64_t  present_since = 0;         /* start of the current PRESENT episode */
    bool     freeze_expired_logged = false;
    uint32_t accepted = 0, wrong_shape = 0;

    /* no-CSI watchdog: without it a dropped link or a CSI shape change
     * freezes the last decision - possibly PRESENT, LED on - forever. */
    int64_t  last_accepted = esp_timer_get_time();
    bool     no_csi = false, reseed_fast = false;

#if CONFIG_CSI_JSON_PERIOD_MS > 0
    int64_t next_json  = esp_timer_get_time() + 1000000;
#endif
    int64_t next_human = esp_timer_get_time() + 250000;
    int64_t next_log   = esp_timer_get_time() + 1000000;
    int64_t next_status = esp_timer_get_time() + 10000000;   /* Step 11 */
#if CONFIG_CSI_REANCHOR_SHADOW
    ra_init();
    bool ra_loaded = false;
#endif

    while (1) {
        /* ---- recalibrate on a long button press ----
         * phase is tested FIRST so the hold timer only advances while we are
         * actually detecting. Otherwise a hold that crosses 2 s during a
         * calibration phase would latch 'fired' and be silently swallowed,
         * and no later press would produce another event until release. */
        bool by_button = phase == PH_DETECT && button_held_2s();
        /* ---- or at the clock time set over Wi-Fi (csi_ctl.h, D-183) ----
         * No countdown: the time itself was chosen for an empty room. */
        bool by_clock = !by_button && (phase == PH_DETECT || phase == PH_LEAVE) && !no_csi &&
                        ctl_cal_due();
        if (by_button || by_clock) {
            ESP_LOGW(TAG, "%s - recalibrating. LEAVE THE ROOM.",
                     by_button ? "button held" : "scheduled calibration");
            present      = false;
            motion_flag  = false;
            static_since = 0;
            last_trigger = 0;
            shadow_reset();
            led_set(false);
            /* Re-seed the EMAs from the next packet. Carrying s_fast/s_slow
             * over from the old room state would make phase A's statistics
             * start from a warm-but-wrong reference and phase B measure
             * deviation against a pre-recalibration baseline. */
            ema_init  = false;
            live_init = false;
            phase = by_clock ? PH_WARMUP : PH_LEAVE;
            phase_start = esp_timer_get_time();
            phase_packets = 0;
        }

        /* ---- Step 11: the station roamed to another BSSID ----
         * The input filter now passes the new AP's frames, but the baseline
         * was measured on the old one (and maybe another channel). Drop the
         * decision and re-lock: PH_LOCK re-checks shape and channel against
         * the stored baseline (D-168). It does NOT know the BSSID, so after a
         * same-channel roam with the same shape it reuses the OLD AP's
         * baseline: recalibrate if the board stays on the new AP. The JSON
         * line reports state "lock" meanwhile, so the host sees it. */
        if (s_bssid_changed && phase == PH_DETECT) {
            s_bssid_changed = false;
            ESP_LOGW(TAG, "BSSID changed - re-locking the CSI shape; presence UNKNOWN until detecting again");
            present = motion_flag = false;
            static_since = last_trigger = 0;
            shadow_reset();
            led_set(false);
            ema_init = live_init = false;
            no_csi = reseed_fast = false;
            s_observed = 0;
            s_shape_n = 0;
            phase = PH_LOCK;
            phase_start = esp_timer_get_time();
            phase_packets = 0;
        }

        if (xQueueReceive(s_raw_q, &r, pdMS_TO_TICKS(100)) != pdTRUE) {
            goto periodic;
        }

        /* ================= PH_LOCK ================= */
        if (phase == PH_LOCK) {
            shape_observe(&r);
            if (++s_observed >= CONFIG_CSI_LOCK_PACKETS) {
                float share = shape_lock(&r);
                ESP_LOGW(TAG, "CSI shape locked: %u bytes, %d subcarriers, fwi=%u, ch=%u (%.1f%%)",
                         s_locked_len, s_locked_nsub, s_locked_fwi, s_locked_ch, share);
                if (share < 90.0f) {
                    ESP_LOGE(TAG, "Only %.1f%% dominant - enable 'Capture L-LTF only'.", share);
                }

                /* Does the stored baseline still apply? A baseline pictures
                 * one channel's subcarriers, so one from another channel is
                 * stale even when the shape matches (docs/DECISIONS.md D-168;
                 * channel 0 on either side = not known, accepted). */
                bool shape_ok = s_have_baseline &&
                                s_base.csi_len == s_locked_len &&
                                s_base.nsub    == (uint16_t)s_locked_nsub &&
                                s_base.fwi     == s_locked_fwi &&
                                s_base.n_selected >= 8 &&
                                s_base.m_std > 0.0f;
                bool same_ch  = s_base.channel == 0 || s_locked_ch == 0 ||
                                s_base.channel == s_locked_ch;
                bool usable   = shape_ok && same_ch;

#if CONFIG_CSI_FORCE_RECALIBRATE
                if (usable) {
                    ESP_LOGW(TAG, "CSI_FORCE_RECALIBRATE is set - ignoring stored baseline.");
                }
                usable = false;
#endif
                if (usable) {
                    rate_hz    = s_base.rate_hz;
                    alpha_fast = 1.0f - expf(-1.0f / (rate_hz * TAU_FAST_S));
                    alpha_slow = 1.0f - expf(-1.0f / (rate_hz * TAU_SLOW_S));
                    ESP_LOGW(TAG, "baseline OK (%u subcarriers, %.1f Hz) - settling then detecting",
                             s_base.n_selected, rate_hz);
                    base_record(0, true, 127, 127);          /* D-184, log only */
#if CONFIG_CSI_REANCHOR_SHADOW
                    if (!ra_loaded) {
                        ra_loaded = true;
                        ra_load();
                    }
#endif
                    phase = PH_SETTLE;
                } else {
                    if (!s_have_baseline) {
                        ESP_LOGW(TAG, "no stored baseline - calibrating");
                    } else if (shape_ok && !same_ch) {
                        ESP_LOGW(TAG, "stored baseline was calibrated on channel %u, now channel %u - "
                                      "recalibrating", s_base.channel, s_locked_ch);
                    } else if (shape_ok) {
                        /* Only reachable with CONFIG_CSI_FORCE_RECALIBRATE. */
                        ESP_LOGW(TAG, "recalibrating (CSI_FORCE_RECALIBRATE)");
                    } else {
                        ESP_LOGW(TAG, "stored baseline does not match this CSI shape - recalibrating");
                    }
                    phase = PH_LEAVE;
                }
                phase_start = esp_timer_get_time();
                phase_packets = 0;
            }
            goto periodic;
        }

        /* Every phase past LOCK requires the locked shape. */
        if (r.len != s_locked_len) {
            wrong_shape++;
            goto periodic;
        }
        accepted++;
        phase_packets++;
        last_accepted = esp_timer_get_time();
        if (no_csi) {
            no_csi      = false;
            reseed_fast = true;     /* s_fast is stale after the gap */
            live_init   = false;
            ESP_LOGW(TAG, "CSI flowing again - detecting");
        }

        /* ---- amplitude + normalise ---- */
        {
            int off  = s_locked_fwi ? 4 : 0;
            int nsub = s_locked_nsub;
            for (int k = 0; k < nsub; k++) {
                s_amp[k] = csi_amp(r.buf, off, k);
            }
            float med = median_of(s_amp, nsub, s_scratch);
            if (med < 1.0f) med = 1.0f;
            for (int k = 0; k < nsub; k++) {
                s_na[k] = s_amp[k] / med;
            }

            /* Seeding: the fast EMA always starts from the first packet.
             * The slow EMA - the empty-room reference the static branch
             * compares against - starts from the STORED empty-room mean
             * when a baseline was just accepted (PH_SETTLE). Seeding it
             * from the first packet meant a boot with someone in the room
             * took that person as "empty", and even an empty boot left D
             * inflated for minutes while a one-packet seed decayed on a
             * 60 s time constant. A fresh calibration re-seeds it from the
             * new mu in PH_SELECT, before phase B measures d_mean/d_std. */
            if (!ema_init) {
                for (int k = 0; k < nsub; k++) {
                    s_fast[k] = s_na[k];
                    s_slow[k] = (phase == PH_SETTLE) ? s_base.mu[k] : s_na[k];
                }
                ema_init = true;
            } else if (reseed_fast) {
                for (int k = 0; k < nsub; k++) { s_fast[k] = s_na[k]; }
                reseed_fast = false;
            } else {
                /* Freeze the slow reference while PRESENT. If it keeps
                 * adapting, it absorbs a person within about a minute (a
                 * still person then reads "clear") and reports their
                 * DEPARTURE as a change as large as their arrival -
                 * PRESENT for 1-2 minutes in an empty room. The cap stops
                 * a genuine change made while someone was present (a moved
                 * chair) from holding PRESENT forever. Residual: a still
                 * person who never crosses a threshold is still absorbed,
                 * on the 60 s time constant. */
                int64_t now_us = esp_timer_get_time();
                bool freeze_slow = (phase == PH_DETECT) && present &&
                    (CONFIG_CSI_SLOW_FREEZE_MAX_S == 0 ||
                     (now_us - present_since) < (int64_t)CONFIG_CSI_SLOW_FREEZE_MAX_S * 1000000);
                if (phase == PH_DETECT && present && !freeze_slow && !freeze_expired_logged) {
                    freeze_expired_logged = true;
                    ESP_LOGW(TAG, "PRESENT for over %d s - letting the empty-room reference adapt again",
                             CONFIG_CSI_SLOW_FREEZE_MAX_S);
                }
                for (int k = 0; k < nsub; k++) {
                    s_fast[k] += alpha_fast * (s_na[k] - s_fast[k]);
                    if (!freeze_slow) {
                        s_slow[k] += alpha_slow * (s_na[k] - s_slow[k]);
                    }
                }
            }
        }

        float elapsed = (esp_timer_get_time() - phase_start) / 1e6f;
        int   nsub    = s_locked_nsub;

        if (phase != PH_DETECT) rgb_led_show(RGB_CAL);       /* D-186, display only */

        switch (phase) {

        /* ================= PH_LEAVE ================= */
        case PH_LEAVE:
            /* A scheduled calibration replaces the countdown (by_clock above). */
            if (elapsed >= CONFIG_CSI_CAL_LEAVE_ROOM_S && ctl_cal_wait_s() < 0) {
                phase = PH_WARMUP;
                phase_start = esp_timer_get_time();
                phase_packets = 0;
                ESP_LOGW(TAG, "calibration starting - stay out of the room");
            }
            break;

        /* ================= PH_WARMUP ================= */
        case PH_WARMUP:
            if (elapsed >= CONFIG_CSI_CAL_WARMUP_S) {
                rate_hz = phase_packets / elapsed;
                if (rate_hz < 1.0f) rate_hz = 1.0f;
                alpha_fast = 1.0f - expf(-1.0f / (rate_hz * TAU_FAST_S));
                alpha_slow = 1.0f - expf(-1.0f / (rate_hz * TAU_SLOW_S));
                ESP_LOGI(TAG, "measured %.1f CSI packets/s", rate_hz);

                memset(s_a_mean, 0, sizeof(s_a_mean));
                memset(s_a_m2, 0, sizeof(s_a_m2));
                s_a_n = 0;
                phase = PH_A;
                phase_start = esp_timer_get_time();
                phase_packets = 0;
            }
            break;

        /* ================= PH_A ================= */
        case PH_A:
            s_a_n++;
            for (int k = 0; k < nsub; k++) {
                double x  = s_na[k];
                double d1 = x - s_a_mean[k];
                s_a_mean[k] += d1 / s_a_n;
                s_a_m2[k]   += d1 * (x - s_a_mean[k]);
            }
            if (elapsed >= CONFIG_CSI_CAL_PHASE_A_S) {
                phase = PH_SELECT;
            }
            break;

        /* ================= PH_SELECT ================= */
        case PH_SELECT: {
            int   n_sel   = 0;
            float min_amp = CONFIG_CSI_SELECT_MIN_AMP / 100.0f;
            for (int k = 0; k < nsub; k++) {
                s_base.mu[k]    = (float)s_a_mean[k];
                s_base.sigma[k] = (s_a_n > 1) ? sqrtf((float)(s_a_m2[k] / (s_a_n - 1))) : 0.0f;
                if (s_base.sigma[k] < SIGMA_FLOOR) s_base.sigma[k] = SIGMA_FLOOR;
                s_base.selected[k] = (s_base.mu[k] >= min_amp) ? 1 : 0;
                if (s_base.selected[k]) n_sel++;
            }
            s_base.n_selected = n_sel;

            /* Re-seed the slow EMA at the empty-room mean before phase B.
             * Until now it has been dragging along whatever it saw first -
             * often the user, still walking out - and on a 60 s time
             * constant that leftover would inflate D through phase B and
             * bake a too-high d_mean/d_std into the baseline. */
            for (int k = 0; k < nsub; k++) {
                s_slow[k] = s_base.mu[k];
            }
            ESP_LOGI(TAG, "using %d of %d subcarriers", n_sel, nsub);
            if (n_sel < 8) {
                ESP_LOGE(TAG, "only %d usable subcarriers - lower CSI_SELECT_MIN_AMP", n_sel);
            }
            s_m_mean = s_m_m2 = s_d_mean = s_d_m2 = 0;
            s_b_n = 0;
            s_b_rssi_sum = s_b_nf_sum = 0;
            s_b_rf_n = 0;
            phase = PH_B;
            phase_start = esp_timer_get_time();
            phase_packets = 0;
            break;
        }

        /* ================= PH_B ================= */
        case PH_B: {
            float sm = 0, sd = 0;
            int   cnt = 0;
            for (int k = 0; k < nsub; k++) {
                if (!s_base.selected[k]) continue;
                float sg = s_base.sigma[k];
                sm += fabsf(s_na[k]   - s_fast[k]) / sg;
                sd += fabsf(s_fast[k] - s_slow[k]) / sg;
                cnt++;
            }
            if (cnt > 0) {
                float M = sm / cnt, D = sd / cnt;
                /* smooth first, then accumulate - see METRIC_SMOOTH above */
                if (!live_init) { live_m = M; live_d = D; live_init = true; }
                live_m += METRIC_SMOOTH * (M - live_m);
                live_d += METRIC_SMOOTH * (D - live_d);
                s_b_n++;
                double e1 = live_m - s_m_mean;
                s_m_mean += e1 / s_b_n; s_m_m2 += e1 * (live_m - s_m_mean);
                double e2 = live_d - s_d_mean;
                s_d_mean += e2 / s_b_n; s_d_m2 += e2 * (live_d - s_d_mean);
            }
            s_b_rssi_sum += r.rssi;          /* D-184: BASE record only */
            s_b_nf_sum   += r.nf;
            s_b_rf_n++;
            if (elapsed >= CONFIG_CSI_CAL_PHASE_B_S) {
                phase = PH_SAVE;
            }
            break;
        }

        /* ================= PH_SAVE ================= */
        case PH_SAVE: {
            s_base.magic   = CSI_BASELINE_MAGIC;
            s_base.version = CSI_BASELINE_VERSION;
            s_base.csi_len = s_locked_len;
            s_base.nsub    = nsub;
            s_base.fwi     = s_locked_fwi;
            /* The channel this calibration ran on. s_locked_ch is only the
             * boot channel: Step 08 does not follow a channel change after
             * lock, and PH_LOCK compares this stamp (D-168). */
            s_base.channel = r.channel ? r.channel : s_locked_ch;
            s_base.rate_hz = rate_hz;
            s_base.m_mean  = (float)s_m_mean;
            s_base.m_std   = (s_b_n > 1) ? sqrtf((float)(s_m_m2 / (s_b_n - 1))) : 0.0f;
            s_base.d_mean  = (float)s_d_mean;
            s_base.d_std   = (s_b_n > 1) ? sqrtf((float)(s_d_m2 / (s_b_n - 1))) : 0.0f;

            esp_err_t err = baseline_save(&s_base);
            s_have_baseline = (err == ESP_OK);

            ESP_LOGW(TAG, "=================================================");
            ESP_LOGW(TAG, " CALIBRATED (%s)", esp_err_to_name(err));
            ESP_LOGW(TAG, "   subcarriers %u/%u, %.1f Hz, channel %u",
                     s_base.n_selected, s_base.nsub, s_base.rate_hz, s_base.channel);
            ESP_LOGW(TAG, "   empty M %.4f +/- %.4f   D %.4f +/- %.4f",
                     s_base.m_mean, s_base.m_std, s_base.d_mean, s_base.d_std);
            ESP_LOGW(TAG, "   trigger at M > %.4f, D > %.4f sustained %d ms",
                     s_base.m_mean + THR_MOTION * s_base.m_std,
                     s_base.d_mean + THR_STATIC * s_base.d_std,
                     CONFIG_CSI_STATIC_SUSTAIN_MS);
            ESP_LOGW(TAG, " DETECTING NOW - walk in and watch it fire.");
            ESP_LOGW(TAG, "=================================================");

            if (s_base.m_std <= 0.0f) {
                ESP_LOGE(TAG, "m_std is zero - calibration did not see enough packets.");
            }
            bool cal_ok = err == ESP_OK && s_base.m_std > 0.0f && s_base.n_selected >= 8;
            ctl_cal_done(cal_ok);
            /* D-184, log only: the new baseline's numbers, and the shadow
             * re-anchor starts again from L = 0, S = 1. */
            base_record(1, cal_ok,
                        s_b_rf_n ? (int)lroundf((float)s_b_rssi_sum / (float)s_b_rf_n) : 127,
                        s_b_rf_n ? (int)lroundf((float)s_b_nf_sum / (float)s_b_rf_n) : 127);
#if CONFIG_CSI_REANCHOR_SHADOW
            ranch_reset(&s_ra, unix_now());
            ra_events();
#endif

            live_init = false;
            phase = PH_DETECT;
            phase_start = esp_timer_get_time();
            break;
        }

        /* ================= PH_SETTLE ================= */
        case PH_SETTLE:
            if (elapsed >= CONFIG_CSI_CAL_WARMUP_S) {
                ESP_LOGW(TAG, "detecting");
                live_init = false;
                phase = PH_DETECT;
                phase_start = esp_timer_get_time();
            }
            break;

        /* ================= PH_DETECT ================= */
        case PH_DETECT: {
            float sm = 0, sd = 0;
            int   cnt = 0;
            for (int k = 0; k < nsub; k++) {
                if (!s_base.selected[k]) continue;
                float sg = s_base.sigma[k];
                sm += fabsf(s_na[k]   - s_fast[k]) / sg;
                sd += fabsf(s_fast[k] - s_slow[k]) / sg;
                cnt++;
            }
            if (cnt == 0) break;

            float M = sm / cnt, D = sd / cnt;
            if (!live_init) { live_m = M; live_d = D; live_init = true; }
            live_m += METRIC_SMOOTH * (M - live_m);
            live_d += METRIC_SMOOTH * (D - live_d);

            float m_sigma = (s_base.m_std > 0) ? (live_m - s_base.m_mean) / s_base.m_std : 0.0f;
            float d_sigma = (s_base.d_std > 0) ? (live_d - s_base.d_mean) / s_base.d_std : 0.0f;

            int64_t now = esp_timer_get_time();

            /* motion branch, hysteresis */
            if (!motion_flag && m_sigma >= THR_MOTION)      motion_flag = true;
            else if (motion_flag && m_sigma < THR_RELEASE)  motion_flag = false;

            /* static branch, must be sustained */
            bool static_flag = false;
            if (d_sigma >= THR_STATIC) {
                if (static_since == 0) static_since = now;
                else if ((now - static_since) / 1000 >= CONFIG_CSI_STATIC_SUSTAIN_MS) static_flag = true;
            } else {
                static_since = 0;
            }

            bool trigger = motion_flag || static_flag;
            if (trigger) last_trigger = now;

            bool new_present = trigger ||
                (present && last_trigger &&
                 (now - last_trigger) / 1000 < CONFIG_CSI_PRESENCE_HOLD_MS);
#if CONFIG_CSI_MOTION_SHADOW
            shadow_step(m_sigma, static_flag, now);
            diag_step(&r, (s_base.m_std > 0) ? (M - s_base.m_mean) / s_base.m_std : 0.0f);
#endif
#if CONFIG_CSI_REANCHOR_SHADOW
            ra_step(m_sigma, static_flag, now);       /* D-184, log only */
#endif

            if (new_present != present) {
                present = new_present;
                if (present) {
                    present_since = now;
                    freeze_expired_logged = false;
                }
                led_set(present);
                ESP_LOGW(TAG, ">>> %s  (motion %.1f sd, deviation %.1f sd)",
                         present ? "HUMAN DETECTED" : "room clear", m_sigma, d_sigma);
            }
            rgb_led_show(motion_flag ? RGB_MOTION : present ? RGB_STILL : RGB_EMPTY);   /* D-186 */

            int level = (int)(m_sigma * 100.0f / THR_MOTION);
            if (level < 0)   level = 0;
            if (level > 999) level = 999;

#if CONFIG_CSI_JSON_PERIOD_MS > 0
            if (now >= next_json) {
                next_json = now + CONFIG_CSI_JSON_PERIOD_MS * 1000LL;
                /* Step 08's keys, then Step 11's "fw" after the last one
                 * (JSON keys are append-only). */
#if CONFIG_CSI_MOTION_SHADOW
                /* Step 11 shadow keys after "fw" (append-only): "m_max" =
                 * max motion_sd since the previous line, "sh" = shadow
                 * present bits for N = 1, 2, 3, 5, 8 (bit 0 == present). */
                float m_max;
                unsigned sh = shadow_take(&m_max);
                pkt_diag_t pd = s_pd;
                s_pd = (pkt_diag_t){ .mr = -1e9f };
                /* D-181 keys after "sh" (append-only): packets since the
                 * previous line, per quality bit, the max raw (unsmoothed)
                 * M in sigma and that packet's q / bb_format / rate /
                 * sig_len. Logged only. */
#if CONFIG_CSI_REANCHOR_SHADOW
                /* D-184 keys after "pk_len" (append-only): the L and S this
                 * line's re-anchored decisions used, and the "ra" bits.
                 * L is clipped to [-4, 6] and S to [0.5, 2] (reanchor.c),
                 * so they add at most 32 characters. */
                float ra_L = s_ra.L, ra_S = s_ra.S;
                unsigned ra = ra_take();
                json_emit("{\"t_ms\":%" PRIu32 ",\"state\":\"detect\",\"present\":%d,"
                          "\"motion_sd\":%.2f,\"dev_sd\":%.2f,\"level\":%d,"
                          "\"rssi\":%d,\"rate_hz\":%.1f,\"nsub\":%u,\"fw\":\"%s\","
                          "\"m_max\":%.2f,\"sh\":%u,\"np\":%u,\"n_rx\":%u,\"n_end\":%u,"
                          "\"n_inv\":%u,\"mr_max\":%.2f,\"pk_q\":%u,\"pk_bb\":%u,"
                          "\"pk_rate\":%u,\"pk_len\":%u,\"ra_L\":%.2f,\"ra_S\":%.2f,\"ra\":%u}",
                          (uint32_t)(now / 1000), present ? 1 : 0,
                          m_sigma, d_sigma, level, r.rssi, rate_hz, s_base.n_selected, s_fw,
                          m_max, sh, pd.np, pd.n_rx, pd.n_end, pd.n_inv, pd.mr,
                          pd.pk_q, pd.pk_bb, pd.pk_rate, pd.pk_len, ra_L, ra_S, ra);
                flog_detect4((uint32_t)(now / 1000), present, m_sigma, d_sigma, level,
                             r.rssi, rate_hz, s_base.n_selected, m_max, sh,
                             pd.np, pd.n_rx, pd.n_end, pd.n_inv, pd.mr,
                             pd.pk_q, pd.pk_bb, pd.pk_rate, pd.pk_len, ra_L, ra_S, ra);
                /* after the line: an anchor found now applies from the
                 * next packet on. The module sees motion_sd as this line
                 * prints it (2 decimals, ranch_round2), so a replay of the
                 * exported lines sees the same values; the per-packet z
                 * uses the unrounded m_sigma. */
                ranch_feed(&s_ra, unix_now(), ranch_round2(m_sigma), s_base.n_selected);
                ra_events();
                if (s_ra.L == 0.0f && s_ra.S == 1.0f && (ra_L != 0.0f || ra_S != 1.0f)) {
                    ra_sync_identity(motion_flag, last_trigger, present);
                }
#else
                json_emit("{\"t_ms\":%" PRIu32 ",\"state\":\"detect\",\"present\":%d,"
                          "\"motion_sd\":%.2f,\"dev_sd\":%.2f,\"level\":%d,"
                          "\"rssi\":%d,\"rate_hz\":%.1f,\"nsub\":%u,\"fw\":\"%s\","
                          "\"m_max\":%.2f,\"sh\":%u,\"np\":%u,\"n_rx\":%u,\"n_end\":%u,"
                          "\"n_inv\":%u,\"mr_max\":%.2f,\"pk_q\":%u,\"pk_bb\":%u,"
                          "\"pk_rate\":%u,\"pk_len\":%u,\"ra_L\":null,\"ra_S\":null,\"ra\":null}",
                          (uint32_t)(now / 1000), present ? 1 : 0,
                          m_sigma, d_sigma, level, r.rssi, rate_hz, s_base.n_selected, s_fw,
                          m_max, sh, pd.np, pd.n_rx, pd.n_end, pd.n_inv, pd.mr,
                          pd.pk_q, pd.pk_bb, pd.pk_rate, pd.pk_len);
                flog_detect3((uint32_t)(now / 1000), present, m_sigma, d_sigma, level,
                             r.rssi, rate_hz, s_base.n_selected, m_max, sh,
                             pd.np, pd.n_rx, pd.n_end, pd.n_inv, pd.mr,
                             pd.pk_q, pd.pk_bb, pd.pk_rate, pd.pk_len);
#endif
#else
                /* The D-180, D-181 and D-184 keys as null: the key set
                 * never depends on Kconfig (ARCHITECTURE §7.1 item 3). */
                json_emit("{\"t_ms\":%" PRIu32 ",\"state\":\"detect\",\"present\":%d,"
                          "\"motion_sd\":%.2f,\"dev_sd\":%.2f,\"level\":%d,"
                          "\"rssi\":%d,\"rate_hz\":%.1f,\"nsub\":%u,\"fw\":\"%s\","
                          "\"m_max\":null,\"sh\":null,\"np\":null,\"n_rx\":null,"
                          "\"n_end\":null,\"n_inv\":null,\"mr_max\":null,\"pk_q\":null,"
                          "\"pk_bb\":null,\"pk_rate\":null,\"pk_len\":null,\"ra_L\":null,"
                          "\"ra_S\":null,\"ra\":null}",
                          (uint32_t)(now / 1000), present ? 1 : 0,
                          m_sigma, d_sigma, level, r.rssi, rate_hz, s_base.n_selected, s_fw);
                flog_detect((uint32_t)(now / 1000), present, m_sigma, d_sigma, level,
                            r.rssi, rate_hz, s_base.n_selected);
#endif
            }
#endif

#if CONFIG_CSI_HUMAN_READABLE
            if (now >= next_human) {
                next_human = now + 250000;
                char bar[41];
                int fill = (int)(m_sigma * 40.0f / (THR_MOTION * 2.0f));
                if (fill < 0)  fill = 0;
                if (fill > 40) fill = 40;
                memset(bar, '#', fill);
                memset(bar + fill, '.', 40 - fill);
                bar[40] = 0;
                printf("%-8s |%s| motion %6.1f sd  dev %6.1f sd  level %3d%%  rssi %d\n",
                       present ? "PRESENT" : "empty", bar, m_sigma, d_sigma, level, r.rssi);
            }
#endif
            break;
        }

        default:
            break;
        }

periodic:
        /* ---- no-CSI watchdog (detect phase only) ---- */
        if (phase == PH_DETECT && !no_csi &&
            (esp_timer_get_time() - last_accepted) / 1000 >= CONFIG_CSI_NO_CSI_TIMEOUT_MS) {
            no_csi       = true;
            motion_flag  = false;
            static_since = 0;
            last_trigger = 0;
            shadow_reset();
            if (present) {
                present = false;
                led_set(false);
            }
            ESP_LOGW(TAG, ">>> no usable CSI for %d ms - link down or CSI shape changed. "
                          "Presence UNKNOWN, reporting clear.", CONFIG_CSI_NO_CSI_TIMEOUT_MS);
        }
#if CONFIG_CSI_JSON_PERIOD_MS > 0
        if (no_csi && esp_timer_get_time() >= next_json) {
            next_json = esp_timer_get_time() + CONFIG_CSI_JSON_PERIOD_MS * 1000LL;
            json_emit("{\"t_ms\":%" PRIu32 ",\"state\":\"no_csi\",\"present\":0}",
                      (uint32_t)(esp_timer_get_time() / 1000));
            flog_state((uint32_t)(esp_timer_get_time() / 1000), "no_csi", -1);
        }
#endif

        if (esp_timer_get_time() >= next_status) {
            next_status = esp_timer_get_time() + 10000000;
            status_log();
        }

        if (esp_timer_get_time() >= next_log) {
            next_log = esp_timer_get_time() + 1000000;
#if CONFIG_CSI_REMOTE_CTL
            bool det = phase == PH_DETECT && !no_csi && live_init;
            ctl_set_state(&(ctl_state_t){
                .phase = no_csi ? "no_csi" : phase_name(phase),
                .busy = phase == PH_WARMUP || phase == PH_A || phase == PH_SELECT ||
                        phase == PH_B || phase == PH_SAVE,
                .csi = accepted > 0 && esp_timer_get_time() - last_accepted < 2000000,
                .present = present,
                .remaining_s = phase == PH_LEAVE ? (ctl_cal_wait_s() >= 0 ? ctl_cal_wait_s()
                    : CONFIG_CSI_CAL_LEAVE_ROOM_S - (int)((esp_timer_get_time() - phase_start) / 1000000)) : -1,
                .motion_sd = det && s_base.m_std > 0 ? (live_m - s_base.m_mean) / s_base.m_std : 0.0f,
                .dev_sd = det && s_base.d_std > 0 ? (live_d - s_base.d_mean) / s_base.d_std : 0.0f,
                .rate_hz = rate_hz, .rssi = accepted ? r.rssi : 0, .nsub = s_base.n_selected,
                /* D-184: the baseline of the last BASE record (none before
                 * the first one; during a calibration still the previous
                 * one, whole; "busy" says a calibration is running) */
                .base_ok = s_base_rec.ok,
                .base_m_mean = s_base_rec.m_mean, .base_m_std = s_base_rec.m_std,
                .base_d_mean = s_base_rec.d_mean, .base_d_std = s_base_rec.d_std,
                .base_nsel = s_base_rec.nsel,
#if CONFIG_CSI_REANCHOR_SHADOW
                .ra_on = true, .ra_L = s_ra.L, .ra_S = s_ra.S, .ra_t = s_ra.t_anchor,
#endif
            });
#endif
            if (phase != PH_DETECT) {
                float el = (esp_timer_get_time() - phase_start) / 1e6f;
                int remain = 0;
                switch (phase) {
                    case PH_LOCK:   remain = 0; break;
                    case PH_LEAVE:  remain = ctl_cal_wait_s() >= 0 ? ctl_cal_wait_s()
                                           : CONFIG_CSI_CAL_LEAVE_ROOM_S - (int)el; break;
                    case PH_WARMUP: remain = CONFIG_CSI_CAL_WARMUP_S     - (int)el; break;
                    case PH_A:      remain = CONFIG_CSI_CAL_PHASE_A_S    - (int)el; break;
                    case PH_B:      remain = CONFIG_CSI_CAL_PHASE_B_S    - (int)el; break;
                    case PH_SETTLE: remain = CONFIG_CSI_CAL_WARMUP_S     - (int)el; break;
                    default: break;
                }
                if (phase == PH_LOCK) {
                    ESP_LOGI(TAG, "[%s] %d/%d packets",
                             phase_name(phase), s_observed, CONFIG_CSI_LOCK_PACKETS);
                } else {
                    ESP_LOGI(TAG, "[%s] %d s left, %" PRIu32 " packets",
                             phase_name(phase), remain > 0 ? remain : 0, phase_packets);
                }
#if CONFIG_CSI_JSON_PERIOD_MS > 0
                json_emit("{\"t_ms\":%" PRIu32 ",\"state\":\"%s\",\"present\":0,"
                          "\"remaining_s\":%d}",
                          (uint32_t)(esp_timer_get_time() / 1000),
                          phase_name(phase), remain > 0 ? remain : 0);
                flog_state((uint32_t)(esp_timer_get_time() / 1000), phase_name(phase),
                           remain > 0 ? remain : 0);
#endif
            } else if (wrong_shape > accepted && accepted > 0) {
                ESP_LOGW(TAG, "most packets have the wrong CSI shape (%" PRIu32 " vs %" PRIu32 ")",
                         wrong_shape, accepted);
            }
        }
    }
}

/* ------------------------------------------------------------------ */
/*  CSI enable / ping / WiFi                                           */
/* ------------------------------------------------------------------ */
static void csi_start(void)
{
#if CONFIG_CSI_LLTF_ONLY
    wifi_csi_config_t csi_cfg = {
        .enable = 1, .acquire_csi_legacy = 1, .acquire_csi_force_lltf = 1,
        .acquire_csi_ht20 = 0, .acquire_csi_ht40 = 0, .acquire_csi_vht = 0,
        .acquire_csi_su = 0, .acquire_csi_mu = 0, .acquire_csi_dcm = 0,
        .acquire_csi_beamformed = 0, .acquire_csi_he_stbc_mode = 0,
        .val_scale_cfg = 0, .dump_ack_en = 1, .reserved = 0,
    };
    ESP_LOGI(TAG, "CSI: L-LTF only (12-bit samples)");
#else
    /* HT-LTF / HE-LTF only, both plain int8. Legacy (11g) frames and ACKs
     * are left out: on the C5 their L-LTF is 12-bit packed, and mixing
     * them in gave a ~50/50 two-shape stream in which the lock often
     * picked the 106-byte ACK shape. Trade-off: a router that answers
     * pings with 11g frames now yields no CSI - Step 03 shows that, and
     * 'Capture L-LTF only' is the fallback. */
    wifi_csi_config_t csi_cfg = {
        .enable = 1, .acquire_csi_legacy = 0, .acquire_csi_force_lltf = 0,
        .acquire_csi_ht20 = 1, .acquire_csi_ht40 = 0, .acquire_csi_vht = 0,
        .acquire_csi_su = 1, .acquire_csi_mu = 1, .acquire_csi_dcm = 0,
        .acquire_csi_beamformed = 0, .acquire_csi_he_stbc_mode = 2,
        .val_scale_cfg = 0, .dump_ack_en = 0, .reserved = 0,
    };
    ESP_LOGI(TAG, "CSI: HT/HE-LTF, auto-lock");
#endif
    ESP_ERROR_CHECK(esp_wifi_set_csi_config(&csi_cfg));
    ESP_ERROR_CHECK(esp_wifi_set_csi_rx_cb(&csi_rx_callback, NULL));
    ESP_ERROR_CHECK(esp_wifi_set_csi(true));
}

static void ping_noop(esp_ping_handle_t hdl, void *args) { }

/* Called on every GOT_IP: resume the session, or re-aim it if the gateway
 * changed. Errors are logged, not ESP_ERROR_CHECKed - this runs from the
 * event handler, and aborting there on a transient failure would reboot. */
static void ping_start(esp_ip4_addr_t target)
{
    if (s_ping) {
        if (s_ping_target.addr == target.addr) {
            esp_ping_start(s_ping);
            ESP_LOGI(TAG, "ping resumed");
            return;
        }
        esp_ping_stop(s_ping);
        esp_ping_delete_session(s_ping);    /* its task exits by itself */
        s_ping = NULL;
    }

    ip_addr_t target_addr = { 0 };
    target_addr.type = IPADDR_TYPE_V4;
    target_addr.u_addr.ip4.addr = target.addr;

    esp_ping_config_t cfg = ESP_PING_DEFAULT_CONFIG();
    cfg.target_addr = target_addr;
    cfg.count       = ESP_PING_COUNT_INFINITE;
    cfg.interval_ms = CONFIG_CSI_PING_INTERVAL_MS;
    cfg.timeout_ms  = CONFIG_CSI_PING_INTERVAL_MS * 2;
    cfg.data_size   = 32;
    cfg.task_prio   = 2;

    esp_ping_callbacks_t cbs = {
        .on_ping_success = ping_noop, .on_ping_timeout = ping_noop,
        .on_ping_end = ping_noop, .cb_args = NULL,
    };
    esp_err_t err = esp_ping_new_session(&cfg, &cbs, &s_ping);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "ping session failed: %s", esp_err_to_name(err));
        s_ping = NULL;
        return;
    }
    s_ping_target = target;
    esp_ping_start(s_ping);
    ESP_LOGI(TAG, "ping -> " IPSTR " every %d ms", IP2STR(&target), CONFIG_CSI_PING_INTERVAL_MS);
}

/* ------------------------------------------------------------------ */
/*  Reconnection policy                                                */
/*  First join: CONFIG_CSI_WIFI_MAX_RETRY attempts, then WIFI_FAIL_BIT */
/*  so app_main can report bad credentials and reboot.                 */
/*  After the first join: never give up. A router reboot or firmware   */
/*  update is off the air for 1-3 minutes, and a board that stops      */
/*  retrying stays offline until someone power-cycles it. Retries back */
/*  off 1, 2, 4 ... 30 s and run from a timer, because a vTaskDelay in */
/*  this handler stalls every other event on the default loop. The     */
/*  ping pauses while the link is down (no send-error flood) and is    */
/*  resumed or re-aimed on the next GOT_IP.                            */
/* ------------------------------------------------------------------ */
static void reconnect_cb(void *arg)
{
    esp_wifi_connect();
}

static void schedule_reconnect(uint32_t delay_ms)
{
    esp_timer_stop(s_reconnect_timer);          /* harmless if idle */
    esp_timer_start_once(s_reconnect_timer, (uint64_t)delay_ms * 1000);
}

/* ------------------------------------------------------------------ */
/*  Extender (Step 11, CSI_EXTENDER)                                   */
/*  APSTA on one radio: the AP follows the station's channel. The AP   */
/*  is up only while the upstream link is: the board boots as a plain  */
/*  station, turns the AP on at GOT_IP, and turns it off again after   */
/*  EXT_AP_DOWN_S without the upstream link (a same-SSID AP with no    */
/*  upstream would attract office devices into a dead end). NAT on the */
/*  AP netif once both the AP netif is up and the station has an IP    */
/*  (as Espressif's examples/wifi/softap_sta does), and the upstream   */
/*  DNS server handed to DHCP clients.                                 */
/* ------------------------------------------------------------------ */
static esp_netif_t *s_sta_netif = NULL;

#if CONFIG_CSI_EXTENDER
#if CONFIG_CSI_EXTENDER_SAME_SSID
#define EXT_SSID CONFIG_CSI_WIFI_SSID
#else
#define EXT_SSID CONFIG_CSI_EXTENDER_SSID
#endif
/* = OFFER_DNS in lwip/include/apps/dhcpserver/dhcpserver.h (v6.1) */
#define EXT_DHCPS_OFFER_DNS 0x02
/* Upstream gone this long (s) = the AP goes off until the next GOT_IP. */
#define EXT_AP_DOWN_S       15

static esp_netif_t       *s_ap_netif = NULL;
static wifi_config_t      s_ap_cfg;               /* set once at boot      */
static bool               s_ap_ok    = false;     /* s_ap_cfg is usable    */
static volatile bool      s_ap_on    = false;     /* mode is APSTA now     */
static volatile bool      s_sta_has_ip = false;   /* GOT_IP .. DISCONNECTED */
static uint32_t           s_ap_dns   = 0;         /* DNS given to clients  */
static bool               s_napt_on  = false;
static esp_timer_handle_t s_ap_down_timer;

static void ap_client_add(const uint8_t *mac)
{
    portENTER_CRITICAL(&s_mac_lock);
    int i;
    for (i = 0; i < s_cli_n; i++) {
        if (memcmp(s_cli_mac[i], mac, 6) == 0) break;
    }
    if (i == s_cli_n && s_cli_n < AP_CLIENT_SLOTS) {
        memcpy(s_cli_mac[s_cli_n++], mac, 6);
    }
    portEXIT_CRITICAL(&s_mac_lock);
}

static void ap_client_del(const uint8_t *mac)
{
    portENTER_CRITICAL(&s_mac_lock);
    for (int i = 0; i < s_cli_n; i++) {
        if (memcmp(s_cli_mac[i], mac, 6) == 0) {
            memcpy(s_cli_mac[i], s_cli_mac[s_cli_n - 1], 6);
            s_cli_n--;
            break;
        }
    }
    portEXIT_CRITICAL(&s_mac_lock);
}

static int ap_client_count(void)
{
    int n;
    portENTER_CRITICAL(&s_mac_lock);
    n = s_cli_n;
    portEXIT_CRITICAL(&s_mac_lock);
    return n;
}

/* Fills the AP config. false = cannot run an AP with these settings; the
 * board then stays a plain station (logged, never a reboot loop). */
static bool ext_ap_config(wifi_config_t *ac)
{
    memset(ac, 0, sizeof(*ac));
    size_t sl = strlen(EXT_SSID);
    if (sl == 0 || sl > sizeof(ac->ap.ssid)) {
        ESP_LOGE(TAG, "extender: SSID length %u is not 1-32 - extender OFF", (unsigned)sl);
        return false;
    }
    memcpy(ac->ap.ssid, EXT_SSID, sl);
    ac->ap.ssid_len = (uint8_t)sl;

    size_t pl = strlen(CONFIG_CSI_WIFI_PASSWORD);
    if (pl == 0) {
#if CONFIG_CSI_EXTENDER_ALLOW_OPEN
        ESP_LOGW(TAG, "extender: the upstream network has no password - the extender AP is OPEN "
                      "and NATs anyone into it (CSI_EXTENDER_ALLOW_OPEN)");
        ac->ap.authmode = WIFI_AUTH_OPEN;
#else
        ESP_LOGE(TAG, "extender: open upstream (no password) - an open AP that NATs into it is "
                      "refused; extender OFF (CSI_EXTENDER_ALLOW_OPEN overrides)");
        return false;
#endif
    } else if (pl < 8 || pl > 63) {
        ESP_LOGE(TAG, "extender: password length %u - WPA2-PSK needs 8-63 characters - extender OFF",
                 (unsigned)pl);
        return false;
    } else {
        memcpy(ac->ap.password, CONFIG_CSI_WIFI_PASSWORD, pl);
        ac->ap.authmode = WIFI_AUTH_WPA2_PSK;
    }
    /* Only a starting value: with one radio the driver moves the AP to the
     * station's channel, and the AP starts only after the station joined. */
    ac->ap.channel          = 1;
    ac->ap.max_connection   = CONFIG_CSI_EXTENDER_MAX_CONN;
    ac->ap.pmf_cfg.required = false;
    return true;
}

/* GOT_IP: turn the AP on. Its config was stored at boot (wifi_init_sta),
 * so switching the mode starts it with OUR SSID/password from the first
 * beacon, never with a default config. Event task; errors are logged. */
static void ext_ap_up(void)
{
    if (!s_ap_ok || s_ap_on) return;
    esp_err_t err = esp_wifi_set_mode(WIFI_MODE_APSTA);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "extender: AP not started (%s) - retried at the next GOT_IP",
                 esp_err_to_name(err));
        return;
    }
    s_ap_on = true;
    err = esp_wifi_set_bandwidth(WIFI_IF_AP, CSI_WIFI_BW20);
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "extender: AP bandwidth not set to 20 MHz (%s)", esp_err_to_name(err));
    }
    ESP_LOGW(TAG, "extender: upstream up - starting AP '%s'", EXT_SSID);
}

/* esp_timer task, EXT_AP_DOWN_S after a disconnect with the AP on. */
static void ext_ap_down_cb(void *arg)
{
    (void)arg;
    if (s_sta_has_ip || !s_ap_on) {
        return;                 /* GOT_IP won the race: keep the AP      */
    }
    esp_err_t err = esp_wifi_set_mode(WIFI_MODE_STA);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "extender: could not stop the AP (%s)", esp_err_to_name(err));
        return;
    }
    s_ap_on   = false;
    s_napt_on = false;
    s_ap_dns  = 0;
    portENTER_CRITICAL(&s_mac_lock);
    s_cli_n = 0;                /* no AP_STADISCONNECTED is guaranteed   */
    portEXIT_CRITICAL(&s_mac_lock);
    ESP_LOGW(TAG, "extender: no upstream for %d s - AP OFF until the station has an IP again",
             EXT_AP_DOWN_S);
}

/* NAT + DHCP DNS. Needs the AP netif up (it comes up at AP_START) AND a
 * station IP, so it runs from AP_START (station has an IP) and from
 * GOT_IP (AP already up, e.g. it survived a short drop). Idempotent. */
static void ext_nat_dns(void)
{
    if (!s_ap_on || !s_ap_netif || !s_sta_netif) return;
    if (!esp_netif_is_netif_up(s_ap_netif)) return;     /* AP_START will call */

    esp_netif_ip_info_t sti = { 0 };
    esp_err_t err = esp_netif_get_ip_info(s_sta_netif, &sti);
    if (err != ESP_OK || sti.ip.addr == 0) {
        if (err != ESP_OK) {
            ESP_LOGW(TAG, "extender: station IP unknown (%s) - NAT waits for GOT_IP",
                     esp_err_to_name(err));
        }
        return;
    }

    esp_netif_set_default_netif(s_sta_netif);

    esp_netif_ip_info_t api = { 0 };
    err = esp_netif_get_ip_info(s_ap_netif, &api);
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "extender: AP address unknown (%s)", esp_err_to_name(err));
    } else {
        uint32_t m = sti.netmask.addr & api.netmask.addr;   /* shorter prefix */
        if (((sti.ip.addr ^ api.ip.addr) & m) == 0) {
            ESP_LOGE(TAG, "extender: upstream address " IPSTR " is inside the AP subnet " IPSTR
                          " - extender clients will not be routed", IP2STR(&sti.ip), IP2STR(&api.ip));
        }
    }

    esp_netif_dns_info_t dns = { 0 };
    err = esp_netif_get_dns_info(s_sta_netif, ESP_NETIF_DNS_MAIN, &dns);
    if (err != ESP_OK || dns.ip.u_addr.ip4.addr == 0) {
        if (s_ap_dns == 0) {
            ESP_LOGW(TAG, "extender: upstream DNS unknown (%s) - clients get no DNS option, "
                          "name lookups on the extender will fail",
                     err != ESP_OK ? esp_err_to_name(err) : "0.0.0.0");
        }
    } else if (dns.ip.u_addr.ip4.addr != s_ap_dns) {
        uint8_t offer = EXT_DHCPS_OFFER_DNS;
        esp_netif_dhcps_stop(s_ap_netif);
        esp_err_t e1 = esp_netif_dhcps_option(s_ap_netif, ESP_NETIF_OP_SET, ESP_NETIF_DOMAIN_NAME_SERVER,
                                              &offer, sizeof(offer));
        esp_err_t e2 = esp_netif_set_dns_info(s_ap_netif, ESP_NETIF_DNS_MAIN, &dns);
        esp_err_t e3 = esp_netif_dhcps_start(s_ap_netif);
        if (e1 == ESP_OK && e2 == ESP_OK && e3 == ESP_OK) {
            s_ap_dns = dns.ip.u_addr.ip4.addr;
            ESP_LOGI(TAG, "extender: DHCP clients get DNS " IPSTR, IP2STR(&dns.ip.u_addr.ip4));
        } else {
            ESP_LOGE(TAG, "extender: DNS for DHCP clients not set (%s / %s / %s)",
                     esp_err_to_name(e1), esp_err_to_name(e2), esp_err_to_name(e3));
        }
    }

    err = esp_netif_napt_enable(s_ap_netif);     /* idempotent */
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "extender: NAPT not enabled (%s) - clients get no upstream access",
                 esp_err_to_name(err));
    } else if (!s_napt_on) {
        s_napt_on = true;
        ESP_LOGW(TAG, "extender: NAPT on - AP clients are routed to the upstream network");
    }
}
#endif /* CONFIG_CSI_EXTENDER */

static void event_handler(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    if (base == WIFI_EVENT && id == WIFI_EVENT_STA_START) {
        esp_wifi_connect();
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_CONNECTED) {
        /* Step 11: the BSSID decides what reaches the detector. Kept
         * across disconnects on purpose (see s_bssid). */
        const wifi_event_sta_connected_t *c = (const wifi_event_sta_connected_t *)data;
        bool changed, was_known;
        uint8_t old[6];
        portENTER_CRITICAL(&s_mac_lock);
        was_known = s_bssid_known;
        memcpy(old, s_bssid, 6);
        changed = !s_bssid_known || memcmp(s_bssid, c->bssid, 6) != 0;
        memcpy(s_bssid, c->bssid, 6);
        s_bssid_known = true;
        portEXIT_CRITICAL(&s_mac_lock);
        if (changed && was_known) {
            /* A roam (office APs sharing an SSID). pipeline_task re-locks. */
            s_bssid_changed = true;
            ESP_LOGW(TAG, "BSSID changed " MACSTR " -> " MACSTR " (channel %u) - the baseline "
                          "belongs to the old AP; re-locking", MAC2STR(old), MAC2STR(c->bssid),
                     c->channel);
        } else if (changed) {
            ESP_LOGW(TAG, "joined BSSID " MACSTR " on channel %u - only its frames reach the detector",
                     MAC2STR(c->bssid), c->channel);
        }
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_DISCONNECTED) {
        wifi_event_sta_disconnected_t *d = (wifi_event_sta_disconnected_t *)data;
        if (s_ping) {
            esp_ping_stop(s_ping);
        }
#if CONFIG_CSI_EXTENDER
        s_sta_has_ip = false;
        /* Fires on every reconnect attempt: arm the take-down only once,
         * so the backoff retries do not keep pushing the deadline out. */
        if (s_ap_on && !esp_timer_is_active(s_ap_down_timer)) {
            esp_timer_start_once(s_ap_down_timer, (uint64_t)EXT_AP_DOWN_S * 1000000ULL);
        }
#endif
        if (s_connected_once) {
            uint32_t delay_s = 1u << (s_retry_count < 5 ? s_retry_count : 5);
            if (delay_s > 30) delay_s = 30;
            s_retry_count++;
            ESP_LOGW(TAG, "link lost (reason %d), reconnect attempt %d in %" PRIu32 " s",
                     d->reason, s_retry_count, delay_s);
            schedule_reconnect(delay_s * 1000);
        } else if (s_retry_count < CONFIG_CSI_WIFI_MAX_RETRY) {
            s_retry_count++;
            ESP_LOGW(TAG, "disconnected (reason %d), retry %d/%d",
                     d->reason, s_retry_count, CONFIG_CSI_WIFI_MAX_RETRY);
            schedule_reconnect(1000);
        } else {
            xEventGroupSetBits(s_wifi_events, WIFI_FAIL_BIT);
        }
#if CONFIG_CSI_EXTENDER
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_AP_START) {
        esp_netif_ip_info_t api = { 0 };
        esp_err_t err = esp_netif_get_ip_info(s_ap_netif, &api);
        if (err != ESP_OK) {
            ESP_LOGW(TAG, "extender: AP '%s' up, AP address unknown (%s)", EXT_SSID, esp_err_to_name(err));
        } else {
            ESP_LOGW(TAG, "extender: AP '%s' up, AP address " IPSTR " netmask " IPSTR
                          " (DHCP clients get addresses in this subnet)",
                     EXT_SSID, IP2STR(&api.ip), IP2STR(&api.netmask));
        }
        if (s_sta_has_ip) {
            ext_nat_dns();
        }
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_AP_STOP) {
        ESP_LOGI(TAG, "extender: AP stopped");
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_AP_STACONNECTED) {
        const wifi_event_ap_staconnected_t *c = (const wifi_event_ap_staconnected_t *)data;
        ap_client_add(c->mac);
        ESP_LOGW(TAG, "extender: client " MACSTR " joined (aid %d), %d connected",
                 MAC2STR(c->mac), c->aid, ap_client_count());
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_AP_STADISCONNECTED) {
        const wifi_event_ap_stadisconnected_t *d = (const wifi_event_ap_stadisconnected_t *)data;
        ap_client_del(d->mac);
        ESP_LOGW(TAG, "extender: client " MACSTR " left (aid %d, reason %d), %d connected",
                 MAC2STR(d->mac), d->aid, d->reason, ap_client_count());
    } else if (base == IP_EVENT && id == IP_EVENT_ASSIGNED_IP_TO_CLIENT) {
        const ip_event_assigned_ip_to_client_t *a = (const ip_event_assigned_ip_to_client_t *)data;
        ESP_LOGI(TAG, "extender: client " MACSTR " got " IPSTR, MAC2STR(a->mac), IP2STR(&a->ip));
#endif
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        ip_event_got_ip_t *e = (ip_event_got_ip_t *)data;
        s_gateway = e->ip_info.gw;
        ESP_LOGI(TAG, "got IP " IPSTR ", gateway " IPSTR,
                 IP2STR(&e->ip_info.ip), IP2STR(&e->ip_info.gw));
#if CONFIG_CSI_STREAM_ENABLE
        ESP_LOGW(TAG, "board IP " IPSTR " - stream: waiting for HELLO on udp/%d",
                 IP2STR(&e->ip_info.ip), CONFIG_CSI_STREAM_PORT);
#endif
        s_retry_count = 0;
        s_connected_once = true;
        ping_start(s_gateway);
#if CONFIG_CSI_EXTENDER
        s_sta_has_ip = true;
        esp_timer_stop(s_ap_down_timer);        /* harmless if idle */
        ext_ap_up();                            /* AP_START then runs NAT */
        ext_nat_dns();                          /* AP already up: refresh */
#endif
        xEventGroupSetBits(s_wifi_events, WIFI_CONNECTED_BIT);
    }
}

/* "aa:bb:cc:dd:ee:ff" (or '-' separators) -> 6 bytes. false = malformed. */
static bool parse_mac(const char *s, uint8_t out[6])
{
    for (int i = 0; i < 6; i++) {
        int v = 0;
        for (int k = 0; k < 2; k++, s++) {
            char ch = *s;
            int d = (ch >= '0' && ch <= '9') ? ch - '0' :
                    (ch >= 'a' && ch <= 'f') ? ch - 'a' + 10 :
                    (ch >= 'A' && ch <= 'F') ? ch - 'A' + 10 : -1;
            if (d < 0) return false;
            v = v * 16 + d;
        }
        out[i] = (uint8_t)v;
        if (i < 5) {
            if (*s != ':' && *s != '-') return false;
            s++;
        }
    }
    return *s == 0;
}

static void wifi_init_sta(void)
{
    s_wifi_events = xEventGroupCreate();

    const esp_timer_create_args_t rt = {
        .callback = reconnect_cb, .name = "wifi_reconnect",
    };
    ESP_ERROR_CHECK(esp_timer_create(&rt, &s_reconnect_timer));

    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    s_sta_netif = esp_netif_create_default_wifi_sta();
#if CONFIG_CSI_EXTENDER
    s_ap_netif = esp_netif_create_default_wifi_ap();     /* 192.168.4.1/24 */
#endif

    wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&cfg));
    ESP_ERROR_CHECK(esp_event_handler_instance_register(
        WIFI_EVENT, ESP_EVENT_ANY_ID, &event_handler, NULL, NULL));
    ESP_ERROR_CHECK(esp_event_handler_instance_register(
        IP_EVENT, IP_EVENT_STA_GOT_IP, &event_handler, NULL, NULL));
#if CONFIG_CSI_EXTENDER
    ESP_ERROR_CHECK(esp_event_handler_instance_register(
        IP_EVENT, IP_EVENT_ASSIGNED_IP_TO_CLIENT, &event_handler, NULL, NULL));
#endif

    wifi_config_t wc = { 0 };
    strncpy((char *)wc.sta.ssid, CONFIG_CSI_WIFI_SSID, sizeof(wc.sta.ssid) - 1);
    strncpy((char *)wc.sta.password, CONFIG_CSI_WIFI_PASSWORD, sizeof(wc.sta.password) - 1);
    /* Do not offer to be a beamformee (DECISIONS D-177). An 11ax AP that
     * may beamform to us steers every frame, and this step's CSI config
     * drops beamformed frames (acquire_csi_beamformed = 0). One 11ax AP,
     * one board (TESTING §5.1 rows 2026-11-05 and 2026-11-16): Step 08's
     * default CSI config got 0 CSI per 10 s with beamformee enabled and
     * 453-477 per 10 s with it disabled, and Step 08 then ran at 47.7/s.
     * Capturing beamformed frames instead would mix the AP's steering
     * matrix into the channel - an inference. */
    wc.sta.he_su_beamformee_disabled  = 1;
    wc.sta.vht_su_beamformee_disabled = 1;
    wc.sta.vht_mu_beamformee_disabled = 1;

    /* Optional: pin one AP so the board cannot roam during a lab session. */
    if (CONFIG_CSI_WIFI_BSSID[0]) {
        if (parse_mac(CONFIG_CSI_WIFI_BSSID, wc.sta.bssid)) {
            wc.sta.bssid_set = 1;
            ESP_LOGW(TAG, "BSSID pinned to " MACSTR " (CSI_WIFI_BSSID): no roaming",
                     MAC2STR(wc.sta.bssid));
        } else {
            ESP_LOGE(TAG, "CSI_WIFI_BSSID '%s' is not aa:bb:cc:dd:ee:ff - not pinned",
                     CONFIG_CSI_WIFI_BSSID);
        }
    }

#if CONFIG_CSI_EXTENDER
    /* The AP config is stored now, before esp_wifi_start, with the AP
     * interface enabled only for that call: the board then STARTS as a
     * plain station (no beacon), and ext_ap_up() at GOT_IP only switches
     * the mode, so the first beacon already carries this config. */
    const esp_timer_create_args_t dt = {
        .callback = ext_ap_down_cb, .name = "ext_ap_down",
    };
    ESP_ERROR_CHECK(esp_timer_create(&dt, &s_ap_down_timer));
    if (ext_ap_config(&s_ap_cfg)) {
        ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_APSTA));
        esp_err_t err = esp_wifi_set_config(WIFI_IF_AP, &s_ap_cfg);
        if (err != ESP_OK) {
            ESP_LOGE(TAG, "extender: AP config rejected (%s) - extender OFF, station only",
                     esp_err_to_name(err));
        } else {
            s_ap_ok = true;
        }
    }
#endif
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_STA, &wc));
    ESP_ERROR_CHECK(esp_wifi_start());

    /* Keep CSI comparable: 2.4 GHz, 20 MHz, radio always awake. The AP's
     * bandwidth is set in ext_ap_up() when it starts. */
    esp_wifi_set_band_mode(WIFI_BAND_MODE_2G_ONLY);
    esp_wifi_set_bandwidth(WIFI_IF_STA, CSI_WIFI_BW20);
    esp_wifi_set_ps(WIFI_PS_NONE);
}

/* ------------------------------------------------------------------ */
void app_main(void)
{
    esp_err_t ret = nvs_flash_init();
    if (ret == ESP_ERR_NVS_NO_FREE_PAGES || ret == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        ret = nvs_flash_init();
    }
    ESP_ERROR_CHECK(ret);

    ESP_LOGI(TAG, "=========================================");
    ESP_LOGI(TAG, " ESP32-C5 Wi-Fi CSI human detector");
    ESP_LOGI(TAG, " Step 11: count lab (stream + extender)");
    ESP_LOGI(TAG, "=========================================");
#if CONFIG_CSI_JSON_PERIOD_MS > 0
    fw_init();
    ESP_LOGI(TAG, "firmware \"%s\" (JSON key fw)", s_fw);
#endif
#if CONFIG_CSI_STREAM_ENABLE
    ESP_LOGI(TAG, "stream: ON, udp/%d, %d slots - sends only to a host that sends CS11HELLO",
             CONFIG_CSI_STREAM_PORT, CONFIG_CSI_STREAM_QUEUE);
#if CONFIG_CSI_JSON_PERIOD_MS == 0
    ESP_LOGW(TAG, "stream: CSI_JSON_PERIOD_MS is 0 - no JSON line, so no JS11 datagrams");
#endif
#else
    ESP_LOGI(TAG, "stream: OFF (CSI_STREAM_ENABLE=n)");
#endif
#if CONFIG_CSI_EXTENDER
#if CONFIG_CSI_EXTENDER_SAME_SSID
    ESP_LOGW(TAG, "extender: ON, SSID '%s' = the SAME SSID and password as the upstream network "
                  "(a rogue / evil-twin AP on a company network: needs IT approval), max %d clients, "
                  "AP up only while the upstream link is", EXT_SSID, CONFIG_CSI_EXTENDER_MAX_CONN);
#else
    ESP_LOGW(TAG, "extender: ON, SSID '%s', upstream password, NAT into the upstream network "
                  "(needs IT approval on a company network), max %d clients, "
                  "AP up only while the upstream link is", EXT_SSID, CONFIG_CSI_EXTENDER_MAX_CONN);
#endif
#else
    ESP_LOGI(TAG, "extender: OFF");
#endif

    ret = baseline_load(&s_base);
    s_have_baseline = (ret == ESP_OK);
    if (s_have_baseline) {
        ESP_LOGI(TAG, "baseline found: %u bytes CSI, %u/%u subcarriers, ch %u, %.1f Hz",
                 s_base.csi_len, s_base.n_selected, s_base.nsub,
                 s_base.channel, s_base.rate_hz);
    } else {
        ESP_LOGW(TAG, "no baseline (%s) - will calibrate automatically",
                 esp_err_to_name(ret));
    }

    led_init();
    led_set(false);
    rgb_led_init();                    /* D-186; no-op unless CSI_RGB_LED_GPIO >= 0 */
    button_init();

    s_raw_q = xQueueCreate(CSI_QUEUE_LEN, sizeof(csi_raw_t));
    if (!s_raw_q) {
        ESP_LOGE(TAG, "queue alloc failed");
        return;
    }

    wifi_init_sta();
    /* After esp_netif_init (inside wifi_init_sta): the sender opens a
     * lwIP socket. Before the join, so it is listening by GOT_IP. */
    stream_init();
#if CONFIG_CSI_JSON_PERIOD_MS > 0
    flog_init(s_fw);
#else
    flog_init("");
#endif
    ctl_init();
    flog_dl_init();

    EventBits_t bits = xEventGroupWaitBits(s_wifi_events,
                                           WIFI_CONNECTED_BIT | WIFI_FAIL_BIT,
                                           pdFALSE, pdFALSE, portMAX_DELAY);
    if (bits & WIFI_FAIL_BIT) {
        ESP_LOGE(TAG, "WiFi failed. Check SSID/password (must be 2.4 GHz).");
        vTaskDelay(pdMS_TO_TICKS(5000));
        esp_restart();
    }

    csi_start();
    /* The ping was already started by the GOT_IP handler. */

    xTaskCreate(pipeline_task, "csi_pipeline", 12288, NULL, 4, NULL);
}
