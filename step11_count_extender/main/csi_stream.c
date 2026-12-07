/*
 * csi_stream.c - Step 11: raw CSI over UDP to a lab host.
 * The wire format and the threading rules are in csi_stream.h.
 */

#include "sdkconfig.h"

#if CONFIG_CSI_STREAM_ENABLE

#include <string.h>
#include <stdio.h>
#include <stdlib.h>
#include <inttypes.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "esp_heap_caps.h"
#include "esp_system.h"
#include "esp_netif.h"
#include "lwip/sockets.h"
#include "csi_stream.h"

static const char *TAG = "stream";

/* CS11_MIN_MPDU_LEN (csi_stream.h): with CSI_LLTF_ONLY, short control
 * frames are never streamed - every datagram the board sends is ACKed by
 * the AP and that ACK raises a CSI callback, so streaming it would start a
 * self-sustaining chain. */

/* Hard ceiling on streamed frames per second, a backstop if the filter
 * above misses a feedback path. Step 08 documents up to ~290 CSI/s on
 * this chip, so 500 should never bind in normal use. */
#define CS11_MAX_PER_S      500

#define CS11_TASK_STACK     4096
#define CS11_TASK_PRIO      3          /* below the detector (4)            */
#define CS11_JSON_MAX       640        /* = main.c json_emit's line buffer (512 until D-184) */

typedef struct {
    cs11_hdr_t h;
    uint8_t    csi[CS11_MAX_CSI];
} cs11_slot_t;

static cs11_slot_t   *s_pool;
static QueueHandle_t  s_free_q;        /* slot indices ready to fill        */
static QueueHandle_t  s_full_q;        /* slot indices ready to send        */

/* Written by the sender task, read by the Wi-Fi task / status line. */
static volatile bool     s_lease;
static volatile bool     s_have_sub;
static volatile uint32_t s_sub_ip;
static volatile uint16_t s_sub_port;
static volatile uint32_t s_sent, s_send_err, s_js_sent, s_hello_refused;
static volatile uint32_t s_stack_free;   /* bytes, 0 = not measured yet  */

/* Written by the Wi-Fi task only. */
static volatile uint32_t s_dropped, s_ctrl_skipped, s_capped;
static int64_t           s_cap_window_end;
static uint32_t          s_cap_count;

static portMUX_TYPE s_json_lock = portMUX_INITIALIZER_UNLOCKED;
static char         s_json[CS11_JSON_MAX];
static size_t       s_json_len;

/* ------------------------------------------------------------------ */
/*  Wi-Fi task side                                                    */
/* ------------------------------------------------------------------ */
void stream_offer(const wifi_csi_info_t *info, uint8_t flags, int64_t t_us)
{
    if (!s_lease || !s_pool) {
        return;                         /* no subscriber: nothing to do     */
    }
    uint16_t len = info->len;
    if (len > CS11_MAX_CSI) {
        s_dropped++;
        return;
    }
#if CONFIG_CSI_LLTF_ONLY
    unsigned sig = info->rx_ctrl.sig_len;
    if (sig != 0 && sig < CS11_MIN_MPDU_LEN) {
        s_ctrl_skipped++;
        return;
    }
#endif
    if (t_us >= s_cap_window_end) {
        s_cap_window_end = t_us + 1000000;
        s_cap_count = 0;
    }
    if (++s_cap_count > CS11_MAX_PER_S) {
        s_capped++;
        return;
    }

    uint8_t idx;
    if (xQueueReceive(s_free_q, &idx, 0) != pdTRUE) {
        s_dropped++;
        return;
    }
    cs11_slot_t *s = &s_pool[idx];
    memcpy(s->h.magic, CS11_MAGIC, 4);
    s->h.version            = CS11_VERSION;
    s->h.flags              = flags;
    s->h.csi_len            = len;
    s->h.seq                = 0;            /* assigned by the sender       */
    s->h.t_us               = (uint64_t)t_us;
    s->h.rssi               = (int8_t)info->rx_ctrl.rssi;
    s->h.noise_floor        = (int8_t)info->rx_ctrl.noise_floor;
    s->h.channel            = (uint8_t)info->rx_ctrl.channel;
    s->h.bb_format          = (uint8_t)info->rx_ctrl.cur_bb_format;
    memcpy(s->h.src, info->mac, 6);
    s->h.first_word_invalid = info->first_word_invalid ? 1 : 0;
    s->h.reserved           = 0;
    memcpy(s->csi, info->buf, len);
    if (xQueueSend(s_full_q, &idx, 0) != pdTRUE) {
        /* Cannot happen (both queues hold every index), but never lose a
         * slot if it does. */
        xQueueSend(s_free_q, &idx, 0);
        s_dropped++;
    }
}

/* ------------------------------------------------------------------ */
/*  Pipeline task side                                                 */
/* ------------------------------------------------------------------ */
void stream_publish_json(const char *json, size_t len)
{
    if (len >= CS11_JSON_MAX) {
        len = CS11_JSON_MAX - 1;
    }
    portENTER_CRITICAL(&s_json_lock);
    memcpy(s_json, json, len);
    s_json_len = len;
    portEXIT_CRITICAL(&s_json_lock);
}

void stream_get_stats(stream_stats_t *out)
{
    out->sent         = s_sent;
    out->dropped      = s_dropped;
    out->send_err     = s_send_err;
    out->ctrl_skipped = s_ctrl_skipped;
    out->capped       = s_capped;
    out->js_sent      = s_js_sent;
    out->hello_refused = s_hello_refused;
    out->stack_free   = s_stack_free;
    out->have_sub     = s_have_sub;
    out->sub_ip       = s_sub_ip;
    out->sub_port     = s_sub_port;
}

/* ------------------------------------------------------------------ */
/*  Sender task: owns the socket                                       */
/* ------------------------------------------------------------------ */
static void ip_str(uint32_t ip_nbo, char *out, size_t n)
{
    const uint8_t *b = (const uint8_t *)&ip_nbo;
    snprintf(out, n, "%u.%u.%u.%u", b[0], b[1], b[2], b[3]);
}

/* Pulls "session":"..." out of the optional JSON after CS11HELLO, for
 * the log only. Printable ASCII, at most n-1 characters. */
static void hello_session(const uint8_t *p, int len, char *out, size_t n)
{
    out[0] = 0;
    const char *key = "\"session\"";
    int klen = (int)strlen(key);
    for (int i = 0; i + klen <= len; i++) {
        if (memcmp(p + i, key, klen) != 0) continue;
        int j = i + klen;
        while (j < len && (p[j] == ' ' || p[j] == ':')) j++;
        if (j >= len || p[j] != '"') return;
        j++;
        size_t o = 0;
        while (j < len && p[j] != '"' && o + 1 < n) {
            out[o++] = (p[j] >= 0x20 && p[j] < 0x7f) ? (char)p[j] : '?';
            j++;
        }
        out[o] = 0;
        return;
    }
}

/* With CSI_EXTENDER, a HELLO from the extender's own AP subnet (its
 * clients, 192.168.4.x by default) is refused: an extender client must not
 * be able to take the stream over. Everything else follows contract A
 * (any source; latest HELLO wins), including a lab PC routed from another
 * subnet. The AP netif is looked up by its default key. */
static bool hello_from_ap_subnet(uint32_t from_nbo)
{
#if CONFIG_CSI_EXTENDER
    esp_netif_t *ap = esp_netif_get_handle_from_ifkey("WIFI_AP_DEF");
    esp_netif_ip_info_t ii;
    if (ap && esp_netif_get_ip_info(ap, &ii) == ESP_OK && ii.ip.addr != 0) {
        return ((from_nbo ^ ii.ip.addr) & ii.netmask.addr) == 0;
    }
#else
    (void)from_nbo;
#endif
    return false;
}

static void sender_task(void *arg)
{
    (void)arg;
    int sock = socket(AF_INET, SOCK_DGRAM, IPPROTO_IP);
    if (sock < 0) {
        ESP_LOGE(TAG, "stream: socket() failed (errno %d) - streaming OFF", errno);
        vTaskDelete(NULL);
        return;
    }
    struct sockaddr_in me = { 0 };
    me.sin_family      = AF_INET;
    me.sin_port        = htons(CONFIG_CSI_STREAM_PORT);
    me.sin_addr.s_addr = htonl(INADDR_ANY);
    if (bind(sock, (struct sockaddr *)&me, sizeof(me)) < 0) {
        ESP_LOGE(TAG, "stream: bind udp/%d failed (errno %d) - streaming OFF",
                 CONFIG_CSI_STREAM_PORT, errno);
        close(sock);
        vTaskDelete(NULL);
        return;
    }

    struct sockaddr_in sub = { 0 };
    int64_t  last_hello = 0, next_js = 0;
    uint32_t seq = 0;
    uint8_t  rx[256];
    static char js[4 + CS11_JSON_MAX];   /* static: off the 4 KB task stack */

    while (1) {
        /* ---- one CSI datagram (waits at most 20 ms) ---- */
        uint8_t idx;
        if (xQueueReceive(s_full_q, &idx, pdMS_TO_TICKS(20)) == pdTRUE) {
            cs11_slot_t *s = &s_pool[idx];
            if (s_have_sub) {
                /* seq advances only on a successful send (csi_stream.h). */
                s->h.seq = seq;
                int n = sendto(sock, s, sizeof(cs11_hdr_t) + s->h.csi_len, 0,
                               (struct sockaddr *)&sub, sizeof(sub));
                if (n < 0) {
                    s_send_err++;
                } else {
                    seq++;
                    s_sent++;
                }
            }
            xQueueSend(s_free_q, &idx, 0);
        }

        /* ---- HELLOs (non-blocking) ---- */
        for (int i = 0; i < 4; i++) {
            struct sockaddr_in from;
            socklen_t fl = sizeof(from);
            int n = recvfrom(sock, rx, sizeof(rx), MSG_DONTWAIT,
                             (struct sockaddr *)&from, &fl);
            if (n <= 0) break;
            if (n < (int)strlen(CS11_HELLO) || memcmp(rx, CS11_HELLO, strlen(CS11_HELLO)) != 0) {
                continue;
            }
            if (hello_from_ap_subnet(from.sin_addr.s_addr)) {
                if (s_hello_refused++ == 0) {
                    char a[16];
                    ip_str(from.sin_addr.s_addr, a, sizeof(a));
                    ESP_LOGW(TAG, "stream: HELLO from %s refused - it is inside the extender's "
                                  "AP subnet (counted as hello_refused from now on)", a);
                }
                continue;
            }
            bool changed = !s_have_sub ||
                           from.sin_addr.s_addr != sub.sin_addr.s_addr ||
                           from.sin_port != sub.sin_port;
            last_hello = esp_timer_get_time();
            if (changed) {
                char a[16], old[16], sess[49];
                ip_str(from.sin_addr.s_addr, a, sizeof(a));
                hello_session(rx, n, sess, sizeof(sess));
                if (s_have_sub) {
                    ip_str(sub.sin_addr.s_addr, old, sizeof(old));
                    ESP_LOGW(TAG, "stream: subscriber %s:%u (session '%s'), replaces %s:%u",
                             a, ntohs(from.sin_port), sess, old, ntohs(sub.sin_port));
                } else {
                    ESP_LOGW(TAG, "stream: subscriber %s:%u (session '%s') - streaming",
                             a, ntohs(from.sin_port), sess);
                }
                sub        = from;
                s_sub_ip   = from.sin_addr.s_addr;
                s_sub_port = ntohs(from.sin_port);
                s_have_sub = true;
                s_lease    = true;
                next_js    = last_hello;
            }
        }

        int64_t now = esp_timer_get_time();

        /* ---- lease ---- */
        if (s_have_sub && now - last_hello > CS11_LEASE_US) {
            char a[16];
            ip_str(sub.sin_addr.s_addr, a, sizeof(a));
            s_lease    = false;
            s_have_sub = false;
            ESP_LOGW(TAG, "stream: no HELLO from %s:%u for %lld s - stopped, "
                          "waiting for HELLO on udp/%d",
                     a, ntohs(sub.sin_port), CS11_LEASE_US / 1000000, CONFIG_CSI_STREAM_PORT);
        }

        /* ---- detector state, 1 Hz ---- */
        if (s_have_sub && now >= next_js) {
            next_js = now + 1000000;
            /* Stack headroom of this task (rx + js buffers + lwIP sendto +
             * ESP_LOGW), for the status line. Never measured on silicon. */
            s_stack_free = (uint32_t)uxTaskGetStackHighWaterMark(NULL) * sizeof(StackType_t);
            size_t len;
            portENTER_CRITICAL(&s_json_lock);
            len = s_json_len;
            memcpy(js + 4, s_json, len);
            portEXIT_CRITICAL(&s_json_lock);
            if (len > 0) {
                memcpy(js, CS11_JSON_MAGIC, 4);
                if (sendto(sock, js, 4 + len, 0, (struct sockaddr *)&sub, sizeof(sub)) >= 0) {
                    s_js_sent++;
                } else {
                    s_send_err++;
                }
            }
        }
    }
}

bool stream_init(void)
{
    const int n = CONFIG_CSI_STREAM_QUEUE;
    s_pool   = heap_caps_malloc((size_t)n * sizeof(cs11_slot_t), MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    s_free_q = xQueueCreate(n, sizeof(uint8_t));
    s_full_q = xQueueCreate(n, sizeof(uint8_t));
    if (!s_pool || !s_free_q || !s_full_q) {
        ESP_LOGE(TAG, "stream: could not allocate %d slots (%u bytes) - streaming OFF",
                 n, (unsigned)(n * sizeof(cs11_slot_t)));
        free(s_pool);
        s_pool = NULL;
        if (s_free_q) vQueueDelete(s_free_q);
        if (s_full_q) vQueueDelete(s_full_q);
        s_free_q = s_full_q = NULL;
        return false;
    }
    for (int i = 0; i < n; i++) {
        uint8_t idx = (uint8_t)i;
        xQueueSend(s_free_q, &idx, 0);
    }
    if (xTaskCreate(sender_task, "csi_stream", CS11_TASK_STACK, NULL, CS11_TASK_PRIO, NULL) != pdPASS) {
        ESP_LOGE(TAG, "stream: task create failed - streaming OFF");
        free(s_pool);
        s_pool = NULL;
        vQueueDelete(s_free_q);
        vQueueDelete(s_full_q);
        s_free_q = s_full_q = NULL;
        return false;
    }
    ESP_LOGI(TAG, "stream: %d slots x %u bytes = %u bytes, free heap now %" PRIu32 " bytes",
             n, (unsigned)sizeof(cs11_slot_t), (unsigned)(n * sizeof(cs11_slot_t)),
             esp_get_free_heap_size());
    return true;
}

#endif /* CONFIG_CSI_STREAM_ENABLE */
