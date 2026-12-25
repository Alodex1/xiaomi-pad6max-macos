// SPDX-License-Identifier: BSD-2-Clause-Patent
// Xiaomi Pad 6 Max 14 (yudi / m80) Dual-DSI Panel ESD Monitor & Auto-Recovery.
// Monitors TLMM GPIO 20 (mi,esd-err-irq-gpio) and GPIO 116 (mi,esd-err-irq-gpio-second).
// When the CSOT NT36532E dual-cascade video-mode DDIC latches ESD_ERR HIGH, pauses DPU INTF_1/2
// and DSI0/DSI1 video engines, pulses panel reset (GPIO 0), transmits the factory 116-command
// M80 42_02_0a 0x39 init sequence + per-chip 1440x1800 DSC PPS (0x0a) sequentially to DSI0 & DSI1
// (matching stock DisplayDxe.efi 0x1250c..0x12544), resumes video mode, kicks KTZ8866, and reloads touch FW.

#include <IOKit/IOLib.h>
#include <IOKit/IOMemoryDescriptor.h>
#include <kern/thread.h>
#include <mach/vm_param.h>
#include <pexpert/pexpert.h>
#include <stdint.h>
#include <string.h>

#include "YudiDsiPacket.h"
#include "YudiPanelM80Init.h"
#include "YudiPanelM80Pps.h"

extern "C" int yudi_backlight_set(uint32_t level, int kick_en) __attribute__((weak_import));
extern "C" int yudi_backlight_pwm_read(uint32_t *pwm_a, uint32_t *pwm_b, uint32_t *cfg_a, uint32_t *cfg_b) __attribute__((weak_import));
extern "C" int yudi_backlight_is_asleep(void) __attribute__((weak_import));
extern "C" void yudi_touch_request_reload(void) __attribute__((weak_import));
extern "C" void yudi_touch_check_alive(void) __attribute__((weak_import));
extern "C" void yudi_dpu_vblank_suspend(bool suspend) __attribute__((weak_import));
extern "C" volatile uint32_t sheng_system_sleeping = 0u;
extern volatile int32_t native_backlight_stats[16] __attribute__((weak_import));

namespace {

constexpr uint64_t kTlmmPhys     = 0x0f100000ULL;
constexpr size_t   kTlmmSize     = 0x00100000u;
constexpr uint64_t kMdpPhys      = 0x0ae01000ULL;
constexpr size_t   kMdpSize      = 0x100u;
constexpr uint64_t kDsi0Phys     = 0x0ae94000ULL;
constexpr uint64_t kDsi1Phys     = 0x0ae96000ULL;
constexpr size_t   kDsiSize      = 0x400u;
constexpr uint64_t kIntf1Phys    = 0x0ae36000ULL; // MDP (0xae01000) + INTF_1 (0x35000, DSI0)
constexpr uint64_t kIntf2Phys    = 0x0ae37000ULL; // MDP (0xae01000) + INTF_2 (0x36000, DSI1)
constexpr size_t   kIntfSize     = 0x400u;

// Last 4 KiB page of the 20 MiB boot splash framebuffer (0xb8000000..0xb93c6000),
// which is 1:1 mapped in the DPU/Display SMMU and unused once dpu-scanout=2 is active.
constexpr uint64_t kCmdDmaPhys   = 0xb93c5000ULL;
constexpr size_t   kCmdDmaSize   = 0x1000u;

constexpr unsigned kPinReset     = 0u;
constexpr unsigned kPinEsd0      = 20u;
constexpr unsigned kPinEsd1      = 116u;

// SM8475 TLMM per-pin interrupt latch registers (INTR_ENABLE=0 & INTR_TARGET_PROC=7 [NONE],
// so GIC SPI 208 shared with NT36532 touch GPIO 21 is NEVER asserted, while INTR_RAW_STATUS_EN=1
// latches any sub-50ms rising edge on GPIO 20 / GPIO 116 into GPIO_INTR_STATUS[0]!).
constexpr uint32_t kGpioCfgOff              = 0x0000u;
constexpr uint32_t kGpioInOutOff            = 0x0004u;
constexpr uint32_t kGpioIntrCfgOff          = 0x0008u;
constexpr uint32_t kGpioIntrStatusOff       = 0x000cu;
constexpr uint32_t kIntrCfgClearMask        = (1u << 8) | (7u << 5) | (1u << 4) | (3u << 2) | (1u << 1) | 1u;
constexpr uint32_t kIntrCfgRisingLatchNoIrq = (7u << 5) | (1u << 4) | (1u << 2) | (1u << 1); // 0x00f6u

// Qualcomm DSI 6G v2.x register offsets (SM8475, +4 shift over dsi.xml base)
constexpr uint32_t kDsiCtrl      = 0x0004u;
constexpr uint32_t kDsiStatus    = 0x0008u;
constexpr uint32_t kDsiDmaCtrl   = 0x003cu;
constexpr uint32_t kDsiDmaOffset = 0x0048u;
constexpr uint32_t kDsiDmaLen    = 0x004cu;
constexpr uint32_t kDsiTrigCtrl  = 0x0084u; // dsi.xml 0x080 + 4: bits[3:0] DMA_TRIGGER (4 = SW)
constexpr uint32_t kDsiTrigDma   = 0x0090u; // dsi.xml 0x08c + 4
constexpr uint32_t kDsiIntCtrl   = 0x0110u; // dsi.xml 0x10c + 4
constexpr uint32_t kDsiReset     = 0x0118u; // dsi.xml 0x114 + 4
constexpr uint32_t kDsiClkCtrl   = 0x011cu; // dsi.xml 0x118 + 4
constexpr uint32_t kDsiLaneCtrl  = 0x00acu; // dsi.xml 0x0a8 + 4 (DSI_LANE_CTRL; 0x00b0 is LANE_SWAP_CTRL)
constexpr uint32_t kMdpIntrStat  = 0x0014u; // MDP_INTR_STATUS
constexpr uint32_t kMdpIntrClr   = 0x0018u; // MDP_INTR_CLEAR
constexpr uint32_t kIntfStatus   = 0x026cu; // INTF_STATUS bit 0 = TIMING_ENGINE_ACTIVE
constexpr uint32_t kClkDmaOn     = 0x033fu; // AHBS+AHBM+PCLK+MAIN+BYTE+ESC + FORCE_ON_DYN_AHBM/BYTE

constexpr uint32_t kCtrlEn       = (1u << 0);
constexpr uint32_t kCtrlVidEn    = (1u << 1);
constexpr uint32_t kCtrlCmdEn    = (1u << 2);
constexpr uint32_t kStatusDmaBsy = (1u << 1);
constexpr uint32_t kStatusVidBsy = (1u << 3);
constexpr uint32_t kDmaLowPower  = (1u << 26);
constexpr uint32_t kDmaEmbedded  = (1u << 28);
constexpr uint32_t kDmaBroadcast = (1u << 31);
constexpr uint32_t kIntDmaDone   = (1u << 0);
constexpr uint32_t kIntDmaMask   = (1u << 1);
constexpr uint32_t kIntStatW1c   = (1u << 0) | (1u << 8) | (1u << 10) | (1u << 12) |
                                   (1u << 16) | (1u << 20) | (1u << 24);

struct MmioWin {
    IOMemoryDescriptor *desc = nullptr;
    IOMemoryMap *map = nullptr;
    volatile uint32_t *va = nullptr;
    bool open(uint64_t pa, size_t len, IOOptionBits cache = kIOMapInhibitCache) {
        if (va) return true;
        const uint64_t pageMask = static_cast<uint64_t>(PAGE_SIZE) - 1ull;
        const uint64_t off = pa & pageMask;
        const size_t span = static_cast<size_t>((static_cast<uint64_t>(len) + off + pageMask) & ~pageMask);
        desc = IOMemoryDescriptor::withPhysicalAddress(pa - off, span, kIODirectionInOut);
        if (!desc) return false;
        map = desc->map(cache);
        if (!map) { desc->release(); desc = nullptr; return false; }
        va = reinterpret_cast<volatile uint32_t *>(map->getVirtualAddress() + off);
        return va != nullptr;
    }
};

struct PanelEsdState {
    MmioWin tlmm;
    MmioWin mdp;
    MmioWin dsi0;
    MmioWin dsi1;
    MmioWin intf1;
    MmioWin intf2;
    MmioWin dmaBuf;
    uint32_t enabled = 0;
    uint32_t started = 0;
    uint32_t recoveries = 0;
    int32_t  lastRc = 0;
    uint32_t bootCtrl[2] = {};
    uint32_t bootClkCtrl[2] = {};
    uint32_t bootDmaCtrl[2] = {};
    uint32_t bootLaneCtrl[2] = {};
    uint32_t bootDmaOff0 = 0;
    uint32_t lastEsdMask = 0;
    uint32_t esdPulses = 0;
    uint32_t edgeLatches = 0;
    uint32_t maxStreak = 0;
    uint32_t recovering = 0;
    uint32_t pwmArmed = 0;
    uint32_t lastPwmA = 0;
    uint32_t lastPwmB = 0;
    uint32_t pwmRecoveries = 0;
} gPanel;

inline uint32_t rd32(volatile uint32_t *b, uint32_t off) { return b[off >> 2]; }
inline void wr32(volatile uint32_t *b, uint32_t off, uint32_t v) {
    b[off >> 2] = v;
    __asm__ volatile("dsb sy" ::: "memory");
}

inline uint32_t gpioIn(unsigned pin) {
    return gPanel.tlmm.va ? (rd32(gPanel.tlmm.va, pin * 0x1000u + 4u) & 1u) : 0u;
}

inline void gpioOut(unsigned pin, bool high) {
    if (!gPanel.tlmm.va) return;
    uint32_t cfg = rd32(gPanel.tlmm.va, pin * 0x1000u);
    cfg = (cfg & ~0x3cu) | (1u << 9); // func=0 (GPIO), OE=1
    wr32(gPanel.tlmm.va, pin * 0x1000u, cfg);
    wr32(gPanel.tlmm.va, pin * 0x1000u + 4u, high ? 2u : 0u);
}

inline void clearEsdLatch(unsigned pin) {
    if (!gPanel.tlmm.va) return;
    wr32(gPanel.tlmm.va, pin * 0x1000u + kGpioIntrStatusOff, 0u);
}

inline void armEsdRisingLatch(unsigned pin) {
    if (!gPanel.tlmm.va) return;
    const uint32_t base = pin * 0x1000u;
    uint32_t gcfg = rd32(gPanel.tlmm.va, base + kGpioCfgOff);
    gcfg &= ~((1u << 9) | 0x3cu); // FUNC_SEL=0 (GPIO), OE=0 (input), preserve pull
    wr32(gPanel.tlmm.va, base + kGpioCfgOff, gcfg);
    uint32_t icfg = rd32(gPanel.tlmm.va, base + kGpioIntrCfgOff);
    icfg = (icfg & ~kIntrCfgClearMask) | kIntrCfgRisingLatchNoIrq; // 0x00f6: INTR_ENABLE=0!
    wr32(gPanel.tlmm.va, base + kGpioIntrCfgOff, icfg);
    wr32(gPanel.tlmm.va, base + kGpioIntrStatusOff, 0u);
}

inline uint32_t takeEsdEdge(unsigned pin) {
    if (!gPanel.tlmm.va) return 0u;
    const uint32_t off = pin * 0x1000u + kGpioIntrStatusOff;
    if ((rd32(gPanel.tlmm.va, off) & 1u) == 0u) return 0u;
    wr32(gPanel.tlmm.va, off, 0u);
    return 1u;
}

bool waitDsiIdle(volatile uint32_t *dsi, uint32_t mask, unsigned loops) {
    for (unsigned i = 0; i < loops; ++i) {
        if ((rd32(dsi, kDsiStatus) & mask) == 0u) return true;
        IODelay(20);
    }
    return false;
}

bool sendDsiOne(volatile uint32_t *dsi, size_t pktLen) {
    if (!dsi) return false;
    const uint32_t savedClk = rd32(dsi, kDsiClkCtrl);
    wr32(dsi, kDsiClkCtrl, savedClk | kClkDmaOn);
    const uint32_t savedTrig = rd32(dsi, kDsiTrigCtrl);
    wr32(dsi, kDsiTrigCtrl, (savedTrig & ~0xfu) | 0x4u);
    const uint32_t savedDma = rd32(dsi, kDsiDmaCtrl);
    wr32(dsi, kDsiDmaCtrl, (savedDma & ~kDmaBroadcast) | kDmaLowPower | kDmaEmbedded);
    const uint32_t ic = rd32(dsi, kDsiIntCtrl);
    wr32(dsi, kDsiIntCtrl, (ic & ~kIntDmaMask) | kIntDmaDone);
    IODelay(5);

    // Reserved splash FB tail kCmdDmaPhys (0xb93c5000, 1:1 mapped in MDSS SMMU, never allocated by XNU).
    wr32(dsi, kDsiDmaOffset, static_cast<uint32_t>(kCmdDmaPhys));
    wr32(dsi, kDsiDmaLen, static_cast<uint32_t>(pktLen));
    wr32(dsi, kDsiTrigDma, 1u);

    bool done = false;
    for (unsigned poll = 0; poll < 2000u; ++poll) {
        if ((rd32(dsi, kDsiIntCtrl) & kIntDmaDone) != 0u &&
            (rd32(dsi, kDsiStatus) & kStatusDmaBsy) == 0u) {
            wr32(dsi, kDsiIntCtrl, (rd32(dsi, kDsiIntCtrl) & ~kIntDmaMask) | kIntDmaDone);
            done = true;
            break;
        }
        if (poll < 60u) IODelay(20);
        else IOSleep(1);
    }

    wr32(dsi, kDsiDmaCtrl, savedDma);
    wr32(dsi, kDsiTrigCtrl, savedTrig);
    wr32(dsi, kDsiClkCtrl, savedClk);
    return done;
}

bool sendDsiBroadcastCmd(uint8_t dtype, const uint8_t *payload, size_t dlen) {
    // Encode into aligned normal RAM first, then write 32-bit aligned words into Device-nGnRnE
    // kIOMapInhibitCache DMA memory (ARM64 memcpy unaligned STP traps with alignment fault!).
    alignas(16) uint8_t tmp[520];
    const size_t pktLen = yudi_dsi_encode_cmd_dma(tmp, sizeof(tmp), dtype, payload, dlen);
    if (!pktLen || pktLen > kCmdDmaSize || (pktLen & 3u) != 0u) return false;
    volatile uint32_t *dst32 = gPanel.dmaBuf.va;
    const uint32_t *src32 = reinterpret_cast<const uint32_t *>(tmp);
    const size_t nwords = pktLen >> 2;
    for (size_t i = 0; i < nwords; ++i) {
        dst32[i] = src32[i];
    }
    __asm__ volatile("dsb sy" ::: "memory");

    // Sequential DSI0 -> DSI1 LP CMD-DMA commit (matches stock DisplayDxe.efi 0x12880..0x128b0
    // for yudi's dual-cascade independent NT36532E chips and eliminates dual-DMA buffer contention).
    return sendDsiOne(gPanel.dsi0.va, pktLen) && sendDsiOne(gPanel.dsi1.va, pktLen);
}

// Linux drivers/gpu/drm/msm/dsi/dsi_host.c + upstream ShengDisplayStandby.cpp:
// Pause video/cmd, SW reset DSI controller so VIDEO_MODE_ENGINE_BUSY clears,
// then explicitly restore CLK_CTRL, LANE_CTRL, and CMD_DMA_CTRL before LP commands.
void dsiEnterCmdMode(volatile uint32_t *dsi, unsigned idx) {
    const uint32_t baseCtrl = gPanel.bootCtrl[idx] ? gPanel.bootCtrl[idx] : rd32(dsi, kDsiCtrl);
    wr32(dsi, kDsiCtrl, baseCtrl & ~(kCtrlEn | kCtrlVidEn | kCtrlCmdEn));
    const uint32_t baseClk = gPanel.bootClkCtrl[idx] ? gPanel.bootClkCtrl[idx] : rd32(dsi, kDsiClkCtrl);
    wr32(dsi, kDsiClkCtrl, baseClk | kClkDmaOn);
    wr32(dsi, kDsiReset, 1u);
    IOSleep(5);
    wr32(dsi, kDsiReset, 0u);
    wr32(dsi, kDsiClkCtrl, baseClk | kClkDmaOn);
    if (gPanel.bootLaneCtrl[idx]) wr32(dsi, kDsiLaneCtrl, gPanel.bootLaneCtrl[idx]);
    const uint32_t baseDma = gPanel.bootDmaCtrl[idx] ? gPanel.bootDmaCtrl[idx] : rd32(dsi, kDsiDmaCtrl);
    wr32(dsi, kDsiDmaCtrl, (baseDma & ~kDmaBroadcast) | kDmaLowPower | kDmaEmbedded);
    wr32(dsi, kDsiCtrl, (baseCtrl & ~kCtrlVidEn) | kCtrlEn | kCtrlCmdEn);
    (void)waitDsiIdle(dsi, kStatusVidBsy, 500u);
    IODelay(200);
}

void dsiRestoreVideoMode() {
    volatile uint32_t *dsis[2] = {gPanel.dsi0.va, gPanel.dsi1.va};
    for (unsigned i = 0; i < 2; ++i) {
        const uint32_t ctrl = gPanel.bootCtrl[i];
        wr32(dsis[i], kDsiCtrl, ctrl & ~(kCtrlEn | kCtrlVidEn | kCtrlCmdEn));
    }
    IODelay(50);
    // Clear sticky W1C interrupt status bits WITHOUT pulsing DSI_SOFT_RESET after 0x29 DISPLAY_ON
    // (matches ShengDisplayStandby.cpp:520; resetting DSI FSMs after DISPLAY_ON breaks NT36532E DSC video lock).
    for (unsigned i = 0; i < 2; ++i) {
        const uint32_t ic = rd32(dsis[i], kDsiIntCtrl);
        wr32(dsis[i], kDsiIntCtrl, (ic & ~kIntDmaMask) | kIntStatW1c);
    }
    // Restore slave (DSI1) before master (DSI0)
    for (int i = 1; i >= 0; --i) {
        if (gPanel.bootClkCtrl[i]) wr32(dsis[i], kDsiClkCtrl, gPanel.bootClkCtrl[i]);
        if (gPanel.bootLaneCtrl[i]) wr32(dsis[i], kDsiLaneCtrl, gPanel.bootLaneCtrl[i]);
        if (gPanel.bootDmaCtrl[i]) wr32(dsis[i], kDsiDmaCtrl, gPanel.bootDmaCtrl[i]);
        wr32(dsis[i], kDsiCtrl, gPanel.bootCtrl[i]);
    }
}

// Non-destructive live probe (matches ShengDisplayStandby.cpp sendDualDsiPacket inVideoMode=true):
// NEVER disables VID_MODE_EN or pulses DSI_SOFT_RESET while DPU INTF_1/2 are scanning out video.
// Instead, enables CMD_MODE_EN alongside VID_MODE_EN, syncs to VIDEO_DONE (BLLP vertical blanking),
// transmits a 4-byte LP DCS NOP, and restores DMA_CTRL/CTRL cleanly.
int doProbe() {
    if (!gPanel.tlmm.va || !gPanel.dsi0.va || !gPanel.dsi1.va || !gPanel.dmaBuf.va)
        return -1;
    if (__atomic_exchange_n(&gPanel.recovering, 1u, __ATOMIC_ACQ_REL))
        return -2;

    volatile uint32_t *dsis[2] = {gPanel.dsi0.va, gPanel.dsi1.va};
    uint32_t savedCtrl[2] = {}, savedDma[2] = {};
    for (unsigned i = 0; i < 2; ++i) {
        savedCtrl[i] = rd32(dsis[i], kDsiCtrl);
        savedDma[i] = rd32(dsis[i], kDsiDmaCtrl);
        wr32(dsis[i], kDsiCtrl, savedCtrl[i] | kCtrlEn | kCtrlCmdEn);
        const uint32_t ic = rd32(dsis[i], kDsiIntCtrl);
        wr32(dsis[i], kDsiIntCtrl, (ic & ~kIntDmaMask) | kIntDmaDone | (1u << 16));
    }

    // Sync to EOF (VIDEO_DONE bit 16) so the LP NOP launches cleanly inside BLLP.
    if (rd32(dsis[0], kDsiStatus) & kStatusVidBsy) {
        for (unsigned wait = 0; wait < 200u; ++wait) {
            if (rd32(dsis[0], kDsiIntCtrl) & (1u << 16)) break;
            IODelay(100);
        }
    }

    const uint8_t nopCmd[1] = {0x00u}; // MIPI DCS NOP (non-destructive)
    const int rc = sendDsiBroadcastCmd(0x05u, nopCmd, 1u) ? 0 : -4;

    for (unsigned i = 0; i < 2; ++i) {
        wr32(dsis[i], kDsiDmaCtrl, savedDma[i]);
        wr32(dsis[i], kDsiCtrl, savedCtrl[i]);
    }
    gPanel.lastRc = rc;
    __atomic_store_n(&gPanel.recovering, 0u, __ATOMIC_RELEASE);
    return rc;
}

int doRecover() {
    if (!gPanel.tlmm.va || !gPanel.dsi0.va || !gPanel.dsi1.va || !gPanel.dmaBuf.va)
        return -1;
    if (__atomic_exchange_n(&gPanel.recovering, 1u, __ATOMIC_ACQ_REL))
        return -2;
    if (&yudi_dpu_vblank_suspend) yudi_dpu_vblank_suspend(true);

    const uint32_t savedIntf1 = gPanel.intf1.va ? rd32(gPanel.intf1.va, 0u) : 0u;
    const uint32_t savedIntf2 = gPanel.intf2.va ? rd32(gPanel.intf2.va, 0u) : 0u;

    // 0. Pause DPU INTF_1 & INTF_2 timing engines and wait for frame end (INTF_STATUS bit 0 == 0)
    if (gPanel.intf1.va) wr32(gPanel.intf1.va, 0u, 0u);
    if (gPanel.intf2.va) wr32(gPanel.intf2.va, 0u, 0u);
    for (unsigned ms = 0; ms < 35u; ++ms) {
        const uint32_t s1 = gPanel.intf1.va ? rd32(gPanel.intf1.va, kIntfStatus) : 0u;
        const uint32_t s2 = gPanel.intf2.va ? rd32(gPanel.intf2.va, kIntfStatus) : 0u;
        if (((s1 | s2) & 1u) == 0u) break;
        IOSleep(1);
    }

    // 1. Disable video engine + SW reset DSI0/DSI1 + restore LANE/CLK/DMA for LP CMD mode
    dsiEnterCmdMode(gPanel.dsi0.va, 0u);
    dsiEnterCmdMode(gPanel.dsi1.va, 1u);

    // 2. CSOT M80 42_02_0a NT36532E reset pulse sequence on GPIO 0
    //    (matches stock DisplayDxe XML <PanelResetSequence> & yudi-dtbo.dts <1 3>, <0 4>, <1 16>):
    gpioOut(kPinReset, true);  IOSleep(3);
    gpioOut(kPinReset, false); IOSleep(5);
    gpioOut(kPinReset, true);  IOSleep(20);

    // 3a. Transmit exact factory M80 42_02_0a pre-sleep-out <DSIInitSequence> commands using table's 0x39 dtype
    //     (includes 0xd1=0x28 PWM enable and 0xff=0x25/0x0f=0x20; ZERO Tianma 0x90/0x91/0x92/0x9d vendor overrides!).
    size_t off = 0;
    int rc = 0;
    while (off + 7u <= sizeof(kYudiM80OnCmds)) {
        const uint8_t dtype = kYudiM80OnCmds[off];
        const uint8_t waitMs = kYudiM80OnCmds[off + 4u];
        const size_t dlen = (static_cast<size_t>(kYudiM80OnCmds[off + 5u]) << 8) | kYudiM80OnCmds[off + 6u];
        if (off + 7u + dlen > sizeof(kYudiM80OnCmds)) { rc = -3; break; }
        const uint8_t cmd0 = dlen ? kYudiM80OnCmds[off + 7u] : 0u;
        if (dlen == 1u && (cmd0 == 0x11u || cmd0 == 0x29u)) {
            off += 7u + dlen;
            continue;
        }
        if (!sendDsiBroadcastCmd(dtype, &kYudiM80OnCmds[off + 7u], dlen)) {
            rc = -4;
            break;
        }
        if (waitMs) IOSleep(waitMs);
        off += 7u + dlen;
    }

    // Explicitly lock NT36532E page-0x10 CABC off (0x55 = 0x00, matching yudi-dtbo.dts
    // mi,mdss-dsi-cabcoff-command) so internal content-adaptive state machines stay disabled.
    if (rc == 0) {
        const uint8_t page10[2] = {0xffu, 0x10u};
        const uint8_t reloadOff[2] = {0xfbu, 0x01u};
        const uint8_t cabcOff[2] = {0x55u, 0x00u};
        if (!sendDsiBroadcastCmd(0x39u, page10, sizeof(page10)) ||
            !sendDsiBroadcastCmd(0x39u, reloadOff, sizeof(reloadOff)) ||
            !sendDsiBroadcastCmd(0x39u, cabcOff, sizeof(cabcOff))) {
            rc = -4;
        }
    }

    // 3b. Pre-latch 128-byte VESA DSC 1.1 PPS (0x0a, per-cascade-chip pic_width = 1440 = 0x05a0,
    //     first_line_bpg_offset = 13), send 0x39 {0x11} Sleep Out (120ms) -> 0x39 {0x29} Display On (20ms),
    //     and re-latch 0x0a PPS once NT36532E TCON SRAM is awake (exact DisplayDxe.efi 0x12518..0x12544 order!).
    if (rc == 0 && !sendDsiBroadcastCmd(0x0au, kYudiM80DscPps, sizeof(kYudiM80DscPps))) {
        rc = -5;
    }
    if (rc == 0) {
        const uint8_t sleepOut[1] = {0x11u};
        const uint8_t dispOn[1] = {0x29u};
        if (!sendDsiBroadcastCmd(0x39u, sleepOut, 1u)) {
            rc = -6;
        } else {
            IOSleep(120);
            if (!sendDsiBroadcastCmd(0x39u, dispOn, 1u)) {
                rc = -7;
            } else {
                IOSleep(20);
                if (!sendDsiBroadcastCmd(0x0au, kYudiM80DscPps, sizeof(kYudiM80DscPps))) {
                    rc = -5;
                } else {
                    IOSleep(10);
                }
            }
        }
    }

    // 4. Cleanly restore DSI1 (slave) & DSI0 (master) video mode, then re-enable DPU INTF_1 & INTF_2
    dsiRestoreVideoMode();
    if (gPanel.intf1.va) wr32(gPanel.intf1.va, 0u, savedIntf1 ? savedIntf1 : 1u);
    if (gPanel.intf2.va) wr32(gPanel.intf2.va, 0u, savedIntf2 ? savedIntf2 : 1u);
    for (unsigned ms = 0; ms < 40u; ++ms) {
        const uint32_t s1 = gPanel.intf1.va ? rd32(gPanel.intf1.va, kIntfStatus) : 1u;
        const uint32_t s2 = gPanel.intf2.va ? rd32(gPanel.intf2.va, kIntfStatus) : 1u;
        if ((s1 & 1u) && (s2 & 1u)) break;
        IOSleep(1);
    }
    // Wait up to 80ms (~9 frames @ 120Hz) for DSI0 VIDEO_DONE and both NT36532E cascade chips
    // to lock onto HS DSC video and deassert ESD_ERR (GPIO 20 & GPIO 116 -> 0) before returning,
    // preventing post-0x29 pre-video ESD transients from leaking into panelEsdWorker.
    for (unsigned ms = 0; ms < 80u; ++ms) {
        const bool vidDone = (rd32(gPanel.dsi0.va, kDsiIntCtrl) & (1u << 16)) != 0u;
        if (vidDone && gpioIn(kPinEsd0) == 0u && gpioIn(kPinEsd1) == 0u) break;
        IOSleep(1);
    }
    clearEsdLatch(kPinEsd0);
    clearEsdLatch(kPinEsd1);
    // Clear transient MDP underrun sticky bits generated while INTF_1/2 were paused/restarting
    if (gPanel.mdp.va) {
        const uint32_t st = rd32(gPanel.mdp.va, kMdpIntrStat);
        if (st) wr32(gPanel.mdp.va, kMdpIntrClr, st);
    }
    if (&yudi_dpu_vblank_suspend) yudi_dpu_vblank_suspend(false);

    // 5. Kick KTZ8866 backlight at previous brightness (clamped >= 100 so screen is always visible)
    if (yudi_backlight_set) {
        uint32_t lvl = 1500u;
        if (&native_backlight_stats && native_backlight_stats[2] >= 100 && native_backlight_stats[2] <= 2047)
            lvl = static_cast<uint32_t>(native_backlight_stats[2]);
        (void)yudi_backlight_set(lvl, 1);
    }

    // 6. GPIO 0 hardware reset wipes flashless NT36532 TDDI SRAM — trigger immediate touch FW reload
    if (yudi_touch_request_reload) {
        yudi_touch_request_reload();
    }

    gPanel.recoveries++;
    gPanel.lastRc = rc;
    __atomic_store_n(&gPanel.recovering, 0u, __ATOMIC_RELEASE);
    return rc;
}

void panelEsdWorker(void *, wait_result_t) {
    thread_set_thread_name(current_thread(), "yudi-panel-esd");
    unsigned highStreak = 0;
    uint32_t pulseMask = 0u;
    unsigned pwmPollDiv = 0;
    unsigned pwmZeroStreak = 0;
    unsigned pwmRetryCount = 0;
    int32_t prevBl = -1;
    for (;;) {
        IOSleep(25);
        if (__atomic_load_n(&gPanel.recovering, __ATOMIC_ACQUIRE) != 0u) {
            highStreak = 0;
            pulseMask = 0u;
            pwmZeroStreak = 0;
            continue;
        }
        const int32_t curBl = (&native_backlight_stats) ? native_backlight_stats[2] : -1;
        const bool sysSleep = (__atomic_load_n(&sheng_system_sleeping, __ATOMIC_ACQUIRE) != 0u);
        // macOS awake brightness levels are kMinLevel..kMaxLevel (100..2047); curBl==24 is display-sleep floor.
        // Suppress ESD recovery while the display is asleep (curBl < 100) so lock-screen sleep never triggers resets.
        const bool asleep = sysSleep || (curBl == 0) || (curBl > 0 && curBl < 100) ||
                            (yudi_backlight_is_asleep && yudi_backlight_is_asleep() != 0);
        // Detect display wake (backlight 0 -> >0) and verify NT36532 touch firmware survived sleep
        if (prevBl == 0 && curBl > 0) {
            clearEsdLatch(kPinEsd0);
            clearEsdLatch(kPinEsd1);
            highStreak = 0;
            pulseMask = 0u;
            if (yudi_touch_check_alive) yudi_touch_check_alive();
            pwmRetryCount = 0;
            pwmZeroStreak = 0;
            pwmPollDiv = 39u; // Check PWM_OUT on the next 25ms tick after wake
        }
        prevBl = curBl;
        if (!gPanel.enabled) continue;
        // Never trigger panel reset while the display is intentionally asleep or dimmed below active floor
        if (asleep) {
            clearEsdLatch(kPinEsd0);
            clearEsdLatch(kPinEsd1);
            highStreak = 0;
            pulseMask = 0u;
            pwmZeroStreak = 0;
            continue;
        }
        const uint32_t lv0 = gpioIn(kPinEsd0);
        const uint32_t lv1 = gpioIn(kPinEsd1);
        const uint32_t ed0 = takeEsdEdge(kPinEsd0);
        const uint32_t ed1 = takeEsdEdge(kPinEsd1);
        const uint32_t liveMask = (lv1 << 1) | lv0;
        const uint32_t edgeMask = (ed1 << 1) | ed0;
        if (edgeMask) gPanel.edgeLatches++;
        if (liveMask || edgeMask) {
            if (highStreak == 0u && pulseMask == 0u) gPanel.esdPulses++;
            pulseMask |= (liveMask | edgeMask);
            gPanel.lastEsdMask = pulseMask;
            if (liveMask) {
                ++highStreak;
                if (highStreak > gPanel.maxStreak) gPanel.maxStreak = highStreak;
            }
            // Recover immediately (<25ms detection -> ~240ms total) on ANY dual-chip fault
            // (pulseMask == 3: both GPIO 20 & GPIO 116 pulsed HIGH, even a 60..95ms video ESD pulse
            // that already dropped back to 0!), OR on a single-chip pulse confirmed across >=25ms.
            const bool dualChipFault = (pulseMask == 3u);
            const bool singleChipSustained = (highStreak >= 2u) || (edgeMask != 0u && liveMask != 0u);
            if (dualChipFault || singleChipSustained) {
                const int rc = doRecover();
                clearEsdLatch(kPinEsd0);
                clearEsdLatch(kPinEsd1);
                IOLog("YudiPanelEsd: recover #%u rc=%d esd=(%u,%u) edge=%u mask=%u pulses=%u\n",
                      gPanel.recoveries, rc, gpioIn(kPinEsd0), gpioIn(kPinEsd1),
                      edgeMask, gPanel.lastEsdMask, gPanel.esdPulses);
                IOSleep(800);
                clearEsdLatch(kPinEsd0);
                clearEsdLatch(kPinEsd1);
                highStreak = 0;
                pulseMask = 0u;
                pwmZeroStreak = 0;
            }
            continue;
        }
        highStreak = 0;
        pulseMask = 0u;

        // Secondary silent-blackout detector: strictly gated behind panel-esd=2 so under default
        // panel-esd=1, ZERO periodic polledXfer/restoreEngine I2C traffic touches KTZ8866 buses
        // (KTZ8866 BL_CFG1 bit 0 PWM_ENABLE is cleared at boot so CABC PWM_OUT cannot black out LEDs).
        if (gPanel.enabled >= 2u && yudi_backlight_pwm_read && (++pwmPollDiv >= 40u)) {
            pwmPollDiv = 0;
            uint32_t pa = 0, pb = 0, ca = 0, cb = 0;
            if (yudi_backlight_pwm_read(&pa, &pb, &ca, &cb) == 0) {
                gPanel.lastPwmA = pa;
                gPanel.lastPwmB = pb;
                const bool pwmEn = ((ca & 1u) != 0u) && ((cb & 1u) != 0u);
                if (pwmEn && pa >= 16u && pb >= 16u) {
                    gPanel.pwmArmed = 1u;
                    pwmZeroStreak = 0;
                    pwmRetryCount = 0;
                } else if (gPanel.enabled >= 2u && gPanel.pwmArmed && pwmEn && pa == 0u && pb == 0u) {
                    if (++pwmZeroStreak >= 3u && pwmRetryCount < 2u) {
                        const int rc = doRecover();
                        gPanel.pwmRecoveries++;
                        pwmRetryCount++;
                        IOLog("YudiPanelEsd: silent PWM_OUT=0 recover #%u rc=%d bl=%d pwm=(%u,%u)\n",
                              gPanel.pwmRecoveries, rc, curBl, pa, pb);
                        IOSleep(5000);
                        pwmZeroStreak = 0;
                        highStreak = 0;
                    }
                } else {
                    pwmZeroStreak = 0;
                }
            }
        }
    }
}

} // namespace

extern "C" void yudi_panel_esd_start(void) {
    if (gPanel.started) return;
    unsigned en = 0; // Read-only ESD monitor by default; panel-esd=1 enables GPIO ESD recovery, panel-esd=2 adds PWM_OUT=0 recovery
    (void)PE_parse_boot_argn("panel-esd", &en, sizeof(en));
    gPanel.enabled = en;
    if (!gPanel.tlmm.open(kTlmmPhys, kTlmmSize) ||
        !gPanel.dsi0.open(kDsi0Phys, kDsiSize) ||
        !gPanel.dsi1.open(kDsi1Phys, kDsiSize)) {
        gPanel.lastRc = -10;
        return;
    }
    (void)gPanel.mdp.open(kMdpPhys, kMdpSize);
    (void)gPanel.intf1.open(kIntf1Phys, kIntfSize);
    (void)gPanel.intf2.open(kIntf2Phys, kIntfSize);
    volatile uint32_t *dsis[2] = {gPanel.dsi0.va, gPanel.dsi1.va};
    for (unsigned i = 0; i < 2; ++i) {
        gPanel.bootCtrl[i] = rd32(dsis[i], kDsiCtrl);
        gPanel.bootClkCtrl[i] = rd32(dsis[i], kDsiClkCtrl);
        gPanel.bootDmaCtrl[i] = rd32(dsis[i], kDsiDmaCtrl);
        gPanel.bootLaneCtrl[i] = rd32(dsis[i], kDsiLaneCtrl);
    }
    gPanel.bootDmaOff0 = rd32(gPanel.dsi0.va, kDsiDmaOffset);
    // Always map reserved splash FB tail kCmdDmaPhys (0xb93c5000) uncached; never touch freed UEFI DXE RAM.
    if (!gPanel.dmaBuf.open(kCmdDmaPhys, kCmdDmaSize, kIOMapInhibitCache)) {
        gPanel.lastRc = -11;
        return;
    }
    armEsdRisingLatch(kPinEsd0);
    armEsdRisingLatch(kPinEsd1);
    gPanel.started = 1u;
    thread_t th = nullptr;
    if (kernel_thread_start(panelEsdWorker, nullptr, &th) == KERN_SUCCESS && th)
        thread_deallocate(th);
}

extern "C" int yudi_panel_esd_probe(void) {
    if (!gPanel.started) yudi_panel_esd_start();
    return doProbe();
}

extern "C" int yudi_panel_esd_recover(void) {
    if (!gPanel.started) yudi_panel_esd_start();
    return doRecover();
}

extern "C" size_t yudi_panel_esd_info(char *buf, size_t cap) {
    if (!buf || !cap) return 0;
    const uint32_t d0c = gPanel.dsi0.va ? rd32(gPanel.dsi0.va, kDsiCtrl) : 0u;
    const uint32_t d1c = gPanel.dsi1.va ? rd32(gPanel.dsi1.va, kDsiCtrl) : 0u;
    const uint32_t d0s = gPanel.dsi0.va ? rd32(gPanel.dsi0.va, kDsiStatus) : 0u;
    const uint32_t d1s = gPanel.dsi1.va ? rd32(gPanel.dsi1.va, kDsiStatus) : 0u;
    const uint32_t dm0 = gPanel.dsi0.va ? rd32(gPanel.dsi0.va, kDsiDmaCtrl) : 0u;
    const uint32_t ic0 = gPanel.dsi0.va ? rd32(gPanel.dsi0.va, kDsiIntCtrl) : 0u;
    const uint32_t mdpSt = gPanel.mdp.va ? rd32(gPanel.mdp.va, kMdpIntrStat) : 0u;
    int n = snprintf(buf, cap,
        "panel st=%u en=%u esd=(%u,%u) mask=%u pulses=%u edges=%u max_s=%u rec=%u rc=%d pwm=(%u,%u) arm=%u prec=%u dsi0=(%x,%x) dsi1=(%x,%x) dma=%x ic=%x clk=%x lane=%x mdp_st=%x dma_pa=%x\r\n",
        gPanel.started, gPanel.enabled, gpioIn(kPinEsd0), gpioIn(kPinEsd1), gPanel.lastEsdMask,
        gPanel.esdPulses, gPanel.edgeLatches, gPanel.maxStreak,
        gPanel.recoveries, gPanel.lastRc, gPanel.lastPwmA, gPanel.lastPwmB, gPanel.pwmArmed, gPanel.pwmRecoveries,
        d0c, d0s, d1c, d1s, dm0, ic0,
        gPanel.bootClkCtrl[0], gPanel.bootLaneCtrl[0], mdpSt, static_cast<uint32_t>(kCmdDmaPhys));
    return n > 0 ? static_cast<size_t>(n) : 0u;
}

// O-09 Deep Sleep Display Gating (matches upstream ShengDisplayStandby contract):
// Skips late lockscreen DPU flips cleanly during kIOMessageSystemWillSleep -> HasPoweredOn
// and suspends/resumes hardware VBlank IRQ cleanly across system sleep transitions.
static volatile uint32_t gDisplayStandbyOff = 0u;
static volatile uint32_t gDisplayStandbySleep = 0u;

extern "C" void sheng_display_standby_notify(bool off) {
    __atomic_store_n(&gDisplayStandbyOff, off ? 1u : 0u, __ATOMIC_RELEASE);
}

extern "C" void sheng_display_standby_wait_awake(void) {
    // Non-blocking guard: sleep quiesce pauses ESD & VBlank without deadlocking WindowServer.
    (void)__atomic_load_n(&gDisplayStandbySleep, __ATOMIC_ACQUIRE);
    (void)__atomic_load_n(&sheng_system_sleeping, __ATOMIC_ACQUIRE);
}

extern "C" void sheng_display_standby_sleep_quiesce(void) {
    __atomic_store_n(&gDisplayStandbySleep, 1u, __ATOMIC_RELEASE);
    __atomic_store_n(&sheng_system_sleeping, 1u, __ATOMIC_RELEASE);
    if (&yudi_dpu_vblank_suspend) yudi_dpu_vblank_suspend(true);
}

extern "C" void sheng_display_standby_wake_async(void) {
    __atomic_store_n(&gDisplayStandbySleep, 0u, __ATOMIC_RELEASE);
    __atomic_store_n(&sheng_system_sleeping, 0u, __ATOMIC_RELEASE);
    __atomic_store_n(&gDisplayStandbyOff, 0u, __ATOMIC_RELEASE);
    if (&yudi_dpu_vblank_suspend) yudi_dpu_vblank_suspend(false);
    if (yudi_touch_check_alive) yudi_touch_check_alive();
}
