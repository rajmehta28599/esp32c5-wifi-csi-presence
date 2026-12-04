/*
 * csi_stream.h - Step 11: raw CSI over UDP to a lab host (the "count lab").
 *
 * Wire contract (all little-endian, packed):
 *
 *   Host -> board, udp/CONFIG_CSI_STREAM_PORT (5011), every 2 s:
 *       b"CS11HELLO" [+ optional JSON {"session": "..."}]
 *     The sender address becomes the one subscriber (latest HELLO wins).
 *     The lease lasts CS11_LEASE_US after the last HELLO; without a lease
 *     the board sends nothing.
 *
 *   Board -> subscriber, one datagram per CSI frame accepted for streaming:
 *       cs11_hdr_t (32 bytes, below) + csi_len raw info->buf bytes.
 *
 *   Board -> subscriber, once a second while the lease exists:
 *       b"JS11" + the JSON object the firmware prints after "JSON "
 *       (same bytes, no "JSON " prefix, no newline).
 *
 * The CSI callback runs in the Wi-Fi task. stream_offer() only copies the
 * frame into a free slot of a fixed pool and queues the slot index (both
 * with a 0 timeout); a separate task owns the socket and does the sendto.
 * A full pool is a counted drop, never a wait.
 *
 * seq counts datagrams that lwIP ACCEPTED: it is assigned before sendto()
 * and advances only when sendto() succeeds, so a host-side gap means a
 * datagram lost after it left the board. Frames the board itself dropped
 * (pool full, over CS11_MAX_PER_S, control frames in CSI_LLTF_ONLY) never
 * get a seq and are invisible to the host; they appear only in the
 * board's 10 s status line ("stream: ... dropped M ... capped C").
 *
 * flags bit1 (CS11_FLAG_FED) means the frame was QUEUED to the presence
 * detector. The detector can still discard it afterwards (a frame whose
 * length is not the locked CSI shape is skipped in pipeline_task), so it
 * does not mean "used".
 *
 * KNOWN LIMITATION (by contract A): any host that can reach udp/5011 takes
 * the stream over with one CS11HELLO (latest HELLO wins), and the board
 * replies to the HELLO's SOURCE address, so a spoofed-source HELLO makes
 * the board send roughly 800 B x 50-290 datagrams/s to a third party for
 * up to 10 s. Two lab servers aimed at one board take turns every 2 s
 * (a WARN line each time). With CSI_EXTENDER, HELLOs from the extender's
 * own AP subnet are refused (counted as hello_refused). Run the lab on a
 * network you trust.
 */

#pragma once

#include <stdint.h>
#include <stdbool.h>
#include <stddef.h>
#include "sdkconfig.h"
#include "esp_wifi_types.h"

#define CS11_MAGIC          "CS11"
#define CS11_JSON_MAGIC     "JS11"
#define CS11_HELLO          "CS11HELLO"
#define CS11_VERSION        1
#define CS11_MAX_CSI        768
#define CS11_LEASE_US       (10LL * 1000000LL)

#define CS11_FLAG_FROM_AP   0x01   /* src MAC == the upstream AP BSSID       */
#define CS11_FLAG_FED       0x02   /* queued to the detector (not "used")    */
#define CS11_FLAG_CLIENT    0x04   /* src MAC = a client of our extender AP  */
#define CS11_FLAG_RX_SUSPECT 0x08  /* (2026-12-02, D-181) rx_ctrl says the frame
                                      or its channel estimate is bad: rx_state
                                      != 0, rxend_state != 0 or
                                      rx_channel_estimate_info_vld == 0 (C5
                                      MAC v3 fields; logged, never acted on) */

/* CSI_LLTF_ONLY only (it sets dump_ack_en = 1 and captures legacy frames;
 * the default HT/HE-LTF config captures neither). rx_ctrl.sig_len is the
 * MPDU length including the FCS; ACK/CTS are 14, RTS 20, BAR 24, compressed
 * BA 32, the shortest data frame (null data) 28. So 1..32 bytes = a control
 * frame or an empty data frame, neither carries a ping reply. sig_len 0 is
 * treated as "not reported". Used twice: the stream skips these (each
 * streamed datagram is ACKed by the AP, and with dump_ack_en that ACK
 * raises a CSI callback of its own: a self-sustaining chain), and main.c
 * keeps them away from the detector, so the detector's input does not
 * depend on whether a host is subscribed. NOT verified on silicon: the
 * first capture shows the counts in the status line. */
#define CS11_MIN_MPDU_LEN   33

typedef struct __attribute__((packed)) {
    char     magic[4];             /*  0  "CS11"                             */
    uint8_t  version;              /*  4  CS11_VERSION                       */
    uint8_t  flags;                /*  5  CS11_FLAG_*                        */
    uint16_t csi_len;              /*  6  raw CSI bytes after this header    */
    uint32_t seq;                  /*  8  per datagram sent, wraps           */
    uint64_t t_us;                 /* 12  esp_timer_get_time() at callback   */
    int8_t   rssi;                 /* 20                                     */
    int8_t   noise_floor;          /* 21                                     */
    uint8_t  channel;              /* 22                                     */
    uint8_t  bb_format;            /* 23  rx_ctrl.cur_bb_format              */
    uint8_t  src[6];               /* 24  info->mac                          */
    uint8_t  first_word_invalid;   /* 30  0/1                                */
    uint8_t  reserved;             /* 31  0                                  */
} cs11_hdr_t;

_Static_assert(sizeof(cs11_hdr_t) == 32, "CS11 header must be 32 bytes");
/* Every field at its contract-B offset: a swap or retype that keeps the
 * total size would otherwise compile and silently break the host decoder. */
_Static_assert(offsetof(cs11_hdr_t, version)            == 4,  "version");
_Static_assert(offsetof(cs11_hdr_t, flags)              == 5,  "flags");
_Static_assert(offsetof(cs11_hdr_t, csi_len)            == 6,  "csi_len");
_Static_assert(offsetof(cs11_hdr_t, seq)                == 8,  "seq");
_Static_assert(offsetof(cs11_hdr_t, t_us)               == 12, "t_us");
_Static_assert(offsetof(cs11_hdr_t, rssi)               == 20, "rssi");
_Static_assert(offsetof(cs11_hdr_t, noise_floor)        == 21, "noise_floor");
_Static_assert(offsetof(cs11_hdr_t, channel)            == 22, "channel");
_Static_assert(offsetof(cs11_hdr_t, bb_format)          == 23, "bb_format");
_Static_assert(offsetof(cs11_hdr_t, src)                == 24, "src");
_Static_assert(offsetof(cs11_hdr_t, first_word_invalid) == 30, "fwi");
_Static_assert(offsetof(cs11_hdr_t, reserved)           == 31, "reserved");

typedef struct {
    uint32_t sent;          /* CS11 datagrams accepted by sendto()        */
    uint32_t dropped;       /* pool full in the callback                  */
    uint32_t send_err;      /* sendto() < 0                               */
    uint32_t ctrl_skipped;  /* short control frames, CSI_LLTF_ONLY only   */
    uint32_t capped;        /* over CS11_MAX_PER_S                        */
    uint32_t js_sent;       /* JS11 datagrams                             */
    uint32_t hello_refused; /* HELLOs from the extender's AP subnet       */
    uint32_t stack_free;    /* sender task stack high-water mark, bytes;
                               0 = not measured yet                       */
    bool     have_sub;
    uint32_t sub_ip;        /* network byte order                         */
    uint16_t sub_port;      /* host byte order                            */
} stream_stats_t;

#if CONFIG_CSI_STREAM_ENABLE

/* Creates the slot pool, the queues and the sender task. Call after
 * esp_netif_init() (the task opens a lwIP socket). Returns false and logs
 * why when anything could not be allocated; streaming is then off. */
bool stream_init(void);

/* Wi-Fi task. Copies the frame into a slot when a lease exists. */
void stream_offer(const wifi_csi_info_t *info, uint8_t flags, int64_t t_us);

/* Pipeline task. Keeps a copy of the latest JSON object for JS11. */
void stream_publish_json(const char *json, size_t len);

void stream_get_stats(stream_stats_t *out);

#else

static inline bool stream_init(void) { return false; }
static inline void stream_offer(const wifi_csi_info_t *info, uint8_t flags, int64_t t_us)
{
    (void)info; (void)flags; (void)t_us;
}
static inline void stream_publish_json(const char *json, size_t len) { (void)json; (void)len; }
static inline void stream_get_stats(stream_stats_t *out)
{
    *out = (stream_stats_t){ 0 };
}

#endif
