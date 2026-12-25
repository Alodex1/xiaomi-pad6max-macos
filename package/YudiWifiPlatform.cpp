// SPDX-License-Identifier: BSD-2-Clause-Patent
// Xiaomi Pad 6 Max 14 (yudi, SM8475) QCA6490 / WCN6855 Wi-Fi Platform Driver
// for macOS 27.3 (26C5035r, Darwin 27):
//   - SM8475 PCIe0 cold start (82/82 QMP PHY sequence + 9 PMIC rails + mx/cx/xo + SN7 BCM)
//   - Live UFS modem_a FAT firmware loading via yudi_modem_read_file() (ZERO embedded blobs!)
//   - Opt-in Apps SMMU SID 0x1c01 native4K translation + polled DesignWare MSI
//   - Bridges Linux ath11k (libYudiAth11k.a, nw_abi.h) -> Darwin27 WifiNet.cpp -> ShengEthernet (en0)
//
// Safety guarantees:
//   - Zero global C++ constructors/destructors (all POD RawWin + raw pointers).
//   - Opt-in only (`wifi=1 wifi-smmu=1` at boot, or interactive `wifi start [0|1]`).
//   - Apps SMMU SID 0x1c01 programming & PCIe Bus Master are STRICTLY BLOCKED unless
//     explicitly approved (`wifi-smmu=1` or `smmuOk=1`).
#include <IOKit/IOLib.h>
#include <IOKit/IOLocks.h>
#include <IOKit/IOBufferMemoryDescriptor.h>
#include <IOKit/IOMapper.h>
#include <IOKit/IODeviceMemory.h>
#include <IOKit/IODeviceTreeSupport.h>
#include <libkern/c++/OSData.h>
#include <libkern/OSKextLib.h>
#include <mach/kmod.h>
#include <mach/vm_param.h>
#include <kern/thread.h>
#include <kern/clock.h>
#include <pexpert/device_tree.h>
#include <pexpert/pexpert.h>
#include <sys/random.h>
#include <sys/systm.h>
#include <sys/errno.h>
#if __has_include(<pexpert/arm64/board_config.h>)
#include <vm/memory_types.h>
#else
#ifndef VM_WIMG_WCOMB
#define VM_WIMG_WCOMB 0x6u
#endif
#endif
#include <stdarg.h>
#include <string.h>
#include "AppsSmmuLock.h"
#include "YudiWifiInputs.h"

extern "C" {
#include "QcomRpmh.h"
#include "ArmSmmu4K.h"
#include "ArmSmmu4KContext.h"
}

#if defined(YUDI_WIFI_ATH11K_LINKED) && YUDI_WIFI_ATH11K_LINKED
#include "nw_abi.h"
#endif

extern "C" {
boolean_t pmap_valid_page(ppnum_t);
void pmap_set_cache_attributes(ppnum_t, unsigned int);
unsigned int pmap_cache_attributes(ppnum_t);
kern_return_t clear_wait(thread_t, wait_result_t);
int armcpu_spi_attach(uint32_t, bool, void (*)(void *), void *, uint32_t *, uint64_t *) __attribute__((weak_import));
int yudi_modem_read_file(const char *relpath, uint8_t **data, size_t *size) __attribute__((weak_import));
void sheng_fp_wifi_mac(uint64_t chip, uint8_t out[6]);
#if defined(YUDI_WIFI_ATH11K_LINKED) && YUDI_WIFI_ATH11K_LINKED
int nw_wifi_firmware_error(void);
void native_wifi_net_static_init(void) __asm__("__GLOBAL__sub_I_WifiNet.cpp");
void sheng_wifi_net_start(const uint8_t mac[6]);
#endif
}

extern kmod_info_t g_kernel_kmod_info;

extern "C" {
volatile int32_t native_yudi_wifi_stats[16]; // [0] stage, [1] id, [2] subsys, [3] tcsr, [4] msi_cnt, [5] fw_loads, [6] smmu_bank, [7] net_up, [8] ath_stage, [9] ath_err
char native_wifi_text[256][112];
volatile uint32_t native_wifi_text_n;
char native_wifi_note[64][112];
volatile uint32_t native_wifi_note_n;
char yudi_wifi_fail_diag[192];
}

namespace {

constexpr uint64_t kIova = 0xa0000000ULL;
#if defined(YUDI_WIFI_ATH11K_LINKED) && YUDI_WIFI_ATH11K_LINKED
constexpr uint32_t kMsiAddrLo = 0x820u;
constexpr uint32_t kMsiAddrHi = 0x824u;
constexpr uint32_t kMsiEnable = 0x828u;
constexpr uint32_t kMsiMask   = 0x82cu;
constexpr uint32_t kMsiStatus = 0x830u;
constexpr uint32_t kMsiSpi    = 141u;
constexpr uint32_t kParfMsi0  = 1u << 23;
#endif
constexpr size_t   kArenaBytes = 64u * 1024u * 1024u;
constexpr size_t   kTableBytes = 512u * 1024u;
constexpr unsigned kArenaBlocks = 32768u;
constexpr unsigned kDmaCacheMax = 512u;
constexpr uint16_t kWifiSid   = 0x1c01u;
constexpr unsigned kFwCacheMax = 8u;

struct RawWin {
    IOMemoryMap *map;
    volatile uint8_t *v;
    size_t n;
};

bool openWin(RawWin &w, uint64_t pa, size_t bytes) {
    if (w.v) return true;
    const uint64_t mask = static_cast<uint64_t>(PAGE_SIZE) - 1ull;
    const uint64_t off = pa & mask;
    const uint64_t span = (static_cast<uint64_t>(bytes) + off + mask) & ~mask;
    IODeviceMemory *m = IODeviceMemory::withRange(pa - off, span);
    if (!m) return false;
    w.map = m->map(kIOMapAnywhere | kIOMapInhibitCache);
    m->release();
    w.n = bytes;
    w.v = w.map ? reinterpret_cast<volatile uint8_t *>(w.map->getVirtualAddress() + off) : nullptr;
    return w.v != nullptr;
}

void closeWin(RawWin &w) {
    if (w.map) { w.map->release(); w.map = nullptr; }
    w.v = nullptr;
    w.n = 0;
}

inline uint32_t r32(const RawWin &w, size_t off) {
    uint32_t x = *reinterpret_cast<volatile uint32_t *>(w.v + off);
    __asm__ volatile("dmb oshld" ::: "memory");
    return x;
}

inline void w32(const RawWin &w, size_t off, uint32_t x) {
    *reinterpret_cast<volatile uint32_t *>(w.v + off) = x;
    __asm__ volatile("dsb oshst" ::: "memory");
}

inline void w64(const RawWin &w, size_t off, uint64_t x) {
    *reinterpret_cast<volatile uint64_t *>(w.v + off) = x;
    __asm__ volatile("dsb sy" ::: "memory");
}

inline uint64_t r64(const RawWin &w, size_t off) {
    uint64_t x = *reinterpret_cast<volatile uint64_t *>(w.v + off);
    __asm__ volatile("dmb oshld" ::: "memory");
    return x;
}

struct FwCacheEntry {
    char name[40];
    uint8_t *data;
    size_t size;
};

struct DmaBlock {
    uint32_t at;
    uint32_t bytes;
    bool used;
};

struct DmaCacheSlot {
    uint32_t at;
    uint32_t bytes;
};

// Trivial POD state — zero global constructors/destructors!
struct YudiWifiState {
    RawWin gcc, tlmm, parf, phy, dbi, atu, cfg, bar, smmu, rsc, db;
    RawWin pmicCore, pmicConfig, pmicObserver;
    unsigned pmicChannels;
    IOBufferMemoryDescriptor *arena, *tables, *msiPage;
    IOMemoryMap *arenaMap;
    uint8_t *arenaVa;
    uint64_t tablePa, msiPa, cbOffset;
    unsigned pcieCap, msiCap;
    volatile uint32_t stopped, wake, msiArrivals, msiPending, msiIrqHits;
    volatile bool msiAttached;
    uint32_t msiEmpty;
    bool dmaOwned, hostMmioReady, classesLoaded, suppliesReady;
    uint32_t smmuApproved;
    uint64_t initDeadline;
    DmaBlock *blocks;
    IOLock *dmaLock;
    unsigned blockCount;
    unsigned dmaFailures;
    DmaCacheSlot dmaCache[kDmaCacheMax];
    unsigned dmaCacheCount;
    FwCacheEntry fwCache[kFwCacheMax];
    unsigned fwCacheCount;
    char macLine[40];
};

YudiWifiState gWifi;
volatile uint32_t gWifiStarted = 0;
volatile uint32_t gWcnOwners = 0;

uint64_t nowMs() {
    uint64_t ns = 0;
    absolutetime_to_nanoseconds(mach_absolute_time(), &ns);
    return ns / 1000000ULL;
}

uint64_t nowNs() {
    uint64_t ns = 0;
    absolutetime_to_nanoseconds(mach_absolute_time(), &ns);
    return ns;
}

void logMsg(int level, const char *s) {
    if (!s) return;
    const uint32_t idx = __atomic_fetch_add(&native_wifi_text_n, 1u, __ATOMIC_RELAXED) % 256u;
    strlcpy(native_wifi_text[idx], s, sizeof(native_wifi_text[idx]));
    if (level <= 6) {
        const uint32_t nidx = __atomic_fetch_add(&native_wifi_note_n, 1u, __ATOMIC_RELAXED) % 64u;
        strlcpy(native_wifi_note[nidx], s, sizeof(native_wifi_note[nidx]));
    }
    if (level <= 6) IOLog("YudiWifi[%d]: %s\n", level, s);
}

bool fail(int code, const char *msg) {
    native_yudi_wifi_stats[0] = -code;
    logMsg(3, msg);
    return false;
}

void cleanCache(void *p, size_t n) {
    uintptr_t a = reinterpret_cast<uintptr_t>(p) & ~uintptr_t(63);
    uintptr_t e = reinterpret_cast<uintptr_t>(p) + n;
    for (; a < e; a += 64) __asm__ volatile("dc civac, %0" :: "r"(a) : "memory");
    __asm__ volatile("dsb sy" ::: "memory");
}

bool waitMask(const RawWin &w, size_t off, uint32_t mask, uint32_t val, unsigned ms) {
    const uint64_t end = nowMs() + ms;
    do {
        if ((r32(w, off) & mask) == val) return true;
        IOSleep(1);
    } while (nowMs() < end);
    return false;
}

void pin(unsigned p, uint32_t conf, int val) {
    const size_t reg = 0x1000u * p;
    const uint32_t old = r32(gWifi.tlmm, reg);
    uint32_t v = (old & ~0x3ffu) | (conf & 0x3ffu);
    if (old & (1u << 11)) v |= (1u << 12); // claim EGPIO (GPIO204 XO_CLK latch)
    if (val >= 0) w32(gWifi.tlmm, reg + 4, val ? 2u : 0u);
    w32(gWifi.tlmm, reg, v);
    if (val >= 0) w32(gWifi.tlmm, reg + 4, val ? 2u : 0u);
}

void enableWlan() {
    if (!(r32(gWifi.tlmm, 81u * 0x1000u + 4) & 1u)) IOSleep(100);
    pin(204, (r32(gWifi.tlmm, 204u * 0x1000u) & ~0x3cu) | (1u << 9), 1);
    IODelay(200);
    pin(80, 3u | (7u << 6) | (1u << 9), 1);
    IODelay(1000);
    IOSleep(3);
    pin(204, (r32(gWifi.tlmm, 204u * 0x1000u) & ~0x3cu) | (1u << 9), 0);
    IOSleep(60);
}

void pulseReset(uint32_t off) {
    w32(gWifi.gcc, off, r32(gWifi.gcc, off) | 1u);
    IODelay(1000);
    w32(gWifi.gcc, off, r32(gWifi.gcc, off) & ~1u);
    IODelay(1000);
}

bool rpmhVote(uint32_t addr, uint32_t val) {
    if (!openWin(gWifi.rsc, 0x17a20000ULL, 0x10000)) return false;
    const QcomRscLayout layout = qcom_rsc_layout(r32(gWifi.rsc, 0));
    AppsSmmuLock guard;
    if (!guard.ready()) return false;
    QcomRpmhWrite wrs[16];
    const unsigned n = qcom_rpmh_active_request(&layout, 4, &addr, &val, 1, wrs, 16);
    if (!n) return false;
    for (unsigned i = 0; i < n; ++i) w32(gWifi.rsc, 0xd00u + wrs[i].offset, wrs[i].value);
    IOSleep(2);
    const unsigned m = qcom_rpmh_finish(&layout, 4, wrs, 16);
    for (unsigned i = 0; i < m; ++i) w32(gWifi.rsc, 0xd00u + wrs[i].offset, wrs[i].value);
    return true;
}

bool bcmVoteSn7(const uint8_t *copy) {
    auto u16 = [](const uint8_t *v) -> unsigned { return (unsigned)v[0] | ((unsigned)v[1] << 8); };
    auto u32 = [](const uint8_t *v) -> unsigned {
        return (unsigned)v[0] | ((unsigned)v[1] << 8) | ((unsigned)v[2] << 16) | ((unsigned)v[3] << 24);
    };
    for (unsigned slave = 0; slave < 8; ++slave) {
        const uint8_t *h = copy + 8 + slave * 16;
        if (!u16(h)) break;
        const size_t heads = 144u + u16(h + 2);
        const size_t data = 144u + u16(h + 4);
        const size_t count = u16(h + 6);
        if (heads > 0x20000u || count > (0x20000u - heads) / 24u) return false;
        for (size_t i = 0; i < count; ++i) {
            const uint8_t *e = copy + heads + 24u * i;
            if (strncmp(reinterpret_cast<const char *>(e), "SN7", 8) != 0) continue;
            const size_t aux = data + u16(e + 22);
            const size_t len = u16(e + 20);
            if (len < 8 || aux > 0x20000u || len > 0x20000u - aux) return false;
            const unsigned unit = u32(copy + aux), width = u16(copy + aux + 4), addr = u32(e + 16);
            if (!unit || !width || !addr) return false;
            const uint64_t scaled = (2000000ULL * width + 15ULL) / 16ULL;
            uint64_t x = (scaled * 1000ULL + unit - 1ULL) / unit;
            if (!x) x = 1;
            if (x > 0x3fffULL) x = 0x3fffULL;
            return rpmhVote(addr, (1u << 30) | (1u << 29) | ((unsigned)x << 14) | (unsigned)x);
        }
    }
    return false;
}

bool supplies() {
    if (!openWin(gWifi.db, 0x80860000ULL, 0x20000)) return false;
    uint8_t *copy = static_cast<uint8_t *>(IOMallocData(0x20000));
    if (!copy) return false;
    for (unsigned i = 0; i < 0x20000u; i += 4) {
        const uint32_t v = r32(gWifi.db, i);
        memcpy(copy + i, &v, 4);
    }
    bool ok = true;
    for (const auto &r : kYudiWifiRails) {
        QcomRpmhResource res = {};
        if (qcom_cmd_db_find(copy, 0x20000, r.name, &res)) { ok = false; break; }
        if (!rpmhVote(res.address + 8u, 7u) || !rpmhVote(res.address, r.mv) || !rpmhVote(res.address + 4u, 1u)) {
            ok = false;
            break;
        }
    }
    const char *parents[2] = {"mx.lvl", "cx.lvl"};
    for (const char *name : parents) {
        if (!ok) break;
        QcomRpmhResource res = {};
        if (qcom_cmd_db_find(copy, 0x20000, name, &res) || !res.level_count) { ok = false; break; }
        unsigned best = 0;
        for (unsigned i = 1; i < res.level_count; ++i)
            if (res.levels[i] > res.levels[best]) best = i;
        ok = rpmhVote(res.address, best);
    }
    if (ok) {
        QcomRpmhResource xo = {};
        ok = (qcom_cmd_db_find(copy, 0x20000, "xo.lvl", &xo) == 0) && rpmhVote(xo.address, 3u);
    }
    if (ok) ok = bcmVoteSn7(copy);
    IOFreeData(copy, 0x20000);
    return ok;
}

bool coldLink() {
    native_yudi_wifi_stats[0] = 10;
    if (!openWin(gWifi.gcc, 0x100000ULL, 0xa0000) || !openWin(gWifi.tlmm, 0xf100000ULL, 0xd0000))
        return fail(10, "GCC/TLMM map failed");
    pin(94, 1u | (1u << 9), 0);
    pin(95, 3u | (1u << 2), -1);
    pin(96, 3u, -1);
    pin(80, 1u | (1u << 9), 0);
    IOSleep(150);

    native_yudi_wifi_stats[0] = 11;
    if (!supplies()) return fail(11, "WLAN RPMh supplies failed");
    gWifi.suppliesReady = true;
    __atomic_or_fetch(&gWcnOwners, 1u, __ATOMIC_RELEASE);
    IOSleep(20);
    enableWlan();

    native_yudi_wifi_stats[0] = 12;
    w32(gWifi.gcc, 0x62008, r32(gWifi.gcc, 0x62008) & ~(1u << 4));
    w32(gWifi.gcc, 0x7b060, (r32(gWifi.gcc, 0x7b060) & ~3u) | 2u);
    w32(gWifi.gcc, kYudiPcieCollapseVote, r32(gWifi.gcc, kYudiPcieCollapseVote) & ~kYudiPcieCollapseMask);
    w32(gWifi.gcc, 0x7b004, r32(gWifi.gcc, 0x7b004) & ~1u);
    if (!waitMask(gWifi.gcc, 0x7b004, 1u << 31, 1u << 31, 100)) return fail(12, "PCIe0 GDSC timeout");

    w32(gWifi.gcc, 0x7b068, 1u);
    w32(gWifi.gcc, 0x7b064, r32(gWifi.gcc, 0x7b064) | 1u);
    w32(gWifi.gcc, 0x62018, r32(gWifi.gcc, 0x62018) | 1u);
    if (!waitMask(gWifi.gcc, 0, 1u << 31, 1u << 31, 100)) return fail(13, "GPLL0 lock timeout");
    w32(gWifi.gcc, 0x7b04c, (1u << 8) | 11u);
    w32(gWifi.gcc, 0x7b048, r32(gWifi.gcc, 0x7b048) | 1u);
    if (!waitMask(gWifi.gcc, 0x7b064, 1u, 0, 20) || !waitMask(gWifi.gcc, 0x7b048, 1u, 0, 20))
        return fail(14, "PCIe RCG update timeout");
    w32(gWifi.gcc, 0x62008, r32(gWifi.gcc, 0x62008) | 0x3fu);
    w32(gWifi.gcc, 0x62000, r32(gWifi.gcc, 0x62000) | (1u << 11) | (1u << 12) | (1u << 19) | (1u << 22));
    w32(gWifi.gcc, 0x9c004, r32(gWifi.gcc, 0x9c004) | 1u);
    for (unsigned o : (const unsigned[]){0x7b01cu, 0x7b020u, 0x7b028u, 0x7b030u, 0x7b034u}) {
        if (!waitMask(gWifi.gcc, o, 1u << 31, 0, 100)) return fail(15, "PCIe branch halted");
    }
    pulseReset(0x7b000);
    pulseReset(0x7c01c);

    native_yudi_wifi_stats[0] = 20;
    if (!openWin(gWifi.parf, 0x1c00000ULL, 0x3000)) return fail(20, "PARF map failed");
    gWifi.hostMmioReady = true;
    w32(gWifi.parf, 0x1b0, r32(gWifi.parf, 0x1b0) & ~(1u << 8));
    if (!openWin(gWifi.dbi, 0x60000000ULL, 0x1000) || !openWin(gWifi.phy, 0x1c06000ULL, 0x2000) ||
        !openWin(gWifi.atu, 0x60001000ULL, 0x1000))
        return fail(21, "DBI/PHY/iATU map failed");

    w32(gWifi.phy, 0x200, 1u);
    w32(gWifi.phy, 0x244, 0u);
    w32(gWifi.phy, kYudiPciePhyPowerDown, 0u);
    IODelay(1000);
    w32(gWifi.parf, 0x1000, 4u);
    w32(gWifi.parf, 0x40, r32(gWifi.parf, 0x40) & ~1u);
    w32(gWifi.parf, 0x350, 0u);
    w32(gWifi.parf, 0x358, 0x04000000u);
    w32(gWifi.parf, 0, 0x365eu);
    w32(gWifi.parf, 0x174, r32(gWifi.parf, 0x174) | (1u << 4));
    w32(gWifi.parf, 0x2b0, 0u);
    w32(gWifi.parf, 0x20, r32(gWifi.parf, 0x20) & ~(1u << 5));
    w32(gWifi.parf, 0x1a8, r32(gWifi.parf, 0x1a8) | (1u << 31));

    for (const auto &e : kYudiWifiPhy) {
        if (e.off == 0x200u && !(e.value & 1u))
            w32(gWifi.gcc, 0x7b060, r32(gWifi.gcc, 0x7b060) & ~3u);
        w32(gWifi.phy, e.off, e.value);
        if (e.delay) IODelay(e.delay);
    }
    IODelay(1000);
    if (!waitMask(gWifi.phy, kYudiPciePhyStatus, kYudiPciePhyStatusMask, 0, 200))
        return fail(22, "QMP PHY not ready");

    // PARF BDF 01:00.0 -> SID 0x1c01
    for (unsigned i = 0; i < 256; ++i) w32(gWifi.parf, 0x2000u + 4u * i, 0u);
    unsigned crc = 0;
    for (unsigned byte : (const unsigned[]){1u, 0u}) {
        crc ^= byte;
        for (unsigned bit = 0; bit < 8; ++bit)
            crc = (crc & 0x80u) ? (((crc << 1) ^ 7u) & 255u) : ((crc << 1) & 255u);
    }
    w32(gWifi.parf, 0x2000u + crc * 4u, 0x01000100u);
    w32(gWifi.parf, 0x2c00, r32(gWifi.parf, 0x2c00) & ~1u);

    w32(gWifi.dbi, 0x8bc, r32(gWifi.dbi, 0x8bc) | 1u);
    w32(gWifi.dbi, 0x710, (r32(gWifi.dbi, 0x710) & ~((0x3fu << 16) | (1u << 7))) | (1u << 16) | (1u << 5));
    w32(gWifi.dbi, 0x80c, (r32(gWifi.dbi, 0x80c) & ~0x1f00u) | 0x100u);
    w32(gWifi.dbi, 0xb40, kYudiPcieAuxMhz);
    const unsigned maxSpeed = r32(gWifi.dbi, 0x7c) & 15u;
    for (unsigned sp = 3; sp <= maxSpeed && sp <= 4; ++sp) {
        w32(gWifi.dbi, 0x890, (r32(gWifi.dbi, 0x890) & ~((3u << 24) | 1u)) | ((sp - 3u) << 24));
        w32(gWifi.dbi, 0x8a8, r32(gWifi.dbi, 0x8a8) & ~0x00ffff00u);
        w32(gWifi.dbi, 0x8ac, r32(gWifi.dbi, 0x8ac) & ~31u);
    }
    if (maxSpeed >= 3) w32(gWifi.dbi, 0x154, 0x55555555u);
    if (maxSpeed >= 4) w32(gWifi.dbi, 0x178, 0x55555555u);
    w32(gWifi.dbi, 0x8bc, r32(gWifi.dbi, 0x8bc) & ~1u);

    w32(gWifi.parf, 0x2c4, r32(gWifi.parf, 0x2c4) | (1u << 8));
    w32(gWifi.dbi, 0x714, r32(gWifi.dbi, 0x714) | (1u << 5));
    w32(gWifi.dbi, 0x78, (r32(gWifi.dbi, 0x78) & ~0x7000u) | 0x2000u);
    w32(gWifi.dbi, 0x80, r32(gWifi.dbi, 0x80) & ~0x13u);
    w32(gWifi.dbi, 0x18, 0x10100u);
    *reinterpret_cast<volatile uint16_t *>(gWifi.dbi.v + 4) = 6u;
    w32(gWifi.dbi, 0xa0, (r32(gWifi.dbi, 0xa0) & ~15u) | kYudiPcieTargetSpeed);

    native_yudi_wifi_stats[0] = 30;
    bool linked = false;
    for (unsigned attempt = 0; attempt < 2 && !linked; ++attempt) {
        if (attempt) {
            w32(gWifi.parf, 0x1b0, r32(gWifi.parf, 0x1b0) & ~(1u << 8));
            pin(94, 1u | (1u << 9), 0);
            pin(80, 1u | (1u << 9), 0);
            IOSleep(150);
            w32(gWifi.gcc, 0x7b060, (r32(gWifi.gcc, 0x7b060) & ~3u) | 2u);
            w32(gWifi.gcc, 0x62008, r32(gWifi.gcc, 0x62008) & ~(1u << 4));
            pulseReset(0x7c01c);
            w32(gWifi.phy, 0x200, 1u);
            w32(gWifi.phy, 0x244, 0u);
            w32(gWifi.phy, kYudiPciePhyPowerDown, 0u);
            IODelay(1000);
            w32(gWifi.gcc, 0x7b060, r32(gWifi.gcc, 0x7b060) & ~3u);
            for (const auto &e : kYudiWifiPhy) { w32(gWifi.phy, e.off, e.value); if (e.delay) IODelay(e.delay); }
            IODelay(1000);
            w32(gWifi.gcc, 0x62008, r32(gWifi.gcc, 0x62008) | (1u << 4));
            if (!waitMask(gWifi.phy, kYudiPciePhyStatus, kYudiPciePhyStatusMask, 0, 200))
                return fail(31, "PCIe PHY retry timeout");
            enableWlan();
        }
        IOSleep(kYudiPcieEpLatencyMs + 100u);
        pin(94, 1u | (1u << 9), 1);
        IODelay(kYudiPciePerstDelayUs);
        w32(gWifi.parf, 0x1b0, r32(gWifi.parf, 0x1b0) | (1u << 8));
        const uint64_t end = nowMs() + 1000;
        do {
            const uint32_t elbi = r32(gWifi.dbi, 0xf28), lnk = r32(gWifi.dbi, 0x80);
            if ((elbi & 0x400u) && (lnk & (1u << 29))) { linked = true; break; }
            IOSleep(2);
        } while (nowMs() < end);
    }
    if (!linked) { pin(94, 1u | (1u << 9), 0); return fail(32, "PCIe0 link training timeout"); }

    const unsigned neg = (r32(gWifi.dbi, 0x80) >> 16) & 15u;
    if (neg == 1 || neg == 2) {
        w32(gWifi.gcc, 0x7b04c, 1u);
        w32(gWifi.gcc, 0x7b048, r32(gWifi.gcc, 0x7b048) | 1u);
        (void)waitMask(gWifi.gcc, 0x7b048, 1u, 0, 20);
    }

    w32(gWifi.dbi, 0x20, 0x63f06020u);
    w32(gWifi.atu, 0, 4u);
    w32(gWifi.atu, 8, 0x60100000u);
    w32(gWifi.atu, 12, 0u);
    w32(gWifi.atu, 16, 0x60100fffu);
    w32(gWifi.atu, 20, 0x01000000u);
    w32(gWifi.atu, 24, 0u);
    w32(gWifi.atu, 4, 0x80000000u);
    if (!waitMask(gWifi.atu, 4, 0x80000000u, 0x80000000u, 20) || !openWin(gWifi.cfg, 0x60100000ULL, 0x1000))
        return fail(33, "CFG0 window failed");

    const uint32_t id = r32(gWifi.cfg, 0);
    const uint32_t sub = r32(gWifi.cfg, 0x2c);
    native_yudi_wifi_stats[1] = (int32_t)id;
    native_yudi_wifi_stats[2] = (int32_t)sub;
    if (id != 0x110317cbu) return fail(34, "Unexpected PCIe0 endpoint ID");

    // Keep Bus Master OFF until SMMU isolation is verified!
    *reinterpret_cast<volatile uint16_t *>(gWifi.cfg.v + 4) = 2u;
    w32(gWifi.cfg, 0x10, 0x60200004u);
    w32(gWifi.cfg, 0x14, 0u);

    constexpr size_t b = 0x200u;
    w32(gWifi.atu, b, 0u);
    w32(gWifi.atu, b + 8, 0x60200000u);
    w32(gWifi.atu, b + 12, 0u);
    w32(gWifi.atu, b + 16, 0x63ffffffu);
    w32(gWifi.atu, b + 20, 0x60200000u);
    w32(gWifi.atu, b + 24, 0u);
    w32(gWifi.atu, b + 4, 0x80000000u);
    if (!waitMask(gWifi.atu, b + 4, 0x80000000u, 0x80000000u, 20)) return fail(35, "BAR0 iATU failed");

    uint64_t seen = 0;
    unsigned cap = r32(gWifi.cfg, 0x34) & 255u;
    for (unsigned n = 0; cap && n < 48; ++n) {
        if (cap < 0x40 || cap > 0xfc || (cap & 3u) || (seen & (1ULL << (cap / 4u))))
            return fail(36, "Invalid PCI cap list");
        seen |= 1ULL << (cap / 4u);
        const uint32_t v = r32(gWifi.cfg, cap);
        if ((v & 255u) == 0x10u) gWifi.pcieCap = cap;
        if ((v & 255u) == 5u)    gWifi.msiCap = cap;
        cap = (v >> 8) & 255u;
    }
    if (!gWifi.pcieCap || !gWifi.msiCap || !openWin(gWifi.bar, 0x60200000ULL, 0x200000))
        return fail(37, "BAR0 map failed");
    // Program WCN6855 endpoint PCIe DEVCTL Max Read Request Size = 512 B (bits 14:12 = 0x2)
    // to match RC DBI 0x78 (512 B) instead of leaving endpoint at 128 B power-on default.
    {
        const unsigned devctlOff = gWifi.pcieCap + 8u;
        uint32_t devctl = r32(gWifi.cfg, devctlOff);
        devctl = (devctl & ~0x7000u) | 0x2000u;
        w32(gWifi.cfg, devctlOff, devctl);
    }
    native_yudi_wifi_stats[3] = (int32_t)r32(gWifi.bar, 0x224);
    native_yudi_wifi_stats[0] = 40;
    return true;
}

IOBufferMemoryDescriptor *allocContig(size_t n, uint64_t *pa) {
    auto *d = IOBufferMemoryDescriptor::inTaskWithOptions(
        kernel_task, IOOptionBits(kIODirectionInOut) | IOOptionBits(kIOMemoryPhysicallyContiguous), n, 4096);
    if (!d) return nullptr;
    IOByteCount span = 0;
    *pa = d->getPhysicalSegment(0, &span, kIOMemoryMapperNone);
    if (!*pa || (*pa & 4095u) || span < n || *pa + n > (1ULL << 36)) { d->release(); return nullptr; }
    bzero(d->getBytesNoCopy(), n);
    return d;
}

// Opt-in Apps SMMU SID 0x1c01 native4K translation bank (strictly requires smmuApproved!).
bool setupIsolation() {
    if (!gWifi.smmuApproved) return fail(40, "SMMU SID 0x1c01 requires explicit wifi-smmu=1 approval");
    if (!openWin(gWifi.smmu, 0x15000000ULL, 0xd0000)) return fail(41, "SMMU map failed");
    if (IOMapper::gSystem) return fail(42, "Unexpected system IOMapper");

    gWifi.arena = IOBufferMemoryDescriptor::inTaskWithOptions(
        kernel_task, IOOptionBits(kIODirectionInOut) | IOOptionBits(kIOMemoryPageable), kArenaBytes, 4096);
    if (!gWifi.arena || gWifi.arena->prepare() != kIOReturnSuccess) return fail(43, "DMA arena wire failed");
    gWifi.arenaVa = static_cast<uint8_t *>(gWifi.arena->getBytesNoCopy());
    if (!gWifi.arenaVa || (reinterpret_cast<uintptr_t>(gWifi.arenaVa) & 4095u) || gWifi.arena->getLength() != kArenaBytes)
        return fail(44, "DMA arena invalid");
    bzero(gWifi.arenaVa, kArenaBytes);

    gWifi.tables = allocContig(kTableBytes, &gWifi.tablePa);
    gWifi.msiPage = allocContig(4096, &gWifi.msiPa);
    if (!gWifi.tables || !gWifi.msiPage) return fail(45, "SMMU table/MSI alloc failed");

    AppsSmmuLock guard;
    if (!guard.ready()) return fail(46, "AppsSmmuLock failed");

    const uint32_t id0 = r32(gWifi.smmu, 0x20), id1 = r32(gWifi.smmu, 0x24), id2 = r32(gWifi.smmu, 0x28);
    unsigned smrCount = id0 & 255u;
    if (smrCount > 120u) smrCount = 120u;
    const unsigned banks = id1 & 255u;
    const unsigned pages = 1u << (((id1 >> 28) & 7u) + 1u);
    if (banks < 4u || (pages + banks) * 4096u > 0xd0000u) return fail(47, "SMMU geometry unsupported");

    // Pick a free SMR slot (prefer 78..120) and an unused disabled context bank (never touch bank banks-1 bypass or active banks).
    unsigned slot = 0xffffffffu, bank = 0xffffffffu;
    bool usedBank[128] = {};
    for (unsigned i = 0; i < smrCount; ++i) {
        const uint32_t smr = r32(gWifi.smmu, 0x800u + 4u * i);
        if (!(smr & 0x80000000u)) {
            if (i >= 78u && i <= 120u && slot == 0xffffffffu) slot = i;
            continue;
        }
        const uint32_t s2cr = r32(gWifi.smmu, 0xc00u + 4u * i);
        if (((s2cr >> 16) & 3u) == 0u) usedBank[s2cr & 127u] = true;
        if (((smr & 0xffffu) == kWifiSid) && (((smr >> 16) & 0x7fffu) == 0u)) {
            slot = i;
            bank = s2cr & 127u;
        }
    }
    if (slot == 0xffffffffu) return fail(48, "No free SMMU SMR slot");
    if (bank == 0xffffffffu) {
        // SM8475 (yudi): only non-secure context banks < 28 are accessible from EL1 (top banks are TZ/HYP).
        for (unsigned b = 21u; b < banks && b < 28u; ++b) {
            if (usedBank[b]) continue;
            const uint32_t cb = (pages + b) * 4096u;
            if ((r32(gWifi.smmu, cb) & 1u) == 0u) { bank = b; break; }
        }
    }
    if (bank == 0xffffffffu) return fail(49, "No free SMMU context bank");

    constexpr size_t kCap = kArenaBytes / 4096u + 1u;
    auto *ranges = IONewData(ArmSmmu4KRange, kCap);
    if (!ranges) return fail(50, "SMMU range alloc failed");
    size_t count = 1;
    ranges[0] = {kIova, gWifi.msiPa, 4096, 3, 0, 2};
    for (size_t off = 0; off < kArenaBytes; off += 4096) {
        IOByteCount span = 0;
        const uint64_t pa = gWifi.arena->getPhysicalSegment(off, &span, kIOMemoryMapperNone);
        if (!pa || (pa & 4095u) || span < 4096u || pa >= (1ULL << 36) || !pmap_valid_page((ppnum_t)(pa >> PAGE_SHIFT))) {
            IODeleteData(ranges, ArmSmmu4KRange, kCap);
            return fail(51, "DMA page outside 36-bit range");
        }
        auto &last = ranges[count - 1];
        if (count > 1 && last.physical + last.bytes == pa) last.bytes += 4096u;
        else ranges[count++] = {kIova + 4096u + off, pa, 4096u, 3, 0, 2};
    }

    cleanCache(gWifi.arenaVa, kArenaBytes);
    for (size_t i = 1; i < count; ++i) {
        const uint64_t startPg = ranges[i].physical >> PAGE_SHIFT;
        const uint64_t endPg = (ranges[i].physical + ranges[i].bytes - 1u) >> PAGE_SHIFT;
        for (uint64_t pg = startPg; pg <= endPg; ++pg)
            pmap_set_cache_attributes((ppnum_t)pg, VM_WIMG_WCOMB);
    }
    __asm__ volatile("dsb sy" ::: "memory");
    // MHI rings and the BHI image are coherent DMA. The physical pages are
    // marked VM_WIMG_WCOMB above, so map the arena with kIOMapWriteCombineCache
    // (ARM64 Normal Non-Cacheable): still 100% uncached for DMA coherency while
    // allowing burst loads/stores on RX/TX memcpy and bzero instead of slow
    // Device-nGnRnE single-beat accesses.
    gWifi.arenaMap = gWifi.arena->map(kIOMapAnywhere | kIOMapWriteCombineCache);
    if (!gWifi.arenaMap) return fail(56, "DMA arena uncached map failed");
    gWifi.arenaVa = reinterpret_cast<uint8_t *>(gWifi.arenaMap->getVirtualAddress());
    if (!gWifi.arenaVa) return fail(56, "DMA arena uncached map failed");

    ArmSmmu4KConfig bc = {32, 36, gWifi.tablePa, (kArenaBytes / 4096u) + 1u};
    ArmSmmu4KResult br = {};
    auto *tv = static_cast<uint64_t *>(gWifi.tables->getBytesNoCopy());
    const ArmSmmu4KStatus built = ArmSmmu4KBuild(&bc, ranges, count, tv, kTableBytes / 4096u, &br);
    IODeleteData(ranges, ArmSmmu4KRange, kCap);
    if (built != ArmSmmu4KSuccess) return fail(52, "ArmSmmu4KBuild failed");

    ArmSmmu4KContextConfig cc = {};
    cc.lower = &bc;
    cc.lower_tables = &br;
    cc.id0 = id0;
    cc.id2 = id2;
    cc.asid = kWifiSid;
    cc.coherent_walk = 1;
    ArmSmmu4KContextImage img = {};
    if (ArmSmmu4KEncodeContext(&cc, &img) != ArmSmmu4KSuccess) return fail(53, "ArmSmmu4KEncodeContext failed");
    cleanCache(tv, br.table_pages * 4096u);

    const size_t cb = (pages + bank) * 4096u;
    w32(gWifi.smmu, cb + 0x00u, 0u);                      // SCTLR off
    w32(gWifi.smmu, 0x1000u + 4u * bank, img.cbar);       // CBAR
    w32(gWifi.smmu, 0x1800u + 4u * bank, img.cba2r);      // CBA2R (VA64)
    w32(gWifi.smmu, cb + 0x10u, img.tcr2 | 0x38000u);     // TCR2 BEFORE TTBR0 (ASID16 + SM8475 TBI)
    w32(gWifi.smmu, cb + 0x30u, img.tcr);                 // TCR
    w32(gWifi.smmu, cb + 0x38u, img.mair0);               // MAIR0
    w32(gWifi.smmu, cb + 0x3cu, img.mair1);               // MAIR1
    w64(gWifi.smmu, cb + 0x20u, img.ttbr0);               // TTBR0
    w64(gWifi.smmu, cb + 0x28u, img.ttbr1);               // TTBR1
    w32(gWifi.smmu, cb + 0x58u, 0xffffffffu);             // clear FSR
    w32(gWifi.smmu, cb + 0x618u, 0u);                     // TLBIALL
    w32(gWifi.smmu, cb + 0x7f0u, 0u);                     // TLBSYNC
    for (unsigned i = 0; i < 2000 && (r32(gWifi.smmu, cb + 0x7f4u) & 1u); ++i) IODelay(1);
    w32(gWifi.smmu, cb + 0x00u, img.sctlr & ~(1u << 12)); // enable bank (SM8475 ASIDPNE=0)
    if ((r32(gWifi.smmu, cb + 0x00u) & 1u) == 0u) return fail(54, "SMMU bank enable readback failed");

    w32(gWifi.smmu, 0xc00u + 4u * slot, bank);
    w32(gWifi.smmu, 0x800u + 4u * slot, 0x80000000u | kWifiSid);
    if (r32(gWifi.smmu, 0xc00u + 4u * slot) != bank || r32(gWifi.smmu, 0x800u + 4u * slot) != (0x80000000u | kWifiSid))
        return fail(55, "SMMU SID 0x1c01 routing failed");

    gWifi.cbOffset = cb;
    gWifi.dmaOwned = true;
    native_yudi_wifi_stats[6] = (int32_t)(bank | (slot << 16));
    native_yudi_wifi_stats[0] = 50;
    return true;
}

// Live UFS modem_a FAT firmware reader with 8-entry cache (zero embedded blobs!).
int fwGet(const char *path, const uint8_t **data, size_t *size) {
    if (!path || !data || !size) return -22;
    const char *name = path;
    for (const char *p = path; *p; ++p) if (*p == '/') name = p + 1;

    if (strcmp(name, "wlan_mac.bin") == 0) {
        if (!gWifi.macLine[0]) {
            uint64_t h = 0xcbf29ce484222325ULL;
            IORegistryEntry *chosen = IORegistryEntry::fromPath("/chosen", gIODTPlane);
            OSData *cid = chosen ? OSDynamicCast(OSData, chosen->getProperty("unique-chip-id")) : nullptr;
            if (cid && cid->getLength() >= 8) {
                const uint8_t *b = static_cast<const uint8_t *>(cid->getBytesNoCopy());
                for (unsigned i = 0; i < 8; ++i) h = (h ^ b[i]) * 0x100000001b3ULL;
            }
            if (chosen) chosen->release();
            uint8_t m[6] = {
                (uint8_t)(((h >> 0) & 0xfeu) | 0x02u), // exact match with ShengEthernet::radioAddress()
                (uint8_t)(h >> 8), (uint8_t)(h >> 16), (uint8_t)(h >> 24), (uint8_t)(h >> 32), (uint8_t)(h >> 40)
            };
            snprintf(gWifi.macLine, sizeof(gWifi.macLine), "Intf0MacAddress=%02X%02X%02X%02X%02X%02X\n",
                     m[0], m[1], m[2], m[3], m[4], m[5]);
        }
        *data = reinterpret_cast<const uint8_t *>(gWifi.macLine);
        *size = strlen(gWifi.macLine);
        return 0;
    }

    // QCA6490 hw2.0 (TCSR 0x224 major==2) uses amss20.bin.
    if (strcmp(name, "amss.bin") == 0 && gWifi.bar.v && ((r32(gWifi.bar, 0x224) >> 8) & 15u) == 2u) {
        name = "amss20.bin";
    }

    for (unsigned i = 0; i < gWifi.fwCacheCount; ++i) {
        if (strcmp(gWifi.fwCache[i].name, name) == 0) {
            *data = gWifi.fwCache[i].data;
            *size = gWifi.fwCache[i].size;
            return 0;
        }
    }
    if (!yudi_modem_read_file || gWifi.fwCacheCount >= kFwCacheMax) return -2;

    char rel[80];
    uint8_t *buf = nullptr;
    size_t len = 0;
    snprintf(rel, sizeof(rel), "image/qca6490/%s", name);
    int rc = yudi_modem_read_file(rel, &buf, &len);
    if (rc != 0) {
        snprintf(rel, sizeof(rel), "image/%s", name);
        rc = yudi_modem_read_file(rel, &buf, &len);
    }
    // Fallback: yudi modem_a ships image/qca6490/bdwlan.elf when exact bdwlan.eXX is absent.
    if (rc != 0 && strncmp(name, "bdwlan", 6) == 0 && strcmp(name, "bdwlan.elf") != 0) {
        rc = yudi_modem_read_file("image/qca6490/bdwlan.elf", &buf, &len);
    }
    if (rc != 0 || !buf || !len) return -2;

    FwCacheEntry &slot = gWifi.fwCache[gWifi.fwCacheCount++];
    strlcpy(slot.name, name, sizeof(slot.name));
    slot.data = buf;
    slot.size = len;
    native_yudi_wifi_stats[5] = (int32_t)gWifi.fwCacheCount;
    *data = buf;
    *size = len;
    return 0;
}

#if defined(YUDI_WIFI_ATH11K_LINKED) && YUDI_WIFI_ATH11K_LINKED
void dmaReleaseIndexLocked(unsigned i) {
    gWifi.blocks[i].used = false;
    if (i + 1u < gWifi.blockCount && !gWifi.blocks[i + 1u].used) {
        gWifi.blocks[i].bytes += gWifi.blocks[i + 1u].bytes;
        memmove(gWifi.blocks + i + 1u, gWifi.blocks + i + 2u, (gWifi.blockCount - i - 2u) * sizeof(DmaBlock));
        --gWifi.blockCount;
    }
    if (i && !gWifi.blocks[i - 1u].used) {
        gWifi.blocks[i - 1u].bytes += gWifi.blocks[i].bytes;
        memmove(gWifi.blocks + i, gWifi.blocks + i + 1u, (gWifi.blockCount - i - 1u) * sizeof(DmaBlock));
        --gWifi.blockCount;
    }
}

void dmaFlushCacheLocked() {
    while (gWifi.dmaCacheCount > 0u) {
        const uint32_t off = gWifi.dmaCache[--gWifi.dmaCacheCount].at;
        unsigned lo = 0, hi = gWifi.blockCount;
        while (lo < hi) {
            const unsigned mid = lo + ((hi - lo) >> 1);
            if (gWifi.blocks[mid].at < off) lo = mid + 1u;
            else hi = mid;
        }
        if (lo < gWifi.blockCount && gWifi.blocks[lo].at == off && gWifi.blocks[lo].used) {
            dmaReleaseIndexLocked(lo);
        }
    }
}

void *dmaAlloc(size_t n, uint64_t *bus) {
    if (!gWifi.blocks || !bus || !n || n > kArenaBytes) return nullptr;
    n = (n + 63u) & ~size_t(63u);
    if (n >= 4096u) n = (n + 4095u) & ~size_t(4095u);
    uint32_t align = 64u;
    if (n >= 4096u) { align = 4096u; while (align < n && align < (2u * 1024u * 1024u)) align <<= 1; }
    if (gWifi.dmaLock) IOLockLock(gWifi.dmaLock);
    // O(1) hot-buffer slab fast path (avoids scanning ~15K blocks + 180KB memmove on RX/TX refills)
    if (n <= 8192u && gWifi.dmaCacheCount > 0u) {
        for (unsigned k = gWifi.dmaCacheCount; k > 0u; --k) {
            const DmaCacheSlot s = gWifi.dmaCache[k - 1u];
            if (s.bytes == (uint32_t)n && (((kIova + 4096u + s.at) & (align - 1u)) == 0u)) {
                gWifi.dmaCache[k - 1u] = gWifi.dmaCache[--gWifi.dmaCacheCount];
                *bus = kIova + 4096u + s.at;
                void *fast = gWifi.arenaVa + s.at;
                if (gWifi.dmaLock) IOLockUnlock(gWifi.dmaLock);
                bzero(fast, n);
                return fast;
            }
        }
    }
    void *result = nullptr;
    for (unsigned attempt = 0; attempt < 2u && !result; ++attempt) {
        for (unsigned i = 0; i < gWifi.blockCount; ++i) {
            const DmaBlock b = gWifi.blocks[i];
            if (b.used) continue;
            const uint64_t addr = kIova + 4096u + b.at;
            const uint32_t pad = (uint32_t)((-addr) & (align - 1u));
            if (n > b.bytes || pad > b.bytes - n) continue;
            const unsigned extra = (pad ? 1u : 0u) + (b.bytes > pad + n ? 1u : 0u);
            if (gWifi.blockCount + extra > kArenaBlocks) continue;
            memmove(gWifi.blocks + i + extra, gWifi.blocks + i, (gWifi.blockCount - i) * sizeof(DmaBlock));
            gWifi.blockCount += extra;
            unsigned at = i;
            if (pad) gWifi.blocks[at++] = {b.at, pad, false};
            gWifi.blocks[at] = {b.at + pad, (uint32_t)n, true};
            if (b.bytes > pad + n) gWifi.blocks[at + 1] = {b.at + pad + (uint32_t)n, b.bytes - pad - (uint32_t)n, false};
            *bus = kIova + 4096u + b.at + pad;
            result = gWifi.arenaVa + b.at + pad;
            break;
        }
        if (!result && gWifi.dmaCacheCount > 0u) dmaFlushCacheLocked();
        else break;
    }
    if (!result) {
        const unsigned failN = ++gWifi.dmaFailures;
        const unsigned bc = gWifi.blockCount;
        if (gWifi.dmaLock) IOLockUnlock(gWifi.dmaLock);
        if (failN <= 8u || (failN & 255u) == 0u) {
            IOLog("[YUDI-WIFI-DMA] alloc failed #%u want=%zu blocks=%u/%u\n", failN, n, bc, kArenaBlocks);
        }
        return nullptr;
    }
    if (gWifi.dmaLock) IOLockUnlock(gWifi.dmaLock);
    bzero(result, n);
    return result;
}

void dmaFree(size_t, void *p, uint64_t) {
    if (!gWifi.blocks || !p) return;
    if (reinterpret_cast<uintptr_t>(p) < reinterpret_cast<uintptr_t>(gWifi.arenaVa)) return;
    const uintptr_t off = reinterpret_cast<uintptr_t>(p) - reinterpret_cast<uintptr_t>(gWifi.arenaVa);
    if (off >= kArenaBytes) return;
    if (gWifi.dmaLock) IOLockLock(gWifi.dmaLock);
    unsigned lo = 0, hi = gWifi.blockCount;
    while (lo < hi) {
        const unsigned mid = lo + ((hi - lo) >> 1);
        if (gWifi.blocks[mid].at < off) lo = mid + 1u;
        else hi = mid;
    }
    if (lo < gWifi.blockCount && gWifi.blocks[lo].at == off && gWifi.blocks[lo].used) {
        if (gWifi.blocks[lo].bytes <= 8192u && gWifi.dmaCacheCount < kDmaCacheMax) {
            gWifi.dmaCache[gWifi.dmaCacheCount++] = {gWifi.blocks[lo].at, gWifi.blocks[lo].bytes};
        } else {
            dmaReleaseIndexLocked(lo);
        }
    }
    if (gWifi.dmaLock) IOLockUnlock(gWifi.dmaLock);
}

uint64_t dmaMap(void *p, size_t n, int) {
    const uintptr_t off = reinterpret_cast<uintptr_t>(p) - reinterpret_cast<uintptr_t>(gWifi.arenaVa);
    return (off < kArenaBytes && n <= kArenaBytes - off) ? (kIova + 4096u + off) : 0;
}

void dmaSync(uint64_t bus, size_t n, int) {
    /* gWifi.arenaVa is mapped kIOMapWriteCombineCache with VM_WIMG_WCOMB pages
     * (ARM64 Normal Non-Cacheable), so CPU accesses never populate L1/L2 D-cache;
     * a full barrier orders DMA buffers against subsequent PCIe MMIO doorbells
     * without burning per-cacheline dc civac stalls on every RX/TX packet. */
    (void)bus;
    (void)n;
    __asm__ volatile("dsb sy" ::: "memory");
}

void *heapAlloc(size_t n) {
    if (n > SIZE_MAX - 16) return nullptr;
    auto *p = static_cast<uint8_t *>(IOMallocData(n + 16));
    if (!p) return nullptr;
    *reinterpret_cast<size_t *>(p) = n + 16;
    return p + 16;
}

void heapFree(void *p) {
    if (!p) return;
    auto *b = static_cast<uint8_t *>(p) - 16;
    IOFreeData(b, *reinterpret_cast<size_t *>(b));
}

void haltWorker() {
    gWifi.stopped = 1;
    gWifi.msiAttached = false;
    if (gWifi.hostMmioReady) {
        if (gWifi.dbi.v) w32(gWifi.dbi, kMsiEnable, 0u);
        if (gWifi.parf.v) w32(gWifi.parf, 0x22c, 0u);
    }
    if (gWifi.tlmm.v) pin(94, 1u | (1u << 9), 0);
    thread_terminate(current_thread());
    thread_block(THREAD_CONTINUE_NULL);
    __builtin_unreachable();
}

extern "C" void nw_wifi_rx_flush(void);

void signalWorker();

void msiIrq(void *) {
    if (!gWifi.dbi.v) return;
    const uint32_t status = r32(gWifi.dbi, kMsiStatus);
    if (status) {
        w32(gWifi.dbi, kMsiStatus, status);
        const uint32_t c = __atomic_fetch_add(&gWifi.msiArrivals, 1u, __ATOMIC_RELAXED) + 1u;
        native_yudi_wifi_stats[4] = (int32_t)c;
        __atomic_fetch_add(&gWifi.msiIrqHits, 1u, __ATOMIC_RELEASE);
        __atomic_fetch_or(&gWifi.msiPending, status, __ATOMIC_RELEASE);
        gWifi.msiEmpty = 0u;
    } else if (++gWifi.msiEmpty > 100000u) {
        // Storm guard: fall back cleanly to polled MSI if line stays stuck high.
        w32(gWifi.dbi, kMsiEnable, 0u);
        gWifi.msiAttached = false;
        return;
    }
    signalWorker();
}

void attachMsiIrq() {
    unsigned wantIrq = 0u;
    (void)PE_parse_boot_argn("wifi-msi-irq", &wantIrq, sizeof wantIrq);
    if (!wantIrq || !armcpu_spi_attach || !gWifi.dbi.v || gWifi.msiAttached) return;
    gWifi.msiEmpty = 0u;
    const int rc = armcpu_spi_attach(32u + kMsiSpi, false, msiIrq, nullptr, nullptr, nullptr);
    gWifi.msiAttached = (rc == 0);
    IOLog("[YUDI-WIFI] PCIe0 MSI0 IRQ SPI %u attach rc=%d\n", kMsiSpi, rc);
}

void pollWorker() {
    // lx_pump() calls this poll hook. nw_wifi_poll() pumps again, so only the
    // outer entry may dispatch; a nested entry still latches MSI status.
    static uint32_t pollDepth;
    if (nw_wifi_firmware_error()) { logMsg(3, "QCA6490 firmware error"); haltWorker(); }
    if (gWifi.initDeadline && nowMs() > gWifi.initDeadline) { logMsg(3, "QCA6490 init deadline exceeded"); haltWorker(); }
    if (gWifi.dmaOwned) {
        const uint32_t fs = r32(gWifi.smmu, gWifi.cbOffset + 0x58u);
        if (fs & 0xc00001feu) {
            IOLog("YudiWifi: SMMU fault=%x FAR=%x%08x\n", fs, r32(gWifi.smmu, gWifi.cbOffset + 0x64u), r32(gWifi.smmu, gWifi.cbOffset + 0x60u));
            haltWorker();
        }
    }
    const bool irqLive = gWifi.msiAttached && (__atomic_load_n(&gWifi.msiIrqHits, __ATOMIC_ACQUIRE) > 0u);
    for (unsigned drain = 0; drain < 64u; ++drain) {
        uint32_t pending = __atomic_exchange_n(&gWifi.msiPending, 0u, __ATOMIC_ACQ_REL);
        uint32_t status = 0;
        if (!irqLive && gWifi.dbi.v) {
            status = r32(gWifi.dbi, kMsiStatus);
            if (status) {
                w32(gWifi.dbi, kMsiStatus, status);
                const uint32_t c = __atomic_fetch_add(&gWifi.msiArrivals, 1u, __ATOMIC_RELAXED) + 1u;
                native_yudi_wifi_stats[4] = (int32_t)c;
                pending |= status;
            }
        }
        nw_wifi_irq_mode(irqLive ? 1 : 0);
        if (pending) nw_wifi_irq_pending(pending);
        if (pollDepth) return;
        const unsigned before = nw_wifi_stats.frames;
        pollDepth = 1u;
        nw_wifi_poll();
        pollDepth = 0u;
        const uint32_t again = irqLive
            ? __atomic_load_n(&gWifi.msiPending, __ATOMIC_ACQUIRE)
            : (gWifi.dbi.v ? r32(gWifi.dbi, kMsiStatus) : 0u);
        if (!pending && !status && !again && nw_wifi_stats.frames == before) break;
    }
    nw_wifi_rx_flush();
}

void sleepWorker(unsigned ms) {
    while (ms) {
        pollWorker();
        const unsigned part = ms > 5u ? 5u : ms;
        IOSleep(part);
        ms -= part;
    }
    pollWorker();
}

int cfgRead(int o, int n, uint32_t *v) {
    unsigned off = (unsigned)o;
    if (off & 0x80000000u) off = (off & 0x7fffffffu) + gWifi.pcieCap;
    if (!v || (n != 1 && n != 2 && n != 4) || off > 4096u - (unsigned)n || (off & ((unsigned)n - 1u))) return -1;
    *v = (n == 1) ? gWifi.cfg.v[off] : (n == 2) ? *reinterpret_cast<volatile uint16_t *>(gWifi.cfg.v + off) : r32(gWifi.cfg, off);
    return 0;
}

int cfgWrite(int o, int n, uint32_t v) {
    unsigned off = (unsigned)o;
    if (off & 0x80000000u) off = (off & 0x7fffffffu) + gWifi.pcieCap;
    if ((n != 1 && n != 2 && n != 4) || off > 4096u - (unsigned)n || (off & ((unsigned)n - 1u))) return -1;
    if (off < 0x40u && !(off == 4u && n == 2 && gWifi.dmaOwned && (v & ~7u) == 0u)) return -1;
    if (n == 1) gWifi.cfg.v[off] = (uint8_t)v;
    else if (n == 2) *reinterpret_cast<volatile uint16_t *>(gWifi.cfg.v + off) = (uint16_t)v;
    else w32(gWifi.cfg, off, v);
    __asm__ volatile("dsb sy" ::: "memory");
    return 0;
}

int msiTarget(uint32_t *lo, uint32_t *hi, uint32_t *data) {
    if (!gWifi.dmaOwned) return -1;
    *lo = (uint32_t)(kIova + 0x40u);
    *hi = 0u;
    *data = 0u;
    return 0;
}

void *mapPhys(uint64_t pa, size_t n) {
    if (pa >= 0x60200000ULL && pa < 0x60400000ULL && n <= 0x60400000ULL - pa)
        return const_cast<uint8_t *>(gWifi.bar.v) + (pa - 0x60200000ULL);
    return nullptr;
}

void signalWorker() {
    __atomic_store_n(&gWifi.wake, 1u, __ATOMIC_RELEASE);
    thread_wakeup(reinterpret_cast<event_t>(const_cast<uint32_t *>(&gWifi.wake)));
}

void waitWorker(unsigned us) {
    if (__atomic_exchange_n(&gWifi.wake, 0u, __ATOMIC_ACQ_REL)) return;
    assert_wait_timeout(reinterpret_cast<event_t>(const_cast<uint32_t *>(&gWifi.wake)), THREAD_UNINT, us, kMicrosecondScale);
    if (__atomic_exchange_n(&gWifi.wake, 0u, __ATOMIC_ACQ_REL)) {
        clear_wait(current_thread(), THREAD_AWAKENED);
        return;
    }
    thread_block(THREAD_CONTINUE_NULL);
}

#endif

void wifiWorker(void *arg, wait_result_t) {
    thread_set_thread_name(current_thread(), "yudi-wifi");
    const unsigned delaySec = static_cast<unsigned>(reinterpret_cast<uintptr_t>(arg));
    if (delaySec > 0 && delaySec <= 180u) {
        IOLog("[YUDI-WIFI] boot settle delay %us before coldLink\n", delaySec);
        IOSleep(delaySec * 1000u);
    }
    if (!coldLink()) { thread_terminate(current_thread()); return; }
#if defined(YUDI_WIFI_ATH11K_LINKED) && YUDI_WIFI_ATH11K_LINKED
    if (!setupIsolation()) { thread_terminate(current_thread()); return; }
    w32(gWifi.dbi, kMsiEnable, 0u);
    w32(gWifi.dbi, kMsiMask, ~0u);
    w32(gWifi.dbi, kMsiStatus, ~0u);
    w32(gWifi.dbi, kMsiAddrLo, (uint32_t)(kIova + 0x40u));
    w32(gWifi.dbi, kMsiAddrHi, 0u);
    // Polled MSI only. Leave the PARF msi0 line masked so SPI 141 stays quiet.
    w32(gWifi.parf, 0x22c, 0u);
    w32(gWifi.parf, 0x228, kParfMsi0);
    w32(gWifi.dbi, kMsiMask, 0u);
    w32(gWifi.dbi, kMsiEnable, ~0u);

    if (!gWifi.blocks) {
        gWifi.blocks = static_cast<DmaBlock *>(IOMallocData(kArenaBlocks * sizeof(DmaBlock)));
        if (!gWifi.blocks) { fail(56, "DMA block table alloc failed"); thread_terminate(current_thread()); return; }
    }
    if (!gWifi.dmaLock) gWifi.dmaLock = IOLockAlloc();
    gWifi.blocks[0] = {0u, (uint32_t)kArenaBytes, false};
    gWifi.blockCount = 1u;
    gWifi.dmaFailures = 0u;
    gWifi.dmaCacheCount = 0u;
    gWifi.msiAttached = false;
    gWifi.msiEmpty = 0u;

    static const lx_platform platform = {
        nowMs, sleepWorker, pollWorker, logMsg, haltWorker,
        heapAlloc, heapFree, dmaAlloc, dmaFree, dmaMap, dmaSync, fwGet,
        nowNs, nowNs, nullptr, nullptr, nullptr
    };
    static nw_board board;
    board = {const_cast<uint8_t *>(gWifi.bar.v), 0x200000u, 0x1103u, (uint16_t)gWifi.msiCap, 800u,
             cfgRead, cfgWrite, msiTarget, mapPhys, 0u};
    if (cfgWrite(4, 2, 6u)) { fail(57, "Bus Master enable failed"); thread_terminate(current_thread()); return; }

    gWifi.initDeadline = nowMs() + 90000ULL;
    native_yudi_wifi_stats[0] = 60;
    int r = nw_wifi_start(&platform, &board);
    if (r) {
        native_yudi_wifi_stats[9] = r;
        const uint32_t mhi = gWifi.bar.v ? r32(gWifi.bar, 0x1048u) : 0u;
        const uint32_t ee = gWifi.bar.v ? r32(gWifi.bar, 0x128u) : 0u;
        const uint32_t bhi = gWifi.bar.v ? r32(gWifi.bar, 0x12cu) : 0u;
        const uint32_t err = gWifi.bar.v ? r32(gWifi.bar, 0x130u) : 0u;
        const uint32_t tx = gWifi.bar.v ? r32(gWifi.bar, 0x32cu) : 0u;
        const uint32_t rx = gWifi.bar.v ? r32(gWifi.bar, 0x36cu) : 0u;
        snprintf(yudi_wifi_fail_diag, sizeof(yudi_wifi_fail_diag),
                 "MHISTATUS=0x%08x BHI_EE=0x%08x BHI_ST=0x%08x BHI_ERR=0x%08x BHIE_TX=0x%08x BHIE_RX=0x%08x MSI_CNT=%d",
                 mhi, ee, bhi, err, tx, rx, (int)native_yudi_wifi_stats[4]);
        IOLog("YudiWifi: %s\n", yudi_wifi_fail_diag);
        fail(60, "nw_wifi_start failed");
        thread_terminate(current_thread());
        return;
    }

    bool netUp = false;
    unsigned burst = 0;
    uint64_t lastTrafficMs = 0;
    for (;;) {
        const unsigned framesBefore = nw_wifi_stats.frames;
        pollWorker();
        const int polled = nw_wifi_stats.frames != framesBefore;
        const bool irqLive = gWifi.msiAttached && (__atomic_load_n(&gWifi.msiIrqHits, __ATOMIC_ACQUIRE) > 0u);
        const uint32_t msiNow = irqLive
            ? __atomic_load_n(&gWifi.msiPending, __ATOMIC_ACQUIRE)
            : (gWifi.dbi.v ? r32(gWifi.dbi, kMsiStatus) : 0u);
        const int busy = nw_wifi_step();
        nw_wifi_status st = {};
        nw_wifi_status_get(&st);
        native_yudi_wifi_stats[8] = (int32_t)nw_wifi_stats.stage;
        native_yudi_wifi_stats[9] = (int32_t)nw_wifi_stats.last_err;
        if (!netUp && st.channels && st.state != NW_STA_OFF && nw_wifi_stats.stage >= 4 && !nw_wifi_stats.last_err) {
            bool valid = false;
            for (unsigned i = 0; i < 6; ++i) valid |= (st.mac[i] != 0);
            if (valid && !(st.mac[0] & 1u)) {
                gWifi.initDeadline = 0;
                netUp = true;
                attachMsiIrq();
                if (!gWifi.classesLoaded) {
#if defined(XNU_TARGET_OS_OSX) && XNU_TARGET_OS_OSX
                    // macOS: WifiNet.cpp defines no IOKit classes (en0 is ShengEthernet).
                    gWifi.classesLoaded = true;
#else
                    void *handle = OSMetaClass::preModLoad(g_kernel_kmod_info.name);
                    if (handle) {
                        native_wifi_net_static_init();
                        if (OSMetaClass::postModLoad(handle) == kIOReturnSuccess) gWifi.classesLoaded = true;
                    }
#endif
                }
                if (gWifi.classesLoaded) {
                    // Use deterministic locally-administered MAC derived from /chosen/unique-chip-id
                    // if firmware reports default QCA 00:03:7f:* placeholder.
                    if (st.mac[0] == 0x00 && st.mac[1] == 0x03 && st.mac[2] == 0x7f) {
                        uint64_t chip = 0;
                        DTEntry chosen = nullptr;
                        void const *val = nullptr;
                        unsigned int sz = 0;
                        if (SecureDTLookupEntry(nullptr, "/chosen", &chosen) == kSuccess &&
                            SecureDTGetProperty(chosen, "unique-chip-id", &val, &sz) == kSuccess &&
                            val && sz >= sizeof(chip)) {
                            memcpy(&chip, val, sizeof(chip));
                        }
                        if (!chip) chip = 0x5955444932364335ULL;
                        sheng_fp_wifi_mac(chip, st.mac);
                    }
                    // Keep IODeviceTree:/chosen/mac-address-wifi0 (and /arm-io/wlan/local-mac-address)
                    // synced to en0's exact MAC so Apple ID Absinthe signing never hits -44006.
                    if (OSData *macData = OSData::withBytes(st.mac, sizeof(st.mac))) {
                        if (IORegistryEntry *chosen = IORegistryEntry::fromPath("/chosen", gIODTPlane)) {
                            chosen->setProperty("mac-address-wifi0", macData);
                            chosen->release();
                        }
                        if (IORegistryEntry *wlan = IORegistryEntry::fromPath("/arm-io/wlan", gIODTPlane)) {
                            wlan->setProperty("local-mac-address", macData);
                            wlan->release();
                        }
                        macData->release();
                    }
                    IOLog("[YUDI-WIFI] en0 mac %02x:%02x:%02x:%02x:%02x:%02x\n",
                          st.mac[0], st.mac[1], st.mac[2], st.mac[3], st.mac[4], st.mac[5]);
                    sheng_wifi_net_start(st.mac);
                    native_yudi_wifi_stats[7] = 1;
                    native_yudi_wifi_stats[0] = 70;
                    nw_wifi_scan(nullptr, 0);
                }
            }
        }
        const int active = polled || msiNow || busy > 0;
        if (active) {
            lastTrafficMs = nowMs();
            if (burst < 1023u) {
                ++burst;
                continue;
            }
        }
        burst = 0;
        if (!msiNow) {
            const bool warm = lastTrafficMs && (nowMs() - lastTrafficMs) < 50ULL;
            waitWorker(irqLive ? (active ? 100u : 25000u) : (warm ? 10u : 1000u));
        }
    }
#else
    native_yudi_wifi_stats[0] = 41; // coldLink verified; ath11k archive not linked in this build
    thread_terminate(current_thread());
#endif
}

} // namespace

extern "C" void PongWifiRandom(void *p, size_t n) {
    while (n) {
        const unsigned part = n > 4096u ? 4096u : (unsigned)n;
        read_random(p, part);
        p = static_cast<uint8_t *>(p) + part;
        n -= part;
    }
}

extern "C" void sheng_wifi_wake(void) {
#if defined(YUDI_WIFI_ATH11K_LINKED) && YUDI_WIFI_ATH11K_LINKED
    signalWorker();
#endif
}

extern "C" int sheng_wifi_file(const char *name, const uint8_t **data, size_t *size) {
    return fwGet(name, data, size);
}

extern "C" void native_wifi_logf(int level, const char *fmt, ...) {
    char line[112];
    va_list a;
    va_start(a, fmt);
    vsnprintf(line, sizeof(line), fmt, a);
    va_end(a);
    logMsg(level, line);
}

static int yudi_wifi_launch_delayed(unsigned smmuOk, unsigned delaySec) {
    if (__atomic_exchange_n(&gWifiStarted, 1u, __ATOMIC_ACQ_REL)) return 0;
    gWifi.smmuApproved = smmuOk ? 1u : 0u;
    thread_t th = nullptr;
    if (kernel_thread_start(wifiWorker, reinterpret_cast<void *>(static_cast<uintptr_t>(delaySec)), &th) != KERN_SUCCESS) {
        __atomic_store_n(&gWifiStarted, 0u, __ATOMIC_RELEASE);
        return -5;
    }
    thread_deallocate(th);
    return 0;
}

extern "C" int yudi_wifi_launch(unsigned smmuOk) {
    return yudi_wifi_launch_delayed(smmuOk, 0u);
}

extern "C" int yudi_wifi_status_text(char *out, size_t cap) {
    if (!out || !cap) return -22;
    if (yudi_wifi_fail_diag[0]) {
        snprintf(out, cap,
                 "st=%d id=0x%08x sub=0x%08x tcsr=0x%08x msi=%d fw=%d smmu=0x%x net=%d ath=(st=%d err=%d) notes=%u %s",
                 (int)native_yudi_wifi_stats[0], (unsigned)native_yudi_wifi_stats[1],
                 (unsigned)native_yudi_wifi_stats[2], (unsigned)native_yudi_wifi_stats[3],
                 (int)native_yudi_wifi_stats[4], (int)native_yudi_wifi_stats[5],
                 (unsigned)native_yudi_wifi_stats[6], (int)native_yudi_wifi_stats[7],
                 (int)native_yudi_wifi_stats[8], (int)native_yudi_wifi_stats[9],
                 (unsigned)native_wifi_note_n, yudi_wifi_fail_diag);
    } else {
        snprintf(out, cap,
                 "st=%d id=0x%08x sub=0x%08x tcsr=0x%08x msi=%d fw=%d smmu=0x%x net=%d ath=(st=%d err=%d) notes=%u",
                 (int)native_yudi_wifi_stats[0], (unsigned)native_yudi_wifi_stats[1],
                 (unsigned)native_yudi_wifi_stats[2], (unsigned)native_yudi_wifi_stats[3],
                 (int)native_yudi_wifi_stats[4], (int)native_yudi_wifi_stats[5],
                 (unsigned)native_yudi_wifi_stats[6], (int)native_yudi_wifi_stats[7],
                 (int)native_yudi_wifi_stats[8], (int)native_yudi_wifi_stats[9],
                 (unsigned)native_wifi_note_n);
    }
    return 0;
}

extern "C" int sheng_wcn_power_get(unsigned radio) {
    if (radio > 1u) return EINVAL;
    if (!gWifi.suppliesReady) {
        if (!supplies()) return EIO;
        gWifi.suppliesReady = true;
        IOSleep(20);
    }
    __atomic_or_fetch(&gWcnOwners, 1u << radio, __ATOMIC_RELEASE);
    return 0;
}

extern "C" int sheng_wcn_power_put(unsigned radio) {
    if (radio > 1u) return EINVAL;
    __atomic_and_fetch(&gWcnOwners, ~(1u << radio), __ATOMIC_RELEASE);
    return 0;
}

extern "C" unsigned sheng_wcn_power_owners(void) {
    return __atomic_load_n(&gWcnOwners, __ATOMIC_ACQUIRE);
}

extern "C" void sheng_wifi_probe(void) {
    unsigned enabled = 0, smmuOk = 0, delaySec = 0u;
    if (!PE_parse_boot_argn("wifi", &enabled, sizeof enabled) || enabled != 1) return;
    (void)PE_parse_boot_argn("wifi-smmu", &smmuOk, sizeof smmuOk);
    (void)PE_parse_boot_argn("wifi-delay", &delaySec, sizeof delaySec);
    (void)yudi_wifi_launch_delayed(smmuOk, delaySec);
}
