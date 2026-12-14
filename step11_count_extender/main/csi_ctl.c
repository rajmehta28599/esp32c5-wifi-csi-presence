/*
 * csi_ctl.c - Step 11: control a board over Wi-Fi. Protocol, security and
 *             rollback rule: csi_ctl.h. DECISIONS D-183.
 */
#include <errno.h>
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "esp_app_desc.h"
#include "esp_app_format.h"
#include "esp_log.h"
#include "esp_ota_ops.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "lwip/sockets.h"
#include "nvs.h"
#include "csi_ctl.h"
#include "rgb_led.h"
#include "csi_flog.h"
#include "cal_sched.h"

static const char *TAG = "ctl";

/* An image without a key could be uploaded but never confirmed. */
_Static_assert(sizeof(CONFIG_CSI_FLASH_LOG_DL_KEY) > 16,
               "CSI_REMOTE_CTL needs a CSI_FLASH_LOG_DL_KEY of at least 16 characters");

#define CTL_NVS          "csictl"
#define CTL_CHUNK        4096
#define CTL_IDLE_US      (15LL * 1000000LL)     /* no byte for this long  */
#define CTL_FW_MAX_US    (300LL * 1000000LL)

enum { CAL_NONE = 0, CAL_OK, CAL_FAILED, CAL_MISSED };

static portMUX_TYPE s_lock = portMUX_INITIALIZER_UNLOCKED;
static int64_t      s_cal_at, s_cal_until;      /* 0 = none scheduled     */
static int64_t      s_cal_every;                /* 0 = once (D-195)       */
static int64_t      s_cal_last;                 /* when, 0 = not recorded */
static uint8_t      s_cal_res;
static ctl_state_t  s_state = { .phase = "boot", .remaining_s = -1 };
static volatile bool s_updating, s_unconfirmed;
static int64_t      s_confirm_by;               /* esp_timer time         */

static bool clock_set(void)
{
    return time(NULL) > 1700000000;
}

/* ---- the schedule, in NVS so that a power cut does not lose it ---- */
static esp_err_t cal_store(void)
{
    int64_t at, until, every, last;
    uint8_t res;
    portENTER_CRITICAL(&s_lock);
    at = s_cal_at; until = s_cal_until; every = s_cal_every; last = s_cal_last; res = s_cal_res;
    portEXIT_CRITICAL(&s_lock);
    nvs_handle_t h;
    esp_err_t e = nvs_open(CTL_NVS, NVS_READWRITE, &h);
    if (e != ESP_OK) {
        return e;
    }
    e = nvs_set_i64(h, "at", at);
    if (e == ESP_OK) e = nvs_set_i64(h, "until", until);
    if (e == ESP_OK) e = nvs_set_i64(h, "every", every);
    if (e == ESP_OK) e = nvs_set_i64(h, "last", last);
    if (e == ESP_OK) e = nvs_set_u8(h, "res", res);
    if (e == ESP_OK) e = nvs_commit(h);
    nvs_close(h);
    return e;
}

static void cal_get(int64_t *at, int64_t *until)
{
    portENTER_CRITICAL(&s_lock);
    *at = s_cal_at;
    *until = s_cal_until;
    portEXIT_CRITICAL(&s_lock);
}

int ctl_cal_wait_s(void)
{
    int64_t at, until;
    cal_get(&at, &until);
    if (!at || !clock_set()) {
        return -1;
    }
    int64_t now = time(NULL);
    if (now >= until) {
        return -1;
    }
    return now >= at ? 0 : (int)(at - now);
}

bool ctl_cal_due(void)
{
    int64_t at, until;
    cal_get(&at, &until);
    if (!at || !clock_set()) {
        return false;
    }
    int64_t now = time(NULL);
    if (now < at) {
        return false;
    }
    if (now >= until) {
        /* One-off: cleared. Repeating (D-195): on to the next window that
         * has not ended, so a night without power does not end the series. */
        portENTER_CRITICAL(&s_lock);
        cal_slot_t sl = { s_cal_at, s_cal_until, s_cal_every };
        bool again = cal_slot_advance(&sl, now);
        s_cal_at = sl.at; s_cal_until = sl.until; s_cal_every = sl.every;
        s_cal_res = CAL_MISSED;
        portEXIT_CRITICAL(&s_lock);
        ESP_LOGW(TAG, "the scheduled calibration was missed (no power, clock or CSI in its window)%s",
                 again ? "; the next window is booked" : "");
        cal_store();
        return false;
    }
    /* Wi-Fi traffic of a transfer would go into the calibration: wait. */
    return !s_updating && !flog_dl_active();
}

void ctl_cal_done(bool ok)
{
    portENTER_CRITICAL(&s_lock);
    s_cal_last = clock_set() ? (int64_t)time(NULL) : 0;
    s_cal_res = ok ? CAL_OK : CAL_FAILED;
    /* A failed one stays scheduled and is repeated until its end time. Any
     * good one before <at> (the button) leaves the schedule alone. A good
     * one in the window clears a one-off slot and moves a repeating one to
     * its next window (D-195). */
    if (ok && s_cal_at && s_cal_last >= s_cal_at) {
        cal_slot_t sl = { s_cal_at, s_cal_until, s_cal_every };
        cal_slot_advance(&sl, s_cal_last);
        s_cal_at = sl.at; s_cal_until = sl.until; s_cal_every = sl.every;
    }
    portEXIT_CRITICAL(&s_lock);
    esp_err_t e = cal_store();
    if (e != ESP_OK) {
        ESP_LOGE(TAG, "calibration record not stored: %s", esp_err_to_name(e));
    }
}

void ctl_set_state(const ctl_state_t *s)
{
    portENTER_CRITICAL(&s_lock);
    s_state = *s;
    portEXIT_CRITICAL(&s_lock);
}

/* ---- confirm or roll back ---- */
static void confirm_task(void *arg)
{
    (void)arg;
    while (s_unconfirmed && esp_timer_get_time() < s_confirm_by) {
        vTaskDelay(pdMS_TO_TICKS(1000));
    }
    if (s_unconfirmed) {
        ESP_LOGE(TAG, "new firmware was not confirmed in %d s - going back to the old one", CTL_CONFIRM_S);
        flog_event("fw-rollback");
        esp_err_t e = esp_ota_mark_app_invalid_rollback_and_reboot();
        ESP_LOGE(TAG, "rollback failed (%s) - staying on this firmware", esp_err_to_name(e));
    }
    vTaskDelete(NULL);
}

void ctl_init(void)
{
    nvs_handle_t h;
    if (nvs_open(CTL_NVS, NVS_READONLY, &h) == ESP_OK) {
        nvs_get_i64(h, "at", &s_cal_at);
        nvs_get_i64(h, "until", &s_cal_until);
        nvs_get_i64(h, "every", &s_cal_every);      /* absent before D-195: 0 */
        nvs_get_i64(h, "last", &s_cal_last);
        nvs_get_u8(h, "res", &s_cal_res);
        nvs_close(h);
    }
    const esp_partition_t *run = esp_ota_get_running_partition();
    esp_ota_img_states_t st = ESP_OTA_IMG_UNDEFINED;
    esp_ota_get_state_partition(run, &st);          /* error: a USB flash */
    ESP_LOGI(TAG, "remote control ON, running from %s, %s; calibration scheduled: %s", run->label,
             st == ESP_OTA_IMG_PENDING_VERIFY ? "NOT confirmed yet" : "confirmed",
             !s_cal_at ? "no" : s_cal_every ? "yes, repeating" : "yes");
    if (st == ESP_OTA_IMG_PENDING_VERIFY) {
        s_unconfirmed = true;
        s_confirm_by = esp_timer_get_time() + CTL_CONFIRM_S * 1000000LL;
        if (xTaskCreate(confirm_task, "ctl_confirm", 4096, NULL, 1, NULL) != pdPASS) {
            ESP_LOGE(TAG, "confirm task failed - going back to the old firmware");
            esp_restart();                          /* unconfirmed = rollback */
        }
    }
}

/* ---- commands ---- */
static void reply(int fd, const char *kind, const char *text)
{
    char b[96];
    int n = snprintf(b, sizeof(b), "%s %s\n", kind, text);
    if (n > 0 && n < (int)sizeof(b)) {
        flog_dl_send(fd, b, (size_t)n);
    }
}

static void cmd_status(int fd)
{
    static const char *const RES[] = { "none", "ok", "failed", "missed" };
    ctl_state_t st;
    int64_t at, until, every, last;
    uint8_t res;
    portENTER_CRITICAL(&s_lock);
    st = s_state; at = s_cal_at; until = s_cal_until; every = s_cal_every; last = s_cal_last; res = s_cal_res;
    portEXIT_CRITICAL(&s_lock);
    const esp_app_desc_t *d = esp_app_get_description();
    const esp_partition_t *run = esp_ota_get_running_partition();
    const esp_partition_t *nxt = esp_ota_get_next_update_partition(NULL);
    flog_stats_t fl;
    flog_get_stats(&fl);
    char elf[65];
    flog_dl_hex(d->app_elf_sha256, 32, elf);
    int64_t left = s_unconfirmed ? (s_confirm_by - esp_timer_get_time()) / 1000000 : 0;
    /* D-184 keys after "stack" (append-only; null when not known) */
    char tail[320];
    int t = st.base_ok
        ? snprintf(tail, sizeof(tail), ",\"base_m_mean\":%.4f,\"base_m_std\":%.4f,\"base_d_mean\":%.4f,"
                   "\"base_d_std\":%.4f,\"base_nsel\":%u", st.base_m_mean, st.base_m_std,
                   st.base_d_mean, st.base_d_std, st.base_nsel)
        : snprintf(tail, sizeof(tail), ",\"base_m_mean\":null,\"base_m_std\":null,\"base_d_mean\":null,"
                   "\"base_d_std\":null,\"base_nsel\":null");
    if (t > 0 && t < (int)sizeof(tail)) {
        if (st.ra_on) {
            snprintf(tail + t, sizeof(tail) - (size_t)t, ",\"ra_L\":%.2f,\"ra_S\":%.2f,\"ra_t\":%" PRId64,
                     st.ra_L, st.ra_S, st.ra_t);
        } else {
            snprintf(tail + t, sizeof(tail) - (size_t)t, ",\"ra_L\":null,\"ra_S\":null,\"ra_t\":null");
        }
    } else {
        tail[0] = 0;
    }
    /* D-195 key after the D-184 ones: the slot's period, 0 = once */
    size_t u = strlen(tail);
    snprintf(tail + u, sizeof(tail) - u, ",\"cal_every\":%" PRId64, every);
    /* 1024 until 2026-12-07; the client reads at most 2048 per line */
    char *b = malloc(1536);
    if (!b) {
        reply(fd, "ERR", "out of memory");
        return;
    }
    int n = snprintf(b, 1536,
        "OK {\"ctl\":1,\"version\":\"%.31s\",\"elf\":\"%s\",\"slot\":\"%s\",\"slot_size\":%" PRIu32 ","
        "\"unconfirmed\":%d,\"confirm_left_s\":%d,\"uptime_s\":%" PRIu32 ",\"reset\":%d,\"clock\":%" PRId64 ","
        "\"phase\":\"%s\",\"remaining_s\":%d,\"busy\":%d,\"csi\":%d,\"present\":%d,\"motion_sd\":%.2f,"
        "\"dev_sd\":%.2f,\"nsub\":%u,\"rssi\":%d,\"rate_hz\":%.1f,\"heap\":%" PRIu32 ",\"heap_min\":%" PRIu32 ","
        "\"log_on\":%d,\"log_sectors\":%" PRIu32 ",\"log_seq\":%" PRIu32 ",\"log_lost\":%" PRIu32 ","
        "\"log_errors\":%" PRIu32 ",\"cal_at\":%" PRId64 ",\"cal_until\":%" PRId64 ",\"cal_last\":%" PRId64 ","
        "\"cal_result\":\"%s\",\"stack\":%u%s}\n",
        d->version, elf, run->label, nxt ? nxt->size : 0,
        s_unconfirmed ? 1 : 0, (int)(left > 0 ? left : 0),
        (uint32_t)(esp_timer_get_time() / 1000000), (int)esp_reset_reason(),
        clock_set() ? (int64_t)time(NULL) : 0,
        st.phase, st.remaining_s, st.busy, st.csi, st.present, st.motion_sd, st.dev_sd, st.nsub,
        st.rssi, st.rate_hz, esp_get_free_heap_size(), esp_get_minimum_free_heap_size(),
        fl.on, fl.sectors, fl.seq, fl.lost, fl.errors, at, until, last,
        RES[res < 4 ? res : 0], (unsigned)uxTaskGetStackHighWaterMark(NULL), tail);
    if (n > 0 && n < 1536) {
        flog_dl_send(fd, b, (size_t)n);
    } else {
        reply(fd, "ERR", "status too long");
    }
    free(b);
}

static void cmd_confirm(int fd)
{
    if (s_unconfirmed) {
        esp_err_t e = esp_ota_mark_app_valid_cancel_rollback();
        if (e != ESP_OK) {
            reply(fd, "ERR", esp_err_to_name(e));
            return;
        }
        s_unconfirmed = false;
        ESP_LOGW(TAG, "firmware confirmed");
        flog_event("fw-confirmed");
    }
    reply(fd, "OK", "{\"unconfirmed\":0}");
}

static void cmd_cal(int fd, const char *p)
{
    char *e1, *e2, *e3;
    int64_t at = strtoll(p, &e1, 10), until = strtoll(e1, &e2, 10), every = 0;
    if (e1 == p || e2 == e1 || (*e2 && *e2 != ' ')) {
        reply(fd, "ERR", "usage: cal <at> <until> [<every>]");
        return;
    }
    if (*e2) {                                      /* D-195: a period */
        every = strtoll(e2, &e3, 10);
        if (e3 == e2 || *e3) {
            reply(fd, "ERR", "usage: cal <at> <until> [<every>]");
            return;
        }
    }
    if ((at != 0 || until != 0) && !clock_set()) {
        reply(fd, "ERR", "the board has no clock yet (SNTP)");
        return;
    }
    const char *why = cal_slot_check(at, until, every, clock_set() ? (int64_t)time(NULL) : 0);
    if (why) {
        reply(fd, "ERR", why);
        return;
    }
    portENTER_CRITICAL(&s_lock);
    s_cal_at = at;
    s_cal_until = until;
    s_cal_every = every;
    portEXIT_CRITICAL(&s_lock);
    esp_err_t e = cal_store();
    if (e != ESP_OK) {
        reply(fd, "ERR", esp_err_to_name(e));
        return;
    }
    char b[88];
    snprintf(b, sizeof(b), "{\"cal_at\":%" PRId64 ",\"cal_until\":%" PRId64 ",\"cal_every\":%" PRId64 "}",
             at, until, every);
    ESP_LOGW(TAG, "calibration %s", !at ? "schedule cleared" : every ? "scheduled, repeating" : "scheduled");
    reply(fd, "OK", b);
}

/* HMAC(key, text) as a new volatile key that can only compute HMACs. */
static bool derive_stream_key(psa_key_id_t key, const char *text, size_t n, psa_key_id_t *out)
{
    uint8_t ek[32];
    size_t  ol = 0;
    psa_status_t st = psa_mac_compute(key, PSA_ALG_HMAC(PSA_ALG_SHA_256), (const uint8_t *)text, n,
                                      ek, sizeof(ek), &ol);
    if (st == PSA_SUCCESS) {
        psa_key_attributes_t at = PSA_KEY_ATTRIBUTES_INIT;
        psa_set_key_usage_flags(&at, PSA_KEY_USAGE_SIGN_MESSAGE);
        psa_set_key_algorithm(&at, PSA_ALG_HMAC(PSA_ALG_SHA_256));
        psa_set_key_type(&at, PSA_KEY_TYPE_HMAC);
        st = psa_import_key(&at, ek, sizeof(ek), out);
    }
    memset(ek, 0, sizeof(ek));
    return st == PSA_SUCCESS;
}

static bool xor_stream(psa_key_id_t ek, uint32_t *block, uint8_t *p, size_t n)
{
    for (size_t o = 0; o < n; o += 32) {
        uint32_t i = *block;
        uint8_t  c[4] = { (uint8_t)i, (uint8_t)(i >> 8), (uint8_t)(i >> 16), (uint8_t)(i >> 24) };
        uint8_t  ks[32];
        size_t   ol = 0;
        if (psa_mac_compute(ek, PSA_ALG_HMAC(PSA_ALG_SHA_256), c, sizeof(c), ks, sizeof(ks), &ol) != PSA_SUCCESS) {
            return false;
        }
        for (size_t k = 0; k < 32 && o + k < n; k++) {
            p[o + k] ^= ks[k];
        }
        (*block)++;
    }
    return true;
}

/* NULL = this firmware project's image for this chip */
static const char *image_problem(const uint8_t *p, size_t n)
{
    const size_t off = sizeof(esp_image_header_t) + sizeof(esp_image_segment_header_t);
    esp_image_header_t h;
    esp_app_desc_t d;
    if (n < off + sizeof(d)) {
        return "image too small";
    }
    memcpy(&h, p, sizeof(h));
    memcpy(&d, p + off, sizeof(d));
    if (h.magic != ESP_IMAGE_HEADER_MAGIC || h.chip_id != CONFIG_IDF_FIRMWARE_CHIP_ID) {
        return "not an image for this chip";
    }
    if (d.magic_word != ESP_APP_DESC_MAGIC_WORD ||
        strncmp(d.project_name, esp_app_get_description()->project_name, sizeof(d.project_name)) != 0) {
        return "not this firmware project";
    }
    return NULL;
}

static bool cmd_fw(int fd, const char *p, const char *nonce, const char *cnonce, const char *mac,
                   psa_key_id_t key, const char *who)
{
    char *e;
    unsigned long size = strtoul(p, &e, 10);
    uint8_t want[32];
    if (e == p || *e != ' ' || !flog_dl_unhex(e + 1, want, sizeof(want))) {
        reply(fd, "ERR", "usage: fw <size> <sha256>");
        return false;
    }
    const char *sha_hex = e + 1;
    const esp_partition_t *dst = esp_ota_get_next_update_partition(NULL);
    portENTER_CRITICAL(&s_lock);
    bool busy = s_state.busy;
    portEXIT_CRITICAL(&s_lock);
    int wait = ctl_cal_wait_s();
    const char *no = !dst ? "no second app slot (partition table)"
                   : s_unconfirmed ? "confirm the running firmware first"
                   : busy ? "the board is calibrating"
                   : (wait >= 0 && wait < 600) ? "a calibration is due within 10 minutes"
                   : (size < CTL_CHUNK || size > dst->size) ? "image size does not fit the slot" : NULL;
    if (no) {
        reply(fd, "ERR", no);
        return false;
    }

    char msg[224];
    int  m = snprintf(msg, sizeof(msg), "CL11CTL1|enc|%s|%s|%s|%s", nonce, cnonce, mac, sha_hex);
    psa_key_id_t ek = 0;
    psa_hash_operation_t sha = PSA_HASH_OPERATION_INIT;
    uint8_t *buf = malloc(CTL_CHUNK);
    esp_ota_handle_t ota = 0;
    const char *err = NULL;
    char        ebuf[64];
    esp_err_t   r = ESP_OK;
    unsigned long got = 0;
    uint32_t    block = 0;

    s_updating = true;
    if (!buf || !derive_stream_key(key, msg, (size_t)m, &ek) ||
        psa_hash_setup(&sha, PSA_ALG_SHA_256) != PSA_SUCCESS) {
        err = "out of memory";
    } else if ((r = esp_ota_begin(dst, OTA_WITH_SEQUENTIAL_WRITES, &ota)) != ESP_OK) {
        ota = 0;
        err = "esp_ota_begin";
    }
    if (!err && !flog_dl_send(fd, "READY\n", 6)) {
        err = "connection lost";
    }
    int64_t t0 = esp_timer_get_time(), last = t0;
    bool lost = err != NULL;
    /* After a refusal the rest is still read and thrown away: closing with
     * the client mid-send left it waiting 30 s without the reason (seen
     * 2026-12-04). */
    while (!lost && got < size) {
        size_t want_n = size - got < CTL_CHUNK ? size - got : CTL_CHUNK, have = 0;
        while (have < want_n) {
            int k = recv(fd, buf + have, want_n - have, 0);
            int64_t now = esp_timer_get_time();
            if (k > 0) {
                have += (size_t)k;
                last = now;
            } else if (k == 0 || (errno != EAGAIN && errno != EWOULDBLOCK) ||
                       now - last > CTL_IDLE_US) {
                err = err ? err : "connection lost";
                lost = true;
                break;
            }
            if (now - t0 > CTL_FW_MAX_US) {
                err = err ? err : "too slow";
                lost = true;
                break;
            }
        }
        if (lost) {
            break;
        }
        if (err) {
            got += have;
            continue;
        }
        if (!xor_stream(ek, &block, buf, have) || psa_hash_update(&sha, buf, have) != PSA_SUCCESS) {
            err = "decryption";
        } else if (got == 0 && (err = image_problem(buf, have)) != NULL) {
            /* refused before anything is written */
        } else if ((r = esp_ota_write(ota, buf, have)) != ESP_OK) {
            err = "esp_ota_write";
        }
        got += have;
    }
    if (!err && psa_hash_verify(&sha, want, sizeof(want)) != PSA_SUCCESS) {
        err = "SHA-256 does not match";
    }
    if (!err) {
        r = esp_ota_end(ota);
        ota = 0;                             /* freed, whatever it returned */
        if (r != ESP_OK) {
            err = "image check";
        } else if ((r = esp_ota_set_boot_partition(dst)) != ESP_OK) {
            err = "esp_ota_set_boot_partition";
        }
    }
    if (ota) {
        esp_ota_abort(ota);
    }
    psa_hash_abort(&sha);
    if (ek) {
        psa_destroy_key(ek);
    }
    free(buf);
    s_updating = false;
    if (err) {
        snprintf(ebuf, sizeof(ebuf), "%s%s%s", err, r != ESP_OK ? ": " : "", r != ESP_OK ? esp_err_to_name(r) : "");
        ESP_LOGE(TAG, "firmware update from %s refused after %lu of %lu B: %s", who, got, size, ebuf);
        reply(fd, "ERR", ebuf);
        return false;
    }
    ESP_LOGW(TAG, "firmware update from %s: %lu B into %s in %.1f s, stack free %u B - restarting", who, size,
             dst->label, (double)(esp_timer_get_time() - t0) / 1e6, (unsigned)uxTaskGetStackHighWaterMark(NULL));
    snprintf(ebuf, sizeof(ebuf), "{\"slot\":\"%s\"}", dst->label);
    reply(fd, "OK", ebuf);
    flog_event("fw-update");
    return true;
}

bool ctl_command(int fd, char *line, const char *nonce, const char *mac, psa_key_id_t key, const char *who)
{
    /* "CMD " cnonce[32] ' ' proof[64] ' ' body */
    uint8_t proof[32], cn[16];
    char   *cnonce = line + 4, *ph = line + 37, *body = line + 102;
    bool ok = strlen(line) > 102 && line[36] == ' ' && line[101] == ' ';
    if (ok) {
        line[36] = line[101] = 0;
        ok = flog_dl_unhex(cnonce, cn, sizeof(cn)) && flog_dl_unhex(ph, proof, sizeof(proof));
    }
    if (ok) {
        char msg[256];
        int  m = snprintf(msg, sizeof(msg), "CL11CTL1|%s|%s|%s|%s", nonce, cnonce, mac, body);
        ok = m > 0 && m < (int)sizeof(msg) &&
             psa_mac_verify(key, PSA_ALG_HMAC(PSA_ALG_SHA_256), (const uint8_t *)msg, (size_t)m,
                            proof, sizeof(proof)) == PSA_SUCCESS;
    }
    if (!ok) {
        ESP_LOGW(TAG, "command refused: %s gave no valid proof of the key", who);
        vTaskDelay(pdMS_TO_TICKS(1000));
        flog_dl_send(fd, "DENIED\n", 7);
        return false;
    }
    if (strcmp(body, "status") == 0) {
        cmd_status(fd);
    } else if (strcmp(body, "confirm") == 0) {
        cmd_confirm(fd);
    } else if (strcmp(body, "reboot") == 0) {
        ESP_LOGW(TAG, "restart requested by %s", who);
        reply(fd, "OK", "{}");
        flog_event("restart");
        return true;
    } else if (strncmp(body, "cal ", 4) == 0) {
        cmd_cal(fd, body + 4);
    } else if (strncmp(body, "led ", 4) == 0) {
        /* "led <flashes> <seconds>": flash the RGB LED (D-186); 0 0 stops */
        int n = -1, sec = -1;
        char extra;
        int rc = sscanf(body + 4, "%d %d %c", &n, &sec, &extra) == 2 ? rgb_led_identify(n, sec) : -1;
        if (rc == 0)       reply(fd, "OK", "{}");
        else if (rc == -2) reply(fd, "ERR", "this firmware has no RGB LED (CSI_RGB_LED_GPIO -1)");
        else               reply(fd, "ERR", "usage: led <flashes 0-9> <seconds 0-300>");
    } else if (strncmp(body, "fw ", 3) == 0) {
        return cmd_fw(fd, body + 3, nonce, cnonce, mac, key, who);
    } else {
        reply(fd, "ERR", "unknown command");
    }
    return false;
}
