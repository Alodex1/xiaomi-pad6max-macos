// SPDX-License-Identifier: BSD-2-Clause-Patent
// Xiaomi Pad 6 Max 14 (yudi / m80) Dual-DSI Panel ESD Monitor & Auto-Recovery.
// Monitors TLMM GPIO 20 (mi,esd-err-irq-gpio) and GPIO 116 (mi,esd-err-irq-gpio-second).
// When the NT36532 dual-DSI video-mode DDIC latches ESD_ERR HIGH (causing a black screen
// while backlight & WindowServer remain alive), pauses DSI0/DSI1 video engines, pulses
// panel reset (GPIO 0), broadcasts the 113-command m80 LP init sequence via DSI CMD-DMA,
// resumes video mode, and kicks KTZ8866 backlight.

#include <IOKit/IOLib.h>
#include <IOKit/IOMemoryDescriptor.h>
#include <kern/thread.h>
#include <pexpert/pexpert.h>
#include <stdint.h>
#include <string.h>

#include "YudiDsiPacket.h"
#include "YudiPanelM80Init.h"
#include "YudiPanelM80Pps.h"

extern "C" int yudi_backlight_set(uint32_t level, int kick_en) __attribute__((weak_import));
extern "C" void yudi_touch_request_reload(void) __attribute__((weak_import));
extern "C" void yudi_touch_check_alive(void) __attribute__((weak_import));
extern volatile int32_t native_backlight_stats[16] __attribute__((weak_import));

namespace {

constexpr uint64_t kTlmmPhys     = 0x0f100000ULL;
constexpr size_t   kTlmmSize     = 0x00100000u;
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

struct MmioWin {
    IOMemoryDescriptor *desc = nullptr;
    IOMemoryMap *map = nullptr;
    volatile uint32_t *va = nullptr;
    bool open(uint64_t pa, size_t len, IOOptionBits cache = kIOMapInhibitCache) {
        if (va) return true;
        desc = IOMemoryDescriptor::withPhysicalAddress(pa, len, kIODirectionInOut);
        if (!desc) return false;
        map = desc->map(cache);
        if (!map) { desc->release(); desc = nullptr; return false; }
        va = reinterpret_cast<volatile uint32_t *>(map->getVirtualAddress());
        return va != nullptr;
    }
};

struct PanelEsdState {
    MmioWin tlmm;
    MmioWin dsi0;
    MmioWin dsi1;
    MmioWin intf1;
    MmioWin intf2;
    MmioWin dmaBuf;
    uint32_t enabled = 0;
    uint32_t started = 0;
    uint32_t recoveries = 0;
    int32_t  lastRc = 0;
    uint32_t lastDsi0Ctrl = 0;
    uint32_t lastDsi1Ctrl = 0;
    uint32_t bootClk0 = 0;
    uint32_t bootDmaOff0 = 0;
    uint32_t recovering = 0;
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

inline void cleanCacheRange(const void *addr, size_t len) {
    uintptr_t p = reinterpret_cast<uintptr_t>(addr) & ~63ULL;
    const uintptr_t end = reinterpret_cast<uintptr_t>(addr) + len;
    while (p < end) {
        __asm__ volatile("dc civac, %0" :: "r"(p) : "memory");
        p += 64u;
    }
    __asm__ volatile("dsb sy" ::: "memory");
}

bool waitDsiIdle(volatile uint32_t *dsi, uint32_t mask, unsigned loops) {
    for (unsigned i = 0; i < loops; ++i) {
        if ((rd32(dsi, kDsiStatus) & mask) == 0u) return true;
        IODelay(20);
    }
    return false;
}

bool sendDsiOne(volatile uint32_t *dsi, size_t pktLen) {
    // Ungate AHBM_SCLK & dynamic clocks required for CMD-DMA fetch (dsi.xml 0x118 + 4 = 0x11c)
    const uint32_t savedClk = rd32(dsi, kDsiClkCtrl);
    wr32(dsi, kDsiClkCtrl, savedClk | kClkDmaOn);
    IODelay(10);

    // Ensure DMA_TRIGGER = SW (4) in TRIG_CTRL (0x84)
    const uint32_t savedTrig = rd32(dsi, kDsiTrigCtrl);
    wr32(dsi, kDsiTrigCtrl, (savedTrig & ~0xfu) | 0x4u);

    // Preserve UEFI DMA_CTRL bits, clear BROADCAST_EN, ensure LOW_POWER + EMBEDDED_MODE
    const uint32_t savedDma = rd32(dsi, kDsiDmaCtrl);
    const uint32_t dmaCtrl = (savedDma & ~kDmaBroadcast) | kDmaLowPower | kDmaEmbedded;
    wr32(dsi, kDsiDmaCtrl, dmaCtrl);

    // Clear stale CMD_DMA_DONE status (bit 0) and enable mask (bit 1)
    const uint32_t ic = rd32(dsi, kDsiIntCtrl);
    wr32(dsi, kDsiIntCtrl, ic | kIntDmaDone | kIntDmaMask);

    // Program the exact DSI CMD-DMA buffer address inherited from UEFI (e.g. 0xfc7ff000)
    const uint32_t dmaPa = gPanel.bootDmaOff0 ? gPanel.bootDmaOff0 : static_cast<uint32_t>(kCmdDmaPhys);
    wr32(dsi, kDsiDmaOffset, dmaPa);
    wr32(dsi, kDsiDmaLen, static_cast<uint32_t>(pktLen));
    wr32(dsi, kDsiTrigDma, 1u);

    bool ok = false;
    for (unsigned i = 0; i < 1500u; ++i) {
        if ((rd32(dsi, kDsiIntCtrl) & kIntDmaDone) != 0u &&
            (rd32(dsi, kDsiStatus) & kStatusDmaBsy) == 0u) {
            wr32(dsi, kDsiIntCtrl, rd32(dsi, kDsiIntCtrl) | kIntDmaDone);
            ok = true;
            break;
        }
        IODelay(20);
    }
    wr32(dsi, kDsiTrigCtrl, savedTrig);
    wr32(dsi, kDsiClkCtrl, savedClk);
    return ok;
}

bool sendDsiBroadcastCmd(uint8_t dtype, const uint8_t *payload, size_t dlen) {
    uint8_t *buf = reinterpret_cast<uint8_t *>(const_cast<uint32_t *>(gPanel.dmaBuf.va));
    const size_t pktLen = yudi_dsi_encode_cmd_dma(buf, kCmdDmaSize, dtype, payload, dlen);
    if (!pktLen) return false;
    cleanCacheRange(buf, pktLen);

    // Send independently to DSI0 and DSI1 (avoids master/slave broadcast sync deadlock)
    return sendDsiOne(gPanel.dsi0.va, pktLen) && sendDsiOne(gPanel.dsi1.va, pktLen);
}

// Linux drivers/gpu/drm/msm/dsi/dsi_host.c: dsi_op_mode_config(video, false) + dsi_sw_reset().
// Without resetting the DSI controller, VIDEO_MODE_ENGINE_BUSY stays latched (0x2008 -> 0x200b)
// and permanently blocks the CMD-DMA engine.
void dsiEnterCmdMode(volatile uint32_t *dsi, uint32_t savedCtrl) {
    wr32(dsi, kDsiCtrl, savedCtrl & ~(kCtrlEn | kCtrlVidEn | kCtrlCmdEn));
    const uint32_t clk = rd32(dsi, kDsiClkCtrl);
    wr32(dsi, kDsiClkCtrl, clk | kClkDmaOn);
    wr32(dsi, kDsiReset, 1u);
    IOSleep(2);
    wr32(dsi, kDsiReset, 0u);
    wr32(dsi, kDsiCtrl, (savedCtrl & ~kCtrlVidEn) | kCtrlEn | kCtrlCmdEn);
    (void)waitDsiIdle(dsi, kStatusVidBsy, 500u);
}

int doProbe() {
    if (!gPanel.tlmm.va || !gPanel.dsi0.va || !gPanel.dsi1.va || !gPanel.dmaBuf.va)
        return -1;
    if (__atomic_exchange_n(&gPanel.recovering, 1u, __ATOMIC_ACQ_REL))
        return -2;
    const uint32_t saved0 = rd32(gPanel.dsi0.va, kDsiCtrl);
    const uint32_t saved1 = rd32(gPanel.dsi1.va, kDsiCtrl);
    dsiEnterCmdMode(gPanel.dsi0.va, saved0);
    dsiEnterCmdMode(gPanel.dsi1.va, saved1);

    const uint8_t nopCmd[1] = {0x00u}; // MIPI DCS NOP (non-destructive)
    const int rc = sendDsiBroadcastCmd(0x05u, nopCmd, 1u) ? 0 : -4;

    wr32(gPanel.dsi0.va, kDsiCtrl, saved0);
    wr32(gPanel.dsi1.va, kDsiCtrl, saved1);
    gPanel.lastRc = rc;
    __atomic_store_n(&gPanel.recovering, 0u, __ATOMIC_RELEASE);
    return rc;
}

int doRecover() {
    if (!gPanel.tlmm.va || !gPanel.dsi0.va || !gPanel.dsi1.va || !gPanel.dmaBuf.va)
        return -1;
    if (__atomic_exchange_n(&gPanel.recovering, 1u, __ATOMIC_ACQ_REL))
        return -2;

    const uint32_t saved0 = rd32(gPanel.dsi0.va, kDsiCtrl);
    const uint32_t saved1 = rd32(gPanel.dsi1.va, kDsiCtrl);
    const uint32_t savedIntf1 = gPanel.intf1.va ? rd32(gPanel.intf1.va, 0u) : 0u;
    const uint32_t savedIntf2 = gPanel.intf2.va ? rd32(gPanel.intf2.va, 0u) : 0u;
    gPanel.lastDsi0Ctrl = saved0;
    gPanel.lastDsi1Ctrl = saved1;

    // 0. Pause DPU INTF_1 & INTF_2 timing engines so DPU stops streaming DSC pixels mid-reset
    if (gPanel.intf1.va) wr32(gPanel.intf1.va, 0u, 0u);
    if (gPanel.intf2.va) wr32(gPanel.intf2.va, 0u, 0u);
    IOSleep(18);

    // 1. Disable video engine + SW reset DSI0/DSI1 so CMD-DMA is unblocked
    dsiEnterCmdMode(gPanel.dsi0.va, saved0);
    dsiEnterCmdMode(gPanel.dsi1.va, saved1);

    // 2. Exact yudi-dtbo.dts reset sequence on GPIO 0: HIGH 1ms -> LOW 3ms -> HIGH 15ms
    gpioOut(kPinReset, true);  IOSleep(2);
    gpioOut(kPinReset, false); IOSleep(4);
    gpioOut(kPinReset, true);  IOSleep(16);

    // 3. Broadcast all 113 m80 DCS init commands in LP mode
    size_t off = 0;
    int rc = 0;
    while (off + 7u <= sizeof(kYudiM80OnCmds)) {
        const uint8_t dtype = kYudiM80OnCmds[off];
        const uint8_t waitMs = kYudiM80OnCmds[off + 4u];
        const size_t dlen = (static_cast<size_t>(kYudiM80OnCmds[off + 5u]) << 8) | kYudiM80OnCmds[off + 6u];
        if (off + 7u + dlen > sizeof(kYudiM80OnCmds)) { rc = -3; break; }
        if (!sendDsiBroadcastCmd(dtype, &kYudiM80OnCmds[off + 7u], dlen)) {
            rc = -4;
            break;
        }
        if (waitMs) IOSleep(waitMs);
        off += 7u + dlen;
    }

    // 3b. Send 128-byte VESA DSC 1.1 PPS packet (dtype 0x0a) required by NT36532 after GPIO reset
    if (rc == 0 && !sendDsiBroadcastCmd(0x0au, kYudiM80DscPps, sizeof(kYudiM80DscPps))) {
        rc = -5;
    }

    // 4. Wait 20ms after Display On + PPS, restore DSI1 (slave) before DSI0 (master) video mode,
    //    then re-enable DPU INTF_2 & INTF_1 timing engines in sync.
    IOSleep(20);
    wr32(gPanel.dsi1.va, kDsiCtrl, saved1);
    wr32(gPanel.dsi0.va, kDsiCtrl, saved0);
    if (gPanel.intf2.va && savedIntf2) wr32(gPanel.intf2.va, 0u, savedIntf2);
    if (gPanel.intf1.va && savedIntf1) wr32(gPanel.intf1.va, 0u, savedIntf1);

    // 5. Kick KTZ8866 backlight at previous brightness
    if (yudi_backlight_set) {
        uint32_t lvl = 1500u;
        if (&native_backlight_stats && native_backlight_stats[2] > 0 && native_backlight_stats[2] <= 2047)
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
    int32_t prevBl = -1;
    for (;;) {
        IOSleep(250);
        const int32_t curBl = (&native_backlight_stats) ? native_backlight_stats[2] : -1;
        // Detect display wake (backlight 0 -> >0) and verify NT36532 touch firmware survived sleep
        if (prevBl == 0 && curBl > 0 && yudi_touch_check_alive) {
            yudi_touch_check_alive();
        }
        prevBl = curBl;
        if (!gPanel.enabled) continue;
        // Never trigger ESD panel reset while the display is intentionally asleep (backlight == 0)
        if (curBl == 0) {
            highStreak = 0;
            continue;
        }
        const uint32_t e0 = gpioIn(kPinEsd0);
        const uint32_t e1 = gpioIn(kPinEsd1);
        if (e0 || e1) {
            if (++highStreak == 4u) {
                const int rc = doRecover();
                IOLog("YudiPanelEsd: recover #%u rc=%d esd=(%u,%u)\n",
                      gPanel.recoveries, rc, gpioIn(kPinEsd0), gpioIn(kPinEsd1));
                IOSleep(2000);
                highStreak = 0;
            }
        } else {
            highStreak = 0;
        }
    }
}

} // namespace

extern "C" void yudi_panel_esd_start(void) {
    if (gPanel.started) return;
    unsigned en = 0; // Read-only ESD monitor by default; set panel-esd=1 to enable recovery
    (void)PE_parse_boot_argn("panel-esd", &en, sizeof(en));
    gPanel.enabled = en ? 1u : 0u;
    if (!gPanel.tlmm.open(kTlmmPhys, kTlmmSize) ||
        !gPanel.dsi0.open(kDsi0Phys, kDsiSize) ||
        !gPanel.dsi1.open(kDsi1Phys, kDsiSize)) {
        gPanel.lastRc = -10;
        return;
    }
    (void)gPanel.intf1.open(kIntf1Phys, kIntfSize);
    (void)gPanel.intf2.open(kIntf2Phys, kIntfSize);
    gPanel.lastDsi0Ctrl = rd32(gPanel.dsi0.va, kDsiCtrl);
    gPanel.lastDsi1Ctrl = rd32(gPanel.dsi1.va, kDsiCtrl);
    gPanel.bootClk0 = rd32(gPanel.dsi0.va, kDsiClkCtrl);
    gPanel.bootDmaOff0 = rd32(gPanel.dsi0.va, kDsiDmaOffset);
    const uint64_t dmaPa = (gPanel.bootDmaOff0 >= 0x80000000u && (gPanel.bootDmaOff0 & 0xfffu) == 0u)
                               ? static_cast<uint64_t>(gPanel.bootDmaOff0)
                               : kCmdDmaPhys;
    if (!gPanel.dmaBuf.open(dmaPa, kCmdDmaSize, kIOMapWriteThruCache)) {
        gPanel.lastRc = -11;
        return;
    }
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
    int n = snprintf(buf, cap,
        "panel st=%u en=%u esd=(%u,%u) rec=%u rc=%d dsi0=(%x,%x) dsi1=(%x,%x) dma=%x ic=%x clk=%x off=%x\r\n",
        gPanel.started, gPanel.enabled, gpioIn(kPinEsd0), gpioIn(kPinEsd1),
        gPanel.recoveries, gPanel.lastRc, d0c, d0s, d1c, d1s, dm0, ic0,
        gPanel.bootClk0, gPanel.bootDmaOff0);
    return n > 0 ? static_cast<size_t>(n) : 0u;
}
