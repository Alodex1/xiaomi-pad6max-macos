/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/* Native Apple Multitouch trackpad framing (MTCompactV7, report ID 0x31) for
 * Xiaomi Pad 6 Max 14 (yudi) Nanosic 803 magnetic keyboard cover touchpad.
 */
#include "YudiTrackpadMtFrame.h"

unsigned yudi_mt_gap_bucket(uint32_t ms)
{
    static const uint32_t below[WN8030_GAP_BUCKETS - 1] = {10, 20, 30, 45, 60, 100, 250};
    unsigned bucket = 0;
    while (bucket < WN8030_GAP_BUCKETS - 1 && ms >= below[bucket]) ++bucket;
    return bucket;
}

static uint32_t mt_next_ts21(struct yudi_mt *state, uint32_t target_ms)
{
    if (!state->ts_started) {
        state->ts_started = 1;
        state->last_ts21 = target_ms;
    } else if ((int32_t)(target_ms - state->last_ts21) <= 0) {
        state->last_ts21 += 1u;
    } else {
        state->last_ts21 = target_ms;
    }
    return state->last_ts21 & 0x1fffffu;
}

static void mt_pack_header(uint8_t out[4], uint8_t button, uint32_t ts21)
{
    const uint32_t hdr = ((uint32_t)(button & 1u)) | ((ts21 & 0x1fffffu) << 3);
    out[0] = YUDI_MT_ID;
    out[1] = (uint8_t)(hdr & 0xffu);
    out[2] = (uint8_t)((hdr >> 8) & 0xffu);
    out[3] = (uint8_t)((hdr >> 16) & 0xffu);
}

static void mt_pack_contact(uint8_t c[9], uint16_t x, uint16_t y, uint8_t cstate, uint8_t pressure, uint8_t slot_id)
{
    const uint32_t cx = x > YUDI_TP_X_MAX ? YUDI_TP_X_MAX : x;
    const uint32_t cy = y > YUDI_TP_Y_MAX ? YUDI_TP_Y_MAX : y;
    const int32_t raw_x = (int32_t)((cx * YUDI_MT_SPAN_X + (YUDI_TP_X_MAX / 2u)) / YUDI_TP_X_MAX) - YUDI_MT_HALF_X;
    const int32_t raw_y = (int32_t)((cy * YUDI_MT_SPAN_Y + (YUDI_TP_Y_MAX / 2u)) / YUDI_TP_Y_MAX) - 2500;
    const uint32_t ux = (uint32_t)raw_x & 0x1fffu;
    const uint32_t uy = (uint32_t)raw_y & 0x1fffu;
    c[0] = (uint8_t)(ux & 0xffu);
    c[1] = (uint8_t)(((ux >> 8) & 0x1fu) | ((uy & 0x07u) << 5));
    c[2] = (uint8_t)((uy >> 3) & 0xffu);
    c[3] = (uint8_t)(((uy >> 11) & 0x03u) | (2u << 2) | (((uint32_t)cstate & 0x07u) << 5));
    if (cstate == 7u) {
        c[4] = 0; c[5] = 0; c[6] = 0; c[7] = 0;
    } else {
        c[4] = 100u; c[5] = 100u; c[6] = 30u; c[7] = pressure;
    }
    /* Bits 5..7 are angle (4 = neutral/none); bit 4 stays clear. */
    c[8] = (uint8_t)((slot_id & 0x0fu) | (4u << 5));
}

static void mt_stage_add(struct yudi_mt_finger *list, uint8_t *count, uint8_t id, uint16_t x, uint16_t y)
{
    for (uint8_t i = 0; i < *count; ++i) {
        if (list[i].contact_id == id) {
            list[i].x = x;
            list[i].y = y;
            return;
        }
    }
    if (*count < YUDI_MT_MAX_FINGERS) {
        list[*count].contact_id = id;
        list[*count].x = x;
        list[*count].y = y;
        ++(*count);
    }
}

static void mt_commit_frame(struct yudi_mt *state, const struct yudi_mt_finger *fingers, uint8_t nfingers,
                            uint8_t raw_buttons, uint32_t frame_ms, struct yudi_mt_batch *out)
{
    const uint8_t button = (raw_buttons & 3u) ? 1u : 0u;
    const int had_fingers = state->fingers_down != 0;
    const int paused = had_fingers && (frame_ms - state->at_ms > WN8030_POINTER_GAP_MS);
    if (had_fingers) ++state->gaps[yudi_mt_gap_bucket(frame_ms - state->at_ms)];
    state->at_ms = frame_ms;

    uint8_t matched_slot[YUDI_MT_SLOTS] = {0};
    uint8_t retired_slot[YUDI_MT_SLOTS] = {0};
    int finger_slot[YUDI_MT_MAX_FINGERS];
    for (uint8_t i = 0; i < nfingers; ++i) finger_slot[i] = -1;

    for (uint8_t i = 0; i < nfingers; ++i) {
        for (unsigned s = 0; s < YUDI_MT_SLOTS; ++s) {
            if (!state->slots[s].active || matched_slot[s] || retired_slot[s]) continue;
            if (state->slots[s].contact_id != fingers[i].contact_id) continue;
            const int32_t dx = (int32_t)fingers[i].x - (int32_t)state->slots[s].x;
            const int32_t dy = (int32_t)fingers[i].y - (int32_t)state->slots[s].y;
            const int32_t dist = (dx < 0 ? -dx : dx) + (dy < 0 ? -dy : dy);
            if (paused && dist > YUDI_MT_JUMP_COUNTS) {
                retired_slot[s] = 1;
                ++state->restarts;
            } else {
                matched_slot[s] = 1;
                finger_slot[i] = (int)s;
            }
            break;
        }
    }
    for (unsigned s = 0; s < YUDI_MT_SLOTS; ++s) {
        if (state->slots[s].active && !matched_slot[s]) retired_slot[s] = 1;
    }

    uint16_t used_mask = 0;
    for (unsigned s = 0; s < YUDI_MT_SLOTS; ++s) {
        if (matched_slot[s] || retired_slot[s]) used_mask |= (uint16_t)(1u << s);
    }

    if (out->count >= YUDI_MT_MAX_OUT) return;
    uint8_t *frame = out->data[out->count];
    unsigned nrecords = 0;
    int had_retired = 0;

    for (unsigned s = 0; s < YUDI_MT_SLOTS; ++s) {
        if (!retired_slot[s]) continue;
        mt_pack_contact(frame + 4 + 9 * nrecords, state->slots[s].x, state->slots[s].y, 7u, 0u, (uint8_t)(s + 1u));
        ++nrecords;
        had_retired = 1;
        state->slots[s].active = 0;
        state->slots[s].touching = 0;
    }

    int primary_assigned = 0;
    for (uint8_t i = 0; i < nfingers; ++i) {
        int slot = finger_slot[i];
        uint8_t cstate = 4u;
        if (slot < 0) {
            /* MultitouchSupport ends a path only after a frame without its slot: avoid immediate reuse while another slot is free. */
            for (unsigned pass = 0; pass < 2 && slot < 0; ++pass) {
                const uint16_t avoid = (uint16_t)(used_mask | (pass ? 0u : state->retired_last));
                for (unsigned s = 0; s < YUDI_MT_SLOTS; ++s) {
                    if (!(avoid & (uint16_t)(1u << s))) {
                        slot = (int)s;
                        used_mask |= (uint16_t)(1u << s);
                        break;
                    }
                }
            }
            if (slot < 0) continue;
            cstate = 3u;
            state->slots[slot].active = 1;
            state->slots[slot].contact_id = fingers[i].contact_id;
        }
        state->slots[slot].touching = 1;
        state->slots[slot].x = fingers[i].x;
        state->slots[slot].y = fingers[i].y;
        const uint8_t pressure = (button && !primary_assigned) ? 100u : 10u;
        primary_assigned = 1;
        mt_pack_contact(frame + 4 + 9 * nrecords, fingers[i].x, fingers[i].y, cstate, pressure, (uint8_t)(slot + 1u));
        ++nrecords;
    }

    unsigned active_now = 0;
    for (unsigned s = 0; s < YUDI_MT_SLOTS; ++s) {
        if (state->slots[s].active) ++active_now;
    }
    state->fingers_down = (uint8_t)active_now;
    if (active_now > state->max_fingers) state->max_fingers = (uint8_t)active_now;

    if (nrecords == 0 && button == state->buttons) return;
    state->buttons = button;
    uint16_t retired_mask = 0;
    for (unsigned s = 0; s < YUDI_MT_SLOTS; ++s) {
        if (retired_slot[s]) retired_mask |= (uint16_t)(1u << s);
    }
    state->retired_last = retired_mask;

    mt_pack_header(frame, button, mt_next_ts21(state, frame_ms));
    out->length[out->count] = 4u + 9u * nrecords;
    ++out->count;
    ++state->sent;

    if (had_retired && active_now == 0 && button == 0 && out->count < YUDI_MT_MAX_OUT) {
        uint8_t *empty = out->data[out->count];
        mt_pack_header(empty, 0u, mt_next_ts21(state, state->last_ts21 + 1u));
        out->length[out->count] = 4u;
        ++out->count;
        ++state->sent;
        state->retired_last = 0;
    }
}

unsigned yudi_mt_report_len(struct yudi_mt *state, const uint8_t *touchpad, uint32_t length,
                            uint32_t now_ms, struct yudi_mt_batch *out)
{
    if (!out) return 0;
    out->count = 0;
    if (!state || !touchpad || length < WN8030_TOUCHPAD_REPORT || touchpad[0] != WN8030_TOUCHPAD_ID) return 0;
    if (((length - 3u) % 6u) != 0u) return 0;

    uint32_t nslots = (length - 3u) / 6u;
    if (nslots > YUDI_MT_MAX_FINGERS) nslots = YUDI_MT_MAX_FINGERS;

    ++state->reports;
    state->last_len = (uint16_t)length;
    const uint8_t raw_buttons = touchpad[1];
    const uint8_t count = touchpad[length - 1u];

    struct yudi_mt_finger pkt[YUDI_MT_MAX_FINGERS];
    uint8_t pkt_n = 0;
    for (uint32_t f = 0; f < nslots; ++f) {
        const uint8_t *p = touchpad + 2 + 6 * f;
        if (!(p[0] & 1u)) continue;
        mt_stage_add(pkt, &pkt_n, p[1], (uint16_t)(p[2] | p[3] << 8), (uint16_t)(p[4] | p[5] << 8));
    }

    if (count > WN8030_TOUCHPAD_FINGERS || pkt_n > WN8030_TOUCHPAD_FINGERS) ++state->wide;
    if (nslots > WN8030_TOUCHPAD_FINGERS && pkt_n > WN8030_TOUCHPAD_FINGERS) ++state->single_wide;

    if (state->staged_packets_left > 0) {
        if (count == 0 && pkt_n > 0 && now_ms - state->staged_at_ms <= YUDI_MT_STAGE_TIMEOUT_MS) {
            state->staged_buttons |= raw_buttons;
            for (uint8_t i = 0; i < pkt_n; ++i) {
                mt_stage_add(state->staged, &state->staged_count, pkt[i].contact_id, pkt[i].x, pkt[i].y);
            }
            --state->staged_packets_left;
            if (state->staged_packets_left == 0) {
                mt_commit_frame(state, state->staged, state->staged_count, state->staged_buttons, now_ms, out);
                state->staged_count = 0;
                state->staged_buttons = 0;
            }
            return out->count;
        }
        state->staged_packets_left = 0;
        mt_commit_frame(state, state->staged, state->staged_count, state->staged_buttons, state->staged_at_ms, out);
        state->staged_count = 0;
        state->staged_buttons = 0;
    }

    if (count == 0 && pkt_n > 0) return out->count;

    if (count > nslots && pkt_n > 0) {
        const uint8_t capped = count > YUDI_MT_MAX_FINGERS ? YUDI_MT_MAX_FINGERS : count;
        state->staged_count = 0;
        for (uint8_t i = 0; i < pkt_n; ++i) {
            mt_stage_add(state->staged, &state->staged_count, pkt[i].contact_id, pkt[i].x, pkt[i].y);
        }
        state->staged_buttons = raw_buttons;
        state->staged_at_ms = now_ms;
        state->staged_packets_left = (uint8_t)((capped - 1u) / nslots);
        return out->count;
    }

    mt_commit_frame(state, pkt, pkt_n, raw_buttons, now_ms, out);
    return out->count;
}

unsigned yudi_mt_report(struct yudi_mt *state, const uint8_t touchpad[WN8030_TOUCHPAD_REPORT],
                        uint32_t now_ms, struct yudi_mt_batch *out)
{
    return yudi_mt_report_len(state, touchpad, WN8030_TOUCHPAD_REPORT, now_ms, out);
}
