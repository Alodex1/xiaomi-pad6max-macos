/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/* Native Apple Multitouch trackpad framing (MTCompactV7, report ID 0x31) for
 * Xiaomi Pad 6 Max 14 (yudi) Nanosic 803 magnetic keyboard cover touchpad
 * (measured raw 2600 x 1625 counts, isotropic 25 counts/mm -> 104.00 x 65.00 mm).
 */
#ifndef YUDI_TRACKPAD_MT_FRAME_H
#define YUDI_TRACKPAD_MT_FRAME_H

#include <stdint.h>
#include "Wn8030.h"

#ifdef __cplusplus
extern "C" {
#endif

#define YUDI_MT_ID               0x31u
#define YUDI_MT_SLOTS            15u
#define YUDI_MT_MAX_FINGERS      8u
#define YUDI_MT_MAX_REPORT       144u
#define YUDI_MT_MAX_OUT          3u
#define YUDI_MT_JUMP_COUNTS      300
#define YUDI_MT_STAGE_TIMEOUT_MS 25u
#define YUDI_TP_X_MAX            2600u
#define YUDI_TP_Y_MAX            1625u

/* Physical surface dimensions for yudi Nanosic 803 touchpad (hundredths of mm):
 * 104.00 mm x 65.00 mm (16:10 isotropic at 25 counts/mm) -> X in [-5200, +5200],
 * Y in [0, +6500] (via Apple HSTFrameParser 2*raw_x, 2*raw_y + 5000). */
#define YUDI_MT_WIDTH_HMM        10400u
#define YUDI_MT_HEIGHT_HMM       6500u
#define YUDI_MT_HALF_X           2600
#define YUDI_MT_SPAN_X           5200u
#define YUDI_MT_SPAN_Y           3250u

struct yudi_mt_slot {
    uint8_t active, contact_id, touching;
    uint16_t x, y;
};

struct yudi_mt_finger {
    uint8_t contact_id;
    uint16_t x, y;
};

struct yudi_mt {
    struct yudi_mt_slot slots[YUDI_MT_SLOTS];
    struct yudi_mt_finger staged[YUDI_MT_MAX_FINGERS];
    uint8_t staged_count, staged_packets_left, staged_buttons;
    uint32_t staged_at_ms;
    uint8_t buttons, fingers_down, ts_started, max_fingers;
    uint16_t retired_last, last_len;
    uint32_t at_ms, last_ts21;
    uint32_t reports, sent, restarts, wide, single_wide;
    uint32_t gaps[WN8030_GAP_BUCKETS];
};

struct yudi_mt_batch {
    unsigned count;
    uint32_t length[YUDI_MT_MAX_OUT];
    uint8_t data[YUDI_MT_MAX_OUT][YUDI_MT_MAX_REPORT];
};

unsigned yudi_mt_gap_bucket(uint32_t ms);
unsigned yudi_mt_report_len(struct yudi_mt *state, const uint8_t *touchpad, uint32_t length,
                            uint32_t now_ms, struct yudi_mt_batch *out);
unsigned yudi_mt_report(struct yudi_mt *state, const uint8_t touchpad[WN8030_TOUCHPAD_REPORT],
                        uint32_t now_ms, struct yudi_mt_batch *out);

#ifdef __cplusplus
}
#endif

#endif /* YUDI_TRACKPAD_MT_FRAME_H */
