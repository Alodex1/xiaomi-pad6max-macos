/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/* Opt-in SM8475 SLPI FastRPC reverse-RPC daemon ("fastrpcglink-apps-dsp") on gSlpiGlink.
 * Bypasses SLPI compute-cb SMMU streams (0x541, 0x542, 0x543) on the shared Apps SMMU bypass
 * bank (bank 22), allocates <4 GiB physically contiguous DMA + 256 KiB listener heap, attaches
 * SLPI sensors_pd, and serves apps_std reads/writes/stats/opendir from /Users/yudi/.yudi-sensors/
 * plus virtual /sys/devices/soc0 metadata (soc_id=531, hw_platform=MTP). */
#ifndef YUDI_SLPI_FASTRPC_H
#define YUDI_SLPI_FASTRPC_H

#include <mach/vm_param.h>

extern "C" {
#include "SmmuBypass.h"
#include "YudiFastrpcProto.h"
#include "YudiFastrpcListener.h"
volatile int32_t native_slpi_frpc[8];
/* [0] stage (0 idle, 1 root, 4 sns, 6 init2, 7 open_def, 8 reg_def, 9 next2, <0 err),
 * [1] last rv, [2] smmu bank, [3] flis calls, [4] hits, [5] misses, [6] writes, [7] tx_count */
}

namespace {

constexpr uint64_t kSlpiSmmuBase = 0x15000000ULL;
constexpr size_t   kSlpiSmmuSize = 0x00100000u;
constexpr uint16_t kSlpiFrpcStreams[] = { 0x541u, 0x542u, 0x543u };
constexpr uint32_t kSlpiFrpcRxMax = 256u;
constexpr uint32_t kSlpiRwSlots = 64u;
constexpr uint32_t kSlpiRwMaxBytes = 32768u;
/* Dedicated <4 GiB low-DRAM window inside DXE Heap (0xF8000000..0xFFC00000),
 * 1 MiB above YudiAudioProbe's verified kLowBuffer (0xFB000000, 64 KiB). */
constexpr uint64_t kSlpiLowDmaPa  = 0xfb100000ULL;
constexpr uint64_t kSlpiLowHeapPa = 0xfb110000ULL;

struct SlpiFrpcDma {
    IOMemoryMap *map = nullptr;
    uint8_t *va = nullptr;
    uint64_t pa = 0;
    size_t bytes = 0;
};

struct SlpiRwFile {
    uint8_t used;
    char name[96];
    uint32_t size;
    uint8_t *data;
};

static struct {
    QcomGlinkChannel *ch = nullptr;
    bool chUp = false;
    bool ready = false;
    uint8_t stage = 0;
    uint8_t txPending = 0;
    uint32_t pd = QCOM_FASTRPC_PD_SENSORS;
    uint32_t waitTicks = 0;
    uint32_t out0Off = 0;
    uint32_t defHandle = 0;
    SlpiFrpcDma dma{};
    SlpiFrpcDma heap{};
    QcomFastrpcMsg msg{};
    QcomFastrpcListener flis{};
    SlpiRwFile rw[kSlpiRwSlots]{};
    uint32_t logCount = 0;
} gSlpiFrpc;

static uint8_t gSlpiFrpcRxBuf[kSlpiFrpcRxMax * 4u];

static uint32_t slpiSmmuRd(void *ctx, unsigned off) {
    Window *w = static_cast<Window *>(ctx);
    const uint32_t v = rd(*w, off);
    __asm__ volatile("dsb ld" ::: "memory");
    return v;
}

static void slpiSmmuWr(void *ctx, unsigned off, uint32_t val) {
    Window *w = static_cast<Window *>(ctx);
    __asm__ volatile("dsb st" ::: "memory");
    wr(*w, off, val);
}

static bool slpiFrpcMapDma32(SlpiFrpcDma &d, uint64_t pa, size_t bytes) {
    if (!pa || !bytes || (pa & 0xfffu) != 0u || pa > 0x100000000ULL || bytes > 0x100000000ULL - pa) return false;
    const uint64_t mask = static_cast<uint64_t>(PAGE_SIZE) - 1ull;
    const uint64_t off = pa & mask;
    const uint64_t span = (static_cast<uint64_t>(bytes) + off + mask) & ~mask;
    IODeviceMemory *mem = IODeviceMemory::withRange(pa - off, span);
    if (!mem) return false;
    /* Normal cacheable RAM mapping + explicit cleanToPoc() guarantees both ARM64 alignment safety and DMA coherence. */
    d.map = mem->map(kIOMapAnywhere | kIOMapCopybackCache);
    mem->release();
    if (!d.map) return false;
    d.va = reinterpret_cast<uint8_t *>(d.map->getVirtualAddress() + off);
    d.pa = pa;
    d.bytes = bytes;
    bzero(d.va, bytes);
    cleanToPoc(d.va, bytes);
    return true;
}

static bool slpiFrpcMapSmmu() {
    const uint64_t lo = gSlpiFrpc.dma.pa < gSlpiFrpc.heap.pa ? gSlpiFrpc.dma.pa : gSlpiFrpc.heap.pa;
    const uint64_t hiD = gSlpiFrpc.dma.pa + gSlpiFrpc.dma.bytes;
    const uint64_t hiH = gSlpiFrpc.heap.pa + gSlpiFrpc.heap.bytes;
    const uint64_t hi = hiD > hiH ? hiD : hiH;
    if (hi <= lo || hi > 0x100000000ULL) return false;

    Window smmuW = {};
    if (!mapWindow(smmuW, kSlpiSmmuBase, kSlpiSmmuSize, kIOMapInhibitCache)) return false;

    bool locked = false;
    for (unsigned w = 0; w < 200 && !locked; ++w) {
        if (!sm8550_apps_smmu_lock || !sm8550_apps_smmu_unlock) { locked = true; break; }
        if (sm8550_apps_smmu_lock()) { locked = true; break; }
        IOSleep(1);
    }
    if (!locked) { unmap(smmuW); return false; }

    struct smmu_io io = { &smmuW, slpiSmmuRd, slpiSmmuWr };
    uint32_t bank = 0;
    bool ok = true;
    for (unsigned i = 0; i < sizeof(kSlpiFrpcStreams) / sizeof(kSlpiFrpcStreams[0]); ++i) {
        struct smmu_plan plan = smmu_plan_bypass(&io, kSlpiFrpcStreams[i], lo, hi - lo);
        const char *err = plan.error ? plan.error : smmu_configure_bypass(&io, &plan, kSlpiFrpcStreams[i]);
        if (err) {
            IOLog("[YUDI-SLPI-FRPC] smmu sid=0x%x err='%s'\n", kSlpiFrpcStreams[i], err);
            native_slpi_frpc[2] = -(int32_t)(i + 1u);
            ok = false;
            break;
        }
        bank = plan.bank;
    }
    if (ok) {
        slpiSmmuWr(&smmuW, 0x070u, 0u); /* TLBIALLNSNH */
        for (unsigned i = 0; i < 100u; ++i) {
            if ((slpiSmmuRd(&smmuW, 0x074u) & 1u) == 0u) break;
            IODelay(100);
        }
        native_slpi_frpc[2] = (int32_t)bank;
        IOLog("[YUDI-SLPI-FRPC] smmu OK bank=%u sids=0x541..543 dma=0x%llx heap=0x%llx\n",
              bank, (unsigned long long)gSlpiFrpc.dma.pa, (unsigned long long)gSlpiFrpc.heap.pa);
    }
    if (sm8550_apps_smmu_unlock) sm8550_apps_smmu_unlock();
    unmap(smmuW);
    return ok;
}

static const char *slpiPathBase(const char *p) {
    if (!p) return "";
    const char *base = p;
    for (const char *q = p; *q; ++q) if (*q == '/' || *q == '\\') base = q + 1;
    return base;
}

static bool slpiPathEndsWith(const char *s, const char *sfx) {
    if (!s || !sfx) return false;
    const size_t sl = strlen(s), xl = strlen(sfx);
    return sl >= xl && strcmp(s + sl - xl, sfx) == 0;
}

static int slpiRwFind(const char *base) {
    if (!base || !base[0]) return -1;
    for (uint32_t i = 0; i < kSlpiRwSlots; ++i) {
        if (gSlpiFrpc.rw[i].used && strcmp(gSlpiFrpc.rw[i].name, base) == 0) return (int)i;
    }
    return -1;
}

static int slpiFlisReadCb(void *, const char *path, uint8_t **out_buf, uint32_t *out_len) {
    if (!path || !path[0]) return -1;
    const char *base = slpiPathBase(path);
    /* 1. Check in-memory RW overlay first (SLPI persist registry writes). */
    const int rwi = slpiRwFind(base);
    if (rwi >= 0) {
        const uint32_t sz = gSlpiFrpc.rw[rwi].size;
        uint8_t *buf = slpiTftpAlloc(sz);
        if (!buf) return -1;
        if (sz && gSlpiFrpc.rw[rwi].data) memcpy(buf, gSlpiFrpc.rw[rwi].data, sz);
        *out_buf = buf; *out_len = sz;
        native_slpi_frpc[4] = native_slpi_frpc[4] + 1;
        return 0;
    }
    /* 2. Fall back to virtual soc0 + /Users/yudi/.yudi-sensors/ VFS reader. */
    if (slpiTftpReadCb(nullptr, path, out_buf, out_len) == 0) {
        native_slpi_frpc[4] = native_slpi_frpc[4] + 1;
        return 0;
    }
    native_slpi_frpc[5] = native_slpi_frpc[5] + 1;
    return -1;
}

static int slpiFlisWriteCb(void *, const char *path, uint32_t offset, const uint8_t *buf, uint32_t len) {
    if (!path || !path[0]) return -1;
    if (offset > kSlpiRwMaxBytes || len > kSlpiRwMaxBytes - offset) return -1;
    const char *base = slpiPathBase(path);
    if (!base[0]) return -1;
    int slot = slpiRwFind(base);
    if (slot < 0) {
        for (uint32_t i = 0; i < kSlpiRwSlots; ++i) {
            if (!gSlpiFrpc.rw[i].used) { slot = (int)i; break; }
        }
    }
    if (slot < 0) return -1;
    const uint32_t oldSz = (gSlpiFrpc.rw[slot].used && gSlpiFrpc.rw[slot].data) ? gSlpiFrpc.rw[slot].size : 0u;
    const uint32_t endSz = offset + len;
    const uint32_t newSz = (offset == 0u && len == 0u) ? 0u : (endSz > oldSz ? endSz : oldSz);
    uint8_t *copy = static_cast<uint8_t *>(IOMallocData(newSz ? newSz : 1u));
    if (!copy) return -1;
    bzero(copy, newSz ? newSz : 1u);
    if (offset > 0u && gSlpiFrpc.rw[slot].data) {
        const uint32_t keep = oldSz < newSz ? oldSz : newSz;
        memcpy(copy, gSlpiFrpc.rw[slot].data, keep);
    }
    if (len && buf) memcpy(copy + offset, buf, len);
    if (gSlpiFrpc.rw[slot].data) IOFreeData(gSlpiFrpc.rw[slot].data, oldSz ? oldSz : 1u);
    gSlpiFrpc.rw[slot].data = copy;
    gSlpiFrpc.rw[slot].size = newSz;
    gSlpiFrpc.rw[slot].used = 1u;
    snprintf(gSlpiFrpc.rw[slot].name, sizeof(gSlpiFrpc.rw[slot].name), "%s", base);
    native_slpi_frpc[6] = native_slpi_frpc[6] + 1;
    return 0;
}

static int slpiFlisStatCb(void *, const char *path, int *outIsDir, uint64_t *outSize) {
    if (!path || !path[0]) return -1;
    if (slpiPathEndsWith(path, "sensors/config") || slpiPathEndsWith(path, "sensors/config/") ||
        slpiPathEndsWith(path, "registry/registry") || slpiPathEndsWith(path, "registry/registry/")) {
        if (outIsDir) *outIsDir = 1;
        if (outSize) *outSize = 0;
        return 0;
    }
    uint8_t *tmp = nullptr;
    uint32_t len = 0;
    if (slpiFlisReadCb(nullptr, path, &tmp, &len) == 0) {
        slpiTftpFreeCb(nullptr, tmp);
        if (outIsDir) *outIsDir = 0;
        if (outSize) *outSize = len;
        return 0;
    }
    return -1;
}

static int slpiFlisListDirCb(void *, const char *path, uint8_t **outNames, uint32_t *outLen) {
    if (!path || !path[0]) return -1;
    if (slpiPathEndsWith(path, "sensors/config") || slpiPathEndsWith(path, "sensors/config/")) {
        uint8_t *raw = nullptr;
        uint32_t len = 0;
        if (slpiTftpReadVfsFile("/Users/yudi/.yudi-sensors/config.list", &raw, &len) != 0) return -1;
        for (uint32_t i = 0; i < len; ++i) {
            if (raw[i] == '\n' || raw[i] == '\r') raw[i] = '\0';
        }
        *outNames = raw; *outLen = len;
        return 0;
    }
    if (slpiPathEndsWith(path, "registry/registry") || slpiPathEndsWith(path, "registry/registry/")) {
        uint32_t total = 0;
        for (uint32_t i = 0; i < kSlpiRwSlots; ++i) {
            if (gSlpiFrpc.rw[i].used) total += (uint32_t)strlen(gSlpiFrpc.rw[i].name) + 1u;
        }
        uint8_t *buf = slpiTftpAlloc(total ? total : 1u);
        if (!buf) return -1;
        uint32_t pos = 0;
        for (uint32_t i = 0; i < kSlpiRwSlots; ++i) {
            if (!gSlpiFrpc.rw[i].used) continue;
            const uint32_t n = (uint32_t)strlen(gSlpiFrpc.rw[i].name);
            memcpy(buf + pos, gSlpiFrpc.rw[i].name, n);
            buf[pos + n] = '\0';
            pos += n + 1u;
        }
        *outNames = buf; *outLen = total;
        return 0;
    }
    return -1;
}

static void slpiFlisLogCb(void *, const char *op, const char *s, uint32_t a, uint32_t b) {
    if (gSlpiFrpc.logCount < 25u) {
        gSlpiFrpc.logCount++;
        IOLog("[YUDI-SLPI-FRPC] %s '%s' (0x%x,0x%x)\n", op ? op : "?", s ? s : "", a, b);
    }
}

static void slpiFrpcPumpTx() {
    if (!gSlpiFrpc.txPending || !gSlpiFrpc.ch || !gSlpiFrpc.ch->up) return;
    if (qcom_glink_send(&gSlpiGlink, gSlpiFrpc.ch,
                        reinterpret_cast<const uint8_t *>(&gSlpiFrpc.msg),
                        (uint32_t)sizeof(gSlpiFrpc.msg)) == QcomGlinkOk) {
        gSlpiFrpc.txPending = 0u;
        native_slpi_frpc[7] = native_slpi_frpc[7] + 1;
    }
}

static void slpiFrpcQueueStage(uint8_t stage) {
    int rc = -1;
    const uint32_t pd = gSlpiFrpc.pd;
    const int32_t cid = (pd == QCOM_FASTRPC_PD_ROOT) ? 100 : (pd == QCOM_FASTRPC_PD_USER ? 102 : 103);
    if (stage == 1u) {
        rc = qcom_fastrpc_build_attach_pd(gSlpiFrpc.dma.va, gSlpiFrpc.dma.pa, 1u, 100, QCOM_FASTRPC_PD_ROOT, &gSlpiFrpc.msg);
    } else if (stage == 4u) {
        rc = qcom_fastrpc_build_attach_pd(gSlpiFrpc.dma.va, gSlpiFrpc.dma.pa, 4u + pd, cid, pd, &gSlpiFrpc.msg);
    } else if (stage == 6u) {
        rc = qcom_fastrpc_build_invoke0(gSlpiFrpc.dma.va, gSlpiFrpc.dma.pa, 6u, cid, pd,
                                        3u, 3u /* adsp_listener_init2 */, &gSlpiFrpc.msg);
    } else if (stage == 7u) {
        rc = qcom_fastrpc_build_remotectl_open(gSlpiFrpc.dma.va, gSlpiFrpc.dma.pa, 7u, cid, pd,
                                               "adsp_default_listener", &gSlpiFrpc.out0Off, &gSlpiFrpc.msg);
    } else if (stage == 8u) {
        rc = qcom_fastrpc_build_invoke0(gSlpiFrpc.dma.va, gSlpiFrpc.dma.pa, 8u, cid, pd,
                                        gSlpiFrpc.defHandle, 0u /* adsp_default_listener_register */, &gSlpiFrpc.msg);
    } else if (stage == 9u) {
        rc = qcom_flis_build_next2(&gSlpiFrpc.flis, gSlpiFrpc.heap.va, gSlpiFrpc.heap.pa,
                                   cid, pd, 0u, 0, 0u, &gSlpiFrpc.msg);
        if (rc == 0) {
            cleanToPoc(gSlpiFrpc.heap.va + FLIS_META_OFF, QCOM_FASTRPC_PAGE_SIZE);
            gSlpiFrpc.stage = stage;
            gSlpiFrpc.txPending = 1u;
            native_slpi_frpc[0] = stage;
            slpiFrpcPumpTx();
        }
        return;
    }
    if (rc == 0) {
        cleanToPoc(gSlpiFrpc.dma.va, QCOM_FASTRPC_PAGE_SIZE);
        gSlpiFrpc.stage = stage;
        gSlpiFrpc.txPending = 1u;
        native_slpi_frpc[0] = stage;
        slpiFrpcPumpTx();
    }
}

static void slpiFrpcTick() {
    slpiFrpcPumpTx();
    if (gSlpiFrpc.stage == 2u && !gSlpiFrpc.txPending && gSlpiSvc400Up) {
        if (++gSlpiFrpc.waitTicks >= 25u) { /* ~50ms after SNS_CLIENT_SVC (400) announced */
            IOLog("[YUDI-SLPI-FRPC] svc400 up -> attaching pd=%u\n", gSlpiFrpc.pd);
            slpiFrpcQueueStage(4u);
        }
    }
}

static void slpiFrpcState(void *, QcomGlinkChannel *, int up) {
    gSlpiFrpc.chUp = (up != 0);
    IOLog("[YUDI-SLPI-FRPC] fastrpcglink state up=%d ready=%d\n", up, gSlpiFrpc.ready ? 1 : 0);
    if (up && gSlpiFrpc.ready && gSlpiFrpc.stage == 0u) {
        slpiFrpcQueueStage(1u);
    }
}

static void slpiFrpcRx(void *, QcomGlinkChannel *, const uint8_t *rx, uint32_t len) {
    uint64_t rctx = 0;
    int32_t rv = -1;
    if (qcom_fastrpc_parse_rsp(rx, len, &rctx, &rv) != 0) return;
    native_slpi_frpc[1] = rv;

    const uint8_t st = gSlpiFrpc.stage;
    const uint32_t pd = gSlpiFrpc.pd;
    const int32_t cid = (pd == QCOM_FASTRPC_PD_ROOT) ? 100 : (pd == QCOM_FASTRPC_PD_USER ? 102 : 103);
    if (st == 9u) {
        if (rv != 0) {
            IOLog("[YUDI-SLPI-FRPC] next2 err rv=0x%x\n", rv);
            gSlpiFrpc.stage = 10u;
            native_slpi_frpc[0] = -9;
            return;
        }
        cleanToPoc(gSlpiFrpc.heap.va + FLIS_META_OFF, QCOM_FASTRPC_PAGE_SIZE);
        const uint32_t *out0 = reinterpret_cast<const uint32_t *>(gSlpiFrpc.heap.va + FLIS_META_OFF + gSlpiFrpc.flis.out0_off);
        const uint32_t lctx = out0[0], lhandle = out0[1], lsc = out0[2], lreq = out0[3];
        if (lreq > 0u && lreq <= FLIS_IN_CAP) {
            cleanToPoc(gSlpiFrpc.heap.va + FLIS_IN_OFF, lreq);
        }
        uint32_t prevLen = 0u;
        const int32_t prevRes = qcom_flis_dispatch(&gSlpiFrpc.flis, gSlpiFrpc.heap.va, lhandle, lsc, lreq, &prevLen);
        native_slpi_frpc[3] = (int32_t)gSlpiFrpc.flis.calls;
        if (prevLen > 0u) cleanToPoc(gSlpiFrpc.heap.va + FLIS_PREV_OFF, prevLen);
        if (qcom_flis_build_next2(&gSlpiFrpc.flis, gSlpiFrpc.heap.va, gSlpiFrpc.heap.pa,
                                  cid, pd, lctx, prevRes, prevLen, &gSlpiFrpc.msg) == 0) {
            cleanToPoc(gSlpiFrpc.heap.va + FLIS_META_OFF, QCOM_FASTRPC_PAGE_SIZE);
            gSlpiFrpc.txPending = 1u;
            slpiFrpcPumpTx();
        }
        return;
    }

    uint32_t w0 = 0, w1 = 0;
    if (gSlpiFrpc.out0Off + 8u <= QCOM_FASTRPC_PAGE_SIZE) {
        cleanToPoc(gSlpiFrpc.dma.va, QCOM_FASTRPC_PAGE_SIZE);
        const uint32_t *out0 = reinterpret_cast<const uint32_t *>(gSlpiFrpc.dma.va + gSlpiFrpc.out0Off);
        w0 = out0[0]; w1 = out0[1];
    }
    IOLog("[YUDI-SLPI-FRPC] st=%u pd=%u rsp rv=0x%x w0=0x%x w1=0x%x\n", st, pd, rv, w0, w1);

    if (st == 1u && rv == 0) {
        gSlpiFrpc.stage = 2u; /* wait for SNS_CLIENT_SVC (400) before attaching sensors_pd */
        gSlpiFrpc.waitTicks = 0;
        native_slpi_frpc[0] = 2;
    } else if (st == 4u && rv == 0) {
        slpiFrpcQueueStage(6u);
    } else if (st == 4u && rv != 0) {
        if (gSlpiFrpc.pd == QCOM_FASTRPC_PD_SENSORS) {
            gSlpiFrpc.pd = QCOM_FASTRPC_PD_USER;
            slpiFrpcQueueStage(4u);
        } else if (gSlpiFrpc.pd == QCOM_FASTRPC_PD_USER) {
            gSlpiFrpc.pd = QCOM_FASTRPC_PD_ROOT;
            IOLog("[YUDI-SLPI-FRPC] falling back to ROOT pd=0 listener\n");
            slpiFrpcQueueStage(6u);
        } else {
            gSlpiFrpc.stage = 10u;
            native_slpi_frpc[0] = -4;
        }
    } else if (st == 6u && rv == 0) {
        slpiFrpcQueueStage(7u);
    } else if (st == 7u && rv == 0 && w1 == 0u) {
        gSlpiFrpc.defHandle = w0;
        slpiFrpcQueueStage(8u);
    } else if (st == 8u && rv == 0) {
        qcom_flis_init(&gSlpiFrpc.flis, slpiFlisReadCb, slpiTftpFreeCb, slpiFlisStatCb,
                       slpiFlisListDirCb, slpiFlisLogCb, nullptr);
        qcom_flis_set_write_cb(&gSlpiFrpc.flis, slpiFlisWriteCb);
        IOLog("[YUDI-SLPI-FRPC] listener REGISTERED on pd=%u -> entering next2!\n", pd);
        slpiFrpcQueueStage(9u);
    } else {
        gSlpiFrpc.stage = 10u;
        native_slpi_frpc[0] = -(int32_t)st;
    }
}

static void slpiFrpcInitAndAttach() {
    if (!slpiFrpcMapDma32(gSlpiFrpc.dma, kSlpiLowDmaPa, QCOM_FASTRPC_PAGE_SIZE) ||
        !slpiFrpcMapDma32(gSlpiFrpc.heap, kSlpiLowHeapPa, FLIS_HEAP_MIN_BYTES)) {
        IOLog("[YUDI-SLPI-FRPC] mapDma32(0x%llx/0x%llx) failed!\n",
              (unsigned long long)kSlpiLowDmaPa, (unsigned long long)kSlpiLowHeapPa);
        native_slpi_frpc[0] = -1;
        return;
    }
    if (!slpiFrpcMapSmmu()) {
        native_slpi_frpc[0] = -2;
        return;
    }
    gSlpiFrpc.ready = true;
    static const QcomGlinkClient kFrpcGlue = { slpiFrpcState, slpiFrpcRx };
    gSlpiFrpc.ch = qcom_glink_channel(&gSlpiGlink, "fastrpcglink-apps-dsp",
                                      kSlpiFrpcRxMax, 4u, gSlpiFrpcRxBuf, &kFrpcGlue, nullptr, 0);
}

}  // namespace

#endif
