/*
 * csi_flog_dl.c - Step 11: download the flash log over Wi-Fi (TCP), so the
 * boards can stay where they calibrated (DECISIONS D-182).
 *
 * The log is a history of when a room was occupied, so the port is closed
 * unless CONFIG_CSI_FLASH_LOG_DL_KEY has at least FLOG_DL_KEY_MIN characters,
 * and every download needs a fresh proof of that key. GET only ever READS
 * the csilog partition. With CONFIG_CSI_REMOTE_CTL the same port also takes
 * "CMD ..." lines, which do change the board (csi_ctl.h, D-183).
 * The sectors themselves are not encrypted: whoever can capture this TCP
 * connection can read them (as with the live stream, csi_stream.h).
 *
 * Protocol, one client at a time, text lines end in '\n':
 *   board   CL11DL 1 <nonce, 32 hex> <station MAC, 12 hex> <ring sectors>
 *   client  GET <from_seq> <proof, 64 hex>
 *           proof = HMAC-SHA256(key, "CL11DL1|<nonce>|<mac>|<from_seq>")
 *   board   DENIED                     (after 1 s; then it closes)
 *        or OK <n>                     then n raw 4096-byte CL11 sectors,
 *                                      oldest first, then it closes
 * Only sectors with seq >= from_seq are sent. A sector the writer replaces
 * during the transfer arrives newer or torn: the exporter sorts by seq and
 * checks each CRC (csi_flog.h). The sector being filled in RAM is not sent.
 * Client: tools/count_lab/flog_fetch.py.
 */
#include <errno.h>
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "esp_log.h"
#include "esp_mac.h"
#include "esp_partition.h"
#include "esp_random.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "lwip/sockets.h"
#include "psa/crypto.h"
#include "csi_ctl.h"
#include "csi_flog.h"

static const char *TAG = "flog-dl";

#define FLOG_DL_KEY_MIN   16
#if CONFIG_CSI_REMOTE_CTL
#define FLOG_DL_STACK     7168     /* esp_ota and a status line with floats */
#else
#define FLOG_DL_STACK     5120
#endif
#define FLOG_DL_PRIO      1        /* below the detector (4), stream (3), log writer (2) */
#define FLOG_DL_SECTOR    4096
#define FLOG_DL_PACE_MS   20       /* per sector: at most ~200 KB/s      */
#define FLOG_DL_LINE_US   (10LL * 1000000LL)

static psa_key_id_t  s_key;
static char          s_mac[13];
static volatile bool s_active;

bool flog_dl_active(void)
{
    return s_active;
}

void flog_dl_hex(const uint8_t *in, size_t n, char *out)
{
    static const char d[] = "0123456789abcdef";
    for (size_t i = 0; i < n; i++) {
        out[2 * i]     = d[in[i] >> 4];
        out[2 * i + 1] = d[in[i] & 15];
    }
    out[2 * n] = 0;
}

static int unhex1(char c)
{
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    return -1;
}

bool flog_dl_unhex(const char *in, uint8_t *out, size_t n)
{
    if (strlen(in) != 2 * n) {
        return false;
    }
    for (size_t i = 0; i < n; i++) {
        int hi = unhex1(in[2 * i]), lo = unhex1(in[2 * i + 1]);
        if (hi < 0 || lo < 0) {
            return false;
        }
        out[i] = (uint8_t)(hi << 4 | lo);
    }
    return true;
}

bool flog_dl_send(int fd, const void *buf, size_t n)
{
    const uint8_t *p = buf;
    while (n) {
        int r = send(fd, p, n, 0);
        if (r <= 0) {
            return false;
        }
        p += r;
        n -= (size_t)r;
    }
    return true;
}

/* One line, without the '\n'. The whole line must arrive within
 * FLOG_DL_LINE_US, so a client that drips bytes cannot hold the port. */
static bool read_line(int fd, char *out, size_t size)
{
    int64_t end = esp_timer_get_time() + FLOG_DL_LINE_US;
    size_t  n = 0;
    while (n + 1 < size && esp_timer_get_time() < end) {
        char c;
        int  r = recv(fd, &c, 1, 0);
        if (r == 0 || (r < 0 && errno != EAGAIN && errno != EWOULDBLOCK)) {
            return false;
        }
        if (r < 0) {
            continue;                     /* 1 s receive timeout: re-check  */
        }
        if (c == '\n') {
            out[n] = 0;
            return true;
        }
        out[n++] = c;
    }
    return false;
}

/* "GET <decimal from_seq> <64 lower-case hex>", nothing else. */
static bool parse_get(const char *line, uint32_t *from_seq, uint8_t proof[32])
{
    if (strncmp(line, "GET ", 4) != 0) {
        return false;
    }
    const char *p = line + 4;
    uint64_t v = 0;
    int digits = 0;
    while (*p >= '0' && *p <= '9' && digits < 10) {
        v = v * 10 + (uint64_t)(*p++ - '0');
        digits++;
    }
    if (digits == 0 || v > UINT32_MAX || *p++ != ' ' || !flog_dl_unhex(p, proof, 32)) {
        return false;
    }
    *from_seq = (uint32_t)v;
    return true;
}

/* true = restart the board once the socket is closed (csi_ctl.c) */
static bool serve(int fd, const char *who)
{
    const esp_partition_t *part = NULL;
    uint32_t nsec = 0, start = 0;
    if (!flog_ring(&part, &nsec, &start)) {
        nsec = 0;                         /* no log: GET sends 0 sectors */
    }
    uint8_t nonce[16];
    char    nonce_hex[33], line[256];
    esp_fill_random(nonce, sizeof(nonce));
    flog_dl_hex(nonce, sizeof(nonce), nonce_hex);
    int n = snprintf(line, sizeof(line), "CL11DL 1 %s %s %" PRIu32 "\n", nonce_hex, s_mac, nsec);
    if (!flog_dl_send(fd, line, (size_t)n)) {
        return false;
    }

    uint32_t from = 0;
    uint8_t  proof[32];
    bool ok = read_line(fd, line, sizeof(line));
#if CONFIG_CSI_REMOTE_CTL
    if (ok && strncmp(line, "CMD ", 4) == 0) {
        return ctl_command(fd, line, nonce_hex, s_mac, s_key, who);
    }
#endif
    ok = ok && parse_get(line, &from, proof);
    if (ok) {
        char msg[80];
        int  m = snprintf(msg, sizeof(msg), "CL11DL1|%s|%s|%" PRIu32, nonce_hex, s_mac, from);
        ok = psa_mac_verify(s_key, PSA_ALG_HMAC(PSA_ALG_SHA_256), (const uint8_t *)msg, (size_t)m,
                            proof, sizeof(proof)) == PSA_SUCCESS;
    }
    if (!ok) {
        ESP_LOGW(TAG, "download refused: %s gave no valid proof of the key", who);
        vTaskDelay(pdMS_TO_TICKS(1000));
        flog_dl_send(fd, "DENIED\n", 7);
        return false;
    }

    uint8_t *sec  = malloc(FLOG_DL_SECTOR);
    uint8_t *pick = calloc((nsec + 7) / 8 + 1, 1);
    s_active = true;
    if (!sec || !pick) {
        ESP_LOGE(TAG, "download: out of memory");
        goto out;
    }
    uint32_t count = 0, sent = 0;
    for (uint32_t k = 0; k < nsec; k++) {
        uint32_t i = (start + k) % nsec, seq;
        if (flog_sector_seq(i, &seq) && seq >= from) {
            pick[i / 8] |= (uint8_t)(1u << (i % 8));
            count++;
        }
    }
    n = snprintf(line, sizeof(line), "OK %" PRIu32 "\n", count);
    int64_t t0 = esp_timer_get_time();
    bool up = flog_dl_send(fd, line, (size_t)n);
    for (uint32_t k = 0; up && k < nsec; k++) {
        uint32_t i = (start + k) % nsec;
        if (!(pick[i / 8] & (1u << (i % 8)))) {
            continue;
        }
        if (esp_partition_read(part, (size_t)i * FLOG_DL_SECTOR, sec, FLOG_DL_SECTOR) != ESP_OK) {
            memset(sec, 0, FLOG_DL_SECTOR);   /* keeps the count; fails its CRC */
        }
        up = flog_dl_send(fd, sec, FLOG_DL_SECTOR);
        sent += up;
        vTaskDelay(pdMS_TO_TICKS(FLOG_DL_PACE_MS));
    }
    ESP_LOGI(TAG, "download to %s: %" PRIu32 " of %" PRIu32 " sectors in %.1f s%s, stack free %u B",
             who, sent, count, (double)(esp_timer_get_time() - t0) / 1e6,
             up ? "" : " (connection lost)", (unsigned)uxTaskGetStackHighWaterMark(NULL));
out:
    s_active = false;
    free(sec);
    free(pick);
    return false;
}

static void dl_task(void *arg)
{
    (void)arg;
    for (;;) {
        int ls = socket(AF_INET, SOCK_STREAM, 0);
        int one = 1;
        struct sockaddr_in a = {
            .sin_family = AF_INET,
            .sin_port = htons(CONFIG_CSI_FLASH_LOG_DL_PORT),
            .sin_addr.s_addr = htonl(INADDR_ANY),
        };
        if (ls < 0 || setsockopt(ls, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one)) < 0 ||
            bind(ls, (struct sockaddr *)&a, sizeof(a)) < 0 || listen(ls, 1) < 0) {
            ESP_LOGE(TAG, "listen on tcp/%d failed (errno %d), retrying in 30 s",
                     CONFIG_CSI_FLASH_LOG_DL_PORT, errno);
            if (ls >= 0) close(ls);
            vTaskDelay(pdMS_TO_TICKS(30000));
            continue;
        }
        for (;;) {
            struct sockaddr_in c;
            socklen_t cl = sizeof(c);
            int fd = accept(ls, (struct sockaddr *)&c, &cl);
            if (fd < 0) {
                break;                         /* re-open the listener        */
            }
            struct timeval rx = { .tv_sec = 1 }, tx = { .tv_sec = 15 };
            setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &rx, sizeof(rx));
            setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tx, sizeof(tx));
            char who[16];
            inet_ntoa_r(c.sin_addr, who, sizeof(who));
            bool restart = serve(fd, who);
            shutdown(fd, SHUT_WR);
            close(fd);
            if (restart) {
                vTaskDelay(pdMS_TO_TICKS(1000));      /* let the answer leave */
                esp_restart();
            }
        }
        close(ls);
        vTaskDelay(pdMS_TO_TICKS(1000));
    }
}

void flog_dl_init(void)
{
    const char *key = CONFIG_CSI_FLASH_LOG_DL_KEY;
    size_t klen = strlen(key);
    if (klen == 0) {
        ESP_LOGI(TAG, "log download over Wi-Fi: off (no key)");
        return;
    }
    if (klen < FLOG_DL_KEY_MIN) {
        ESP_LOGE(TAG, "log download over Wi-Fi: OFF, the key needs at least %d characters",
                 FLOG_DL_KEY_MIN);
        return;
    }
#if !CONFIG_CSI_REMOTE_CTL
    const esp_partition_t *part;
    uint32_t nsec, start;
    if (!flog_ring(&part, &nsec, &start)) {
        ESP_LOGW(TAG, "log download over Wi-Fi: off (no flash log)");
        return;
    }
#endif
    uint8_t mac[6];
    esp_read_mac(mac, ESP_MAC_WIFI_STA);
    flog_dl_hex(mac, sizeof(mac), s_mac);

    psa_key_attributes_t at = PSA_KEY_ATTRIBUTES_INIT;
    psa_set_key_usage_flags(&at, PSA_KEY_USAGE_VERIFY_MESSAGE
#if CONFIG_CSI_REMOTE_CTL
                                 | PSA_KEY_USAGE_SIGN_MESSAGE     /* derives the stream key */
#endif
                            );
    psa_set_key_algorithm(&at, PSA_ALG_HMAC(PSA_ALG_SHA_256));
    psa_set_key_type(&at, PSA_KEY_TYPE_HMAC);
    psa_status_t st = psa_crypto_init();
    if (st == PSA_SUCCESS) {
        st = psa_import_key(&at, (const uint8_t *)key, klen, &s_key);
    }
    if (st != PSA_SUCCESS) {
        ESP_LOGE(TAG, "log download over Wi-Fi: OFF, key import failed (%d)", (int)st);
        return;
    }
    if (xTaskCreate(dl_task, "flog_dl", FLOG_DL_STACK, NULL, FLOG_DL_PRIO, NULL) != pdPASS) {
        ESP_LOGE(TAG, "log download over Wi-Fi: OFF, task create failed");
        return;
    }
    ESP_LOGI(TAG, "log download%s over Wi-Fi: ON, tcp/%d, key required",
#if CONFIG_CSI_REMOTE_CTL
             " and control",
#else
             "",
#endif
             CONFIG_CSI_FLASH_LOG_DL_PORT);
}
