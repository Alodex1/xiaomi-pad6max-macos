/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/* Opt-in SM8475 SLPI (PAS 12, slpi_region@0x88000000 + 0x1900000, remote-pid 3, IPCC client 4)
 * bring-up + QRTR SNS_CLIENT_SVC (400) client for ALS (ambient_light) and Gravity/Accel (accel).
 * Included inside AdspProbe.cpp's anonymous namespace so SLPI shares SMEM/IPCC/SCM/RPMh on the
 * single polled adspThread with zero lock/doorbell contention. Default OFF (invoked via Port 0
 * `slpi start` or boot-arg `slpi=1`). */
#ifndef YUDI_SLPI_H
#define YUDI_SLPI_H

#include <IOKit/IOPlatformExpert.h>
#include <libkern/c++/OSNumber.h>

extern "C" {
#include "QcomQrtr.h"
#include "YudiQshAls.h"
volatile int32_t native_slpi_stats[16];
/* [0] stage (0 idle, 1 part, 2 fw, 3 smp2p, 4 rails, 5 loaded, 6 started, 7 ready, 8 glink, 9 qrtr,
 *            10 svc400, 11 suid_req, 12 streaming, <0 error stage),
 * [1] last err, [2] ipcc doorbells, [3] slave bits, [4] fw_kb, [5] ready_ms,
 * [6] glink rx, [7] glink tx, [8] qrtr rx, [9] qrtr tx,
 * [10] als millilux, [11] als samples, [12] remote svc count, [13] svc400 node, [14] svc400 port, [15] qmi ind count */
volatile int32_t native_slpi_accel[8];
/* [0] ax_mm_s2, [1] ay_mm_s2, [2] az_mm_s2, [3] orientation_deg (0/90/180/270, -1 flat/unknown),
 * [4] accel samples, [5] als_has_suid, [6] accel_has_suid, [7] last_qmi_err */
volatile uint32_t native_slpi_svcs[16];
char native_slpi_text[128];
}

namespace {

constexpr uint64_t kSlpiBase = 0x88000000ULL;
constexpr uint64_t kSlpiSize = 0x01900000ULL;
constexpr uint32_t kPasSlpi = 12u;
constexpr uint32_t kSlpiRemotePid = 3u;
constexpr uint16_t kSlpiItemIn  = 481u;   /* 0x1e1 smp2p-dsps IN (first cell of qcom,smem) */
constexpr uint16_t kSlpiItemOut = 430u;   /* 0x1ae smp2p-dsps OUT (second cell of qcom,smem) */
constexpr uint16_t kSlpiItemCrash = 424u; /* sm8450_slpi_resource crash_reason_smem */
constexpr uint32_t kSlpiIpccClient = 4u;  /* IPCC client 4 (dsps/slpi) */
/* Each QRTR source port is a separate SNS_CLIENT_SVC (400) connection; keep ALS and Accel isolated. */
constexpr uint32_t kSlpiPortAls   = 0x4010u;
constexpr uint32_t kSlpiPortAccel = 0x4011u;

static volatile uint32_t gSlpiStartReq = 0;
static bool gSlpiBooted = false;
static bool gSlpiGlinkStarted = false;
static QcomSmemPartition gSlpiPart = {};
static QcomSmp2p gSlpiP2p = {};
static int gSlpiStopEntry = -1;
static int gSlpiSleepEntry = -1;
static uint32_t gSlpiSlave = 0;
static QcomGlink gSlpiGlink = {};
static QcomGlinkChannel *gSlpiIpcrtr = nullptr;
static uint8_t *gSlpiRxBuf = nullptr;
static Image gSlpiImage = {}; /* kept off kernel stack (QcomMdtImage is multi-KiB!) */
static QcomQrtr gSlpiQrtr = {};
static uint16_t gSlpiQmiTxn = 0;
static uint32_t gSlpiSvc400Node = 0, gSlpiSvc400Port = 0;
static bool gSlpiSvc400Up = false;
static QshSuid gSlpiAlsSuid = {}, gSlpiAccelSuid = {};
static bool gSlpiHasAls = false, gSlpiHasAccel = false;
static bool gSlpiAlsEnabled = false, gSlpiAccelEnabled = false;
static bool gSlpiAutoChecked = false;
static unsigned gSlpiAutoMode = 0;
static uint64_t gSlpiAutoBaseNs = 0;
static uint64_t gSlpiAutoLastProbeNs = 0;
static uint64_t gSlpiLastPubNs = 0;
static int32_t gSlpiPubCache[8] = {-999, -1, -1, 0, 0, 0, -999, -1};
struct SlpiTxSlot { uint32_t len; uint8_t data[512]; };
static SlpiTxSlot gSlpiTxQ[16];
static uint32_t gSlpiTxHead = 0, gSlpiTxTail = 0, gSlpiTxCount = 0;

static void slpiNote(const char *prefix, const char *txt) {
    size_t at = 0;
    for (; prefix[at] && at < sizeof(native_slpi_text) - 1; ++at) native_slpi_text[at] = prefix[at];
    for (size_t i = 0; txt && txt[i] && at < sizeof(native_slpi_text) - 1; ++i) native_slpi_text[at++] = txt[i];
    native_slpi_text[at] = 0;
}

static void slpiFail(int st, int err) {
    native_slpi_stats[1] = err;
    native_slpi_stats[0] = -st;
}

static volatile uint8_t *slpiItem(uint16_t id, uint32_t *size) {
    uint32_t at = 0, bytes = 0;
    if (qcom_smem_find(&gSmem, &gSlpiPart, id, &at, &bytes)) return nullptr;
    if (size) *size = bytes;
    return gSmemW.va + at;
}

static int slpiAllocItem(uint16_t id, uint32_t size) {
    if (!lockSmem()) return -16;
    const int rc = qcom_smem_alloc(&gSmem, &gSlpiPart, id, size);
    unlockSmem();
    return rc == QcomSmemExists ? 0 : rc;
}

static void slpiReadCrashReason() {
    QcomSmemPartition global;
    uint32_t at = 0, size = 0;
    if (qcom_smem_partition(&gSmem, QCOM_SMEM_HOST_GLOBAL, QCOM_SMEM_HOST_GLOBAL, &global) ||
        qcom_smem_find(&gSmem, &global, kSlpiItemCrash, &at, &size) || !size)
        return;
    char txt[96];
    size_t n = 0;
    for (; n < sizeof(txt) - 1 && n < size; ++n) {
        const char c = (char)gSmemW.va[at + n];
        if (!c) break;
        txt[n] = (c >= 32 && c < 127) ? c : '.';
    }
    txt[n] = 0;
    if (n) slpiNote("crash: ", txt);
}

/* Pure-integer IEEE-754 float32 -> signed milli-units (e.g. m/s^2 -> mm/s^2), zero FP registers. */
static inline int32_t slpiF32BitsToMilli(uint32_t bits) {
    const int neg = (bits >> 31) != 0u;
    const int exp = (int)((bits >> 23) & 0xffu) - 127;
    const uint32_t frac = bits & 0x7fffffu;
    if (exp == 128) return 0; /* NaN / Inf */
    if (exp == -127 && frac == 0u) return 0;
    uint64_t sig = (exp == -127) ? (uint64_t)frac : ((uint64_t)0x800000u | (uint64_t)frac);
    int shift = (exp == -127 ? -126 : exp) - 23;
    uint64_t scaled = sig * 1000ULL;
    if (shift >= 0) {
        if (shift > 20) return neg ? -1000000 : 1000000;
        scaled <<= shift;
    } else {
        const int rsh = -shift;
        if (rsh >= 63) return 0;
        scaled >>= rsh;
    }
    if (scaled > 1000000ULL) scaled = 1000000ULL;
    return neg ? -(int32_t)scaled : (int32_t)scaled;
}

static inline int32_t slpiAccelToOrientation(int32_t ax, int32_t ay, int32_t az) {
    const int32_t aax = ax < 0 ? -ax : ax;
    const int32_t aay = ay < 0 ? -ay : ay;
    const int32_t aaz = az < 0 ? -az : az;
    if (aaz > 7500 && aax < 4500 && aay < 4500) return -1; /* lying flat */
    /* Xiaomi Pad 6 Max 14 (yudi) landscape-native frame matched to macOS CoreGraphics CCW rotation:
     * +X=bottom (0°), -X=top (180°), +Y=right/USB-C down (90°), -Y=left short edge down (270°). */
    if (aax >= aay && aax > 4500) return ax > 0 ? 0 : 180;
    if (aay > aax && aay > 4500) return ay > 0 ? 90 : 270;
    return -1;
}

static void slpiKickGlink(void *) { ring(kSlpiIpccClient, QCOM_IPCC_SIGNAL_GLINK_QMP); }
static void slpiKickSmp2p() { ring(kSlpiIpccClient, QCOM_IPCC_SIGNAL_SMP2P); }

static void slpiServiceSmp2p() {
    if (!gSlpiP2p.in) {
        volatile uint8_t *in = slpiItem(kSlpiItemIn, nullptr);
        if (in && !qcom_smp2p_check_in(reinterpret_cast<volatile uint32_t *>(in), 0, kSlpiRemotePid)) {
            gSlpiP2p.in = reinterpret_cast<volatile uint32_t *>(in);
        }
    }
    if (!gSlpiP2p.in) return;
    uint32_t value = 0, changed = 0;
    if (qcom_smp2p_service(&gSlpiP2p, "slave-kernel", &value, &changed)) slpiKickSmp2p();
    gSlpiSlave = value;
    native_slpi_stats[3] = (int32_t)gSlpiSlave;
    if (changed & value & kFatal) slpiReadCrashReason();
}

static void slpiFlushQrtrTx() {
    while (gSlpiTxCount > 0u && gSlpiIpcrtr && gSlpiIpcrtr->up) {
        const SlpiTxSlot &slot = gSlpiTxQ[gSlpiTxHead];
        const int rc = qcom_glink_send(&gSlpiGlink, gSlpiIpcrtr, slot.data, slot.len);
        if (rc != QcomGlinkOk) break;
        native_slpi_stats[9] = native_slpi_stats[9] + 1;
        gSlpiTxHead = (gSlpiTxHead + 1u) & 15u;
        --gSlpiTxCount;
    }
}

static int slpiQrtrSendRaw(void *, const uint8_t *pkt, uint32_t len) {
    if (!gSlpiIpcrtr || !gSlpiIpcrtr->up || !pkt || !len || len > sizeof(gSlpiTxQ[0].data)) return -1;
    slpiFlushQrtrTx();
    if (gSlpiTxCount == 0u) {
        const int rc = qcom_glink_send(&gSlpiGlink, gSlpiIpcrtr, pkt, len);
        if (rc == QcomGlinkOk) {
            native_slpi_stats[9] = native_slpi_stats[9] + 1;
            return 0;
        }
    }
    if (gSlpiTxCount >= 16u) return -1;
    SlpiTxSlot &slot = gSlpiTxQ[gSlpiTxTail];
    slot.len = len;
    memcpy(slot.data, pkt, len);
    gSlpiTxTail = (gSlpiTxTail + 1u) & 15u;
    ++gSlpiTxCount;
    return 0;
}

static int slpiSendPb(uint32_t local_port, const uint8_t *pb, size_t pb_len) {
    if (!gSlpiSvc400Up || !pb || !pb_len || pb_len > 360u) return -1;
    uint8_t qmi[384];
    const size_t qlen = qsh_qmi_encode_sns_req(qmi, sizeof(qmi), ++gSlpiQmiTxn, pb, (uint16_t)pb_len);
    if (!qlen) return -1;
    return qcom_qrtr_send_data(&gSlpiQrtr, local_port, gSlpiSvc400Node, gSlpiSvc400Port, qmi, (uint32_t)qlen);
}

static void slpiQuerySensors() {
    uint8_t pb[160];
    size_t n = qsh_pb_encode_suid_lookup_ex(pb, sizeof(pb), "ambient_light", 0,
                                            QSH_CLIENT_PROC_APSS, QSH_DELIVERY_WAKEUP);
    if (n) (void)slpiSendPb(kSlpiPortAls, pb, n);
    n = qsh_pb_encode_suid_lookup_ex(pb, sizeof(pb), "accel", 0,
                                     QSH_CLIENT_PROC_APSS, QSH_DELIVERY_WAKEUP);
    if (n) (void)slpiSendPb(kSlpiPortAccel, pb, n);
    if (native_slpi_stats[0] < 11) native_slpi_stats[0] = 11;
}

static void slpiQrtrSnsRx(void *, QcomQrtr *, uint32_t port, uint32_t, uint32_t, const uint8_t *data, uint32_t length) {
    static int gRespCnt = 0;
    if (!data || !length) return;
    if (data[0] == QSH_QMI_TYPE_RESP) {
        uint32_t res_err = 0;
        if (qsh_qmi_extract_resp_err(data, length, &res_err) == 0) {
            native_slpi_accel[7] = (int32_t)res_err;
            if (++gRespCnt <= 12) IOLog("[YUDI-SLPI] qmi_resp#%d port=0x%x res_err=0x%x\n", gRespCnt, port, res_err);
        }
        return;
    }
    if (data[0] != QSH_QMI_TYPE_IND) return;
    const uint8_t *pb = nullptr;
    size_t pb_len = 0;
    uint64_t cid = 0;
    if (qsh_qmi_extract_ind_pb(data, length, &cid, &pb, &pb_len) != 0) return;
    native_slpi_stats[15] = native_slpi_stats[15] + 1;

    QshEventParsed ev;
    const int prc = qsh_pb_parse_client_event(pb, pb_len, &ev);
    if (native_slpi_stats[15] <= 24) {
        IOLog("[YUDI-SLPI] ind#%d port=0x%x pb=%zu prc=%d ev=%u msg=%u src=0x%08x suids=%u dt='%s' err=%u has_s=%d has_d=%d dc=%u\n",
              native_slpi_stats[15], port, pb_len, prc, ev.ev_count, ev.last_msg_id, (uint32_t)ev.src_suid.low,
              ev.suid_count, ev.suid_data_type, ev.error_code, ev.has_suid_resp, ev.has_sensor_data, ev.data_count);
    }
    if (prc != 0) return;

    if (ev.has_suid_resp) {
        if (!strcmp(ev.suid_data_type, "ambient_light") && (ev.found_suid.low || ev.found_suid.high) && !gSlpiHasAls) {
            gSlpiAlsSuid = ev.found_suid;
            gSlpiHasAls = true;
            native_slpi_accel[5] = 1;
            IOLog("[YUDI-SLPI] ALS SUID FOUND! lo=0x%llx hi=0x%llx -> enabling on port 0x%x!\n",
                  (unsigned long long)gSlpiAlsSuid.low, (unsigned long long)gSlpiAlsSuid.high, kSlpiPortAls);
            uint8_t req[128];
            size_t n = qsh_pb_encode_client_req_ex(req, sizeof(req), gSlpiAlsSuid, QSH_MSGID_STD_ON_CHANGE_CFG,
                                                   QSH_CLIENT_PROC_APSS, QSH_DELIVERY_WAKEUP, nullptr, 0u);
            if (n && slpiSendPb(kSlpiPortAls, req, n) == 0) gSlpiAlsEnabled = true;
        } else if (!strcmp(ev.suid_data_type, "accel") && (ev.found_suid.low || ev.found_suid.high) && !gSlpiHasAccel) {
            gSlpiAccelSuid = ev.found_suid;
            gSlpiHasAccel = true;
            native_slpi_accel[6] = 1;
            IOLog("[YUDI-SLPI] ACCEL SUID FOUND! lo=0x%llx hi=0x%llx -> enabling 5Hz on port 0x%x!\n",
                  (unsigned long long)gSlpiAccelSuid.low, (unsigned long long)gSlpiAccelSuid.high, kSlpiPortAccel);
            uint8_t req[128];
            const size_t n = qsh_pb_encode_sensor_cfg_ex(req, sizeof(req), gSlpiAccelSuid,
                                                         0x40a00000u /* 5.0f Hz */,
                                                         QSH_CLIENT_PROC_APSS, QSH_DELIVERY_WAKEUP);
            if (n && slpiSendPb(kSlpiPortAccel, req, n) == 0) gSlpiAccelEnabled = true;
        }
        return;
    }

    if (ev.has_sensor_data && ev.data_count >= 1u) {
        if (gSlpiHasAls && qsh_suid_eq(ev.src_suid, gSlpiAlsSuid)) {
            uint32_t mlux = 0;
            if (qsh_f32_bits_to_millilux(ev.data_bits[0], &mlux)) {
                native_slpi_stats[10] = (int32_t)mlux;
                native_slpi_stats[11] = native_slpi_stats[11] + 1;
                native_slpi_stats[0] = 12;
                if (native_slpi_stats[11] <= 5) {
                    IOLog("[YUDI-SLPI] LIVE ALS #%d: %u mlux (%u.%03u lux)\n",
                          native_slpi_stats[11], mlux, mlux / 1000u, mlux % 1000u);
                }
            }
        } else if (gSlpiHasAccel && ev.data_count >= 3u && qsh_suid_eq(ev.src_suid, gSlpiAccelSuid)) {
            const int32_t ax = slpiF32BitsToMilli(ev.data_bits[0]);
            const int32_t ay = slpiF32BitsToMilli(ev.data_bits[1]);
            const int32_t az = slpiF32BitsToMilli(ev.data_bits[2]);
            native_slpi_accel[0] = ax;
            native_slpi_accel[1] = ay;
            native_slpi_accel[2] = az;
            native_slpi_accel[3] = slpiAccelToOrientation(ax, ay, az);
            native_slpi_accel[4] = native_slpi_accel[4] + 1;
            native_slpi_stats[0] = 12;
            if (native_slpi_accel[4] <= 5) {
                IOLog("[YUDI-SLPI] LIVE ACCEL #%d: ax=%d ay=%d az=%d mm/s^2 rot=%d\n",
                      native_slpi_accel[4], ax, ay, az, native_slpi_accel[3]);
            }
        }
    }
}

static void slpiQrtrServlocRx(void *, QcomQrtr *q, uint32_t port, uint32_t node, uint32_t from,
                              const uint8_t *data, uint32_t length) {
    static const char *const kSlpiSnsSvcs[] = {"qsh/sensor_pd", "sns/sensors", nullptr};
    static const QcomPdDomain kDomains[] = {
        {"msm/slpi/sensor_pd", 0x4au, kSlpiSnsSvcs},
    };
    uint8_t out[256];
    const uint32_t n = qcom_servloc_answer(kDomains, 1, data, length, out, sizeof(out));
    if (n) (void)qcom_qrtr_send_data(q, port, node, from, out, n);
}

static void slpiScanQrtrServices() {
    static uint32_t lastCnt = 0;
    const uint32_t cnt = gSlpiQrtr.remote_count;
    native_slpi_stats[12] = (int32_t)cnt;
    for (uint32_t i = 0; i < cnt && i < 16u; ++i) {
        native_slpi_svcs[i] = gSlpiQrtr.remote[i].service;
    }
    if (cnt != lastCnt) {
        for (uint32_t i = lastCnt; i < cnt && i < 16u; ++i) {
            IOLog("[YUDI-SLPI] qrtr svc=%u inst=0x%x node=%u port=%u\n",
                  gSlpiQrtr.remote[i].service, gSlpiQrtr.remote[i].instance,
                  gSlpiQrtr.remote[i].node, gSlpiQrtr.remote[i].port);
        }
        lastCnt = cnt;
    }
    if (!gSlpiSvc400Up) {
        const int idx = qcom_qrtr_find_remote(&gSlpiQrtr, QSH_SNS_CLIENT_SVC_ID);
        if (idx >= 0) {
            gSlpiSvc400Node = gSlpiQrtr.remote[idx].node;
            gSlpiSvc400Port = gSlpiQrtr.remote[idx].port;
            gSlpiSvc400Up = true;
            native_slpi_stats[13] = (int32_t)gSlpiSvc400Node;
            native_slpi_stats[14] = (int32_t)gSlpiSvc400Port;
            if (native_slpi_stats[0] < 10) native_slpi_stats[0] = 10;
            IOLog("[YUDI-SLPI] SNS_CLIENT_SVC(400) UP at (%u,%u) -> querying ALS & Accel!\n",
                  gSlpiSvc400Node, gSlpiSvc400Port);
            slpiQuerySensors();
        }
    }
}

constexpr uint32_t kSlpiMaxCfgFileSz = 65536u;

static void slpiTftpFreeCb(void *, uint8_t *buf) {
    if (!buf) return;
    /* Header word stored 16 bytes before returned pointer holds total allocation size. */
    uint32_t *hdr = reinterpret_cast<uint32_t *>(buf - 16);
    if (hdr[0] == 0x59535446u && hdr[1] >= 16u && hdr[1] <= kSlpiMaxCfgFileSz + 32u) {
        const size_t total = hdr[1];
        hdr[0] = 0;
        IOFreeData(hdr, total);
    }
}

static uint8_t *slpiTftpAlloc(uint32_t len) {
    const size_t total = 16u + (len ? len : 1u);
    uint8_t *raw = static_cast<uint8_t *>(IOMallocData(total));
    if (!raw) return nullptr;
    uint32_t *hdr = reinterpret_cast<uint32_t *>(raw);
    hdr[0] = 0x59535446u; /* 'YSTF' */
    hdr[1] = (uint32_t)total;
    hdr[2] = 0; hdr[3] = 0;
    return raw + 16;
}

static int slpiTftpReadVfsFile(const char *path, uint8_t **out_buf, uint32_t *out_len) {
    void *h = nullptr;
    uint64_t fsz = 0;
    if (sheng_fw_open(path, &h, &fsz) != 0 || !h) return -1;
    if (fsz > kSlpiMaxCfgFileSz) { sheng_fw_close(h); return -1; }
    uint8_t *buf = slpiTftpAlloc((uint32_t)fsz);
    if (!buf) { sheng_fw_close(h); return -1; }
    const int rc = (fsz > 0) ? sheng_fw_read(h, 0, buf, (size_t)fsz) : 0;
    sheng_fw_close(h);
    if (rc != 0) { slpiTftpFreeCb(nullptr, buf); return -1; }
    *out_buf = buf;
    *out_len = (uint32_t)fsz;
    return 0;
}

static int slpiTftpReadCb(void *, const char *req_path, uint8_t **out_buf, uint32_t *out_len) {
    if (!req_path || !req_path[0]) return -1;
    const char *p = req_path;
    while (*p == '/' || *p == '\\') ++p;
    const char *base = p;
    for (const char *q = p; *q; ++q) if (*q == '/' || *q == '\\') base = q + 1;

    /* 1. Virtual SM8475 (yudi) /sys/devices/soc0 metadata (soc_id=531, hw_platform=MTP). */
    static const struct { const char *name; const char *val; } kSoc0[] = {
        {"hw_platform", "MTP\n"},
        {"platform_subtype", "Unknown\n"},
        {"platform_subtype_id", "0\n"},
        {"platform_version", "65536\n"},
        {"soc_id", "531\n"},
        {"revision", "2.0\n"},
    };
    for (size_t i = 0; i < sizeof(kSoc0) / sizeof(kSoc0[0]); ++i) {
        if (!strcmp(base, kSoc0[i].name)) {
            const uint32_t n = (uint32_t)strlen(kSoc0[i].val);
            uint8_t *buf = slpiTftpAlloc(n);
            if (!buf) return -1;
            memcpy(buf, kSoc0[i].val, n);
            *out_buf = buf; *out_len = n;
            return 0;
        }
    }

    /* 2. Try staged stock yudi sensor configs on macOS Data volume (/Users/yudi/.yudi-sensors). */
    if (!base[0]) return -1;
    for (const char *q = req_path; q[0] && q[1]; ++q) {
        if (q[0] == '.' && q[1] == '.') return -1;
    }
    char full[256];
    snprintf(full, sizeof(full), "/Users/yudi/.yudi-sensors/%s", base);
    if (slpiTftpReadVfsFile(full, out_buf, out_len) == 0) return 0;
    snprintf(full, sizeof(full), "/Users/yudi/.yudi-sensors/config/%s", base);
    if (slpiTftpReadVfsFile(full, out_buf, out_len) == 0) return 0;
    return -1;
}

static void slpiSetIoregI64(IOPlatformExpert *pe, const char *key, int64_t val) {
    OSNumber *n = OSNumber::withNumber((unsigned long long)val, 64);
    if (n) {
        pe->setProperty(key, n);
        n->release();
    }
}

static void slpiPublishRegistry() {
    uint64_t nowNs = 0;
    absolutetime_to_nanoseconds(mach_absolute_time(), &nowNs);
    if (gSlpiLastPubNs && (nowNs - gSlpiLastPubNs) < 250000000ULL) return; /* <= 4 Hz */
    IOPlatformExpert *pe = IOService::getPlatform();
    if (!pe) return;
    const int32_t cur[8] = {
        native_slpi_stats[0], native_slpi_stats[10], native_slpi_stats[11],
        native_slpi_accel[0], native_slpi_accel[1], native_slpi_accel[2],
        native_slpi_accel[3], native_slpi_accel[4]
    };
    static const char *const kKeys[8] = {
        "YudiSlpiStage", "YudiAlsMlux", "YudiAlsSamples",
        "YudiAccelX", "YudiAccelY", "YudiAccelZ",
        "YudiOrientationDeg", "YudiAccelSamples"
    };
    bool any = false;
    for (unsigned i = 0; i < 8u; ++i) {
        if (cur[i] != gSlpiPubCache[i]) {
            slpiSetIoregI64(pe, kKeys[i], (int64_t)cur[i]);
            gSlpiPubCache[i] = cur[i];
            any = true;
        }
    }
    if (any) gSlpiLastPubNs = nowNs;
}

}  // namespace
#include "YudiSlpiFastrpc.h"
namespace {

static void slpiIpcrtrState(void *, QcomGlinkChannel *, int up) {
    if (!up) return;
    if (native_slpi_stats[0] < 9) native_slpi_stats[0] = 9;
    qcom_qrtr_start(&gSlpiQrtr);
}

static inline uint32_t slpiRd32(const uint8_t *p) {
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}
static inline void slpiWr32(uint8_t *p, uint32_t v) {
    p[0] = (uint8_t)v; p[1] = (uint8_t)(v >> 8); p[2] = (uint8_t)(v >> 16); p[3] = (uint8_t)(v >> 24);
}

/* Exact Linux net/qrtr/af_qrtr.c qrtr_send_resume_tx(): addresses (dst_node,dst_port) -> (src_node,src_port)
 * so Hexagon SLPI user-PD endpoints (e.g. sensor_pd port 13) actually receive the flow-control credit. */
static void slpiSendResumeTx(uint32_t src_node, uint32_t src_port, uint32_t dst_node, uint32_t dst_port) {
    uint8_t pkt[QCOM_QRTR_HEADER + 20u] = {};
    slpiWr32(pkt + 0u,  1u);
    slpiWr32(pkt + 4u,  QCOM_QRTR_RESUME_TX);
    slpiWr32(pkt + 8u,  dst_node);
    slpiWr32(pkt + 12u, dst_port);
    slpiWr32(pkt + 16u, 0u);
    slpiWr32(pkt + 20u, 20u);
    slpiWr32(pkt + 24u, src_node);
    slpiWr32(pkt + 28u, src_port);
    slpiWr32(pkt + 32u, QCOM_QRTR_RESUME_TX);
    slpiWr32(pkt + 36u, dst_node);
    slpiWr32(pkt + 40u, dst_port);
    (void)slpiQrtrSendRaw(nullptr, pkt, sizeof(pkt));
}

static void slpiIpcrtrRx(void *, QcomGlinkChannel *, const uint8_t *data, uint32_t length) {
    static uint32_t confirmLog = 0;
    native_slpi_stats[8] = native_slpi_stats[8] + 1;
    bool needResume = false;
    uint32_t snode = 0, sport = 0, dnode = 0, dport = 0;
    if (data && length >= QCOM_QRTR_HEADER && slpiRd32(data) == 1u && slpiRd32(data + 4u) == QCOM_QRTR_DATA) {
        const uint32_t cfm = slpiRd32(data + 16u);
        if (cfm) {
            needResume = true;
            snode = slpiRd32(data + 8u);
            sport = slpiRd32(data + 12u);
            dnode = slpiRd32(data + 24u);
            dport = slpiRd32(data + 28u);
        }
    }
    (void)qcom_qrtr_receive(&gSlpiQrtr, data, length);
    if (needResume) {
        slpiSendResumeTx(snode, sport, dnode, dport);
        if (++confirmLog <= 8u) {
            IOLog("[YUDI-SLPI] RESUME_TX #%u (%u:0x%x -> %u:%u q=%u)\n",
                  confirmLog, dnode, dport, snode, sport, gSlpiTxCount);
        }
    }
    slpiFlushQrtrTx();
    slpiScanQrtrServices();
}

static void slpiServiceGlink() {
    static uint32_t lastUnk = 0;
    if (!gSlpiGlinkStarted) return;
    if (!gSlpiGlink.rx.data) {
        uint32_t sz = 0;
        if (volatile uint8_t *rx = slpiItem(kItemGlinkRx, &sz)) qcom_glink_set_rx(&gSlpiGlink, rx, sz);
    }
    qcom_glink_poll(&gSlpiGlink);
    native_slpi_stats[6] = (int32_t)gSlpiGlink.rx_messages;
    native_slpi_stats[7] = (int32_t)gSlpiGlink.tx_messages;
    if (gSlpiGlink.unknown_opens != lastUnk) {
        lastUnk = gSlpiGlink.unknown_opens;
        IOLog("[YUDI-SLPI] glink_unk=%u names='%s'\n", lastUnk, gSlpiGlink.unknown_names);
        slpiNote("open: ", gSlpiGlink.unknown_names);
    }
    if (gSlpiGlink.version_agreed && native_slpi_stats[0] < 8) native_slpi_stats[0] = 8;
}

static void slpiCopyToDevice(volatile uint8_t *dst, const uint8_t *src, size_t n) {
    size_t k = 0;
    while (k < n && (((uintptr_t)(dst + k)) & 7u)) {
        dst[k] = src[k];
        ++k;
    }
    while (k + 8u <= n) {
        uint64_t v = 0;
        memcpy(&v, src + k, 8);
        *reinterpret_cast<volatile uint64_t *>(dst + k) = v;
        k += 8u;
    }
    while (k < n) {
        dst[k] = src[k];
        ++k;
    }
}

static void slpiBringUp() {
    IOLog("[YUDI-SLPI] 1:smem_part(0,3)\n"); IOSleep(20);
    if (qcom_smem_partition(&gSmem, QCOM_SMEM_HOST_APPS, kSlpiRemotePid, &gSlpiPart)) {
        slpiFail(1, -2);
        slpiNote("err: ", "no SMEM (0,3) partition");
        return;
    }
    native_slpi_stats[0] = 1;

    IOLog("[YUDI-SLPI] 2:open modem:slpi\n"); IOSleep(20);
    gSlpiImage = {};
    int rc = openImage(gSlpiImage, "modem:slpi");
    if (rc) {
        slpiFail(2, rc);
        slpiNote("err: ", "open modem:slpi failed");
        return;
    }
    native_slpi_stats[4] = (int32_t)(gSlpiImage.size >> 10);
    native_slpi_stats[0] = 2;

    IOLog("[YUDI-SLPI] 3:smp2p fw_kb=%d reloc=%d segs=%u\n", native_slpi_stats[4], gSlpiImage.mdt.relocatable, gSlpiImage.mdt.count); IOSleep(20);
    slpiServiceSmp2p();
    if (gSlpiSlave != 0u) {
        (void)scm(QCOM_SCM_PAS_SHUTDOWN, qcom_scm_args(1, 0, 0, 0), kPasSlpi, 0, 0);
        gSlpiSlave = 0;
    }

    rc = slpiAllocItem(kSlpiItemOut, QCOM_SMP2P_ITEM_BYTES);
    if (rc) { release(gSlpiImage); slpiFail(3, rc); slpiNote("err: ", "alloc smp2p out 430 failed"); return; }
    volatile uint8_t *outItem = slpiItem(kSlpiItemOut, nullptr);
    if (!outItem) { release(gSlpiImage); slpiFail(3, -2); return; }
    qcom_smp2p_init_out(&gSlpiP2p, reinterpret_cast<volatile uint32_t *>(outItem), 0, kSlpiRemotePid);
    gSlpiStopEntry = qcom_smp2p_add_entry(&gSlpiP2p, "master-kernel");
    /* Note: smp2p-dsps/sleepstate-out polarity is 0=APSS awake, 1=APSS suspended (proved on stage71/72). */
    gSlpiSleepEntry = qcom_smp2p_add_entry(&gSlpiP2p, "sleepstate");
    if (gSlpiSleepEntry >= 0) (void)qcom_smp2p_update(&gSlpiP2p, gSlpiSleepEntry, 1u, 0u); /* APSS awake */
    wr(gIpcc, QCOM_IPCC_RECV_ENABLE, qcom_ipcc_id(kSlpiIpccClient, QCOM_IPCC_SIGNAL_SMP2P));
    wr(gIpcc, QCOM_IPCC_RECV_ENABLE, qcom_ipcc_id(kSlpiIpccClient, QCOM_IPCC_SIGNAL_GLINK_QMP));
    slpiKickSmp2p();
    native_slpi_stats[0] = 3;

    IOLog("[YUDI-SLPI] 4:rails\n"); IOSleep(20);
    /* Proxy cx/mx rails (same phandles 0x93/0x94 as ADSP; gLcx/gLmx already resolved). */
    if (gLcx.address && gLmx.address) {
        uint32_t lcx = 0, lmx = 0;
        if (!qcom_rpmh_level_index(&gLcx, 0x180u, &lcx) && !qcom_rpmh_level_index(&gLmx, 0x180u, &lmx)) {
            (void)vote(lcx, lmx);
        }
    }
    native_slpi_stats[0] = 4;

    IOLog("[YUDI-SLPI] 5a:meta bytes=%llu min=0x%llx max=0x%llx span=0x%llx hash=%d\n",
          (unsigned long long)qcom_mdt_metadata_size(&gSlpiImage.mdt),
          (unsigned long long)gSlpiImage.mdt.min_address,
          (unsigned long long)gSlpiImage.mdt.max_address,
          (unsigned long long)qcom_mdt_span(&gSlpiImage.mdt),
          gSlpiImage.mdt.hash);
    IOSleep(25);

    const uint64_t metaBytes = qcom_mdt_metadata_size(&gSlpiImage.mdt);
    gSlpiImage.meta = IOBufferMemoryDescriptor::inTaskWithPhysicalMask(
        kernel_task, (IOOptionBits)kIODirectionInOut | (IOOptionBits)kIOMemoryPhysicallyContiguous,
        metaBytes, 0xfffffffffffff000ull);
    if (!gSlpiImage.meta || gSlpiImage.meta->prepare() != kIOReturnSuccess) {
        release(gSlpiImage); slpiFail(5, -12); slpiNote("err: ", "meta alloc failed"); return;
    }
    uint8_t *metaVa = static_cast<uint8_t *>(gSlpiImage.meta->getBytesNoCopy());
    if ((rc = qcom_mdt_metadata(&gSlpiImage.mdt, fileRead, gSlpiImage.file, metaVa, metaBytes))) {
        release(gSlpiImage); slpiFail(5, -5); slpiNote("err: ", "mdt metadata read failed"); return;
    }
    cleanToPoc(metaVa, metaBytes);
    const uint64_t metaPhys = gSlpiImage.meta->getPhysicalSegment(0, nullptr, kIOMemoryMapperNone);
    IOLog("[YUDI-SLPI] 5b:PAS_INIT_IMAGE(12, phys=0x%llx)\n", (unsigned long long)metaPhys);
    IOSleep(25);
    const ScmResult srInit = scm(QCOM_SCM_PAS_INIT_IMAGE, qcom_scm_args(2, QCOM_SCM_VAL, QCOM_SCM_RW, 0), kPasSlpi, metaPhys, 0);
    IOLog("[YUDI-SLPI] 5b:rc x0=%lld x1=0x%llx\n", (long long)srInit.x0, (unsigned long long)srInit.x1);
    IOSleep(25);
    if (!scmOk(srInit)) {
        release(gSlpiImage);
        slpiFail(5, (int)(srInit.x0 ? srInit.x0 : (int64_t)srInit.x1));
        slpiNote("err: ", "PAS_INIT_IMAGE(12) failed");
        return;
    }
    const uint64_t slpiSpan = qcom_mdt_span(&gSlpiImage.mdt);
    if (gSlpiImage.mdt.relocatable) {
        IOLog("[YUDI-SLPI] 5c:PAS_MEM_SETUP(12, 0x%llx, span=0x%llx)\n",
              (unsigned long long)kSlpiBase, (unsigned long long)slpiSpan);
        IOSleep(25);
        const ScmResult srMem = scm(QCOM_SCM_PAS_MEM_SETUP, qcom_scm_args(3, 0, 0, 0), kPasSlpi, kSlpiBase, slpiSpan);
        IOLog("[YUDI-SLPI] 5c:rc x0=%lld x1=0x%llx\n", (long long)srMem.x0, (unsigned long long)srMem.x1);
        IOSleep(25);
        if (!scmOk(srMem)) {
            (void)scm(QCOM_SCM_PAS_SHUTDOWN, qcom_scm_args(1, 0, 0, 0), kPasSlpi, 0, 0);
            release(gSlpiImage);
            slpiFail(5, (int)(srMem.x0 ? srMem.x0 : (int64_t)srMem.x1));
            slpiNote("err: ", "PAS_MEM_SETUP(12) failed");
            return;
        }
    }
    IOLog("[YUDI-SLPI] 5d:slpiLoadSegments(0x%llx, 0x%llx)\n", (unsigned long long)kSlpiBase, (unsigned long long)kSlpiSize);
    {
        /* 4 KiB single-page static bounce buffer + strictly-aligned Device-safe copy (no unaligned stp q on Device memory!). */
        static uint8_t gSlpiBounce[4096] __attribute__((aligned(4096)));
        unsigned loadedSegs = 0;
        rc = 0;
        for (unsigned i = 0; !rc && i < gSlpiImage.mdt.count; ++i) {
            const QcomMdtSegment &s = gSlpiImage.mdt.segment[i];
            uint64_t at = 0;
            if (!s.load) continue;
            if (qcom_mdt_place(&gSlpiImage.mdt, i, kSlpiBase, kSlpiSize, &at)) { rc = -7; break; }
            for (uint64_t done = 0; !rc && done < s.memory_size;) {
                const size_t n = (s.memory_size - done < sizeof(gSlpiBounce))
                    ? (size_t)(s.memory_size - done) : sizeof(gSlpiBounce);
                const size_t file = (done < s.file_size)
                    ? ((s.file_size - done < n) ? (size_t)(s.file_size - done) : n)
                    : 0u;
                const uint64_t phys = kSlpiBase + at + done;
                const uint64_t page = phys & ~UINT64_C(4095);
                const size_t off = (size_t)(phys - page);
                const size_t span = (off + n + 4095u) & ~size_t(4095u);
                if (file && sheng_fw_read(gSlpiImage.file, s.file_offset + done, gSlpiBounce, file)) { rc = -5; break; }
                if (file < n) bzero(gSlpiBounce + file, n - file);
                Window slice = {};
                if (phys < kSlpiBase || phys - kSlpiBase > kSlpiSize || n > kSlpiSize - (phys - kSlpiBase) ||
                    !mapWindow(slice, page, span, kIOMapWriteCombineCache)) { rc = -12; break; }
                slpiCopyToDevice(slice.va + off, gSlpiBounce, n);
                __asm__ volatile("dsb sy" ::: "memory");
                unmap(slice);
                done += n;
            }
            ++loadedSegs;
        }
        IOLog("[YUDI-SLPI] 5d6:done rc=%d segs=%u\n", rc, loadedSegs);
        IOSleep(15);
    }
    if (rc) {
        (void)scm(QCOM_SCM_PAS_SHUTDOWN, qcom_scm_args(1, 0, 0, 0), kPasSlpi, 0, 0);
        release(gSlpiImage);
        slpiFail(5, rc);
        slpiNote("err: ", "loadSegments slpi failed");
        return;
    }
    native_slpi_stats[0] = 5;

    IOLog("[YUDI-SLPI] 6:PAS_AUTH_AND_RESET(12)\n"); IOSleep(20);
    const uint64_t began = mach_absolute_time();
    const ScmResult sr = scm(QCOM_SCM_PAS_AUTH_AND_RESET, qcom_scm_args(1, 0, 0, 0), kPasSlpi, 0, 0);
    release(gSlpiImage);
    if (!scmOk(sr)) {
        slpiFail(6, (int)(sr.x0 ? sr.x0 : (int64_t)sr.x1));
        slpiNote("err: ", "PAS_AUTH_AND_RESET(12) failed");
        return;
    }
    native_slpi_stats[0] = 6;

    uint64_t deadline = 0;
    clock_interval_to_deadline(5000, kMillisecondScale, &deadline);
    while (!(gSlpiSlave & (kReady | kFatal)) && mach_absolute_time() < deadline) {
        (void)pollIpccRegs();
        slpiServiceSmp2p();
        IOSleep(5);
    }
    uint64_t ns = 0;
    absolutetime_to_nanoseconds(mach_absolute_time() - began, &ns);
    native_slpi_stats[5] = (int32_t)(ns / 1000000ULL);
    if (!(gSlpiSlave & kReady) || (gSlpiSlave & kFatal)) {
        slpiReadCrashReason();
        slpiFail(7, (gSlpiSlave & kFatal) ? -5 : -60);
        return;
    }
    native_slpi_stats[0] = 7;

    rc = slpiAllocItem(kItemGlinkDesc, 32);
    if (!rc) rc = slpiAllocItem(kItemGlinkTx, kGlinkFifo);
    uint32_t txSz = 0;
    volatile uint8_t *desc = slpiItem(kItemGlinkDesc, nullptr);
    volatile uint8_t *txf = slpiItem(kItemGlinkTx, &txSz);
    if (rc || !desc || !txf) {
        slpiFail(8, rc ? rc : -2);
        slpiNote("err: ", "alloc slpi glink items failed");
        return;
    }
    volatile uint32_t *d = reinterpret_cast<volatile uint32_t *>(desc);
    const QcomGlinkFifo tx = {&d[1], &d[0], txf, txSz};
    const QcomGlinkFifo rx = {&d[3], &d[2], nullptr, 0};
    qcom_glink_init(&gSlpiGlink, tx, rx, slpiKickGlink, nullptr);
    gSlpiRxBuf = static_cast<uint8_t *>(IOMallocData(0x4400u * 4u));
    if (!gSlpiRxBuf) { slpiFail(8, -12); return; }

    qcom_qrtr_init(&gSlpiQrtr, 1u, slpiQrtrSendRaw, nullptr);
    (void)qcom_qrtr_add_service(&gSlpiQrtr, QCOM_SERVLOC_SERVICE, QCOM_SERVLOC_INSTANCE, 0x4000u, slpiQrtrServlocRx, nullptr);
    (void)qcom_qrtr_add_service(&gSlpiQrtr, 0u, 0u, kSlpiPortAls, slpiQrtrSnsRx, nullptr);
    (void)qcom_qrtr_add_service(&gSlpiQrtr, 0u, 0u, kSlpiPortAccel, slpiQrtrSnsRx, nullptr);

    static const QcomGlinkClient kGlue = {slpiIpcrtrState, slpiIpcrtrRx};
    gSlpiIpcrtr = qcom_glink_channel(&gSlpiGlink, "IPCRTR", 0x4400u, 4u, gSlpiRxBuf, &kGlue, nullptr, 1);
    slpiFrpcInitAndAttach();
    gSlpiGlinkStarted = true;
    slpiServiceGlink();
    IOLog("[YUDI-SLPI] READY in %d ms! slave=0x%x glink_ver=%d\n",
          native_slpi_stats[5], gSlpiSlave, gSlpiGlink.version_agreed);
}

static void yudi_slpi_tick() {
    if (!gSlpiAutoChecked && native_adsp_stats[0] >= 12) {
        gSlpiAutoChecked = true;
        PE_parse_boot_argn("slpi", &gSlpiAutoMode, sizeof(gSlpiAutoMode));
        absolutetime_to_nanoseconds(mach_absolute_time(), &gSlpiAutoBaseNs);
    }
    if (gSlpiAutoMode >= 1u && !gSlpiBooted && !__atomic_load_n(&gSlpiStartReq, __ATOMIC_ACQUIRE)) {
        uint64_t nowNs = 0;
        absolutetime_to_nanoseconds(mach_absolute_time(), &nowNs);
        const uint64_t elapsedNs = nowNs - gSlpiAutoBaseNs;
        if (elapsedNs > 45000000000ULL) {
            gSlpiAutoMode = 0; /* stop probing if Data volume configs were never staged */
        } else if (elapsedNs >= 5000000000ULL && (nowNs - gSlpiAutoLastProbeNs) >= 500000000ULL) {
            gSlpiAutoLastProbeNs = nowNs;
            void *h = nullptr;
            uint64_t fsz = 0;
            if (sheng_fw_open("/Users/yudi/.yudi-sensors/sns_reg_config", &h, &fsz) == 0 && h) {
                sheng_fw_close(h);
                IOLog("[YUDI-SLPI] auto-start (slpi=%u): Data volume sensor configs ready -> launching SLPI\n", gSlpiAutoMode);
                __atomic_store_n(&gSlpiStartReq, 1u, __ATOMIC_RELEASE);
            }
        }
    }
    if (__atomic_load_n(&gSlpiStartReq, __ATOMIC_ACQUIRE) && !gSlpiBooted) {
        gSlpiBooted = true;
        slpiBringUp();
    }
    if (gSlpiBooted && native_slpi_stats[0] >= 7) {
        slpiServiceSmp2p();
        slpiServiceGlink();
        slpiFlushQrtrTx();
        slpiFrpcTick();
        slpiPublishRegistry();
    }
}

}  // namespace

extern "C" int yudi_slpi_launch(void) {
    if (native_adsp_stats[0] < 12) return -19; /* ADSP/SMEM not initialized yet */
    uint32_t expected = 0;
    if (!__atomic_compare_exchange_n(&gSlpiStartReq, &expected, 1u, false, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE))
        return -17; /* EEXIST / already started */
    wake(kEvGlink);
    return 0;
}

#endif
