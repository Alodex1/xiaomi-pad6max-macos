// SPDX-License-Identifier: BSD-2-Clause-Patent
// Xiaomi Pad 6 Max 14 (yudi, SM8475) DPU 8.1 (0x80050000) hardware INTF_1 VBlank IRQ.
//
// Hardware register map verified against stock yudi-capep-0x213.dtb (qcom,mdss_mdp@ae00000:
// interrupts = <0 0x53 4> -> GIC_SPI 83 / INTID 115, qcom,sde-off = 0x1000) and Linux
// mainline drivers/gpu/drm/msm/disp/dpu1/catalog/dpu_8_1_sm8450.h:
//   - MDSS_BASE = 0x0ae00000, MDSS_HW_INTR_STATUS = +0x010 (MDP = bit 0)
//   - MDP_BASE  = 0x0ae01000, MDP_INTR_EN/STATUS/CLEAR = +0x010/+0x014/+0x018
//   - INTF_1 (DSI_0 master) VSYNC = MDP_SSPP_TOP0_INTR bit 27 (1u << 27)
//   - DSI0/DSI1 INTR_CTRL = 0x0ae94110 / 0x0ae96110 (mask bits cleared before SPI attach)
//
// Safety:
//   - All MMIO regions align down to PAGE_SIZE so this works identically on 4K and 16K kernels.
//   - On >256 spurious or unhandled level-triggered IRQs, masks INTF_1 VSYNC AND calls
//     armcpu_spi_mask(115, true) so an IRQ storm cannot occur.

#include <IOKit/IODeviceMemory.h>
#include <IOKit/IOLib.h>
#include <kern/clock.h>
#include <mach/vm_param.h>
#include <pexpert/pexpert.h>
#include <stdint.h>

extern "C" {
int armcpu_spi_attach(uint32_t intid, bool edge, void (*fn)(void *), void *ctx,
                      uint32_t *outCpu, uint64_t *outAffinity) __attribute__((weak_import));
int armcpu_spi_mask(uint32_t intid, bool masked) __attribute__((weak_import));

// Live telemetry exported to Port 0 `dpu` command:
// [0]=enabled, [1]=armed, [2]=faulted, [3]=spurious, [4]=attached, [5]=suspended,
// [6]=lastHwIntrStatus, [7]=lastMdpIntrEn, [8]=lastMdpIntrStatus
volatile uint64_t yudi_dpu_vblank_irqs = 0;
volatile uint32_t yudi_dpu_vblank_stats[9] = {0, 0, 0, 0, 0, 0, 0, 0, 0};
}

namespace {

constexpr uint64_t kMdssBase = 0x0ae00000ULL;
constexpr uint64_t kMdpBase  = 0x0ae01000ULL;
constexpr uint64_t kDsi0Base = 0x0ae94000ULL;
constexpr uint64_t kDsi1Base = 0x0ae96000ULL;
constexpr uint64_t kRegSpan  = 0x1000ULL;

constexpr uint32_t kMdssGicIntId      = 32u + 83u; // GIC_SPI 83 (0x53)
constexpr uint32_t kMdssHwIntrStatus  = 0x010u;
constexpr uint32_t kMdssIntrMdpBit    = (1u << 0);

constexpr uint32_t kMdpIntrEn         = 0x010u;
constexpr uint32_t kMdpIntrStatus     = 0x014u;
constexpr uint32_t kMdpIntrClear      = 0x018u;
constexpr uint32_t kMdpIrqIntf1Vsync  = (1u << 27);

constexpr uint32_t kDsiIntrCtrl       = 0x110u;
// DSI 6G v2.x mask bits in DSI_INTR_CTRL (odd/mask bits: DMA=1, MDP=9, VID=17, BTA=25, ERR=29)
constexpr uint32_t kDsiIntrMaskBits   = (1u << 1) | (1u << 9) | (1u << 17) | (1u << 25) | (1u << 29);
constexpr uint32_t kDsiIntrStatBits   = (1u << 0) | (1u << 8) | (1u << 16) | (1u << 24) | (1u << 28);

constexpr uint32_t kSpuriousLimit     = 256u;

struct VblankState {
    IOMemoryMap *mdssMap;
    IOMemoryMap *mdpMap;
    IOMemoryMap *dsi0Map;
    IOMemoryMap *dsi1Map;
    volatile uint32_t *mdssVa;
    volatile uint32_t *mdpVa;
    volatile uint32_t *dsi0Va;
    volatile uint32_t *dsi1Va;
    void (*volatile cb)(void *);
    void *volatile cbCtx;
    volatile uint64_t lastAbs;
    volatile uint32_t initState; // 0=uninit, 1=initing, 2=ready, 3=disabled/failed
    volatile uint32_t wanted;
    volatile uint32_t suspended;
    volatile uint32_t faulted;
    volatile uint32_t spurious;
};

VblankState gVb = {};

static inline uint32_t rd32(volatile uint32_t *base, uint32_t off) {
    uint32_t v = base[off >> 2];
    __asm__ volatile("dsb ld" ::: "memory");
    return v;
}

static inline void wr32(volatile uint32_t *base, uint32_t off, uint32_t val) {
    base[off >> 2] = val;
    __asm__ volatile("dsb sy" ::: "memory");
}

static volatile uint32_t *mapPageAligned(uint64_t pa, uint64_t bytes, IOMemoryMap **outMap) {
    const uint64_t mask = static_cast<uint64_t>(PAGE_SIZE) - 1ull;
    const uint64_t off = pa & mask;
    const uint64_t span = (bytes + off + mask) & ~mask;
    IODeviceMemory *mem = IODeviceMemory::withRange(pa - off, span);
    if (!mem) return nullptr;
    IOMemoryMap *map = mem->map(kIOMapAnywhere | kIOMapInhibitCache);
    mem->release();
    if (!map) return nullptr;
    *outMap = map;
    return reinterpret_cast<volatile uint32_t *>(map->getVirtualAddress() + off);
}

static void vblankFaultShutoff(uint32_t hwSt, uint32_t mdpSt) {
    __atomic_store_n(&gVb.faulted, 1u, __ATOMIC_RELEASE);
    yudi_dpu_vblank_stats[2] = 1u;
    yudi_dpu_vblank_stats[6] = hwSt;
    yudi_dpu_vblank_stats[8] = mdpSt;
    if (gVb.mdpVa) {
        const uint32_t cur = rd32(gVb.mdpVa, kMdpIntrEn);
        yudi_dpu_vblank_stats[7] = cur;
        wr32(gVb.mdpVa, kMdpIntrEn, cur & ~kMdpIrqIntf1Vsync);
        wr32(gVb.mdpVa, kMdpIntrClear, kMdpIrqIntf1Vsync);
    }
    if (&armcpu_spi_mask) {
        (void)armcpu_spi_mask(kMdssGicIntId, true);
    }
}

static void vblankApplyHw(bool enable) {
    if (!gVb.mdpVa || __atomic_load_n(&gVb.faulted, __ATOMIC_ACQUIRE) != 0u) return;
    const uint32_t cur = rd32(gVb.mdpVa, kMdpIntrEn);
    if (enable) {
        wr32(gVb.mdpVa, kMdpIntrClear, kMdpIrqIntf1Vsync);
        wr32(gVb.mdpVa, kMdpIntrEn, cur | kMdpIrqIntf1Vsync);
        yudi_dpu_vblank_stats[1] = 1u;
    } else {
        wr32(gVb.mdpVa, kMdpIntrEn, cur & ~kMdpIrqIntf1Vsync);
        wr32(gVb.mdpVa, kMdpIntrClear, kMdpIrqIntf1Vsync);
        yudi_dpu_vblank_stats[1] = 0u;
    }
}

static void yudiDpuVblankIrq(void *) {
    if (!gVb.mdssVa || !gVb.mdpVa) return;
    if (__atomic_load_n(&gVb.faulted, __ATOMIC_ACQUIRE) != 0u) {
        if (&armcpu_spi_mask) (void)armcpu_spi_mask(kMdssGicIntId, true);
        return;
    }

    const uint32_t hwSt = rd32(gVb.mdssVa, kMdssHwIntrStatus);
    if ((hwSt & kMdssIntrMdpBit) == 0u) {
        // Clear any stale DSI0/DSI1 interrupt mask+status if DSI fired on shared GIC SPI 83.
        if ((hwSt & (1u << 4)) && gVb.dsi0Va) {
            const uint32_t ic = rd32(gVb.dsi0Va, kDsiIntrCtrl);
            wr32(gVb.dsi0Va, kDsiIntrCtrl, (ic & ~kDsiIntrMaskBits) | (ic & kDsiIntrStatBits));
        }
        if ((hwSt & (1u << 5)) && gVb.dsi1Va) {
            const uint32_t ic = rd32(gVb.dsi1Va, kDsiIntrCtrl);
            wr32(gVb.dsi1Va, kDsiIntrCtrl, (ic & ~kDsiIntrMaskBits) | (ic & kDsiIntrStatBits));
        }
        const uint32_t sp = __atomic_add_fetch(&gVb.spurious, 1u, __ATOMIC_RELAXED);
        yudi_dpu_vblank_stats[3] = sp;
        yudi_dpu_vblank_stats[6] = hwSt;
        if (sp > kSpuriousLimit) {
            vblankFaultShutoff(hwSt, 0u);
        }
        return;
    }

    const uint32_t mdpSt = rd32(gVb.mdpVa, kMdpIntrStatus);
    if ((mdpSt & kMdpIrqIntf1Vsync) != 0u) {
        wr32(gVb.mdpVa, kMdpIntrClear, kMdpIrqIntf1Vsync);
        if (__atomic_load_n(&gVb.suspended, __ATOMIC_ACQUIRE) == 0u) {
            __atomic_store_n(&gVb.lastAbs, mach_absolute_time(), __ATOMIC_RELEASE);
            __atomic_fetch_add(&yudi_dpu_vblank_irqs, 1ull, __ATOMIC_RELAXED);
            void (*cb)(void *) = __atomic_load_n(&gVb.cb, __ATOMIC_ACQUIRE);
            void *ctx = __atomic_load_n(&gVb.cbCtx, __ATOMIC_ACQUIRE);
            if (cb) cb(ctx);
        }
        return;
    }

    // Another MDP interrupt bit is asserted and unmasked: mask & clear it so SPI 83 drops, or fault-shutoff.
    const uint32_t otherBits = mdpSt & ~kMdpIrqIntf1Vsync;
    if (otherBits) {
        const uint32_t curEn = rd32(gVb.mdpVa, kMdpIntrEn);
        wr32(gVb.mdpVa, kMdpIntrEn, curEn & ~otherBits);
        wr32(gVb.mdpVa, kMdpIntrClear, otherBits);
    }
    const uint32_t sp = __atomic_add_fetch(&gVb.spurious, 1u, __ATOMIC_RELAXED);
    yudi_dpu_vblank_stats[3] = sp;
    yudi_dpu_vblank_stats[6] = hwSt;
    yudi_dpu_vblank_stats[8] = mdpSt;
    if (sp > kSpuriousLimit) {
        vblankFaultShutoff(hwSt, mdpSt);
    }
}

static bool ensureInit(void) {
    uint32_t st = __atomic_load_n(&gVb.initState, __ATOMIC_ACQUIRE);
    if (st == 2u) return true;
    if (st == 3u) return false;
    uint32_t expected = 0u;
    if (!__atomic_compare_exchange_n(&gVb.initState, &expected, 1u, false,
                                     __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) {
        while ((st = __atomic_load_n(&gVb.initState, __ATOMIC_ACQUIRE)) == 1u) {
            IOSleep(1);
        }
        return st == 2u;
    }

    uint32_t en = 0u;
    PE_parse_boot_argn("dpu-vblank", &en, sizeof(en));
    if (en == 0u || !&armcpu_spi_attach) {
        __atomic_store_n(&gVb.initState, 3u, __ATOMIC_RELEASE);
        return false;
    }

    gVb.mdssVa = mapPageAligned(kMdssBase, kRegSpan, &gVb.mdssMap);
    gVb.mdpVa  = mapPageAligned(kMdpBase, kRegSpan, &gVb.mdpMap);
    gVb.dsi0Va = mapPageAligned(kDsi0Base, kRegSpan, &gVb.dsi0Map);
    gVb.dsi1Va = mapPageAligned(kDsi1Base, kRegSpan, &gVb.dsi1Map);
    if (!gVb.mdssVa || !gVb.mdpVa) {
        IOLog("[YUDI-VBLANK] map failed mdss=%p mdp=%p\n", gVb.mdssVa, gVb.mdpVa);
        __atomic_store_n(&gVb.initState, 3u, __ATOMIC_RELEASE);
        return false;
    }

    // Clear UEFI-leftover DSI0/DSI1 interrupt masks (keep polling status clean) before attaching SPI 83.
    if (gVb.dsi0Va) {
        const uint32_t ic0 = rd32(gVb.dsi0Va, kDsiIntrCtrl);
        wr32(gVb.dsi0Va, kDsiIntrCtrl, (ic0 & ~kDsiIntrMaskBits) | (ic0 & kDsiIntrStatBits));
    }
    if (gVb.dsi1Va) {
        const uint32_t ic1 = rd32(gVb.dsi1Va, kDsiIntrCtrl);
        wr32(gVb.dsi1Va, kDsiIntrCtrl, (ic1 & ~kDsiIntrMaskBits) | (ic1 & kDsiIntrStatBits));
    }

    const uint32_t preHw  = rd32(gVb.mdssVa, kMdssHwIntrStatus);
    const uint32_t preEn  = rd32(gVb.mdpVa, kMdpIntrEn);
    const uint32_t preSt  = rd32(gVb.mdpVa, kMdpIntrStatus);
    yudi_dpu_vblank_stats[6] = preHw;
    yudi_dpu_vblank_stats[7] = preEn;
    yudi_dpu_vblank_stats[8] = preSt;

    // Mask and clear all pending MDP interrupts before attaching level-triggered GIC SPI 83 (INTID 115).
    wr32(gVb.mdpVa, kMdpIntrEn, 0u);
    wr32(gVb.mdpVa, kMdpIntrClear, 0xffffffffu);

    const int rc = armcpu_spi_attach(kMdssGicIntId, false, yudiDpuVblankIrq, nullptr, nullptr, nullptr);
    if (rc != 0) {
        IOLog("[YUDI-VBLANK] armcpu_spi_attach(intid=%u) failed rc=%d\n", kMdssGicIntId, rc);
        __atomic_store_n(&gVb.initState, 3u, __ATOMIC_RELEASE);
        return false;
    }

    yudi_dpu_vblank_stats[0] = 1u;
    yudi_dpu_vblank_stats[4] = 1u;
    __atomic_store_n(&gVb.initState, 2u, __ATOMIC_RELEASE);
    IOLog("[YUDI-VBLANK] attached SM8475 DPU 8.1 INTF_1 VSYNC (SPI 83/INTID %u pre hw=0x%x en=0x%x st=0x%x)\n",
          kMdssGicIntId, preHw, preEn, preSt);
    return true;
}

} // namespace

extern "C" int sheng_dpu_vblank_register(void (*cb)(void *), void *ctx) {
    if (!ensureInit()) return -1;
    __atomic_store_n(&gVb.cbCtx, ctx, __ATOMIC_RELEASE);
    __atomic_store_n(&gVb.cb, cb, __ATOMIC_RELEASE);
    return 0;
}

extern "C" void sheng_dpu_vblank_arm(bool enable) {
    if (__atomic_load_n(&gVb.initState, __ATOMIC_ACQUIRE) != 2u) return;
    const uint32_t want = enable ? 1u : 0u;
    const uint32_t prev = __atomic_exchange_n(&gVb.wanted, want, __ATOMIC_ACQ_REL);
    if (prev == want) return;
    if (__atomic_load_n(&gVb.suspended, __ATOMIC_ACQUIRE) == 0u) {
        vblankApplyHw(enable);
    }
}

extern "C" uint64_t sheng_dpu_vblank_last_abs(void) {
    if (__atomic_load_n(&gVb.initState, __ATOMIC_ACQUIRE) != 2u) return 0ull;
    return __atomic_load_n(&gVb.lastAbs, __ATOMIC_ACQUIRE);
}

extern "C" void yudi_dpu_vblank_suspend(bool suspend) {
    if (__atomic_load_n(&gVb.initState, __ATOMIC_ACQUIRE) != 2u) return;
    const uint32_t val = suspend ? 1u : 0u;
    __atomic_store_n(&gVb.suspended, val, __ATOMIC_RELEASE);
    yudi_dpu_vblank_stats[5] = val;
    if (suspend) {
        vblankApplyHw(false);
    } else if (__atomic_load_n(&gVb.wanted, __ATOMIC_ACQUIRE) != 0u) {
        vblankApplyHw(true);
    }
}
