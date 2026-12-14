/*
 * csi_ctl.h - Step 11: control a board over Wi-Fi (CONFIG_CSI_REMOTE_CTL,
 *             DECISIONS D-183): status, firmware update, a calibration at a
 *             clock time, restart. The port and the key are those of the log
 *             download (csi_flog_dl.c); the client is
 *             tools/count_lab/board_ctl.py.
 *
 * After the greeting "CL11DL 1 <nonce> <mac> <sectors>" a client may send,
 * instead of GET:
 *   CMD <cnonce, 32 hex> <proof, 64 hex> <body>\n
 *       proof = HMAC-SHA256(key, "CL11CTL1|<nonce>|<cnonce>|<mac>|<body>")
 *   board: DENIED\n (after 1 s), or OK <json>\n, or ERR <reason>\n
 * Bodies:
 *   status                        one JSON object; keys append-only (since
 *                                 D-184: base_m_mean, base_m_std, base_d_mean,
 *                                 base_d_std, base_nsel, ra_L, ra_S, ra_t;
 *                                 since D-195: cal_every)
 *   confirm                       keep the firmware that is running
 *   reboot                        (unconfirmed firmware then rolls back)
 *   cal <at> <until>              Unix times: calibrate once, from <at> on,
 *                                 never after <until>; "cal 0 0" cancels
 *   cal <at> <until> <every>      the same, then again every <every> seconds
 *                                 (86400 = nightly, D-195): the board books
 *                                 its next window itself after a good
 *                                 calibration and after a missed window
 *                                 (cal_sched.h). "cal 0 0" ends it. Firmware
 *                                 before D-195 answers "ERR usage: ...".
 *   fw <size> <SHA-256, 64 hex>   board: READY\n, then <size> bytes,
 *                                 encrypted, then OK / ERR; then it restarts
 *
 * Firmware bytes are XORed with a keystream, because the image holds the
 * Wi-Fi password and the key itself:
 *   ek       = HMAC-SHA256(key, "CL11CTL1|enc|<nonce>|<cnonce>|<mac>|<sha>")
 *   block i  = HMAC-SHA256(ek, i as u32 little-endian), i = 0, 1, ...
 * Both sides add a fresh nonce, so a keystream is never used twice. The
 * SHA-256 is inside the proof, and the board switches slots only when the
 * decrypted bytes match it.
 *
 * New firmware must be confirmed over this port within CTL_CONFIRM_S; any
 * restart before that, or no confirmation, brings the old firmware back
 * (bootloader rollback). So an update that cannot be controlled any more
 * undoes itself.
 */
#pragma once

#include <stdbool.h>
#include <stdint.h>
#include "sdkconfig.h"

#if CONFIG_CSI_REMOTE_CTL
#include "psa/crypto.h"

#define CTL_CONFIRM_S  600

/* app_main, after nvs_flash_init and flog_init. */
void ctl_init(void);

/* Pipeline task. ctl_cal_due: true when the scheduled calibration should
 * start now; call it only in a phase that can start one. ctl_cal_wait_s:
 * seconds until it (0 = due), -1 = none scheduled or no clock yet.
 * ctl_cal_done: after every calibration, scheduled or not. */
bool ctl_cal_due(void);
int  ctl_cal_wait_s(void);
void ctl_cal_done(bool ok);

typedef struct {
    const char *phase;          /* a string constant                      */
    bool        busy;           /* calibrating: no update, no download    */
    bool        csi;            /* CSI frames of the locked shape arrive  */
    bool        present;
    int         remaining_s;    /* -1 = not counting                      */
    float       motion_sd, dev_sd, rate_hz;
    int         rssi;
    unsigned    nsub;
    /* D-184 (log only): the baseline of the last BASE record (the one in
     * use; during a calibration still the previous one, whole) and the
     * re-anchor shadow */
    bool        base_ok;        /* false = no baseline yet: printed as null */
    float       base_m_mean, base_m_std, base_d_mean, base_d_std;
    unsigned    base_nsel;
    bool        ra_on;          /* CSI_REANCHOR_SHADOW: false = null        */
    float       ra_L, ra_S;
    int64_t     ra_t;           /* unix s of the last anchor, 0 = none      */
} ctl_state_t;
void ctl_set_state(const ctl_state_t *s);      /* once a second            */

/* csi_flog_dl.c's task, for a line that starts with "CMD ". Returns true
 * when the board must restart (after the socket is closed). */
bool ctl_command(int fd, char *line, const char *nonce, const char *mac,
                 psa_key_id_t key, const char *who);

#else

#define ctl_init()        ((void)0)
#define ctl_cal_due()     (false)
#define ctl_cal_wait_s()  (-1)
#define ctl_cal_done(ok)  ((void)(ok))

#endif
