// SPDX-License-Identifier: BSD-2-Clause-Patent
// Xiaomi Pad 6 Max 14 (yudi, SM8475) self-contained polling DWC3 USB2 High-Speed
// dual-port CDC-ACM transport:
//   - Port 0 (Interfaces 0/1, EP1 OUT/IN): live XNU kernel msgbuf console + commands
//     ("help", "stats", "dmesg", "reboot fastboot", "reboot fastboot now")
//   - Port 1 (Interfaces 2/3, EP3 OUT/IN): direct raw in-kernel TCP bridge to
//     127.0.0.1:2222 (standalone sshd -D) via XNU kpi_socket
//
// Design: zero AppleUSBXDCI / AppleUSBDeviceMux / GIC SPI 165 dependencies.
// Uses SM8475-proven polling DWC3 (GEVNTSIZ.INTMASK=1) + 64 KiB Normal-NC DMA
// + dedicated apps_smmu SID 0x00 bank (default bank 21, Normal-NC Stage-1 or VA64 bypass).

#include <IOKit/IOBufferMemoryDescriptor.h>
#include <IOKit/IODeviceMemory.h>
#include <IOKit/IOLib.h>
#include <libkern/libkern.h>
#include <kern/clock.h>
#include <kern/task.h>
#include <kern/thread.h>
#include <mach/vm_param.h>
#include <netinet/in.h>
#include <pexpert/pexpert.h>
#include <string.h>
#include <sys/errno.h>
#include <sys/kpi_socket.h>
#include <sys/socket.h>

#ifndef TCP_NODELAY
#define TCP_NODELAY 1
#endif

extern "C" {
struct yudi_msgbuf {
    int msg_magic;
    int msg_size;
    int msg_bufx;
    int msg_bufr;
    char *msg_bufc;
};
extern struct yudi_msgbuf *msgbufp;
bool sm8550_apps_smmu_lock(void) __attribute__((weak_import));
void sm8550_apps_smmu_unlock(void) __attribute__((weak_import));
int boot_reset_probe(char *, unsigned) __attribute__((weak_import));
int boot_reset_mark_bootloader(char *, unsigned) __attribute__((weak_import));
int boot_reset_bootloader(char *, unsigned) __attribute__((weak_import));
int reboot_kernel(int, char *) __attribute__((weak_import));
size_t sheng_cpufreq_snapshot_text(char *, size_t) __attribute__((weak_import));
extern uint32_t native_gpu_perf_vote[2] __attribute__((weak_import));
extern volatile uint32_t native_gpu_dcvs[15] __attribute__((weak_import));
extern volatile int32_t native_thermal_now[8] __attribute__((weak_import));
extern volatile uint32_t native_thermal_info[9] __attribute__((weak_import));
size_t yudi_touch_get_info(char *, size_t) __attribute__((weak_import));
void yudi_touch_set_cal(uint32_t, uint32_t, uint32_t, int32_t, int32_t) __attribute__((weak_import));
void yudi_touch_set_span(uint32_t, uint32_t) __attribute__((weak_import));
void yudi_touch_reset_extent(void) __attribute__((weak_import));
extern volatile int32_t native_keyboard_stats[17] __attribute__((weak_import));
extern volatile int32_t native_keyboard_hid_stats[6] __attribute__((weak_import));
extern volatile int32_t native_keyboard_touch_range[4] __attribute__((weak_import));
extern volatile uint8_t native_keyboard_last_frame[16] __attribute__((weak_import));
extern volatile uint32_t native_keyboard_diag[12] __attribute__((weak_import));
extern volatile uint32_t native_keyboard_mt_diag[8] __attribute__((weak_import));
extern volatile uint8_t native_keyboard_tp_multi[36] __attribute__((weak_import));
extern volatile uint32_t native_dpu_stats[20] __attribute__((weak_import));
extern volatile uint32_t native_dpu_pipes[54] __attribute__((weak_import));
extern volatile uint32_t native_ufs_dpu_state __attribute__((weak_import));
extern volatile uint32_t native_ufs_dpu_smmu[24] __attribute__((weak_import));
extern volatile uint32_t native_ufs_dpu_check[8] __attribute__((weak_import));
extern volatile uint32_t native_legacy_direct[14] __attribute__((weak_import));
extern volatile uint64_t yudi_dpu_vblank_irqs __attribute__((weak_import));
extern volatile uint32_t yudi_dpu_vblank_stats[9] __attribute__((weak_import));
extern volatile uint32_t native_legacy_formats[10] __attribute__((weak_import));
extern volatile uint32_t native_legacy_swapstat[16] __attribute__((weak_import));
size_t yudi_backlight_info(char *, size_t) __attribute__((weak_import));
int yudi_backlight_set(uint32_t, int) __attribute__((weak_import));
void yudi_panel_esd_start(void) __attribute__((weak_import));
int yudi_panel_esd_probe(void) __attribute__((weak_import));
int yudi_panel_esd_recover(void) __attribute__((weak_import));
size_t yudi_panel_esd_info(char *, size_t) __attribute__((weak_import));
extern volatile int32_t native_adsp_stats[16] __attribute__((weak_import));
extern volatile int32_t native_buttons_stats[10] __attribute__((weak_import));
extern char native_adsp_text[96] __attribute__((weak_import));
int yudi_adsp_step(uint32_t, char *, size_t) __attribute__((weak_import));
int yudi_adsp_phase(uint32_t, char *, size_t) __attribute__((weak_import));
int yudi_adsp_launch(uint32_t) __attribute__((weak_import));
int yudi_modem_probe(char *, size_t) __attribute__((weak_import));
int yudi_hw_probe(uint32_t, char *, size_t) __attribute__((weak_import));
int yudi_battery_launch(unsigned) __attribute__((weak_import));
int yudi_battery_status_text(char *, size_t) __attribute__((weak_import));
int yudi_audio_launch(unsigned, unsigned, unsigned) __attribute__((weak_import));
int yudi_audio_status_text(char *, size_t) __attribute__((weak_import));
int yudi_audio_step(uint32_t, char *, size_t) __attribute__((weak_import));
int yudi_wifi_launch(unsigned) __attribute__((weak_import));
int yudi_wifi_status_text(char *, size_t) __attribute__((weak_import));
extern volatile int32_t native_battery_stats[16] __attribute__((weak_import));
extern volatile int32_t native_battery_raw[10] __attribute__((weak_import));
extern volatile int32_t native_cdsp_stats[16] __attribute__((weak_import));
extern volatile int32_t native_cdsp_frpc[8] __attribute__((weak_import));
extern char native_cdsp_text[128] __attribute__((weak_import));
int yudi_cdsp_launch(void) __attribute__((weak_import));
int yudi_cdsp_ping(uint32_t *, uint32_t *, int32_t *) __attribute__((weak_import));
extern volatile int32_t native_camera_stats[16] __attribute__((weak_import));
int qcom_camera_probe(void) __attribute__((weak_import));
int qcom_camera_start(uint32_t) __attribute__((weak_import));
void qcom_camera_stop(uint32_t) __attribute__((weak_import));
void qcom_camera_idle(void) __attribute__((weak_import));
void sheng_uvc_start(void) __attribute__((weak_import));
size_t sheng_uvc_report(char *, size_t) __attribute__((weak_import));
extern volatile int32_t native_charger_stats[16] __attribute__((weak_import));
extern volatile int32_t sheng_sleep_stats[8] __attribute__((weak_import));
extern volatile uint64_t native_bluetooth_stats[32] __attribute__((weak_import));
extern volatile uint32_t native_bluetooth_boot_state[12] __attribute__((weak_import));
int yudi_bt_launch(unsigned logLevel) __attribute__((weak_import));
int yudi_slpi_launch(void) __attribute__((weak_import));
extern volatile int32_t native_slpi_stats[16] __attribute__((weak_import));
extern volatile int32_t native_slpi_accel[8] __attribute__((weak_import));
extern volatile int32_t native_slpi_frpc[8] __attribute__((weak_import));
extern volatile uint32_t native_slpi_svcs[16] __attribute__((weak_import));
extern char native_slpi_text[128] __attribute__((weak_import));
int yudi_modem_read_file(const char *relpath, uint8_t **data, size_t *size) __attribute__((weak_import));
}

namespace YudiCdc {

// SM8475 hardware addresses
constexpr uint64_t kCorePa = 0x0a600000ULL;
constexpr uint64_t kQscratchPagePa = 0x0a6f8000ULL;
constexpr uint32_t kQscratchOff = 0x800u;
constexpr uint64_t kGccPa = 0x00100000ULL;
constexpr uint64_t kSmmuPa = 0x15000000ULL;
constexpr uint16_t kUsbSid = 0x0000u;

// DWC3 register offsets (from 0x0a600000)
constexpr uint32_t kGctl = 0xC110u;
constexpr uint32_t kGsnpsid = 0xC120u;
constexpr uint32_t kGuctl1 = 0xC11Cu;
constexpr uint32_t kGusb2PhyCfg0 = 0xC200u;
constexpr uint32_t kGusb3PipeCtl0 = 0xC2C0u;
constexpr uint32_t kGevntAdrLo0 = 0xC400u;
constexpr uint32_t kGevntAdrHi0 = 0xC404u;
constexpr uint32_t kGevntSiz0 = 0xC408u;
constexpr uint32_t kGevntCount0 = 0xC40Cu;
constexpr uint32_t kDcfg = 0xC700u;
constexpr uint32_t kDctl = 0xC704u;
constexpr uint32_t kDevten = 0xC708u;
constexpr uint32_t kDsts = 0xC70Cu;
constexpr uint32_t kDalepena = 0xC720u;
static inline uint32_t depCmdPar2(unsigned ep) { return 0xC800u + ep * 0x10u; }
static inline uint32_t depCmdPar1(unsigned ep) { return 0xC804u + ep * 0x10u; }
static inline uint32_t depCmdPar0(unsigned ep) { return 0xC808u + ep * 0x10u; }
static inline uint32_t depCmd(unsigned ep) { return 0xC80Cu + ep * 0x10u; }

constexpr uint32_t kDctlRunStop = 1u << 31;
constexpr uint32_t kDctlCsftRst = 1u << 30;
constexpr uint32_t kDstsDevCtrlHlt = 1u << 22;

constexpr uint32_t kDepCmdAct = 1u << 10;
constexpr uint32_t kDepCmdSetEpConfig = 0x01u;
constexpr uint32_t kDepCmdSetXferRes = 0x02u;
constexpr uint32_t kDepCmdSetStall = 0x04u;
constexpr uint32_t kDepCmdClearStall = 0x05u;
constexpr uint32_t kDepCmdStartXfer = 0x06u;
constexpr uint32_t kDepCmdEndXfer = 0x08u;
constexpr uint32_t kDepCmdDepStartCfg = 0x09u;
static inline uint32_t gTxFifoSiz(unsigned n) { return 0xC300u + n * 4u; }

constexpr uint32_t kTrbHwo = 1u << 0;
constexpr uint32_t kTrbLst = 1u << 1;
constexpr uint32_t kTrbIoc = 1u << 11;
constexpr uint32_t kTrbCtlNormal = 1u << 4;
constexpr uint32_t kTrbCtlSetup = 2u << 4;
constexpr uint32_t kTrbCtlStatus2 = 3u << 4;
constexpr uint32_t kTrbCtlStatus3 = 4u << 4;
constexpr uint32_t kTrbCtlData = 5u << 4;

// 64 KiB DMA buffer layout
constexpr uint32_t kDmaBytes = 65536u;
constexpr uint32_t kEvtOff = 0x0000u;
constexpr uint32_t kEp0Trb = 0x1000u;
constexpr uint32_t kEp0Setup = 0x1100u;
constexpr uint32_t kEp0Data = 0x1200u;
constexpr uint32_t kConRxTrb = 0x2000u;
constexpr uint32_t kConTxTrb = 0x2020u;
constexpr uint32_t kSshRxTrb = 0x2040u;
constexpr uint32_t kSshTxTrb = 0x2060u;
constexpr uint32_t kConRxBuf = 0x4000u;
constexpr uint32_t kConTxBuf = 0x5000u;
constexpr uint32_t kSshRxBuf = 0x6000u;
constexpr uint32_t kSshTxBuf = 0x7000u;

struct Mmio {
    IOMemoryMap *map = nullptr;
    volatile uint32_t *va = nullptr;
    bool open(uint64_t pa, size_t bytes, IOOptionBits cache = kIOMapInhibitCache) {
        const uint64_t mask = static_cast<uint64_t>(PAGE_SIZE) - 1ull;
        const uint64_t off = pa & mask;
        const uint64_t span = (static_cast<uint64_t>(bytes) + off + mask) & ~mask;
        IODeviceMemory *d = IODeviceMemory::withRange(pa - off, span);
        map = d ? d->map(kIOMapAnywhere | cache) : nullptr;
        if (d) d->release();
        va = map ? reinterpret_cast<volatile uint32_t *>(map->getVirtualAddress() + off) : nullptr;
        return va != nullptr;
    }
    uint32_t r(uint32_t off) const {
        const uint32_t v = va[off / 4u];
        __asm__ volatile("dmb oshld" ::: "memory");
        return v;
    }
    void w(uint32_t off, uint32_t v) const {
        va[off / 4u] = v;
        __asm__ volatile("dsb oshst" ::: "memory");
    }
};

static inline void barrier() { __asm__ volatile("dsb sy" ::: "memory"); }

static inline uint64_t nowMs() {
    uint64_t ns = 0;
    absolutetime_to_nanoseconds(mach_absolute_time(), &ns);
    return ns / 1000000ULL;
}

static Mmio gCore, gGcc, gQscratchMap, gSmmu, gDma;
static volatile uint32_t *gQscratch = nullptr;
static IOBufferMemoryDescriptor *gDmaDesc = nullptr;
static IOBufferMemoryDescriptor *gSmmuTable = nullptr;
static uint8_t *gDmaBase = nullptr;
static uint64_t gDmaPa = 0;
static bool gDmaNeedsFlush = false;
static unsigned gSmmuBank = 0, gSmmuPages = 0;
static uint32_t gSnpsId = 0;

static inline void dmaFlushRange(uint32_t off, uint32_t len) {
    if (!gDmaNeedsFlush) {
        barrier();
        return;
    }
    uintptr_t p = reinterpret_cast<uintptr_t>(gDmaBase + off) & ~uintptr_t(63);
    const uintptr_t end = reinterpret_cast<uintptr_t>(gDmaBase + off + len);
    for (; p < end; p += 64) __asm__ volatile("dc civac, %0" :: "r"(p) : "memory");
    barrier();
}

static inline uint8_t *dmaPtr(uint32_t off) { return gDmaBase + off; }
static inline volatile uint32_t *dmaU32(uint32_t off) {
    return reinterpret_cast<volatile uint32_t *>(gDmaBase + off);
}

// Dual-port CDC-ACM composite device (VID 0x1209 PID 0x2730 — zero usbmuxd/remoted interference!)
static const uint8_t kDeviceDesc[18] = {
    18, 1, 0x00, 0x02,
    0xEF, 0x02, 0x01,  // Misc / Common / IAD composite
    64,
    0x09, 0x12,        // idVendor = 0x1209 (pid.codes)
    0x30, 0x27,        // idProduct = 0x2730
    0x00, 0x01,        // bcdDevice = 1.00
    1, 2, 3, 1
};

// 9 + 66 (CDC Port 0: Console, IF 0/1, EP 0x82/0x81/0x01) + 66 (CDC Port 1: SSH TCP, IF 2/3, EP 0x84/0x83/0x03) = 141
static const uint8_t kConfigDesc[141] = {
    // Configuration descriptor (9)
    9, 2, 141, 0, 4, 1, 0, 0xC0, 50,

    // Function 0: Console (IF 0, 1) — 66 bytes
    8, 11, 0, 2, 2, 2, 1, 4,              // IAD
    9, 4, 0, 0, 1, 2, 2, 1, 4,            // IF 0 CDC Control
    5, 0x24, 0x00, 0x10, 0x01,            // CDC Header
    5, 0x24, 0x01, 0x00, 1,               // CDC Call Mgmt (data IF 1)
    4, 0x24, 0x02, 0x02,                  // CDC ACM
    5, 0x24, 0x06, 0, 1,                  // CDC Union (ctrl 0, data 1)
    7, 5, 0x82, 3, 16, 0, 16,             // EP 0x82 Int IN (phys EP 5)
    9, 4, 1, 0, 2, 0x0A, 0, 0, 0,         // IF 1 CDC Data
    7, 5, 0x81, 2, 0x00, 0x02, 0,         // EP 0x81 Bulk IN (phys EP 3)
    7, 5, 0x01, 2, 0x00, 0x02, 0,         // EP 0x01 Bulk OUT (phys EP 2)

    // Function 1: SSH Direct TCP Bridge (IF 2, 3) — 66 bytes
    8, 11, 2, 2, 2, 2, 1, 5,              // IAD
    9, 4, 2, 0, 1, 2, 2, 1, 5,            // IF 2 CDC Control
    5, 0x24, 0x00, 0x10, 0x01,            // CDC Header
    5, 0x24, 0x01, 0x00, 3,               // CDC Call Mgmt (data IF 3)
    4, 0x24, 0x02, 0x02,                  // CDC ACM
    5, 0x24, 0x06, 2, 3,                  // CDC Union (ctrl 2, data 3)
    7, 5, 0x84, 3, 16, 0, 16,             // EP 0x84 Int IN (phys EP 9)
    9, 4, 3, 0, 2, 0x0A, 0, 0, 0,         // IF 3 CDC Data
    7, 5, 0x83, 2, 0x00, 0x02, 0,         // EP 0x83 Bulk IN (phys EP 7)
    7, 5, 0x03, 2, 0x00, 0x02, 0          // EP 0x03 Bulk OUT (phys EP 6)
};
static_assert(sizeof(kConfigDesc) == 141, "Dual CDC config descriptor length");

// State
static unsigned gEvtOff = 0;
static unsigned gEp0Stage = 0;
static unsigned gCtrlBytes = 0;
static unsigned gStatusDep = 1;
static unsigned gPacket = 512;
static bool gFailed = false;
static bool gConfigured = false;
static bool gDtr[2] = {false, false};
static uint8_t gLineCoding[2][7] = {
    {0x00, 0xC2, 0x01, 0x00, 0, 0, 8},
    {0x00, 0xC2, 0x01, 0x00, 0, 0, 8}
};
static unsigned gPendingCodingPort = 0;
static bool gPendingCoding = false;

// Console port (EP2 OUT / EP3 IN)
static bool gConRxActive = false;
static bool gConTxActive = false;
static bool gConZlp = false;
static unsigned gConTxBytes = 0;
static char gCmdLine[96] = {};
static unsigned gCmdLen = 0;
static bool gCmdDiscard = false;
static uint8_t gConOutBuf[16384] = {};
static unsigned gConOutHead = 0, gConOutSize = 0;
static const char *gMsgBufPtr = nullptr;
static int gMsgBufSize = 0;
static int gMsgBufPos = 0;
static bool gMsgSynced = false;

// SSH direct TCP bridge port (EP6 OUT / EP7 IN <-> 127.0.0.1:gSshPort)
static uint16_t gSshPort = 2222u;
static socket_t gSshSock = nullptr;
static bool gSshConnecting = false;
static bool gSshConnected = false;
static bool gSshPeerClosed = false;
static uint64_t gSshNextRetryMs = 0;
static bool gSshRxActive = false;
static bool gSshTxActive = false;
static bool gSshZlp = false;
static unsigned gSshTxBytes = 0;
static uint8_t gSshRxRing[32768] = {};
static unsigned gSshRxHead = 0, gSshRxSize = 0;

// Diagnostics
static uint64_t gStatEvents = 0, gStatSshRx = 0, gStatSshTx = 0;
static uint32_t gStatSshConns = 0, gStatSshErrs = 0;
static uint32_t gEpRscIdx[16] = {};

static void conEnqueue(const char *s, size_t n) {
    for (size_t i = 0; i < n; ++i) {
        if (gConOutSize >= sizeof(gConOutBuf)) {
            gConOutHead = (gConOutHead + 1u) % sizeof(gConOutBuf);
            --gConOutSize;
        }
        gConOutBuf[(gConOutHead + gConOutSize) % sizeof(gConOutBuf)] = static_cast<uint8_t>(s[i]);
        ++gConOutSize;
    }
}

static void conPrint(const char *s) { conEnqueue(s, strlen(s)); }

static void endEpTransfer(unsigned ep) {
    if (ep >= 16u || !gEpRscIdx[ep]) return;
    // DWC3 ENDTRANSFER with FORCE_RM (bit 9) + CMDIOC (bit 8)
    const uint32_t cmd = kDepCmdEndXfer | (gEpRscIdx[ep] << 16) | (1u << 9) | (1u << 8);
    gCore.w(depCmdPar0(ep), 0u);
    gCore.w(depCmdPar1(ep), 0u);
    gCore.w(depCmdPar2(ep), 0u);
    gCore.w(depCmd(ep), cmd | kDepCmdAct);
    for (unsigned i = 0; i < 2000u && (gCore.r(depCmd(ep)) & kDepCmdAct); ++i) IODelay(1);
    IODelay(100);
    gEpRscIdx[ep] = 0u;
}

static void sshClose(bool peerClosed) {
    if (gSshSock) {
        sock_close(gSshSock);
        gSshSock = nullptr;
    }
    gSshConnecting = false;
    gSshConnected = false;
    gSshPeerClosed = peerClosed;
    gSshRxHead = 0;
    gSshRxSize = 0;
    if (!peerClosed) {
        if (gSshRxActive) { endEpTransfer(6u); gSshRxActive = false; }
        if (gSshTxActive) { endEpTransfer(7u); gSshTxActive = false; }
        gSshZlp = false;
        gSshTxBytes = 0u;
    }
}

static bool waitReg(uint32_t reg, uint32_t mask, uint32_t val, unsigned ms) {
    for (unsigned i = 0; i < ms * 10u; ++i) {
        if ((gCore.r(reg) & mask) == val) return true;
        IODelay(100);
    }
    return (gCore.r(reg) & mask) == val;
}

static bool branchUnhalt(uint32_t off) {
    volatile uint32_t *reg = gGcc.va + off / 4u;
    *reg = *reg | 1u;
    barrier();
    for (unsigned i = 0; i < 1000u; ++i) {
        const uint32_t v = *reg;
        if (!(v & 0x80000000u) || (v & 2u)) return true;
        IODelay(100);
    }
    return false;
}

static bool depCommand(unsigned ep, uint32_t command, uint32_t p0 = 0, uint32_t p1 = 0, uint32_t p2 = 0) {
    gCore.w(depCmdPar0(ep), p0);
    gCore.w(depCmdPar1(ep), p1);
    gCore.w(depCmdPar2(ep), p2);
    gCore.w(depCmd(ep), command | kDepCmdAct);
    for (unsigned i = 0; i < 2000u; ++i) {
        const uint32_t v = gCore.r(depCmd(ep));
        if (!(v & kDepCmdAct)) {
            if (((v >> 12) & 0xfu) == 0u) return true;
            break;
        }
        IODelay(1);
    }
    IOLog("[YUDI-CDC] ep %u cmd 0x%x failed status=0x%x\n", ep, command, gCore.r(depCmd(ep)));
    gFailed = true;
    return false;
}

static bool startTransfer(unsigned ep, uint32_t trbOff, uint32_t bufOff, uint32_t size, uint32_t type) {
    if (size) dmaFlushRange(bufOff, size);
    volatile uint32_t *trb = dmaU32(trbOff);
    const uint64_t bufPa = gDmaPa + bufOff;
    trb[0] = static_cast<uint32_t>(bufPa);
    trb[1] = static_cast<uint32_t>(bufPa >> 32);
    trb[2] = size & 0x00ffffffu;
    barrier();
    trb[3] = type | kTrbLst | kTrbIoc | kTrbHwo;
    dmaFlushRange(trbOff, 16u);
    const uint64_t trbPa = gDmaPa + trbOff;
    if (!depCommand(ep, kDepCmdStartXfer, static_cast<uint32_t>(trbPa >> 32), static_cast<uint32_t>(trbPa))) return false;
    if (ep < 16u) gEpRscIdx[ep] = (gCore.r(depCmd(ep)) >> 16) & 0x7fu;
    return true;
}

static bool configEndpoint(unsigned ep, unsigned type, unsigned maxPkt, unsigned fifo) {
    uint32_t p0 = ((type & 3u) << 1) | ((maxPkt & 0x7ffu) << 3);
    if (ep & 1u) p0 |= ((fifo & 0x1fu) << 17);
    const uint32_t p1 = ((ep & 0x1fu) << 25) | (1u << 8) | (1u << 10); // XFER_COMPLETE + XFER_NOT_READY
    return depCommand(ep, kDepCmdSetEpConfig, p0, p1) && depCommand(ep, kDepCmdSetXferRes, 1u);
}

static void armSetup() {
    gEp0Stage = 0;
    startTransfer(0, kEp0Trb, kEp0Setup, 8u, kTrbCtlSetup);
}

static void stallControl() {
    depCommand(0, kDepCmdSetStall);
    armSetup();
}

static void statusStage(unsigned ep) {
    gEp0Stage = 3;
    startTransfer(ep, kEp0Trb, kEp0Setup, 0u, gCtrlBytes ? kTrbCtlStatus3 : kTrbCtlStatus2);
}

static void controlData(unsigned ep, uint32_t len) {
    gEp0Stage = 1;
    // DWC3 databook: Control OUT Data TRB size MUST be bMaxPacketSize0 (64 bytes), never a short length like 7!
    startTransfer(ep, kEp0Trb, kEp0Data, ep ? len : 64u, kTrbCtlData);
}

static void disconnectAll() {
    gConfigured = false;
    gDtr[0] = gDtr[1] = false;
    gConRxActive = gConTxActive = gConZlp = false;
    gSshRxActive = gSshTxActive = gSshZlp = false;
    gPendingCoding = false;
    gCmdLen = 0;
    gCmdDiscard = false;
    sshClose(false);
}

static void resetEndpoints() {
    disconnectAll();
    gCore.w(kDalepena, 0u);
    if (!depCommand(0, kDepCmdDepStartCfg) ||
        !configEndpoint(0, 0, 64, 0) ||
        !configEndpoint(1, 0, 64, 0)) return;
    gCore.w(kDalepena, 3u);
    armSetup();
}

static unsigned buildConfigDesc(uint8_t *out, bool otherSpeed) {
    memcpy(out, kConfigDesc, sizeof(kConfigDesc));
    if (otherSpeed) out[1] = 7u;
    const unsigned pkt = otherSpeed ? (gPacket == 512u ? 64u : 512u) : gPacket;
    for (unsigned n = 9u; n + 2u <= sizeof(kConfigDesc) && out[n] >= 2u; n += out[n]) {
        if (out[n + 1u] == 5u && out[n] >= 7u && (out[n + 3u] & 3u) == 2u) {
            out[n + 4u] = static_cast<uint8_t>(pkt & 0xffu);
            out[n + 5u] = static_cast<uint8_t>(pkt >> 8);
        }
    }
    return sizeof(kConfigDesc);
}

static unsigned buildStringDesc(unsigned index, uint8_t *out) {
    if (index == 0u) {
        out[0] = 4; out[1] = 3; out[2] = 9; out[3] = 4;
        return 4;
    }
    const char *str = "";
    switch (index) {
        case 1: str = "UniXNU Yudi"; break;
        case 2: str = "Yudi Dual CDC Console+SSH"; break;
        case 3: str = "YUDI-SM8475-CDC"; break;
        case 4: str = "Yudi Kernel Console"; break;
        case 5: str = "Yudi SSH Bridge"; break;
        default: break;
    }
    unsigned len = static_cast<unsigned>(strlen(str));
    if (len > 60u) len = 60u;
    out[0] = static_cast<uint8_t>(2u + 2u * len);
    out[1] = 3u;
    for (unsigned i = 0; i < len; ++i) {
        out[2u + 2u * i] = static_cast<uint8_t>(str[i]);
        out[3u + 2u * i] = 0u;
    }
    return out[0];
}

static void handleSetup() {
    dmaFlushRange(kEp0Setup, 64u);
    const uint8_t *in = dmaPtr(kEp0Setup);
    const unsigned bmReq = in[0];
    const unsigned bReq = in[1];
    const unsigned wVal = static_cast<unsigned>(in[2]) | (static_cast<unsigned>(in[3]) << 8);
    const unsigned wIdx = static_cast<unsigned>(in[4]) | (static_cast<unsigned>(in[5]) << 8);
    gCtrlBytes = static_cast<unsigned>(in[6]) | (static_cast<unsigned>(in[7]) << 8);
    gStatusDep = (bmReq & 0x80u) ? 0u : 1u;
    uint8_t *out = dmaPtr(kEp0Data);
    unsigned len = 0u;

    if ((bmReq & 0x60u) == 0u && bReq == 6u && (bmReq & 0x80u)) {
        switch (wVal >> 8) {
            case 1: memcpy(out, kDeviceDesc, sizeof(kDeviceDesc)); len = sizeof(kDeviceDesc); break;
            case 2: len = buildConfigDesc(out, false); break;
            case 7: len = buildConfigDesc(out, true); break;
            case 3: len = buildStringDesc(wVal & 0xffu, out); break;
            case 6: {
                const uint8_t q[10] = {10, 6, 0x00, 0x02, 0xEF, 0x02, 0x01, 64, 1, 0};
                memcpy(out, q, 10); len = 10;
                break;
            }
            default: stallControl(); return;
        }
    } else if (bmReq == 0x00u && bReq == 5u && !gCtrlBytes && wVal < 128u) {
        gCore.w(kDcfg, (gCore.r(kDcfg) & ~(0x7fu << 3)) | (wVal << 3));
        statusStage(1u);
        return;
    } else if (bmReq == 0x02u && bReq == 1u && !wVal && !gCtrlBytes) {
        const unsigned ep = ((wIdx & 0xfu) << 1) | ((wIdx >> 7) & 1u);
        if (wIdx > 0x8fu || (wIdx & 0x70u) || (ep != 2u && ep != 3u && ep != 5u && ep != 6u && ep != 7u && ep != 9u)) {
            stallControl(); return;
        }
        depCommand(ep, kDepCmdClearStall);
        statusStage(1u);
        return;
    } else if (bmReq == 0x00u && bReq == 9u && !gCtrlBytes && wVal <= 1u) {
        if (gConfigured && wVal == 1u) { statusStage(1u); return; }
        gConfigured = (wVal != 0u);
        if (gConfigured) {
            // Re-index non-EP0 transfer resources from 2
            if (!depCommand(0, kDepCmdDepStartCfg | (2u << 16)) ||
                !configEndpoint(2, 2, gPacket, 0) ||
                !configEndpoint(3, 2, gPacket, 1) ||
                !configEndpoint(5, 3, 16, 2) ||
                !configEndpoint(6, 2, gPacket, 0) ||
                !configEndpoint(7, 2, gPacket, 3) ||
                !configEndpoint(9, 3, 16, 4)) return;
            gCore.w(kDalepena, gCore.r(kDalepena) | 0x2ecu);
            IOLog("[YUDI-CDC] host configured dual CDC-ACM (pkt=%u ssh_port=%u)\n", gPacket, gSshPort);
        } else {
            disconnectAll();
        }
        statusStage(1u);
        return;
    } else if (bmReq == 0x80u && bReq == 8u) {
        out[0] = gConfigured ? 1u : 0u; len = 1u;
    } else if ((bmReq & 0x60u) == 0u && bReq == 0u && (bmReq & 0x80u)) {
        out[0] = (bmReq == 0x80u) ? 1u : 0u; out[1] = 0u; len = 2u;
    } else if (bmReq == 0xA1u && bReq == 0x21u) {
        const unsigned p = (wIdx == 2u) ? 1u : 0u;
        memcpy(out, gLineCoding[p], 7); len = 7u;
    } else if (bmReq == 0x21u && bReq == 0x20u && gCtrlBytes == 7u) {
        gPendingCodingPort = (wIdx == 2u) ? 1u : 0u;
        gPendingCoding = true;
        controlData(0u, 7u);
        return;
    } else if (bmReq == 0x21u && bReq == 0x22u && !gCtrlBytes) {
        const bool on = (wVal & 1u) != 0u;
        if (wIdx == 0u) {
            const bool prev = gDtr[0];
            gDtr[0] = on;
            if (on && !prev) {
                gCmdLen = 0; gCmdDiscard = false;
                conPrint("\r\n[YUDI-CDC] console attached (commands: help, stats, clocks, touch, kbd, dmesg, reboot fastboot)\r\n");
            }
        } else if (wIdx == 2u) {
            const bool prev = gDtr[1];
            gDtr[1] = on;
            if (!on) {
                sshClose(false);
            } else if (!prev) {
                gSshPeerClosed = false;
                gSshNextRetryMs = 0;
            }
        }
        statusStage(1u);
        return;
    } else if (bmReq == 0x21u && bReq == 0x23u && !gCtrlBytes) {
        statusStage(1u); return;
    } else if (bmReq == 0x01u && bReq == 11u && !gCtrlBytes && !wVal) {
        statusStage(1u); return;
    } else if (bmReq == 0x81u && bReq == 10u) {
        out[0] = 0u; len = 1u;
    } else {
        stallControl();
        return;
    }
    if (len > gCtrlBytes) len = gCtrlBytes;
    if (gCtrlBytes) controlData(1u, len);
    else statusStage(gStatusDep);
}

static int parseIntList(const char *s, int32_t *out, int maxN) {
    int n = 0;
    while (*s && n < maxN) {
        while (*s == ' ') ++s;
        if (!*s) break;
        bool neg = false;
        if (*s == '-') { neg = true; ++s; }
        else if (*s == '+') { ++s; }
        if (*s < '0' || *s > '9') break;
        int32_t v = 0;
        while (*s >= '0' && *s <= '9') { v = v * 10 + (*s - '0'); ++s; }
        out[n++] = neg ? -v : v;
    }
    return n;
}

static void handleConsoleCmd(const char *cmd) {
    char buf[512];
    if (!strcmp(cmd, "help")) {
        conPrint("commands: help | stats | clocks | touch | touch cal <rot> <sx> <sy> <ox> <oy> | touch span <sx> <sy> | touch reset | kbd | dpu | panel | backlight [kick|<0..2047>] | adsp | cdsp [check|start|ping] | cam [probe|start|stop] | batt | dmesg | reboot fastboot | reboot fastboot now\r\n");
    } else if (!strcmp(cmd, "stats")) {
        const uint32_t gfsr = gSmmu.va ? gSmmu.r(0x48u) : 0u;
        const uint32_t cbfsr = gSmmu.va ? gSmmu.r((gSmmuPages + gSmmuBank) * 4096u + 0x58u) : 0u;
        snprintf(buf, sizeof(buf),
                 "id=0x%x pkt=%u ev=%llu dtr=%u/%u ssh_port=%u conn=%u/%u/%u rx=%llu tx=%llu conns=%u errs=%u act=%u/%u txf=%x/%x/%x/%x gfsr=0x%x cbfsr=0x%x\r\n",
                 gSnpsId, gPacket, gStatEvents, gDtr[0] ? 1u : 0u, gDtr[1] ? 1u : 0u,
                 static_cast<unsigned>(gSshPort), gSshSock ? 1u : 0u, gSshConnecting ? 1u : 0u, gSshConnected ? 1u : 0u,
                 gStatSshRx, gStatSshTx, gStatSshConns, gStatSshErrs,
                 gSshRxActive ? 1u : 0u, gSshTxActive ? 1u : 0u,
                 gCore.r(gTxFifoSiz(0)) & 0xffffu, gCore.r(gTxFifoSiz(1)) & 0xffffu,
                 gCore.r(gTxFifoSiz(2)) & 0xffffu, gCore.r(gTxFifoSiz(3)) & 0xffffu, gfsr, cbfsr);
        conPrint(buf);
    } else if (!strcmp(cmd, "clocks")) {
        static char cbuf[1536];
        if (sheng_cpufreq_snapshot_text) {
            cbuf[0] = 0;
            (void)sheng_cpufreq_snapshot_text(cbuf, sizeof(cbuf));
            conPrint(cbuf);
        } else {
            conPrint("cpufreq: unavailable\r\n");
        }
        if (&native_gpu_perf_vote) {
            const uint32_t dcvsOn = &native_gpu_dcvs ? native_gpu_dcvs[0] : 0u;
            const uint32_t dcvsLvl = &native_gpu_dcvs ? native_gpu_dcvs[1] : 0u;
            const uint32_t dcvsBusy = &native_gpu_dcvs ? native_gpu_dcvs[4] : 0u;
            snprintf(buf, sizeof(buf), "gpu opp=%u bw=%u dcvs_on=%u dcvs_lvl=%u dcvs_busy=%u%%\r\n",
                     native_gpu_perf_vote[0], native_gpu_perf_vote[1], dcvsOn, dcvsLvl, dcvsBusy);
            conPrint(buf);
        }
        if (&native_thermal_now && &native_thermal_info) {
            snprintf(buf, sizeof(buf), "thermal st=%u samp=%u d0=%d d1=%d d2=%d cpuss=%d gpu=%d other=%d (mC)\r\n",
                     native_thermal_info[0], native_thermal_info[1],
                     native_thermal_now[0], native_thermal_now[1], native_thermal_now[2],
                     native_thermal_now[3], native_thermal_now[4], native_thermal_now[6]);
            conPrint(buf);
        }
    } else if (!strcmp(cmd, "touch")) {
        if (yudi_touch_get_info) {
            (void)yudi_touch_get_info(buf, sizeof(buf));
            conPrint(buf);
        } else {
            conPrint("touch: unavailable\r\n");
        }
    } else if (!strncmp(cmd, "touch cal ", 10)) {
        int32_t v[5] = {1, 1000, 1000, 0, 0};
        if (yudi_touch_set_cal && parseIntList(cmd + 10, v, 5) == 5) {
            yudi_touch_set_cal((uint32_t)v[0], (uint32_t)v[1], (uint32_t)v[2], v[3], v[4]);
            if (yudi_touch_get_info) { (void)yudi_touch_get_info(buf, sizeof(buf)); conPrint(buf); }
        } else {
            conPrint("usage: touch cal <rot> <sx> <sy> <ox> <oy>\r\n");
        }
    } else if (!strncmp(cmd, "touch span ", 11)) {
        int32_t v[2] = {18000, 28800};
        if (yudi_touch_set_span && parseIntList(cmd + 11, v, 2) == 2) {
            yudi_touch_set_span((uint32_t)v[0], (uint32_t)v[1]);
            if (yudi_touch_get_info) { (void)yudi_touch_get_info(buf, sizeof(buf)); conPrint(buf); }
        } else {
            conPrint("usage: touch span <spanX> <spanY>\r\n");
        }
    } else if (!strcmp(cmd, "touch reset")) {
        if (yudi_touch_reset_extent) yudi_touch_reset_extent();
        conPrint("touch extent reset\r\n");
    } else if (!strcmp(cmd, "kbd")) {
        if (&native_keyboard_stats) {
            snprintf(buf, sizeof(buf),
                     "kbd st=%d det=%d eng=0x%x rom=0x%x irq=%d fr=%d rep=0x%x att=0x%x hall=0x%x en=%d i2c_err=%d se_irq=%d last_err=0x%x cmd=%d auth=0x%x palms=%d\r\n",
                     native_keyboard_stats[0], native_keyboard_stats[1], native_keyboard_stats[2], native_keyboard_stats[3],
                     native_keyboard_stats[5], native_keyboard_stats[6], native_keyboard_stats[7], native_keyboard_stats[8],
                     native_keyboard_stats[9], native_keyboard_stats[10], native_keyboard_stats[11], native_keyboard_stats[12],
                     native_keyboard_stats[13], native_keyboard_stats[14], native_keyboard_stats[15], native_keyboard_stats[16]);
            conPrint(buf);
        }
        if (&native_keyboard_hid_stats && &native_keyboard_touch_range) {
            snprintf(buf, sizeof(buf),
                     "kbd_hid start=%d in=%d fail=%d out=%d feat=%d err=0x%x tp_range=[%d..%d, %d..%d]\r\n",
                     native_keyboard_hid_stats[0], native_keyboard_hid_stats[1], native_keyboard_hid_stats[2],
                     native_keyboard_hid_stats[3], native_keyboard_hid_stats[4], native_keyboard_hid_stats[5],
                     native_keyboard_touch_range[0], native_keyboard_touch_range[1],
                     native_keyboard_touch_range[2], native_keyboard_touch_range[3]);
            conPrint(buf);
        }
        if (&native_keyboard_last_frame) {
            snprintf(buf, sizeof(buf),
                     "kbd_frame=%02x %02x %02x %02x %02x %02x %02x %02x %02x %02x %02x %02x %02x %02x %02x %02x\r\n",
                     native_keyboard_last_frame[0], native_keyboard_last_frame[1], native_keyboard_last_frame[2], native_keyboard_last_frame[3],
                     native_keyboard_last_frame[4], native_keyboard_last_frame[5], native_keyboard_last_frame[6], native_keyboard_last_frame[7],
                     native_keyboard_last_frame[8], native_keyboard_last_frame[9], native_keyboard_last_frame[10], native_keyboard_last_frame[11],
                     native_keyboard_last_frame[12], native_keyboard_last_frame[13], native_keyboard_last_frame[14], native_keyboard_last_frame[15]);
            conPrint(buf);
        }
        if (&native_keyboard_diag) {
            snprintf(buf, sizeof(buf),
                     "kbd_diag ios=(%x,%x) se=%x pins=%x gi2c=%x rcg=(%x,%x) cbcr=%x irq0=%x err0=%x romId=%x rails=%u\r\n",
                     native_keyboard_diag[0], native_keyboard_diag[1], native_keyboard_diag[2], native_keyboard_diag[3],
                     native_keyboard_diag[4], native_keyboard_diag[5], native_keyboard_diag[6], native_keyboard_diag[7],
                     native_keyboard_diag[8], native_keyboard_diag[9], native_keyboard_diag[10], native_keyboard_diag[11]);
            conPrint(buf);
        }
        if (&native_keyboard_mt_diag) {
            snprintf(buf, sizeof(buf),
                     "kbd_mt rep=%u sent=%u wide=%u single_w=%u max_f=%u len=%u down=%u rst=%u\r\n",
                     native_keyboard_mt_diag[0], native_keyboard_mt_diag[1], native_keyboard_mt_diag[2],
                     native_keyboard_mt_diag[7], native_keyboard_mt_diag[3], native_keyboard_mt_diag[4],
                     native_keyboard_mt_diag[5], native_keyboard_mt_diag[6]);
            conPrint(buf);
        }
        if (&native_keyboard_tp_multi && native_keyboard_tp_multi[0]) {
            int pos = snprintf(buf, sizeof(buf), "kbd_tp_multi len=%u:", native_keyboard_tp_multi[0]);
            for (unsigned i = 1u; i < 36u && pos < (int)sizeof(buf) - 5; ++i) {
                pos += snprintf(buf + pos, sizeof(buf) - (size_t)pos, " %02x", native_keyboard_tp_multi[i]);
            }
            snprintf(buf + pos, sizeof(buf) - (size_t)pos, "\r\n");
            conPrint(buf);
        }
    } else if (!strcmp(cmd, "dpu")) {
        if (&native_dpu_stats) {
            const uint32_t fr = native_dpu_stats[6] - native_dpu_stats[5];
            const uint32_t us = native_dpu_stats[18], per = native_dpu_stats[19];
            snprintf(buf, sizeof(buf),
                     "dpu st=%u ver=0x%x intf1_en=%u fr=%u/%uus per=%uus (%uHz) vsync=%u\r\n",
                     native_dpu_stats[0], native_dpu_stats[1], native_dpu_stats[2],
                     fr, us, per, per ? (1000000u / per) : 0u, native_dpu_stats[8]);
            conPrint(buf);
        }
        if (&native_dpu_pipes) {
            snprintf(buf, sizeof(buf),
                     "pipes vig0=(%x@%x str=%x fmt=%x) vig1=(%x@%x str=%x fmt=%x) fb=%x ctl0=(lm=%x fl=%x intf=%x)\r\n",
                     native_dpu_pipes[0], native_dpu_pipes[1], native_dpu_pipes[2], native_dpu_pipes[3],
                     native_dpu_pipes[4], native_dpu_pipes[5], native_dpu_pipes[6], native_dpu_pipes[7],
                     native_dpu_pipes[40], native_dpu_pipes[42], native_dpu_pipes[43], native_dpu_pipes[44]);
            conPrint(buf);
        }
        if (&native_legacy_formats && &native_legacy_swapstat) {
            snprintf(buf, sizeof(buf),
                     "disp fmt=[%u,%u,%u,%u,%u,%u] swap=[sub=%u cp=%u fl=%u lat=%u]\r\n",
                     native_legacy_formats[0], native_legacy_formats[1], native_legacy_formats[2],
                     native_legacy_formats[3], native_legacy_formats[4], native_legacy_formats[5],
                     native_legacy_swapstat[0], native_legacy_swapstat[7],
                     native_legacy_swapstat[9], native_legacy_swapstat[10]);
            conPrint(buf);
        }
        if (&native_ufs_dpu_state && &native_ufs_dpu_smmu && &native_ufs_dpu_check) {
            snprintf(buf, sizeof(buf),
                     "dpu_smmu st=0x%x hdr=0x%x f0=(%x,%x,%x,%x,%x) chk=(%x,%x,%x,%x,%x)\r\n",
                     native_ufs_dpu_state, native_ufs_dpu_smmu[0],
                     native_ufs_dpu_smmu[4], native_ufs_dpu_smmu[5], native_ufs_dpu_smmu[6],
                     native_ufs_dpu_smmu[7], native_ufs_dpu_smmu[9],
                     native_ufs_dpu_check[0], native_ufs_dpu_check[1], native_ufs_dpu_check[2],
                     native_ufs_dpu_check[3], native_ufs_dpu_check[4]);
            conPrint(buf);
        }
        if (&native_legacy_direct) {
            snprintf(buf, sizeof(buf),
                     "direct fl=%u map=%u mfail=%u fb=%u slow=%u wait=%u\r\n",
                     native_legacy_direct[0], native_legacy_direct[1], native_legacy_direct[2],
                     native_legacy_direct[7], native_legacy_direct[3], native_legacy_direct[9]);
            conPrint(buf);
        }
        if (&yudi_dpu_vblank_stats && &yudi_dpu_vblank_irqs) {
            snprintf(buf, sizeof(buf),
                     "vblank en=%u arm=%u irq=%llu fault=%u spur=%u susp=%u hw=0x%x mdp_en=0x%x mdp_st=0x%x\r\n",
                     yudi_dpu_vblank_stats[0], yudi_dpu_vblank_stats[1],
                     (unsigned long long)yudi_dpu_vblank_irqs,
                     yudi_dpu_vblank_stats[2], yudi_dpu_vblank_stats[3], yudi_dpu_vblank_stats[5],
                     yudi_dpu_vblank_stats[6], yudi_dpu_vblank_stats[7], yudi_dpu_vblank_stats[8]);
            conPrint(buf);
        }
    } else if (!strcmp(cmd, "buttons")) {
        if (&native_buttons_stats) {
            snprintf(buf, sizeof(buf),
                     "buttons st=%d irq=%d rep=%d mask=0x%x pon=%d gpio=%d oth=%d pdc=0x%x err=%d spur=%d\r\n",
                     native_buttons_stats[0], native_buttons_stats[1], native_buttons_stats[2],
                     native_buttons_stats[3], native_buttons_stats[4], native_buttons_stats[5],
                     native_buttons_stats[6], native_buttons_stats[7], native_buttons_stats[8],
                     native_buttons_stats[9]);
            conPrint(buf);
        } else {
            conPrint("buttons: unavailable\r\n");
        }
    } else if (!strcmp(cmd, "panel")) {
        if (yudi_panel_esd_info) {
            char pbuf[256] = {};
            (void)yudi_panel_esd_info(pbuf, sizeof(pbuf));
            conPrint(pbuf);
        } else {
            conPrint("panel: unavailable\r\n");
        }
    } else if (!strcmp(cmd, "panel probe")) {
        if (yudi_panel_esd_probe) {
            const int rc = yudi_panel_esd_probe();
            snprintf(buf, sizeof(buf), "panel_probe rc=%d\r\n", rc);
            conPrint(buf);
            if (yudi_panel_esd_info) {
                char pbuf[256] = {};
                (void)yudi_panel_esd_info(pbuf, sizeof(pbuf));
                conPrint(pbuf);
            }
        } else {
            conPrint("panel: unavailable\r\n");
        }
    } else if (!strcmp(cmd, "panel recover")) {
        if (yudi_panel_esd_recover) {
            const int rc = yudi_panel_esd_recover();
            snprintf(buf, sizeof(buf), "panel_recover rc=%d\r\n", rc);
            conPrint(buf);
            if (yudi_panel_esd_info) {
                char pbuf[256] = {};
                (void)yudi_panel_esd_info(pbuf, sizeof(pbuf));
                conPrint(pbuf);
            }
        } else {
            conPrint("panel: unavailable\r\n");
        }
    } else if (!strcmp(cmd, "backlight")) {
        static char blbuf[1024];
        if (yudi_backlight_info) {
            blbuf[0] = 0;
            (void)yudi_backlight_info(blbuf, sizeof(blbuf));
            conPrint(blbuf);
        } else {
            conPrint("backlight: unavailable\r\n");
        }
    } else if (!strcmp(cmd, "backlight kick")) {
        if (yudi_backlight_set) {
            const int rc = yudi_backlight_set(0xffffffffu, 1);
            snprintf(buf, sizeof(buf), "backlight kick rc=%d\r\n", rc);
            conPrint(buf);
            if (yudi_backlight_info) {
                static char blbuf[1024];
                blbuf[0] = 0;
                (void)yudi_backlight_info(blbuf, sizeof(blbuf));
                conPrint(blbuf);
            }
        } else {
            conPrint("backlight: unavailable\r\n");
        }
    } else if (!strncmp(cmd, "backlight ", 10)) {
        int32_t lv = 0;
        if (yudi_backlight_set && parseIntList(cmd + 10, &lv, 1) == 1 && lv >= 0 && lv <= 2047) {
            const int rc = yudi_backlight_set(static_cast<uint32_t>(lv), 0);
            snprintf(buf, sizeof(buf), "backlight set=%d rc=%d\r\n", lv, rc);
            conPrint(buf);
        } else {
            conPrint("usage: backlight [kick|<0..2047>]\r\n");
        }
    } else if (!strncmp(cmd, "adsp step ", 10)) {
        int32_t st = 0;
        if (yudi_adsp_step && parseIntList(cmd + 10, &st, 1) == 1 && st >= 1 && st <= 6) {
            char obuf[256] = {};
            const int rc = yudi_adsp_step(static_cast<uint32_t>(st), obuf, sizeof(obuf));
            snprintf(buf, sizeof(buf), "adsp_step rc=%d %s\r\n", rc, obuf);
            conPrint(buf);
        } else {
            conPrint("usage: adsp step <1..6>\r\n");
        }
    } else if (!strncmp(cmd, "adsp phase ", 11)) {
        int32_t ph = 0;
        if (yudi_adsp_phase && parseIntList(cmd + 11, &ph, 1) == 1 && ph >= 1 && ph <= 14) {
            char obuf[256] = {};
            const int rc = yudi_adsp_phase(static_cast<uint32_t>(ph), obuf, sizeof(obuf));
            snprintf(buf, sizeof(buf), "adsp_phase rc=%d %s\r\n", rc, obuf);
            conPrint(buf);
        } else {
            conPrint("usage: adsp phase <1..14>\r\n");
        }
    } else if (!strcmp(cmd, "cdsp")) {
        if (&native_cdsp_stats && &native_cdsp_frpc) {
            snprintf(buf, sizeof(buf),
                     "cdsp st=%d err=%d db=%d slv=0x%x fw=%dKB rdy=%dms gl=(%d/%d) cb=(%d/%d) rpc=%d us=%d ten=%d pg=%d hdl=0x%x svc=%d\r\n"
                     "frpc st=%d rv=%d flis=%d vfs=(%d/%d/%d) tx=%d rx=%d txt=%s\r\n",
                     native_cdsp_stats[0], native_cdsp_stats[1], native_cdsp_stats[2],
                     (unsigned)native_cdsp_stats[3], native_cdsp_stats[4], native_cdsp_stats[5],
                     native_cdsp_stats[6], native_cdsp_stats[7], native_cdsp_stats[8],
                     native_cdsp_stats[9], native_cdsp_stats[10], native_cdsp_stats[11],
                     native_cdsp_stats[12], native_cdsp_stats[13], (unsigned)native_cdsp_stats[14],
                     native_cdsp_stats[15],
                     native_cdsp_frpc[0], native_cdsp_frpc[1], native_cdsp_frpc[2],
                     native_cdsp_frpc[3], native_cdsp_frpc[4], native_cdsp_frpc[5],
                     native_cdsp_frpc[6], native_cdsp_frpc[7],
                     &native_cdsp_text ? native_cdsp_text : "");
            conPrint(buf);
        } else {
            conPrint("cdsp: unavailable\r\n");
        }
    } else if (!strcmp(cmd, "cdsp check")) {
        if (yudi_modem_probe) {
            static char mbuf[512];
            mbuf[0] = 0;
            const int rc = yudi_modem_probe(mbuf, sizeof(mbuf));
            snprintf(buf, sizeof(buf), "cdsp_check rc=%d ", rc);
            conPrint(buf);
            conPrint(mbuf);
            conPrint("\r\n");
        } else {
            conPrint("cdsp check: unavailable\r\n");
        }
    } else if (!strcmp(cmd, "cdsp start")) {
        if (yudi_cdsp_launch) {
            const int rc = yudi_cdsp_launch();
            snprintf(buf, sizeof(buf), "cdsp_start rc=%d st=%d\r\n",
                     rc, &native_cdsp_stats ? native_cdsp_stats[0] : -99);
            conPrint(buf);
        } else {
            conPrint("cdsp start: unavailable\r\n");
        }
    } else if (!strcmp(cmd, "cdsp ping")) {
        if (yudi_cdsp_ping) {
            uint32_t us = 0, hdl = 0;
            int32_t rv = 0;
            const int rc = yudi_cdsp_ping(&us, &hdl, &rv);
            snprintf(buf, sizeof(buf), "cdsp_ping rc=%d us=%u handle=0x%x rv=%d\r\n",
                     rc, us, hdl, rv);
            conPrint(buf);
        } else {
            conPrint("cdsp ping: unavailable\r\n");
        }
    } else if (!strcmp(cmd, "cam")) {
        if (&native_camera_stats) {
            snprintf(buf, sizeof(buf),
                     "cam st=%d rpmh=0x%x front=%d(id=0x%x err=0x%x fr=%d isr=%d) "
                     "rear=%d(id=0x%x err=0x%x fr=%d isr=%d) depth=%d(id=0x%x) smmu=%d cci0=0x%x\r\n",
                     native_camera_stats[0], (unsigned)native_camera_stats[1],
                     native_camera_stats[5], (unsigned)native_camera_stats[6], (unsigned)native_camera_stats[7],
                     native_camera_stats[11], native_camera_stats[13],
                     native_camera_stats[2], (unsigned)native_camera_stats[3], (unsigned)native_camera_stats[4],
                     native_camera_stats[10], native_camera_stats[12],
                     native_camera_stats[8], (unsigned)native_camera_stats[9],
                     native_camera_stats[14], (unsigned)native_camera_stats[15]);
            conPrint(buf);
        } else {
            conPrint("cam: unavailable\r\n");
        }
        if (sheng_uvc_report) {
            char ubuf[320] = {};
            (void)sheng_uvc_report(ubuf, sizeof(ubuf));
            conPrint(ubuf);
        }
    } else if (!strcmp(cmd, "cam probe")) {
        if (qcom_camera_probe) {
            const int rc = qcom_camera_probe();
            if (rc == 0 && sheng_uvc_start) sheng_uvc_start();
            snprintf(buf, sizeof(buf), "cam_probe rc=%d st=%d\r\n",
                     rc, &native_camera_stats ? native_camera_stats[0] : -99);
            conPrint(buf);
        } else {
            conPrint("cam probe: unavailable\r\n");
        }
    } else if (!strcmp(cmd, "cam start") || !strncmp(cmd, "cam start ", 10)) {
        int32_t idx = 1;
        if (!strncmp(cmd, "cam start ", 10)) (void)parseIntList(cmd + 10, &idx, 1);
        if (qcom_camera_start && (idx == 0 || idx == 1)) {
            const int rc = qcom_camera_start(static_cast<uint32_t>(idx));
            snprintf(buf, sizeof(buf), "cam_start(%d) rc=%d\r\n", idx, rc);
            conPrint(buf);
        } else {
            conPrint("usage: cam start [0|1]\r\n");
        }
    } else if (!strcmp(cmd, "cam stop") || !strncmp(cmd, "cam stop ", 9)) {
        int32_t idx = 1;
        if (!strncmp(cmd, "cam stop ", 9)) (void)parseIntList(cmd + 9, &idx, 1);
        if (qcom_camera_stop && (idx == 0 || idx == 1)) {
            qcom_camera_stop(static_cast<uint32_t>(idx));
            if (qcom_camera_idle) qcom_camera_idle();
            snprintf(buf, sizeof(buf), "cam_stop(%d) ok\r\n", idx);
            conPrint(buf);
        } else {
            conPrint("usage: cam stop [0|1]\r\n");
        }
    } else if (!strcmp(cmd, "modem check")) {
        if (yudi_modem_probe) {
            static char mbuf[512];
            mbuf[0] = 0;
            const int rc = yudi_modem_probe(mbuf, sizeof(mbuf));
            snprintf(buf, sizeof(buf), "modem_check rc=%d ", rc);
            conPrint(buf);
            conPrint(mbuf);
            conPrint("\r\n");
        } else {
            conPrint("modem check: unavailable\r\n");
        }
    } else if (!strcmp(cmd, "audio probe")) {
        if (yudi_hw_probe) {
            static char hbuf[512];
            hbuf[0] = 0;
            const int rc = yudi_hw_probe(1u, hbuf, sizeof(hbuf));
            snprintf(buf, sizeof(buf), "audio_probe rc=%d ", rc);
            conPrint(buf);
            conPrint(hbuf);
            conPrint("\r\n");
        } else {
            conPrint("audio probe: unavailable\r\n");
        }
    } else if (!strcmp(cmd, "wifi status")) {
        if (yudi_hw_probe) {
            static char hbuf[512];
            hbuf[0] = 0;
            const int rc = yudi_hw_probe(2u, hbuf, sizeof(hbuf));
            snprintf(buf, sizeof(buf), "wifi_status rc=%d ", rc);
            conPrint(buf);
            conPrint(hbuf);
            conPrint("\r\n");
        } else {
            conPrint("wifi status: unavailable\r\n");
        }
    } else if (!strcmp(cmd, "wifi link")) {
        if (yudi_hw_probe) {
            static char hbuf[512];
            hbuf[0] = 0;
            const int rc = yudi_hw_probe(3u, hbuf, sizeof(hbuf));
            snprintf(buf, sizeof(buf), "wifi_link rc=%d ", rc);
            conPrint(buf);
            conPrint(hbuf);
            conPrint("\r\n");
        } else {
            conPrint("wifi link: unavailable\r\n");
        }
    } else if (!strncmp(cmd, "wifi step ", 10)) {
        int32_t st = 0;
        if (yudi_hw_probe && parseIntList(cmd + 10, &st, 1) == 1 && st >= 1 && st <= 4) {
            static char hbuf[512];
            hbuf[0] = 0;
            const int rc = yudi_hw_probe(10u + static_cast<uint32_t>(st), hbuf, sizeof(hbuf));
            snprintf(buf, sizeof(buf), "wifi_step%d rc=%d ", st, rc);
            conPrint(buf);
            conPrint(hbuf);
            conPrint("\r\n");
        } else {
            conPrint("usage: wifi step <1..4>\r\n");
        }
    } else if (!strncmp(cmd, "wifi rail ", 10)) {
        int32_t ri = -1;
        if (yudi_hw_probe && parseIntList(cmd + 10, &ri, 1) == 1 && ri >= 0 && ri <= 12) {
            static char hbuf[512];
            hbuf[0] = 0;
            const int rc = yudi_hw_probe(20u + static_cast<uint32_t>(ri), hbuf, sizeof(hbuf));
            snprintf(buf, sizeof(buf), "wifi_rail%d rc=%d ", ri, rc);
            conPrint(buf);
            conPrint(hbuf);
            conPrint("\r\n");
        } else {
            conPrint("usage: wifi rail <0..12>\r\n");
        }
    } else if (!strncmp(cmd, "wifi start", 10)) {
        int32_t smmuOk = 0;
        if (cmd[10] == ' ') (void)parseIntList(cmd + 11, &smmuOk, 1);
        if (yudi_wifi_launch) {
            const int rc = yudi_wifi_launch(smmuOk ? 1u : 0u);
            snprintf(buf, sizeof(buf), "wifi_launch smmu=%d rc=%d\r\n", smmuOk ? 1 : 0, rc);
            conPrint(buf);
        } else {
            conPrint("wifi start: unavailable\r\n");
        }
    } else if (!strcmp(cmd, "wifi info")) {
        if (yudi_wifi_status_text) {
            static char wbuf[384];
            wbuf[0] = 0;
            const int rc = yudi_wifi_status_text(wbuf, sizeof(wbuf));
            snprintf(buf, sizeof(buf), "wifi_info rc=%d ", rc);
            conPrint(buf);
            conPrint(wbuf);
            conPrint("\r\n");
        } else {
            conPrint("wifi info: unavailable\r\n");
        }
    } else if (!strncmp(cmd, "audio start", 11)) {
        int32_t args[3] = {1, 0, 2};
        const int n = (cmd[11] == ' ') ? parseIntList(cmd + 12, args, 3) : 0;
        if (yudi_audio_launch && args[0] >= 1 && args[0] <= 15) {
            const unsigned smmuOk = (n >= 2 && args[1] != 0) ? 1u : 0u;
            const unsigned sdLine = (n >= 3 && (args[2] == 1 || args[2] == 2)) ? static_cast<unsigned>(args[2]) : 2u;
            const int rc = yudi_audio_launch(static_cast<unsigned>(args[0]), smmuOk, sdLine);
            snprintf(buf, sizeof(buf), "audio_launch mode=%d smmu=%u sd=%u rc=%d\r\n", args[0], smmuOk, sdLine, rc);
            conPrint(buf);
        } else {
            conPrint("usage: audio start <mode 1..15> [smmu 0|1] [sd 1|2]\r\n");
        }
    } else if (!strcmp(cmd, "audio status")) {
        if (yudi_audio_status_text) {
            static char abuf[384];
            abuf[0] = 0;
            const int rc = yudi_audio_status_text(abuf, sizeof(abuf));
            snprintf(buf, sizeof(buf), "audio_status rc=%d ", rc);
            conPrint(buf);
            conPrint(abuf);
            conPrint("\r\n");
        } else {
            conPrint("audio status: unavailable\r\n");
        }
    } else if (!strncmp(cmd, "audio step ", 11)) {
        int32_t st = 0;
        if (yudi_audio_step && parseIntList(cmd + 11, &st, 1) == 1 && st >= 1 && st <= 11) {
            static char abuf[256];
            abuf[0] = 0;
            const int rc = yudi_audio_step(static_cast<uint32_t>(st), abuf, sizeof(abuf));
            snprintf(buf, sizeof(buf), "audio_step%d rc=%d %s\r\n", st, rc, abuf);
            conPrint(buf);
        } else {
            conPrint("usage: audio step <1..6|11>\r\n");
        }
    } else if (!strncmp(cmd, "batt start", 10)) {
        int32_t prof = 0;
        if (cmd[10] == ' ') (void)parseIntList(cmd + 11, &prof, 1);
        if (yudi_battery_launch) {
            const int rc = yudi_battery_launch(prof ? 1u : 0u);
            snprintf(buf, sizeof(buf), "batt_launch prof=%d rc=%d\r\n", prof ? 1 : 0, rc);
            conPrint(buf);
        } else {
            conPrint("batt start: unavailable\r\n");
        }
    } else if (!strncmp(cmd, "adsp start ", 11)) {
        int32_t md = 0;
        if (yudi_adsp_launch && parseIntList(cmd + 11, &md, 1) == 1 && (md == 1 || md == 2)) {
            const int rc = yudi_adsp_launch(static_cast<uint32_t>(md));
            snprintf(buf, sizeof(buf), "adsp_launch mode=%d rc=%d\r\n", md, rc);
            conPrint(buf);
        } else {
            conPrint("usage: adsp start <1|2>\r\n");
        }
    } else if (!strcmp(cmd, "adsp")) {
        if (&native_adsp_stats) {
            snprintf(buf, sizeof(buf),
                     "adsp st=%d err=%d ipcc=%d slave=0x%x items=0x%x qmp=0x%x rsc=0x%x fw_kb=%d ready_ms=%d glink=(rx=%d tx=%d ch=0x%x unk=%d) scm=(%d,%d) votes=0x%x text=\"%s\"\r\n",
                     native_adsp_stats[0], native_adsp_stats[1], native_adsp_stats[2],
                     native_adsp_stats[3], native_adsp_stats[4], native_adsp_stats[5],
                     native_adsp_stats[6], native_adsp_stats[7], native_adsp_stats[8],
                     native_adsp_stats[9], native_adsp_stats[10], native_adsp_stats[11],
                     native_adsp_stats[12], native_adsp_stats[13], native_adsp_stats[14],
                     native_adsp_stats[15], (&native_adsp_text ? native_adsp_text : ""));
            conPrint(buf);
        } else {
            conPrint("adsp: unavailable\r\n");
        }
    } else if (!strcmp(cmd, "batt")) {
        if (&native_battery_stats) {
            snprintf(buf, sizeof(buf),
                     "batt st=%d pct=%d%% mv=%d ma=%d temp=%d flags=0x%x ref=%d ans=%d to_err=0x%x notif=%d usb=%d full=%d design=%d cyc=%d drop=0x%x send_ref=%d\r\n",
                     native_battery_stats[0], native_battery_stats[1], native_battery_stats[2],
                     native_battery_stats[3], native_battery_stats[4], native_battery_stats[5],
                     native_battery_stats[6], native_battery_stats[7], native_battery_stats[8],
                     native_battery_stats[9], native_battery_stats[10], native_battery_stats[11],
                     native_battery_stats[12], native_battery_stats[13], native_battery_stats[14],
                     native_battery_stats[15]);
            conPrint(buf);
            if (&native_battery_raw) {
                snprintf(buf, sizeof(buf),
                         "batt_raw cap=%d g1=%d/%d g2=%d/%d temp=%d curr_ua=%d valid=0x%x skip=%d\r\n",
                         native_battery_raw[0], native_battery_raw[1], native_battery_raw[2],
                         native_battery_raw[3], native_battery_raw[4], native_battery_raw[5],
                         native_battery_raw[6], native_battery_raw[7], native_battery_raw[8]);
                conPrint(buf);
            }
            if (&native_charger_stats) {
                snprintf(buf, sizeof(buf),
                         "chg online=%d usb_t=%d adp=%d/%d ilim=%d/%d usb=%dmV/%dmA bst=%d ct=%d th=%d ichg=%d w=%d auth=0x%x\r\n",
                         native_charger_stats[0], native_charger_stats[1], native_charger_stats[2],
                         native_charger_stats[3], native_charger_stats[4], native_charger_stats[5],
                         native_charger_stats[6], native_charger_stats[7], native_charger_stats[8],
                         native_charger_stats[9], native_charger_stats[10], native_charger_stats[11],
                         native_charger_stats[12], native_charger_stats[13]);
                conPrint(buf);
            }
        } else {
            conPrint("batt: unavailable\r\n");
        }
    } else if (!strncmp(cmd, "bt start", 8)) {
        int32_t lvl = 2;
        if (cmd[8] == ' ') (void)parseIntList(cmd + 9, &lvl, 1);
        if (yudi_bt_launch) {
            const int rc = yudi_bt_launch(lvl > 0 ? static_cast<unsigned>(lvl) : 0u);
            snprintf(buf, sizeof(buf), "bt_launch log=%d rc=%d\r\n", lvl, rc);
            conPrint(buf);
        } else {
            conPrint("bt start: unavailable\r\n");
        }
    } else if (!strcmp(cmd, "bt")) {
        if (&native_bluetooth_stats) {
            snprintf(buf, sizeof(buf),
                     "bt st=%llu err=%lld step=%llu baud=%llu tx=%llu rx=%llu irq=%llu to=%llu pwr=0x%llx own=0x%llx prod=0x%llx soc=0x%llx ver=0x%llx smmu=(%llu,%llu) qup=0x%llx proto=0x%llx\r\n",
                     (unsigned long long)native_bluetooth_stats[0], (long long)(int64_t)native_bluetooth_stats[1],
                     (unsigned long long)native_bluetooth_stats[14], (unsigned long long)native_bluetooth_stats[2],
                     (unsigned long long)native_bluetooth_stats[3], (unsigned long long)native_bluetooth_stats[4],
                     (unsigned long long)native_bluetooth_stats[5], (unsigned long long)native_bluetooth_stats[6],
                     (unsigned long long)native_bluetooth_stats[20], (unsigned long long)native_bluetooth_stats[21],
                     (unsigned long long)native_bluetooth_stats[17], (unsigned long long)native_bluetooth_stats[18],
                     (unsigned long long)native_bluetooth_stats[19], (unsigned long long)native_bluetooth_stats[8],
                     (unsigned long long)native_bluetooth_stats[9], (unsigned long long)native_bluetooth_stats[12],
                     (unsigned long long)native_bluetooth_stats[11]);
            conPrint(buf);
        } else {
            conPrint("bt: unavailable\r\n");
        }
    } else if (!strcmp(cmd, "sleep")) {
        if (&sheng_sleep_stats) {
            snprintf(buf, sizeof(buf),
                     "sleep st=%d sleeps=%d lid_w=%d pwr_w=%d closed=%d rc=%d will=%d woke=%d\r\n",
                     sheng_sleep_stats[0], sheng_sleep_stats[1], sheng_sleep_stats[2],
                     sheng_sleep_stats[3], sheng_sleep_stats[4], sheng_sleep_stats[5],
                     sheng_sleep_stats[6], sheng_sleep_stats[7]);
            conPrint(buf);
        } else {
            conPrint("sleep: unavailable\r\n");
        }
    } else if (!strcmp(cmd, "slpi start")) {
        if (yudi_slpi_launch) {
            const int rc = yudi_slpi_launch();
            snprintf(buf, sizeof(buf), "slpi_launch rc=%d\r\n", rc);
            conPrint(buf);
        } else {
            conPrint("slpi start: unavailable\r\n");
        }
    } else if (!strcmp(cmd, "slpi")) {
        if (&native_slpi_stats && &native_slpi_accel) {
            snprintf(buf, sizeof(buf),
                     "slpi st=%d err=%d ipcc=%d slave=0x%x fw_kb=%d ms=%d glink=(%d,%d) qrtr=(%d,%d) svcs=%d s400=(%d,%d) ind=%d\r\n",
                     native_slpi_stats[0], native_slpi_stats[1], native_slpi_stats[2], native_slpi_stats[3],
                     native_slpi_stats[4], native_slpi_stats[5], native_slpi_stats[6], native_slpi_stats[7],
                     native_slpi_stats[8], native_slpi_stats[9], native_slpi_stats[12],
                     native_slpi_stats[13], native_slpi_stats[14], native_slpi_stats[15]);
            conPrint(buf);
            snprintf(buf, sizeof(buf),
                     "slpi_sns als=(mlux=%d n=%d suid=%d) accel=(%d,%d,%d rot=%d n=%d suid=%d) qerr=0x%x txt=\"%s\"\r\n",
                     native_slpi_stats[10], native_slpi_stats[11], native_slpi_accel[5],
                     native_slpi_accel[0], native_slpi_accel[1], native_slpi_accel[2],
                     native_slpi_accel[3], native_slpi_accel[4], native_slpi_accel[6],
                     native_slpi_accel[7], (&native_slpi_text ? native_slpi_text : ""));
            conPrint(buf);
            if (&native_slpi_frpc) {
                snprintf(buf, sizeof(buf),
                         "slpi_frpc st=%d rv=0x%x bank=%d calls=%d hits=%d misses=%d wr=%d tx=%d\r\n",
                         native_slpi_frpc[0], native_slpi_frpc[1], native_slpi_frpc[2],
                         native_slpi_frpc[3], native_slpi_frpc[4], native_slpi_frpc[5],
                         native_slpi_frpc[6], native_slpi_frpc[7]);
                conPrint(buf);
            }
            if (&native_slpi_svcs && native_slpi_stats[12] > 0) {
                const int cnt = native_slpi_stats[12] < 16 ? native_slpi_stats[12] : 16;
                int pos = snprintf(buf, sizeof(buf), "slpi_svcs:");
                for (int i = 0; i < cnt && pos < (int)sizeof(buf) - 12; ++i) {
                    pos += snprintf(buf + pos, sizeof(buf) - (size_t)pos, " %u", native_slpi_svcs[i]);
                }
                snprintf(buf + pos, sizeof(buf) - (size_t)pos, "\r\n");
                conPrint(buf);
            }
        } else {
            conPrint("slpi: unavailable\r\n");
        }
    } else if (!strcmp(cmd, "slpi check")) {
        if (yudi_modem_read_file) {
            static const char *const kPaths[] = {
                "image/slpi.mdt", "image/slpi.b00", "image/slpisplit.mdt",
                "image/btfw.tlv", "image/hpbtfw21.tlv", "image/hpnv21.bin",
            };
            for (unsigned i = 0; i < sizeof(kPaths) / sizeof(kPaths[0]); ++i) {
                uint8_t *d = nullptr;
                size_t sz = 0;
                const int rc = yudi_modem_read_file(kPaths[i], &d, &sz);
                snprintf(buf, sizeof(buf), "modem_file %s rc=%d sz=%zu\r\n", kPaths[i], rc, sz);
                conPrint(buf);
                if (d && sz) IOFreeData(d, sz);
            }
        } else {
            conPrint("slpi check: unavailable\r\n");
        }
    } else if (!strcmp(cmd, "dmesg")) {
        gMsgSynced = false;
    } else if (!strcmp(cmd, "reboot fastboot")) {
        conPrint("[YUDI-CDC] marking fastboot SDAM and calling clean reboot_kernel()...\r\n");
        char pbuf[160] = {}, mbuf[80] = {};
        if (boot_reset_probe) (void)boot_reset_probe(pbuf, sizeof(pbuf));
        if (boot_reset_mark_bootloader) (void)boot_reset_mark_bootloader(mbuf, sizeof(mbuf));
        if (reboot_kernel) (void)reboot_kernel(0, const_cast<char *>("fastboot"));
        else if (boot_reset_bootloader) (void)boot_reset_bootloader(mbuf, sizeof(mbuf));
    } else if (!strcmp(cmd, "reboot fastboot now")) {
        conPrint("[YUDI-CDC] immediate hardware reset to fastboot...\r\n");
        char pbuf[160] = {}, mbuf[80] = {};
        if (boot_reset_probe) (void)boot_reset_probe(pbuf, sizeof(pbuf));
        if (boot_reset_bootloader) (void)boot_reset_bootloader(mbuf, sizeof(mbuf));
    } else {
        conPrint("unknown command; try: help\r\n");
    }
}

static void handleConsoleInput(const uint8_t *data, unsigned size) {
    for (unsigned i = 0; i < size; ++i) {
        const uint8_t c = data[i];
        if (c == '\r' || c == '\n') {
            if (gCmdLen && !gCmdDiscard) {
                gCmdLine[gCmdLen] = 0;
                handleConsoleCmd(gCmdLine);
            }
            gCmdLen = 0;
            gCmdDiscard = false;
        } else if (c < 32u || c > 126u || gCmdLen >= sizeof(gCmdLine) - 1u) {
            gCmdDiscard = true;
        } else if (!gCmdDiscard) {
            gCmdLine[gCmdLen++] = static_cast<char>(c);
        }
    }
}

static void handleEpEvent(uint32_t ev) {
    const unsigned ep = (ev >> 1) & 31u;
    const unsigned kind = (ev >> 6) & 15u;
    const unsigned status = (ev >> 12) & 15u;

    if (ep >= 2u) {
        if (kind != 1u) return; // XFERCOMPLETE only
        if (ep == 2u && gConRxActive) {
            dmaFlushRange(kConRxTrb, 16u);
            const uint32_t trb2 = dmaU32(kConRxTrb)[2];
            const uint32_t trb3 = dmaU32(kConRxTrb)[3];
            const unsigned rem = trb2 & 0x00ffffffu;
            if (!(trb3 & kTrbHwo) && rem <= gPacket && !(status & 1u)) {
                const unsigned got = gPacket - rem;
                if (got) {
                    dmaFlushRange(kConRxBuf, got);
                    handleConsoleInput(dmaPtr(kConRxBuf), got);
                }
            }
            gConRxActive = false;
        } else if (ep == 3u && gConTxActive) {
            if (!(status & 1u) && gConTxBytes && (gConTxBytes % gPacket) == 0u) {
                gConTxBytes = 0u;
                gConZlp = true;
            } else {
                gConTxActive = false;
                gConZlp = false;
            }
        } else if (ep == 6u && gSshRxActive) {
            dmaFlushRange(kSshRxTrb, 16u);
            const uint32_t trb2 = dmaU32(kSshRxTrb)[2];
            const uint32_t trb3 = dmaU32(kSshRxTrb)[3];
            const unsigned rem = trb2 & 0x00ffffffu;
            if (!(trb3 & kTrbHwo) && rem <= 4096u && !(status & 1u)) {
                const unsigned got = 4096u - rem;
                if (got) {
                    dmaFlushRange(kSshRxBuf, got);
                    const uint8_t *src = dmaPtr(kSshRxBuf);
                    for (unsigned i = 0; i < got && gSshRxSize < sizeof(gSshRxRing); ++i) {
                        gSshRxRing[(gSshRxHead + gSshRxSize) % sizeof(gSshRxRing)] = src[i];
                        ++gSshRxSize;
                    }
                    gStatSshRx += got;
                }
            }
            gSshRxActive = false;
        } else if (ep == 7u && gSshTxActive) {
            if (!(status & 1u) && gSshTxBytes && (gSshTxBytes % gPacket) == 0u) {
                gSshTxBytes = 0u;
                gSshZlp = true;
            } else {
                gSshTxActive = false;
                gSshZlp = false;
            }
        }
        return;
    }

    // Control EP0/EP1
    if (kind == 3u && gEp0Stage == 2u && status == 2u) { statusStage(ep); return; }
    if (kind != 1u) return;
    if (gEp0Stage == 0u) { handleSetup(); return; }
    if (gEp0Stage == 1u) {
        if (gPendingCoding) {
            dmaFlushRange(kEp0Data, 7u);
            memcpy(gLineCoding[gPendingCodingPort], dmaPtr(kEp0Data), 7u);
            gPendingCoding = false;
        }
        gEp0Stage = 2u;
        return;
    }
    if (gEp0Stage == 3u) armSetup();
}

static bool pollEvents() {
    const uint32_t count = gCore.r(kGevntCount0) & 0xfffcu;
    if (!count) return false;
    if (count > 4096u) {
        IOLog("[YUDI-CDC] event ring overrun count=%u\n", count);
        gFailed = true;
        return false;
    }
    for (uint32_t done = 0; done < count; done += 4u) {
        dmaFlushRange(kEvtOff + gEvtOff, 4u);
        const uint32_t ev = *dmaU32(kEvtOff + gEvtOff);
        gEvtOff = (gEvtOff + 4u) & 4095u;
        ++gStatEvents;
        if (!(ev & 1u)) {
            handleEpEvent(ev);
        } else {
            switch ((ev >> 8) & 15u) {
                case 0u: disconnectAll(); break;
                case 1u:
                    gCore.w(kDcfg, gCore.r(kDcfg) & ~(0x7fu << 3));
                    resetEndpoints();
                    break;
                case 2u:
                    gPacket = ((gCore.r(kDsts) & 7u) == 0u) ? 512u : 64u;
                    break;
                default: break;
            }
        }
    }
    gCore.w(kGevntCount0, count);
    return true;
}

static void pumpMsgbuf() {
    struct yudi_msgbuf *m = msgbufp;
    if (!m || !m->msg_bufc || m->msg_size <= 0) return;
    const int size = m->msg_size;
    int x = m->msg_bufx;
    if (x < 0 || x >= size) x = 0;
    if (!gMsgSynced || gMsgBufPtr != m->msg_bufc || gMsgBufSize != size) {
        // Send last 8 KiB of boot log on attach
        const int win = size > 8192 ? 8192 : size;
        const int start = (x + size - win) % size;
        for (int i = 0; i < win; ++i) {
            const char c = m->msg_bufc[(start + i) % size];
            if (c) conEnqueue(&c, 1u);
        }
        gMsgBufPtr = m->msg_bufc;
        gMsgBufSize = size;
        gMsgBufPos = x;
        gMsgSynced = true;
    } else {
        int guard = 0;
        while (gMsgBufPos != x && guard++ < 4096) {
            const char c = m->msg_bufc[gMsgBufPos];
            gMsgBufPos = (gMsgBufPos + 1 == size) ? 0 : (gMsgBufPos + 1);
            if (c) conEnqueue(&c, 1u);
        }
    }
}

static bool pumpConsole() {
    if (!gConfigured || !gDtr[0]) return false;
    bool moved = false;
    if (!gConRxActive) {
        gConRxActive = startTransfer(2u, kConRxTrb, kConRxBuf, gPacket, kTrbCtlNormal);
    }
    if (gConZlp) {
        gConZlp = false;
        startTransfer(3u, kConTxTrb, kConTxBuf, 0u, kTrbCtlNormal);
        return true;
    }
    if (gConTxActive) return false;
    pumpMsgbuf();
    if (!gConOutSize) return false;
    unsigned len = gConOutSize > 2048u ? 2048u : gConOutSize;
    uint8_t *dst = dmaPtr(kConTxBuf);
    for (unsigned i = 0; i < len; ++i) {
        dst[i] = gConOutBuf[(gConOutHead + i) % sizeof(gConOutBuf)];
    }
    gConOutHead = (gConOutHead + len) % sizeof(gConOutBuf);
    gConOutSize -= len;
    gConTxBytes = len;
    gConTxActive = startTransfer(3u, kConTxTrb, kConTxBuf, len, kTrbCtlNormal);
    moved = gConTxActive;
    return moved;
}

static bool pumpSsh() {
    if (!gConfigured || !gDtr[1]) return false;
    bool moved = false;

    // 1. Establish loopback TCP connection to 127.0.0.1:gSshPort
    if (!gSshSock && !gSshPeerClosed) {
        const uint64_t now = nowMs();
        if (now >= gSshNextRetryMs) {
            int err = sock_socket(PF_INET, SOCK_STREAM, IPPROTO_TCP, nullptr, nullptr, &gSshSock);
            if (!err && gSshSock) {
                int one = 1;
                (void)sock_setsockopt(gSshSock, SOL_SOCKET, SO_NOSIGPIPE, &one, sizeof(one));
                (void)sock_setsockopt(gSshSock, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
                sockaddr_in addr = {};
                addr.sin_len = sizeof(addr);
                addr.sin_family = AF_INET;
                addr.sin_port = static_cast<uint16_t>((gSshPort >> 8) | (gSshPort << 8));
                addr.sin_addr.s_addr = 0x0100007fu; // 127.0.0.1
                err = sock_connect(gSshSock, reinterpret_cast<struct sockaddr *>(&addr), MSG_DONTWAIT);
                if (err == 0) {
                    gSshConnected = true;
                    gSshConnecting = false;
                    ++gStatSshConns;
                    moved = true;
                } else if (err == EINPROGRESS) {
                    gSshConnecting = true;
                    gSshConnected = false;
                } else {
                    sock_close(gSshSock);
                    gSshSock = nullptr;
                    ++gStatSshErrs;
                    gSshNextRetryMs = now + 300ULL;
                }
            } else {
                gSshSock = nullptr;
                ++gStatSshErrs;
                gSshNextRetryMs = now + 300ULL;
            }
        }
    } else if (gSshSock && gSshConnecting) {
        int soerr = 0;
        int sz = sizeof(soerr);
        int r = sock_getsockopt(gSshSock, SOL_SOCKET, SO_ERROR, &soerr, &sz);
        if (r) soerr = r;
        if (soerr) {
            sock_close(gSshSock);
            gSshSock = nullptr;
            gSshConnecting = false;
            ++gStatSshErrs;
            gSshNextRetryMs = nowMs() + 300ULL;
        } else {
            sockaddr_in peer = {};
            int pe = sock_getpeername(gSshSock, reinterpret_cast<struct sockaddr *>(&peer), sizeof(peer));
            if (pe == 0) {
                gSshConnecting = false;
                gSshConnected = true;
                ++gStatSshConns;
                moved = true;
            } else if (pe != ENOTCONN) {
                sock_close(gSshSock);
                gSshSock = nullptr;
                gSshConnecting = false;
                ++gStatSshErrs;
                gSshNextRetryMs = nowMs() + 300ULL;
            }
        }
    }

    // 2. Arm USB Bulk OUT (EP6) whenever rxRing has room for 4096 bytes
    if (!gSshRxActive && gSshConnected && (sizeof(gSshRxRing) - gSshRxSize) >= 4096u) {
        gSshRxActive = startTransfer(6u, kSshRxTrb, kSshRxBuf, 4096u, kTrbCtlNormal);
    }

    // 3. Flush rxRing -> loopback socket
    if (gSshSock && gSshConnected && gSshRxSize > 0u) {
        const unsigned contig = sizeof(gSshRxRing) - gSshRxHead;
        const unsigned chunk = gSshRxSize < contig ? gSshRxSize : contig;
        struct iovec iov = {};
        struct msghdr msg = {};
        size_t sent = 0;
        iov.iov_base = gSshRxRing + gSshRxHead;
        iov.iov_len = chunk;
        msg.msg_iov = &iov;
        msg.msg_iovlen = 1;
        const int err = sock_send(gSshSock, &msg, MSG_DONTWAIT, &sent);
        if (sent > 0u) {
            gSshRxHead = (gSshRxHead + static_cast<unsigned>(sent)) % sizeof(gSshRxRing);
            gSshRxSize -= static_cast<unsigned>(sent);
            moved = true;
        }
        if (err && err != EAGAIN && err != EWOULDBLOCK && err != EINPROGRESS) {
            ++gStatSshErrs;
            sshClose(true);
            return moved;
        }
    }

    // 4. Send pending ZLP on EP7 IN
    if (gSshZlp) {
        gSshZlp = false;
        startTransfer(7u, kSshTxTrb, kSshTxBuf, 0u, kTrbCtlNormal);
        return true;
    }

    // 5. Read loopback socket -> normal kernel buffer -> USB Bulk IN (EP7)
    if (gSshSock && gSshConnected && !gSshTxActive) {
        static uint8_t tmpBuf[4096];
        struct iovec iov = {};
        struct msghdr msg = {};
        size_t got = 0;
        iov.iov_base = tmpBuf;
        iov.iov_len = sizeof(tmpBuf);
        msg.msg_iov = &iov;
        msg.msg_iovlen = 1;
        const int err = sock_receive(gSshSock, &msg, MSG_DONTWAIT, &got);
        if (!err && got > 0u) {
            memcpy(dmaPtr(kSshTxBuf), tmpBuf, got);
            gSshTxBytes = static_cast<unsigned>(got);
            gStatSshTx += got;
            gSshTxActive = startTransfer(7u, kSshTxTrb, kSshTxBuf, gSshTxBytes, kTrbCtlNormal);
            moved = true;
        } else if (!err && got == 0u) {
            // Peer closed TCP cleanly
            sshClose(true);
        } else if (err && err != EAGAIN && err != EWOULDBLOCK && err != EINPROGRESS) {
            ++gStatSshErrs;
            sshClose(true);
        }
    }
    return moved;
}

static bool setupSmmu() {
    unsigned smmuMode = 1u; // 1 = Stage-1 Normal-NC (MAIR=0x44), 0 = VA64 bypass, 2 = Stage-1 WB-IS
    PE_parse_boot_argn("yudi-cdc-smmu", &smmuMode, sizeof(smmuMode));
    if (!gSmmu.open(kSmmuPa, 0xd0000u)) return false;

    bool locked = false;
    for (unsigned w = 0; w < 200u && !locked; ++w) {
        if (!sm8550_apps_smmu_lock || !sm8550_apps_smmu_unlock) { locked = true; break; }
        if (sm8550_apps_smmu_lock()) { locked = true; break; }
        IOSleep(1);
    }
    if (!locked) {
        IOLog("[YUDI-CDC] apps_smmu lock timeout\n");
        return false;
    }
    struct Unlocker { ~Unlocker() { if (sm8550_apps_smmu_unlock) sm8550_apps_smmu_unlock(); } } guard;

    const uint32_t idr0 = gSmmu.r(0x20u), idr1 = gSmmu.r(0x24u), idr2 = gSmmu.r(0x28u);
    unsigned groups = idr0 & 255u;
    if (groups > 120u) groups = 120u;
    const unsigned banks = idr1 & 255u;
    const unsigned pages = 1u << (((idr1 >> 28) & 7u) + 1u);
    if ((idr1 >> 31) || !groups || banks < 2u || banks > 128u || pages > 128u || (pages + banks) * 4096u > 0xd0000u) {
        return false;
    }

    uint64_t used[2] = {};
    unsigned slot = 0xffffffffu;
    for (unsigned i = 0; i < groups; ++i) {
        const uint32_t smr = gSmmu.r(0x800u + 4u * i);
        if (!(smr & 0x80000000u)) {
            if (slot == 0xffffffffu) slot = i;
            continue;
        }
        const uint32_t s2cr = gSmmu.r(0xc00u + 4u * i);
        if (((smr ^ kUsbSid) & 0xffffu & ~((smr >> 16) & 0x7fffu)) == 0u) {
            if (((smr >> 16) & 0x7fffu) != 0u) return false;
            slot = i;
        }
        if (((s2cr >> 16) & 3u) == 0u) used[(s2cr & 127u) / 64u] |= 1ULL << ((s2cr & 127u) % 64u);
    }
    if (slot == 0xffffffffu) return false;

    unsigned wantBank = 21u;
    PE_parse_boot_argn("yudi-cdc-bank", &wantBank, sizeof(wantBank));
    unsigned bank = 0xffffffffu;
    for (unsigned b = wantBank; b < banks && b < 28u; ++b) {
        if ((used[b / 64u] >> (b % 64u)) & 1ULL) continue;
        if (gSmmu.r((pages + b) * 4096u) & 1u) continue;
        bank = b;
        break;
    }
    if (bank == 0xffffffffu) return false;

    const uint32_t cbOff = (pages + bank) * 4096u;
    gSmmu.w(cbOff + 0x00u, 0u); // SCTLR = 0
    gSmmu.w(0x1800u + 4u * bank, 1u); // CBA2R = VA64
    gSmmu.w(0x1000u + 4u * bank, (smmuMode == 2u) ? (0x10000u | (0xfu << 12) | (3u << 8)) : 0x10000u);

    if (smmuMode == 1u || smmuMode == 2u) {
        gSmmuTable = IOBufferMemoryDescriptor::inTaskWithOptions(
            kernel_task,
            static_cast<IOOptionBits>(kIODirectionInOut) | static_cast<IOOptionBits>(kIOMemoryPhysicallyContiguous) | static_cast<IOOptionBits>(kIOMemoryMapperNone),
            4096u, 4096u);
        if (!gSmmuTable || gSmmuTable->prepare() != kIOReturnSuccess) return false;
        uint64_t *table = static_cast<uint64_t *>(gSmmuTable->getBytesNoCopy());
        const uint64_t tablePa = gSmmuTable->getPhysicalSegment(0, nullptr, kIOMemoryMapperNone);
        bzero(table, 4096u);
        // SM8475 qcom,use-3-lvl-tables self-ref L0->L1 + 2..63 GiB 1 GiB blocks
        table[0] = (tablePa & ~0xfffULL) | 3ULL;
        const uint64_t ngBit = (smmuMode == 1u) ? (1ULL << 11) : 0ULL;
        for (uint64_t i = 2; i < 64; ++i) {
            table[i] = (i << 30) | ngBit | (1ULL << 10) | (3ULL << 8) | (1ULL << 6) | 1ULL;
        }
        for (uintptr_t p = reinterpret_cast<uintptr_t>(table); p < reinterpret_cast<uintptr_t>(table) + 4096u; p += 64) {
            __asm__ volatile("dc civac, %0" :: "r"(p) : "memory");
        }
        barrier();

        const uint32_t oasCode = (idr2 >> 4) & 0xfu;
        const uint32_t paSize = oasCode < 5u ? oasCode : 5u;
        gSmmu.w(cbOff + 0x10u, paSize | (7u << 15)); // TCR2
        gSmmu.w(cbOff + 0x30u, (smmuMode == 2u) ? (28u | (1u << 8) | (1u << 10) | (3u << 12) | (1u << 23)) : (28u | (1u << 23))); // TCR
        gSmmu.w(cbOff + 0x20u, static_cast<uint32_t>(tablePa));
        gSmmu.w(cbOff + 0x24u, static_cast<uint32_t>(tablePa >> 32));
        gSmmu.w(cbOff + 0x28u, 0u);
        gSmmu.w(cbOff + 0x2cu, 0u);
        // MAIR0: attr0 = 0x44 (Normal Non-Cacheable) for mode 1, 0xff (Normal WB) for mode 2
        gSmmu.w(cbOff + 0x38u, (smmuMode == 1u) ? 0x44u : 0xffu);
        gSmmu.w(cbOff + 0x3cu, 0u);
        gSmmu.w(cbOff + 0x618u, 0u); // TLBIALL
        gSmmu.w(cbOff + 0x7f0u, 0u); // TLBSYNC
        for (unsigned i = 0; i < 10000u && (gSmmu.r(cbOff + 0x7f4u) & 1u); ++i) IODelay(10);
        gSmmu.w(cbOff + 0x58u, gSmmu.r(cbOff + 0x58u)); // clear FSR
        gSmmu.w(cbOff + 0x00u, (smmuMode == 1u) ? (1u | (1u << 5)) : (1u | (1u << 1) | (1u << 2) | (1u << 5) | (1u << 12)));
    }

    gSmmu.w(0xc00u + 4u * slot, bank);
    gSmmu.w(0x800u + 4u * slot, 0x80000000u | kUsbSid);
    gSmmuBank = bank;
    gSmmuPages = pages;
    IOLog("[YUDI-CDC] smmu ok mode=%u slot=%u bank=%u sctlr=0x%x\n", smmuMode, slot, bank, gSmmu.r(cbOff));
    return true;
}

static bool initHardware() {
    unsigned port = 2222u;
    PE_parse_boot_argn("yudi-cdc-port", &port, sizeof(port));
    if (port > 0u && port < 65536u) gSshPort = static_cast<uint16_t>(port);

    if (!gGcc.open(kGccPa, 0xa0000u) ||
        !gCore.open(kCorePa, 0xe000u) ||
        !gQscratchMap.open(kQscratchPagePa, 0x1000u)) {
        IOLog("[YUDI-CDC] MMIO map failed\n");
        return false;
    }
    gQscratch = gQscratchMap.va + kQscratchOff / 4u;

    // Ensure USB30 GDSC is on (keep ABL state if already on)
    volatile uint32_t *gdscReg = gGcc.va + 0x49004u / 4u;
    if (!(*gdscReg & 0x80000000u)) {
        *gdscReg = (*gdscReg & ~1u) | (1u << 11);
        barrier();
        for (unsigned i = 0; i < 1000u && !(*gdscReg & 0x80000000u); ++i) IODelay(100);
        if (!(*gdscReg & 0x80000000u)) {
            IOLog("[YUDI-CDC] GDSC fail 0x%x\n", *gdscReg);
            return false;
        }
    }

    // Ensure SM8475 USB GCC branches are unhalted
    static const uint32_t kBranches[6] = {0x49088u, 0x49018u, 0x49084u, 0x49020u, 0x49024u, 0x9c00cu};
    for (uint32_t b : kBranches) {
        if (!branchUnhalt(b)) {
            IOLog("[YUDI-CDC] branch 0x%x halt fail\n", b);
            return false;
        }
    }

    // Select UTMI clock if QSCRATCH doesn't already have it set
    if ((gQscratch[0x8u / 4u] & 9u) != 9u) {
        gQscratch[0x8u / 4u] = gQscratch[0x8u / 4u] | (1u << 8); barrier(); IOSleep(1);
        gQscratch[0x8u / 4u] = gQscratch[0x8u / 4u] | 9u; barrier(); IOSleep(1);
        gQscratch[0x8u / 4u] = gQscratch[0x8u / 4u] & ~(1u << 8); barrier();
    }

    gSnpsId = gCore.r(kGsnpsid);
    const uint32_t hi = gSnpsId & 0xffff0000u;
    if (hi != 0x33310000u && hi != 0x55330000u && hi != 0x55340000u) {
        IOLog("[YUDI-CDC] unexpected GSNPSID=0x%x\n", gSnpsId);
        return false;
    }

    // Allocate 64 KiB physically contiguous DMA buffer
    gDmaDesc = IOBufferMemoryDescriptor::inTaskWithOptions(
        kernel_task,
        static_cast<IOOptionBits>(kIODirectionInOut) | static_cast<IOOptionBits>(kIOMemoryPhysicallyContiguous) | static_cast<IOOptionBits>(kIOMemoryMapperNone),
        kDmaBytes, 4096u);
    if (!gDmaDesc || gDmaDesc->prepare() != kIOReturnSuccess) {
        IOLog("[YUDI-CDC] DMA alloc failed\n");
        return false;
    }
    void *cachedVa = gDmaDesc->getBytesNoCopy();
    bzero(cachedVa, kDmaBytes);
    for (uintptr_t p = reinterpret_cast<uintptr_t>(cachedVa); p < reinterpret_cast<uintptr_t>(cachedVa) + kDmaBytes; p += 64) {
        __asm__ volatile("dc civac, %0" :: "r"(p) : "memory");
    }
    barrier();
    gDmaPa = gDmaDesc->getPhysicalSegment(0, nullptr, kIOMemoryMapperNone);

    // Prefer Normal Non-Cacheable mapping so CPU & DWC3 never fight over cache lines
    if (gDma.open(gDmaPa, kDmaBytes, kIOMapWriteCombineCache)) {
        gDmaBase = reinterpret_cast<uint8_t *>(const_cast<uint32_t *>(gDma.va));
        gDmaNeedsFlush = false;
    } else {
        gDmaBase = static_cast<uint8_t *>(cachedVa);
        gDmaNeedsFlush = true;
    }

    if (!setupSmmu()) {
        IOLog("[YUDI-CDC] SMMU setup failed\n");
        return false;
    }

    // Halt controller cleanly before soft reset
    gCore.w(kDctl, gCore.r(kDctl) & ~kDctlRunStop);
    (void)waitReg(kDsts, kDstsDevCtrlHlt, kDstsDevCtrlHlt, 250u);
    gCore.w(kDevten, 0u);
    gCore.w(kDalepena, 0u);

    // Core soft reset (DCTL.CSFTRST)
    gCore.w(kDctl, gCore.r(kDctl) | kDctlCsftRst);
    if (!waitReg(kDctl, kDctlCsftRst, 0u, 250u)) {
        IOLog("[YUDI-CDC] CSFTRST timeout\n");
        return false;
    }

    // Device mode + disable clock gating; disable PHY suspend & LPM
    gCore.w(kGctl, (gCore.r(kGctl) & ~(3u << 12)) | (2u << 12) | 1u);
    gCore.w(kGusb2PhyCfg0, gCore.r(kGusb2PhyCfg0) & ~((1u << 6) | (1u << 8)));
    gCore.w(kGusb3PipeCtl0, gCore.r(kGusb3PipeCtl0) & ~(1u << 17));
    gCore.w(kGuctl1, gCore.r(kGuctl1) | (1u << 26)); // DEV_FORCE_20_CLK_FOR_30_CLK
    gCore.w(kDcfg, gCore.r(kDcfg) & ~(0x3ffu | (1u << 22))); // High-Speed, addr 0, LPM_CAP=0

    // Event buffer: 4096 bytes, polling mode (INTMASK = bit 31)
    gCore.w(kGevntAdrLo0, static_cast<uint32_t>(gDmaPa + kEvtOff));
    gCore.w(kGevntAdrHi0, static_cast<uint32_t>((gDmaPa + kEvtOff) >> 32));
    gCore.w(kGevntSiz0, 4096u | (1u << 31));
    gCore.w(kGevntCount0, 0u);
    gEvtOff = 0u;

    resetEndpoints();
    if (gFailed) return false;

    gCore.w(kDevten, 0x0fu);

    // Assert Qualcomm QSCRATCH VBUS override and connect (RUN_STOP)
    gQscratch[0x30u / 4u] = gQscratch[0x30u / 4u] | (1u << 24);
    gQscratch[0x10u / 4u] = gQscratch[0x10u / 4u] | (1u << 20) | (1u << 28);
    barrier();
    gCore.w(kDctl, gCore.r(kDctl) | kDctlRunStop);

    IOLog("[YUDI-CDC] ready id=0x%x dmaPa=0x%llx nc=%d bank=%u sshPort=%u\n",
          gSnpsId, gDmaPa, gDmaNeedsFlush ? 0 : 1, gSmmuBank, static_cast<unsigned>(gSshPort));
    return true;
}

} // namespace YudiCdc

extern "C" void yudi_usb_cdc_run(void) {
    using namespace YudiCdc;
    if (!initHardware()) {
        IOLog("[YUDI-CDC] init failed; continuing boot\n");
        return;
    }
    if (yudi_panel_esd_start) yudi_panel_esd_start();
    while (!gFailed) {
        unsigned burst = 0;
        while (!gFailed && burst < 32u) {
            const bool a = pollEvents();
            const bool b = pumpConsole();
            const bool c = pumpSsh();
            if (!a && !b && !c) break;
            ++burst;
        }
        IOSleep((gConfigured && (gDtr[0] || gDtr[1])) ? 1u : 5u);
    }
    gCore.w(kDctl, gCore.r(kDctl) & ~kDctlRunStop);
    sshClose(false);
    IOLog("[YUDI-CDC] stopped after controller error\n");
}
