/*
 * csi_flog.h - Step 11: a rolling on-board log in the "csilog" flash
 *              partition, for nights with no lab PC (CONFIG_CSI_FLASH_LOG).
 *
 * What is logged (2026-11-30; the user's boards have 8 MB flash, ~6 MB log):
 *   - every JSON line the detector emits (1 Hz), as a compact record that
 *     tools/count_lab/flog_export.py turns back into the identical JSON;
 *   - one raw CSI frame (the CS11 datagram, csi_stream.h contract B) every
 *     CSI_FLASH_LOG_CSI_PERIOD_MS, from the frames fed to the detector;
 *   - one BOOT record per boot (reset reason).
 * Measured 2026-12-01 (TESTING §5.1 row 14:50): with the office build's
 * 500 ms JSON period and one frame per 10 s, 1520 sectors held 18.5 h
 * (4.5 h of it a leave-room countdown, 1 Hz state lines). With type 5
 * records and one frame per 30 s, about 78 B/s, ~21.8 h (estimate).
 *
 * Format (little-endian, packed). The partition is a ring of 4096-byte
 * sectors, each written once, whole, after an erase:
 *   0  char[4] "CL11"          36 u32 records lost this boot (queue full)
 *   4  u8  version (1)         40 char[24] fw (as the JSON "fw", NUL padded)
 *   5  u8  header length (64)
 *   6  u16 data_len            records start at 64:
 *   8  u32 seq (monotonic over   u16 n (bytes after this field), u8 type,
 *          boots)                payload of n-1 bytes
 *  12  u32 boot_id (random)    type 1 DETECT: u32 t_ms, u8 present, i16 level,
 *  16  u64 t_us at the flush        i8 rssi, u16 nsub, f32 motion_sd,
 *  24  i64 unix_us at the same      f32 dev_sd, f32 rate_hz
 *          instant, 0 = no clock  type 2 STATE: u32 t_ms, i32 remaining_s
 *  32  u32 CRC-32 (zlib) of the     (-1 = none), u8 len, char name[len]
 *          data_len bytes        type 3 CS11: the CS11 datagram
 *                                type 4 BOOT: u32 reset reason
 *                                type 5 DETECT2 (CSI_MOTION_SHADOW): DETECT
 *                                  + f32 m_max + u8 shadow bits
 *                                type 6 DETECT3 (2026-12-02, D-181): DETECT2
 *                                  + u16 np, n_rx, n_end, n_inv, f32 mr_max,
 *                                  u8 pk_q, pk_bb, pk_rate, u16 pk_len
 * A type 1 record exports without "m_max"/"sh" (as image 5e8171c9 printed
 * it); a build after 2026-12-01 with CSI_MOTION_SHADOW off prints them as
 * null, which the export does not add.
 * With CONFIG_CSI_REMOTE_CTL (D-183) three more STATE names, remaining -1:
 * "fw-update", "fw-rollback" and "restart" before the restart they cause,
 * and "fw-confirmed".
 * A sector whose magic, version or CRC does not check is ignored by the
 * exporter (a write cut by a power loss loses at most one sector, ~50 s).
 *
 * Failure policy: a missing partition or any erase/write error turns the
 * log OFF and says so; the detector never waits for it and never restarts
 * because of it.
 */
#pragma once

#include <stdbool.h>
#include <stdint.h>
#include "esp_wifi_types.h"
#include "esp_partition.h"

#if CONFIG_CSI_FLASH_LOG

/* Finds the partition, the newest sector, starts the writer task and SNTP.
 * Call after esp_netif_init(). fw = the JSON "fw" string. */
void flog_init(const char *fw);

/* Wi-Fi task: keeps one frame every CSI_FLASH_LOG_CSI_PERIOD_MS. */
void flog_offer_csi(const wifi_csi_info_t *info, uint8_t flags, int64_t t_us);

/* Pipeline task. */
void flog_detect(uint32_t t_ms, bool present, float motion_sd, float dev_sd,
                 int level, int rssi, float rate_hz, unsigned nsub);
void flog_state(uint32_t t_ms, const char *name, int remaining_s);
void flog_detect2(uint32_t t_ms, bool present, float motion_sd, float dev_sd,
                  int level, int rssi, float rate_hz, unsigned nsub,
                  float m_max, unsigned shadow_bits);

void flog_detect3(uint32_t t_ms, bool present, float motion_sd, float dev_sd,
                  int level, int rssi, float rate_hz, unsigned nsub,
                  float m_max, unsigned shadow_bits,
                  unsigned np, unsigned n_rx, unsigned n_end, unsigned n_inv, float mr_max,
                  unsigned pk_q, unsigned pk_bb, unsigned pk_rate, unsigned pk_len);

/* For the 10 s status line. */
typedef struct {
    bool     on;
    uint32_t sectors;       /* ring size                                  */
    uint32_t next_sector;   /* index the next flush writes                */
    uint32_t seq;           /* seq of the next flush                      */
    uint32_t written;       /* sectors written this boot                  */
    uint32_t lost;          /* records lost (queue full)                  */
    uint32_t errors;        /* erase/write errors                         */
    bool     clock;         /* SNTP time set                              */
} flog_stats_t;
void flog_get_stats(flog_stats_t *out);

/* For csi_flog_dl.c (any task). flog_ring: false = no log; start = the
 * index after the newest sector, i.e. the oldest when the ring has wrapped.
 * flog_sector_seq: false = that sector holds no valid header. */
bool flog_ring(const esp_partition_t **part, uint32_t *sectors, uint32_t *start);
bool flog_sector_seq(uint32_t index, uint32_t *seq);

/* Wi-Fi download of the log (csi_flog_dl.c, D-182). Does nothing unless
 * CSI_FLASH_LOG_DL_KEY is set. Call after flog_init(). */
void flog_dl_init(void);

/* A STATE record called name, then everything so far written to flash now
 * (the RAM sector holds up to ~50 s). Waits at most 2 s; any task. */
void flog_event(const char *name);

/* csi_flog_dl.c, shared with csi_ctl.c */
bool flog_dl_active(void);                        /* a log download is running */
bool flog_dl_send(int fd, const void *buf, size_t n);
void flog_dl_hex(const uint8_t *in, size_t n, char *out);   /* out: 2n + 1 */
bool flog_dl_unhex(const char *in, uint8_t *out, size_t n);  /* exactly 2n lower-case digits */

#else

static inline void flog_init(const char *fw) { (void)fw; }
static inline void flog_dl_init(void) { }
static inline void flog_offer_csi(const wifi_csi_info_t *info, uint8_t flags, int64_t t_us)
{
    (void)info; (void)flags; (void)t_us;
}
static inline void flog_detect(uint32_t t_ms, bool present, float motion_sd, float dev_sd,
                               int level, int rssi, float rate_hz, unsigned nsub)
{
    (void)t_ms; (void)present; (void)motion_sd; (void)dev_sd;
    (void)level; (void)rssi; (void)rate_hz; (void)nsub;
}
static inline void flog_state(uint32_t t_ms, const char *name, int remaining_s)
{
    (void)t_ms; (void)name; (void)remaining_s;
}
static inline void flog_detect3(uint32_t t_ms, bool present, float motion_sd, float dev_sd,
                                int level, int rssi, float rate_hz, unsigned nsub,
                                float m_max, unsigned shadow_bits,
                                unsigned np, unsigned n_rx, unsigned n_end, unsigned n_inv,
                                float mr_max, unsigned pk_q, unsigned pk_bb, unsigned pk_rate,
                                unsigned pk_len)
{
    (void)t_ms; (void)present; (void)motion_sd; (void)dev_sd; (void)level; (void)rssi;
    (void)rate_hz; (void)nsub; (void)m_max; (void)shadow_bits; (void)np; (void)n_rx;
    (void)n_end; (void)n_inv; (void)mr_max; (void)pk_q; (void)pk_bb; (void)pk_rate; (void)pk_len;
}
static inline void flog_detect2(uint32_t t_ms, bool present, float motion_sd, float dev_sd,
                                int level, int rssi, float rate_hz, unsigned nsub,
                                float m_max, unsigned shadow_bits)
{
    (void)t_ms; (void)present; (void)motion_sd; (void)dev_sd; (void)level;
    (void)rssi; (void)rate_hz; (void)nsub; (void)m_max; (void)shadow_bits;
}

#endif
