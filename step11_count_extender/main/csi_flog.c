/*
 * csi_flog.c - Step 11 rolling flash log. Format and policy: csi_flog.h.
 *
 * Threads: flog_offer_csi runs in the Wi-Fi task, flog_detect / flog_state
 * in the pipeline task. Each producer owns one static staging item and
 * hands it over with a non-blocking xQueueSend (a full queue counts a lost
 * record, it never waits). Only the writer task touches the sector buffer
 * and the flash.
 */
#include <stdlib.h>
#include <string.h>
#include <inttypes.h>
#include <sys/time.h>
#include <time.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "esp_random.h"
#include "esp_system.h"
#include "esp_partition.h"
#include "esp_netif_sntp.h"
#include "csi_stream.h"          /* cs11_hdr_t, CS11_* (contract B)        */
#include "csi_flog.h"

static const char *TAG = "flog";

#define FLOG_SECTOR      4096
#define FLOG_HDR         64
#define FLOG_VERSION     1
#define FLOG_SUBTYPE     0x40
#define FLOG_LABEL       "csilog"
#define FLOG_ITEM_MAX    (1 + sizeof(cs11_hdr_t) + CS11_MAX_CSI)
#define FLOG_QUEUE_LEN   8
#define FLOG_MAX_ERRORS  3

enum { REC_DETECT = 1, REC_STATE = 2, REC_CS11 = 3, REC_BOOT = 4, REC_DETECT2 = 5,
       REC_DETECT3 = 6, REC_DETECT4 = 7, REC_BASE = 8, REC_RANCH = 9 };

typedef struct {
    uint16_t n;                      /* bytes used in b (type + payload)   */
    uint8_t  b[FLOG_ITEM_MAX];
} flog_item_t;

typedef struct __attribute__((packed)) {
    char     magic[4];
    uint8_t  version;
    uint8_t  hdr_len;
    uint16_t data_len;
    uint32_t seq;
    uint32_t boot_id;
    uint64_t t_us;
    int64_t  unix_us;
    uint32_t crc;
    uint32_t lost;
    char     fw[24];
} flog_sector_hdr_t;
_Static_assert(sizeof(flog_sector_hdr_t) == FLOG_HDR, "CL11 sector header must be 64 bytes");

typedef struct __attribute__((packed)) {
    uint8_t  type;
    uint32_t t_ms;
    uint8_t  present;
    int16_t  level;
    int8_t   rssi;
    uint16_t nsub;
    float    motion_sd;
    float    dev_sd;
    float    rate_hz;
} rec_detect_t;
_Static_assert(sizeof(rec_detect_t) == 23, "DETECT record is 1 + 22 bytes");

static const esp_partition_t *s_part;
static QueueHandle_t s_q;
static volatile bool s_on;
static uint32_t s_nsec, s_next, s_seq, s_boot_id, s_written, s_errors;
static volatile uint32_t s_lost;
static char s_fw[24];

static uint8_t     s_sec[FLOG_SECTOR];     /* writer task only              */
static uint16_t    s_used;                 /* data bytes after the header   */
static flog_item_t s_rx;                   /* writer task only              */
static flog_item_t s_cb_item;              /* Wi-Fi task only               */
static flog_item_t s_pl_item;              /* pipeline task only            */
static int64_t     s_next_csi_us;          /* Wi-Fi task only               */
static uint32_t    s_csi_seq;              /* Wi-Fi task only               */
static volatile uint32_t s_flushes;        /* flush requests served         */

/* zlib / IEEE CRC-32, bitwise: one sector every ~50 s, so speed is moot,
 * and Python's zlib.crc32 checks it without any guesswork about ROM CRC
 * conventions. */
static uint32_t crc32_ieee(const uint8_t *p, size_t n)
{
    uint32_t c = 0xFFFFFFFFu;
    while (n--) {
        c ^= *p++;
        for (int k = 0; k < 8; k++) {
            c = (c >> 1) ^ (0xEDB88320u & (0u - (c & 1u)));
        }
    }
    return ~c;
}

static bool clock_set(void)
{
    return time(NULL) > 1700000000;    /* 2023-11: SNTP has run          */
}

static void flush_sector(void)
{
    if (s_used == 0) {
        return;
    }
    flog_sector_hdr_t h;
    memset(&h, 0, sizeof(h));
    memcpy(h.magic, "CL11", 4);
    h.version  = FLOG_VERSION;
    h.hdr_len  = FLOG_HDR;
    h.data_len = s_used;
    h.seq      = s_seq;
    h.boot_id  = s_boot_id;
    h.t_us     = (uint64_t)esp_timer_get_time();
    if (clock_set()) {
        struct timeval tv;
        gettimeofday(&tv, NULL);
        h.unix_us = (int64_t)tv.tv_sec * 1000000LL + tv.tv_usec;
    }
    h.crc  = crc32_ieee(s_sec + FLOG_HDR, s_used);
    h.lost = s_lost;
    memcpy(h.fw, s_fw, sizeof(h.fw));
    memcpy(s_sec, &h, sizeof(h));
    memset(s_sec + FLOG_HDR + s_used, 0xFF, FLOG_SECTOR - FLOG_HDR - s_used);

    size_t off = (size_t)s_next * FLOG_SECTOR;
    esp_err_t e = esp_partition_erase_range(s_part, off, FLOG_SECTOR);
    if (e == ESP_OK) {
        e = esp_partition_write(s_part, off, s_sec, FLOG_SECTOR);
    }
    if (e != ESP_OK) {
        s_errors++;
        ESP_LOGE(TAG, "sector %" PRIu32 ": %s (%" PRIu32 " errors)", s_next,
                 esp_err_to_name(e), s_errors);
        if (s_errors >= FLOG_MAX_ERRORS) {
            s_on = false;
            ESP_LOGE(TAG, "flash log OFF after %d errors; detection continues", FLOG_MAX_ERRORS);
        }
    } else {
        s_written++;
    }
    s_next = (s_next + 1) % s_nsec;
    s_seq++;
    s_used = 0;
}

static void writer_task(void *arg)
{
    (void)arg;
    for (;;) {
        if (xQueueReceive(s_q, &s_rx, portMAX_DELAY) != pdTRUE) {
            continue;
        }
        if (!s_on) {
            continue;                   /* drain, so producers never block */
        }
        if (s_rx.n == 0) {              /* flog_event: write out what is here */
            flush_sector();
            s_flushes++;
            continue;
        }
        uint32_t need = 2u + s_rx.n;
        if (FLOG_HDR + s_used + need > FLOG_SECTOR) {
            flush_sector();
            if (!s_on) {
                continue;
            }
        }
        uint8_t *p = s_sec + FLOG_HDR + s_used;
        p[0] = (uint8_t)(s_rx.n & 0xFF);
        p[1] = (uint8_t)(s_rx.n >> 8);
        memcpy(p + 2, s_rx.b, s_rx.n);
        s_used += (uint16_t)need;
    }
}

static void post(flog_item_t *it)
{
    if (!s_on || !s_q) {
        return;
    }
    if (xQueueSend(s_q, it, 0) != pdTRUE) {
        s_lost++;
    }
}

bool flog_sector_seq(uint32_t index, uint32_t *seq)
{
    flog_sector_hdr_t h;
    if (esp_partition_read(s_part, (size_t)index * FLOG_SECTOR, &h, sizeof(h)) != ESP_OK ||
        memcmp(h.magic, "CL11", 4) != 0 || h.version != FLOG_VERSION ||
        h.hdr_len != FLOG_HDR || h.data_len > FLOG_SECTOR - FLOG_HDR) {
        return false;
    }
    *seq = h.seq;
    return true;
}

bool flog_ring(const esp_partition_t **part, uint32_t *sectors, uint32_t *start)
{
    if (!s_part || s_nsec < 2) {
        return false;
    }
    *part = s_part;
    *sectors = s_nsec;
    *start = s_next;
    return true;
}

void flog_init(const char *fw)
{
    strncpy(s_fw, fw ? fw : "", sizeof(s_fw) - 1);

    s_part = esp_partition_find_first(ESP_PARTITION_TYPE_DATA, FLOG_SUBTYPE, FLOG_LABEL);
    if (!s_part) {
        ESP_LOGW(TAG, "flash log: no '%s' partition (data, 0x%02x) - log OFF. "
                      "Build with partitions_log8m.csv and an 8 MB flash size.",
                 FLOG_LABEL, FLOG_SUBTYPE);
        return;
    }
    s_nsec = s_part->size / FLOG_SECTOR;
    if (CONFIG_CSI_FLASH_LOG_MAX_SECTORS > 0 &&
        (uint32_t)CONFIG_CSI_FLASH_LOG_MAX_SECTORS < s_nsec) {
        s_nsec = CONFIG_CSI_FLASH_LOG_MAX_SECTORS;
    }
    if (s_nsec < 2) {
        ESP_LOGW(TAG, "flash log: partition too small - log OFF");
        return;
    }

    /* Resume after the newest valid sector, so a reboot never overwrites
     * what the last boot wrote (only the ring's oldest sectors). */
    bool found = false;
    uint32_t best_seq = 0, best_idx = 0, seq;
    for (uint32_t i = 0; i < s_nsec; i++) {
        if (flog_sector_seq(i, &seq) && (!found || seq > best_seq)) {
            found = true;
            best_seq = seq;
            best_idx = i;
        }
    }
    s_next = found ? (best_idx + 1) % s_nsec : 0;
    s_seq  = found ? best_seq + 1 : 1;
    s_boot_id = esp_random();

    s_q = xQueueCreate(FLOG_QUEUE_LEN, sizeof(flog_item_t));
    if (!s_q) {
        ESP_LOGE(TAG, "flash log: queue alloc failed - log OFF");
        return;
    }
    s_on = true;
    if (xTaskCreate(writer_task, "csi_flog", 3072, NULL, 2, NULL) != pdPASS) {
        s_on = false;
        ESP_LOGE(TAG, "flash log: task create failed - log OFF");
        return;
    }

    ESP_LOGI(TAG, "flash log ON: %" PRIu32 " sectors (%" PRIu32 " KB) at 0x%" PRIx32
                  ", next sector %" PRIu32 ", seq %" PRIu32 ", boot_id %08" PRIx32
                  ", one CSI frame per %d ms",
             s_nsec, s_nsec * 4, (uint32_t)s_part->address, s_next, s_seq, s_boot_id,
             CONFIG_CSI_FLASH_LOG_CSI_PERIOD_MS);

    flog_item_t *it = &s_pl_item;      /* app_main, before the pipeline   */
    uint32_t rr = (uint32_t)esp_reset_reason();
    it->b[0] = REC_BOOT;
    memcpy(it->b + 1, &rr, 4);
    it->n = 5;
    post(it);

    if (strlen(CONFIG_CSI_FLASH_LOG_SNTP_SERVER) > 0) {
        esp_sntp_config_t c = ESP_NETIF_SNTP_DEFAULT_CONFIG(CONFIG_CSI_FLASH_LOG_SNTP_SERVER);
        esp_err_t e = esp_netif_sntp_init(&c);
        ESP_LOGI(TAG, "SNTP %s: %s", CONFIG_CSI_FLASH_LOG_SNTP_SERVER, esp_err_to_name(e));
    }
}

void flog_offer_csi(const wifi_csi_info_t *info, uint8_t flags, int64_t t_us)
{
    if (!s_on || !(flags & CS11_FLAG_FED) || t_us < s_next_csi_us) {
        return;
    }
    uint16_t len = info->len;
    if (len > CS11_MAX_CSI) {
        return;
    }
    s_next_csi_us = t_us + (int64_t)CONFIG_CSI_FLASH_LOG_CSI_PERIOD_MS * 1000;

    flog_item_t *it = &s_cb_item;
    cs11_hdr_t h;
    memcpy(h.magic, CS11_MAGIC, 4);
    h.version            = CS11_VERSION;
    h.flags              = flags;
    h.csi_len            = len;
    h.seq                = s_csi_seq++;
    h.t_us               = (uint64_t)t_us;
    h.rssi               = (int8_t)info->rx_ctrl.rssi;
    h.noise_floor        = (int8_t)info->rx_ctrl.noise_floor;
    h.channel            = (uint8_t)info->rx_ctrl.channel;
    h.bb_format          = (uint8_t)info->rx_ctrl.cur_bb_format;
    memcpy(h.src, info->mac, 6);
    h.first_word_invalid = info->first_word_invalid ? 1 : 0;
    h.reserved           = 0;
    it->b[0] = REC_CS11;
    memcpy(it->b + 1, &h, sizeof(h));
    memcpy(it->b + 1 + sizeof(h), info->buf, len);
    it->n = (uint16_t)(1 + sizeof(h) + len);
    post(it);
}

void flog_detect(uint32_t t_ms, bool present, float motion_sd, float dev_sd,
                 int level, int rssi, float rate_hz, unsigned nsub)
{
    if (!s_on) {
        return;
    }
    rec_detect_t r = {
        .type = REC_DETECT, .t_ms = t_ms, .present = present ? 1 : 0,
        .level = (int16_t)level, .rssi = (int8_t)rssi, .nsub = (uint16_t)nsub,
        .motion_sd = motion_sd, .dev_sd = dev_sd, .rate_hz = rate_hz,
    };
    flog_item_t *it = &s_pl_item;
    memcpy(it->b, &r, sizeof(r));
    it->n = sizeof(r);
    post(it);
}

void flog_detect2(uint32_t t_ms, bool present, float motion_sd, float dev_sd,
                  int level, int rssi, float rate_hz, unsigned nsub,
                  float m_max, unsigned shadow_bits)
{
    if (!s_on) {
        return;
    }
    rec_detect_t r = {
        .type = REC_DETECT2, .t_ms = t_ms, .present = present ? 1 : 0,
        .level = (int16_t)level, .rssi = (int8_t)rssi, .nsub = (uint16_t)nsub,
        .motion_sd = motion_sd, .dev_sd = dev_sd, .rate_hz = rate_hz,
    };
    flog_item_t *it = &s_pl_item;
    memcpy(it->b, &r, sizeof(r));
    memcpy(it->b + sizeof(r), &m_max, 4);
    it->b[sizeof(r) + 4] = (uint8_t)shadow_bits;
    it->n = sizeof(r) + 5;
    post(it);
}

/* type 6's payload into the pipeline's staging item; -> its end */
static uint8_t *fill_detect3(uint8_t type, uint32_t t_ms, bool present, float motion_sd,
                             float dev_sd, int level, int rssi, float rate_hz, unsigned nsub,
                             float m_max, unsigned shadow_bits,
                             unsigned np, unsigned n_rx, unsigned n_end, unsigned n_inv,
                             float mr_max, unsigned pk_q, unsigned pk_bb, unsigned pk_rate,
                             unsigned pk_len)
{
    rec_detect_t r = {
        .type = type, .t_ms = t_ms, .present = present ? 1 : 0,
        .level = (int16_t)level, .rssi = (int8_t)rssi, .nsub = (uint16_t)nsub,
        .motion_sd = motion_sd, .dev_sd = dev_sd, .rate_hz = rate_hz,
    };
    uint8_t *p = s_pl_item.b;
    memcpy(p, &r, sizeof(r)); p += sizeof(r);
    memcpy(p, &m_max, 4); p += 4;
    *p++ = (uint8_t)shadow_bits;
    uint16_t u16[4] = { (uint16_t)np, (uint16_t)n_rx, (uint16_t)n_end, (uint16_t)n_inv };
    memcpy(p, u16, 8); p += 8;
    memcpy(p, &mr_max, 4); p += 4;
    *p++ = (uint8_t)pk_q; *p++ = (uint8_t)pk_bb; *p++ = (uint8_t)pk_rate;
    uint16_t len16 = (uint16_t)pk_len;
    memcpy(p, &len16, 2); p += 2;
    return p;
}

void flog_detect3(uint32_t t_ms, bool present, float motion_sd, float dev_sd,
                  int level, int rssi, float rate_hz, unsigned nsub,
                  float m_max, unsigned shadow_bits,
                  unsigned np, unsigned n_rx, unsigned n_end, unsigned n_inv, float mr_max,
                  unsigned pk_q, unsigned pk_bb, unsigned pk_rate, unsigned pk_len)
{
    if (!s_on) {
        return;
    }
    uint8_t *p = fill_detect3(REC_DETECT3, t_ms, present, motion_sd, dev_sd, level, rssi, rate_hz,
                              nsub, m_max, shadow_bits, np, n_rx, n_end, n_inv, mr_max,
                              pk_q, pk_bb, pk_rate, pk_len);
    s_pl_item.n = (uint16_t)(p - s_pl_item.b);
    post(&s_pl_item);
}

void flog_detect4(uint32_t t_ms, bool present, float motion_sd, float dev_sd,
                  int level, int rssi, float rate_hz, unsigned nsub,
                  float m_max, unsigned shadow_bits,
                  unsigned np, unsigned n_rx, unsigned n_end, unsigned n_inv, float mr_max,
                  unsigned pk_q, unsigned pk_bb, unsigned pk_rate, unsigned pk_len,
                  float ra_L, float ra_S, unsigned ra_bits)
{
    if (!s_on) {
        return;
    }
    uint8_t *p = fill_detect3(REC_DETECT4, t_ms, present, motion_sd, dev_sd, level, rssi, rate_hz,
                              nsub, m_max, shadow_bits, np, n_rx, n_end, n_inv, mr_max,
                              pk_q, pk_bb, pk_rate, pk_len);
    memcpy(p, &ra_L, 4); p += 4;
    memcpy(p, &ra_S, 4); p += 4;
    *p++ = (uint8_t)ra_bits;
    s_pl_item.n = (uint16_t)(p - s_pl_item.b);
    post(&s_pl_item);
}

void flog_base(uint32_t t_ms, unsigned source, bool ok, unsigned nsub, unsigned n_selected,
               unsigned channel, float rate_hz, float m_mean, float m_std, float d_mean,
               float d_std, int rssi_cal, int nf_cal)
{
    if (!s_on) {
        return;
    }
    uint8_t *p = s_pl_item.b;
    *p++ = REC_BASE;
    memcpy(p, &t_ms, 4); p += 4;
    *p++ = (uint8_t)source;
    *p++ = ok ? 1 : 0;
    uint16_t u16[2] = { (uint16_t)nsub, (uint16_t)n_selected };
    memcpy(p, u16, 4); p += 4;
    *p++ = (uint8_t)channel;
    float f[5] = { rate_hz, m_mean, m_std, d_mean, d_std };
    memcpy(p, f, sizeof(f)); p += sizeof(f);
    *p++ = (uint8_t)(int8_t)(rssi_cal < -128 ? -128 : (rssi_cal > 127 ? 127 : rssi_cal));
    *p++ = (uint8_t)(int8_t)(nf_cal < -128 ? -128 : (nf_cal > 127 ? 127 : nf_cal));
    s_pl_item.n = (uint16_t)(p - s_pl_item.b);
    post(&s_pl_item);
}

void flog_ranch(uint32_t t_ms, uint32_t block_end_unix, unsigned kind, unsigned flags, unsigned n,
                float level_or_loc, float scale_or_sc, float r_mad, float r_med, float L, float S)
{
    if (!s_on) {
        return;
    }
    uint8_t *p = s_pl_item.b;
    *p++ = REC_RANCH;
    memcpy(p, &t_ms, 4); p += 4;
    memcpy(p, &block_end_unix, 4); p += 4;
    *p++ = (uint8_t)kind;
    *p++ = (uint8_t)flags;
    *p++ = (uint8_t)n;
    float f[6] = { level_or_loc, scale_or_sc, r_mad, r_med, L, S };
    memcpy(p, f, sizeof(f)); p += sizeof(f);
    s_pl_item.n = (uint16_t)(p - s_pl_item.b);
    post(&s_pl_item);
}

void flog_state(uint32_t t_ms, const char *name, int remaining_s)
{
    if (!s_on) {
        return;
    }
    flog_item_t *it = &s_pl_item;
    size_t len = strlen(name);
    if (len > 32) len = 32;
    int32_t rem = remaining_s;
    it->b[0] = REC_STATE;
    memcpy(it->b + 1, &t_ms, 4);
    memcpy(it->b + 5, &rem, 4);
    it->b[9] = (uint8_t)len;
    memcpy(it->b + 10, name, len);
    it->n = (uint16_t)(10 + len);
    post(it);
}

void flog_event(const char *name)
{
    if (!s_on || !s_q) {
        return;
    }
    flog_item_t *it = malloc(sizeof(*it));
    if (!it) {
        return;
    }
    uint32_t t_ms = (uint32_t)(esp_timer_get_time() / 1000);
    int32_t  rem = -1;
    size_t   len = strlen(name);
    if (len > 32) len = 32;
    it->b[0] = REC_STATE;
    memcpy(it->b + 1, &t_ms, 4);
    memcpy(it->b + 5, &rem, 4);
    it->b[9] = (uint8_t)len;
    memcpy(it->b + 10, name, len);
    it->n = (uint16_t)(10 + len);
    uint32_t before = s_flushes;
    if (xQueueSend(s_q, it, pdMS_TO_TICKS(500)) != pdTRUE) {
        s_lost++;
    }
    it->n = 0;
    if (xQueueSend(s_q, it, pdMS_TO_TICKS(500)) == pdTRUE) {
        for (int i = 0; i < 100 && s_flushes == before; i++) {
            vTaskDelay(pdMS_TO_TICKS(20));
        }
    }
    free(it);
}

void flog_get_stats(flog_stats_t *out)
{
    *out = (flog_stats_t){
        .on = s_on, .sectors = s_nsec, .next_sector = s_next, .seq = s_seq,
        .written = s_written, .lost = s_lost, .errors = s_errors, .clock = clock_set(),
    };
}
