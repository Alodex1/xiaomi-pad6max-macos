// SPDX-License-Identifier: BSD-2-Clause-Patent
// Xiaomi Pad 6 Max 14 (yudi, SM8475) Audio Driver:
//   - 8x Cirrus Logic CS35L43 SmartPA speakers on QUP2 SE0 (0x880000, GPIO 56/57)
//     and QUP2 SE2 (0x888000, GPIO 64/65), Tertiary MI2S (GPIO 121..124 func 1)
//   - 4x Digital Microphones (DMIC0..3 on SM8475 lpi_pinctrl 0x03440000 LPI GPIO 6..9)
//     + WCD938x mic bias / SoundWire TX master (0x033b0000, reset GPIO 43, smpb10 1.8V)
//   - AudioReach GPR ("adsp_apps") playback & capture graphs + CoreAudio HAL service
//     (ShengAudioService.cpp / ShengAudioAbi.h)
//
// Safety guarantees:
//   - Zero global C++ constructors/destructors (all POD RawWin + raw pointers).
//   - Opt-in only (`audio=<mode>` or interactive Port 0 `audio start <mode> <smmu>`).
//   - Apps SMMU SID 0x1801 bypass is STRICTLY BLOCKED unless `audio-smmu=1` or
//     explicit smmu=1 argument is passed after user approval.
//   - Low 32-bit DMA buffer defaults to 0xFB000000 (verified UEFI DXE Heap Conv RAM,
//     avoiding yudi's MTE Reserved 0xC0000000..0xE0000000).
#include <IOKit/IOLib.h>
#include <IOKit/IOMemoryDescriptor.h>
#include <IOKit/IOBufferMemoryDescriptor.h>
#include <IOKit/IODeviceMemory.h>
#include <IOKit/IOService.h>
#include <libkern/OSKextLib.h>
#include <mach/kmod.h>
#include <mach/vm_param.h>
#include <kern/thread.h>
#include <kern/clock.h>
#include <pexpert/pexpert.h>
#include <sys/systm.h>
#include <string.h>
#include "AppsSmmuLock.h"

extern "C" {
#include "ShengAdsp.h"
#include "ShengGpr.h"
#include "YudiAudioReach.h"
#include "YudiCs35l43.h"
#include "GeniI2c.h"
#include "TouchBoard.h"
#include "QcomRpmh.h"
#include "ShengAudioAbi.h"
}

extern kmod_info_t g_kernel_kmod_info;
extern "C" void native_audio_service_static_init(void) __asm__("__GLOBAL__sub_I_ShengAudioService.cpp");
extern "C" void sheng_audio_service_start(void);
extern "C" ShengAdspChannel *sheng_adsp_channel(const char *, uint32_t, uint32_t, int, const ShengAdspClient *, void *) __attribute__((weak_import));
extern "C" int sheng_adsp_send(ShengAdspChannel *, const void *, uint32_t) __attribute__((weak_import));

extern "C" {
volatile int32_t native_audio_stats[16];
volatile int32_t native_audio_passed;
volatile uint32_t native_audio_amps[YUDI_CS35_AMPS][4];
volatile int32_t native_mic_stats[16];
volatile uint32_t native_mic_regs[16];
volatile int32_t native_mic_capture[8];
volatile uint64_t native_audio_pa;
volatile int32_t native_audio_sync[5] = {0, 0x7fffffff, -0x7fffffff, 0, 0};
volatile uint64_t native_audio_requests[17];
extern volatile int32_t native_audio_service[8];
}

namespace {

constexpr uint32_t kIntentSize = 512;
constexpr uint32_t kIntentCount = 20;
constexpr uint32_t kRing = 16;
constexpr uint32_t kMessage = 128;
constexpr uint32_t kPort = 0x2001;
constexpr uint32_t kRate = SHENG_AUDIO_RATE;
constexpr uint32_t kChannels = SHENG_AUDIO_OUT_CHANNELS;
constexpr uint32_t kPeriodFrames = SHENG_AUDIO_PERIOD_FRAMES;
constexpr uint32_t kPeriodBytes = kPeriodFrames * kChannels * 2;
constexpr uint32_t kSlots = 8;
constexpr uint32_t kBufferBytes = 64 * 1024;
constexpr uint32_t kRingFrames = SHENG_AUDIO_RING_FRAMES;
constexpr uint32_t kInFlight = 4;
constexpr uint32_t kLeadFrames = 30 * kPeriodFrames;
constexpr uint32_t kKeepMs = 5000;
constexpr uint32_t kCapBytes = kPeriodFrames * 2;
constexpr uint32_t kCapOffset = 32 * 1024;
constexpr uint32_t kCapSlots = 8;
constexpr int64_t  kDriftLimit = 3 * kPeriodFrames;

// SM8475 (yudi) verified hardware addresses (capep.dts + yudi-dtbo.dts + MemoryMapLib.c)
constexpr uint64_t kGcc        = 0x00100000ULL;
constexpr uint64_t kTlmm       = 0x0f100000ULL;
constexpr uint64_t kSmmu       = 0x15000000ULL;
constexpr uint64_t kSmmuSize   = 0x000d0000ULL;
constexpr uint64_t kCmdDbPa    = 0x80860000ULL;
constexpr uint64_t kRscDrv2Pa  = 0x17a20000ULL;
constexpr uint64_t kLowBuffer  = 0xfb000000ULL; // inside DXE Heap 0xF8000000..0xFFC00000
constexpr uint16_t kAudioSid   = 0x1801u;       // SM8475 msm-audio-ion SID

// SM8475 QUP2 Wrap 2: se15 (SE0) @ 0x880000, se17 (SE2) @ 0x888000
constexpr uint64_t kSe[2]      = {0x00880000ULL, 0x00888000ULL};
constexpr uint32_t kQup2Vote   = 0x62010u;
constexpr uint32_t kQup2Bits   = 0x5fu; // core(0), s_ahb(1), m_ahb(2), core_2x(3), SE0(4), SE2(6)
constexpr uint32_t kHalts[6]   = {0x33280u, 0x3328cu, 0x2e004u, 0x2e008u, 0x2e00cu, 0x2e274u};
constexpr uint32_t kRcg[2]     = {0x2e014u, 0x2e27cu};
constexpr unsigned kI2sPins[4] = {121, 122, 123, 124}; // mi2s2_sck/data0/ws/data1 func 1
constexpr unsigned kI2cPins[4] = {56, 57, 64, 65};     // qupv3_se15_i2c + qupv3_se17_i2c func 1
constexpr unsigned kAmpRst[8]  = {1, 3, 103, 106, 87, 108, 92, 128};

// SM8475 LPASS DMIC + WCD938x
constexpr uint64_t kLpiTlmm    = 0x03440000ULL;
constexpr uint64_t kTxMacro    = 0x03220000ULL;
constexpr uint64_t kVaMacro    = 0x033f0000ULL;
constexpr uint64_t kSwrVa      = 0x033b0000ULL;
constexpr unsigned kWcdReset   = 43u;

// GENI I2C 400 kHz from 19.2 MHz
constexpr uint32_t kSclCounters = (5u << 20) | (11u << 10) | 22u;
constexpr uint32_t kClkCfg      = (2u << 4) | 1u;

const uint32_t kMicUp[2]   = {YAR_SG_MIC, YAR_SG_CAPTURE};
const uint32_t kMicDown[2] = {YAR_SG_CAPTURE, YAR_SG_MIC};

const int16_t kSine[64] = {
    0, 3212, 6393, 9512, 12539, 15446, 18204, 20787, 23170, 25329, 27245, 28898, 30273, 31356, 32137, 32609,
    32767, 32609, 32137, 31356, 30273, 28898, 27245, 25329, 23170, 20787, 18204, 15446, 12539, 9512, 6393, 3212,
    0, -3212, -6393, -9512, -12539, -15446, -18204, -20787, -23170, -25329, -27245, -28898, -30273, -31356, -32137, -32609,
    -32767, -32609, -32137, -31356, -30273, -28898, -27245, -25329, -23170, -20787, -18204, -15446, -12539, -9512, -6393, -3212
};

// Trivial POD MMIO window (zero constructor/destructor!).
struct RawWin {
    IOMemoryMap *map;
    uintptr_t va;
};

bool openWin(RawWin &w, uint64_t pa, size_t len, IOOptionBits cache = kIOMapInhibitCache) {
    if (w.va) return true;
    const uint64_t mask = static_cast<uint64_t>(PAGE_SIZE) - 1ull;
    const uint64_t off = pa & mask;
    const uint64_t span = (static_cast<uint64_t>(len) + off + mask) & ~mask;
    IODeviceMemory *m = IODeviceMemory::withRange(pa - off, span);
    if (!m) return false;
    w.map = m->map(kIOMapAnywhere | cache);
    m->release();
    w.va = w.map ? static_cast<uintptr_t>(w.map->getVirtualAddress() + off) : 0;
    return w.va != 0;
}

void closeWin(RawWin &w) {
    if (w.map) { w.map->release(); w.map = nullptr; }
    w.va = 0;
}

inline uint32_t rd32(uintptr_t base, uint32_t reg) {
    uint32_t v = *reinterpret_cast<volatile uint32_t *>(base + reg);
    __asm__ volatile("dmb oshld" ::: "memory");
    return v;
}

inline void wr32(uintptr_t base, uint32_t reg, uint32_t val) {
    *reinterpret_cast<volatile uint32_t *>(base + reg) = val;
    __asm__ volatile("dsb sy" ::: "memory");
}

void cacheClean(const void *p, size_t len) {
    uint64_t ctr = 0;
    __asm__ volatile("mrs %0, ctr_el0" : "=r"(ctr));
    const size_t line = 4u << ((ctr >> 16) & 15);
    for (uintptr_t a = reinterpret_cast<uintptr_t>(p) & ~(line - 1), end = reinterpret_cast<uintptr_t>(p) + len;
         a < end; a += line) {
        __asm__ volatile("dc cvac, %0" :: "r"(a) : "memory");
    }
    __asm__ volatile("dsb sy" ::: "memory");
}

uint32_t ioRd(void *ctx, uint32_t reg) { return rd32(reinterpret_cast<uintptr_t>(ctx), reg); }
void ioWr(void *ctx, uint32_t reg, uint32_t val) { wr32(reinterpret_cast<uintptr_t>(ctx), reg, val); }
uint64_t nowMs() { uint64_t ns = 0; absolutetime_to_nanoseconds(mach_absolute_time(), &ns); return ns / 1000000ULL; }
void fail(int step) { native_audio_stats[0] = -step; }
void stage(int step) { native_audio_stats[0] = step; }

// Trivial POD state — zero global C++ destructors!
struct YudiAudioState {
    RawWin gcc, tlmm, smmu, se[2], low, lpi, txm, vam, swr;
    GeniI2c bus[2];
    uint8_t *bufferVa;
    uint64_t bufferPa;
    uint64_t dspAddr;
    ShengAdspChannel *channel;
    IOLock *lock;
    IOSimpleLock *ringLock;
    struct { uint32_t length; uint8_t data[kMessage]; } ring[kRing];
    uint32_t ringHead, ringCount, token, handle;
    volatile uint32_t up;
    uint32_t mode, toneMs, atten, gainDb, sdLine, micDma;
    uint32_t smmuApproved, doReset;
    IOBufferMemoryDescriptor *control, *outRing, *inRing;
    ShengAudioControl *ctl;
    int16_t *out;
    int16_t *in;
    volatile uint32_t want;
    volatile uint32_t serving;
    bool running, statusRead, tone, bitClock, micReady, capturing, classesLoaded;
    uint64_t next, done, first, stopAsked;
    uint32_t inFlight;
    uint64_t capNext, capDone, capPos;
    uint32_t capInFlight;
    int64_t baseLead, baseCapture;
    uint8_t swrCmdId;
};

YudiAudioState gAudio;
volatile uint32_t gAudioLaunched = 0;

void tlmmCfg(unsigned gpio, uint32_t cfg, int outVal) {
    const uint32_t off = gpio * 0x1000u;
    const uint32_t old = rd32(gAudio.tlmm.va, off);
    uint32_t v = (old & ~0x3ffu) | (cfg & 0x3ffu);
    if (old & (1u << 11)) v |= (1u << 12); // claim EGPIO if advertised
    if (outVal >= 0) wr32(gAudio.tlmm.va, off + 4, outVal ? 2u : 0u);
    wr32(gAudio.tlmm.va, off, v);
    if (outVal >= 0) wr32(gAudio.tlmm.va, off + 4, outVal ? 2u : 0u);
}

void dspState(void *, int up) {
    __atomic_store_n(&gAudio.up, up ? 1u : 0u, __ATOMIC_RELEASE);
    IOLockWakeup(gAudio.lock, &gAudio.ringCount, false);
}

void dspReceive(void *, const uint8_t *data, uint32_t length) {
    IOSimpleLockLock(gAudio.ringLock);
    if (gAudio.ringCount < kRing) {
        auto &slot = gAudio.ring[(gAudio.ringHead + gAudio.ringCount) % kRing];
        slot.length = length < kMessage ? length : kMessage;
        memcpy(slot.data, data, slot.length);
        gAudio.ringCount++;
    }
    IOSimpleLockUnlock(gAudio.ringLock);
    IOLockWakeup(gAudio.lock, &gAudio.ringCount, false);
}

bool nextAnswer(YArAnswer &a, uint32_t ms) {
    const uint64_t end = nowMs() + ms;
    for (;;) {
        uint8_t data[kMessage];
        uint32_t length = 0;
        IOSimpleLockLock(gAudio.ringLock);
        if (gAudio.ringCount) {
            auto &slot = gAudio.ring[gAudio.ringHead];
            length = slot.length;
            memcpy(data, slot.data, length);
            gAudio.ringHead = (gAudio.ringHead + 1) % kRing;
            gAudio.ringCount--;
        }
        IOSimpleLockUnlock(gAudio.ringLock);
        if (length) {
            if (yar_parse(data, length, &a) == YArBad) continue;
            native_audio_stats[2] = native_audio_stats[2] + 1;
            native_audio_stats[12] = (int32_t)a.opcode;
            return true;
        }
        const uint64_t now = nowMs();
        if (now >= end) return false;
        uint64_t deadline = 0;
        clock_interval_to_deadline((uint32_t)(end - now), kMillisecondScale, &deadline);
        IOLockLock(gAudio.lock);
        if (!gAudio.ringCount) IOLockSleepDeadline(gAudio.lock, &gAudio.ringCount, deadline, THREAD_UNINT);
        IOLockUnlock(gAudio.lock);
    }
}

bool sendPkt(const uint8_t *pkt, uint32_t len) {
    return len && sheng_adsp_send && sheng_adsp_send(gAudio.channel, pkt, len) == 0;
}

void handle(const YArAnswer &a);

bool command(uint32_t len, const uint8_t *pkt, uint32_t opcode) {
    if (!sendPkt(pkt, len)) return false;
    YArAnswer a;
    const uint64_t end = nowMs() + 2000;
    while (nowMs() < end) {
        if (!nextAnswer(a, 2000)) break;
        if (a.opcode == YAR_OP_MEM_MAP_DONE && opcode == YAR_OP_MEM_MAP) {
            gAudio.handle = a.handle;
            native_audio_stats[3] = (int32_t)a.handle;
            return a.handle != 0;
        }
        if (a.opcode == GPR_OP_BASIC_RESULT && a.result_opcode == opcode) {
            native_audio_stats[1] = (int32_t)a.status;
            if (opcode == YAR_OP_MEM_MAP && a.status == 0) continue; // wait for MEM_MAP_DONE
            return a.status == 0;
        }
        if ((a.opcode == YAR_OP_PRM_REQUEST_DONE && opcode == YAR_OP_PRM_REQUEST) ||
            (a.opcode == YAR_OP_PRM_RELEASE_DONE && opcode == YAR_OP_PRM_RELEASE)) {
            native_mic_stats[1] = (int32_t)a.status;
            return a.status == 0;
        }
        if (gAudio.serving && (a.opcode == YAR_OP_WRITE_DONE || a.opcode == YAR_OP_READ_DONE)) {
            handle(a);
            native_audio_passed = native_audio_passed + 1;
        }
    }
    native_audio_stats[1] = -60;
    return false;
}

// Retry the Apps SMMU lock so a back-to-back wifi/audio start does not fail with st=-11.
class SmmuRetryGuard {
    bool held;
public:
    SmmuRetryGuard() : held(false) {
        if (!sm8550_apps_smmu_lock) {
            held = true;
            return;
        }
        if (!sm8550_apps_smmu_unlock) return;
        for (unsigned attempt = 0; attempt < 30u; ++attempt) {
            if (sm8550_apps_smmu_lock()) {
                held = true;
                return;
            }
            if (attempt + 1u < 30u) IOSleep(100);
        }
    }
    ~SmmuRetryGuard() {
        if (held && sm8550_apps_smmu_unlock) sm8550_apps_smmu_unlock();
    }
    bool ready() const { return held; }
    SmmuRetryGuard(const SmmuRetryGuard &) = delete;
    SmmuRetryGuard &operator=(const SmmuRetryGuard &) = delete;
};

// SM8475 Apps SMMU SID 0x1801 physical pass-through (strictly opt-in!).
bool setupSmmu() {
    if (!gAudio.smmuApproved) {
        native_audio_stats[9] = 0x534b4950; // "SKIP" (requires explicit audio-smmu=1 approval)
        return true;
    }
    if (!openWin(gAudio.smmu, kSmmu, kSmmuSize)) return false;
    SmmuRetryGuard smmuGuard;
    if (!smmuGuard.ready()) return false;

    const uintptr_t s = gAudio.smmu.va;
    const uint32_t idr0 = rd32(s, 0x20), idr1 = rd32(s, 0x24), idr2 = rd32(s, 0x28);
    if (!(idr0 & (1u << 30)) || !(idr2 & (1u << 12))) { native_audio_stats[9] = -1; return false; }
    unsigned count = idr0 & 255u;
    if (count > 120u) count = 120u;
    const unsigned banks = idr1 & 255u;
    const unsigned pages = 1u << (((idr1 >> 28) & 7u) + 1u);
    if ((idr1 >> 31) || !count || pages > 128u || banks < 2u || banks > 128u || (pages + banks) * 4096u > kSmmuSize) {
        native_audio_stats[9] = -2;
        return false;
    }
    // SM8475 (yudi): only non-secure context banks < 28 are accessible from EL1 (top banks are TZ/HYP).
    uint64_t used[2] = {};
    unsigned slot = 0xffffffffu;
    unsigned bank = 0xffffffffu;
    bool reuse = false;
    for (unsigned i = 0; i < count; ++i) {
        const uint32_t smr = rd32(s, 0x800u + 4u * i);
        if (!(smr & 0x80000000u)) {
            if (i >= 78u && i <= 119u && slot == 0xffffffffu) slot = i;
            continue;
        }
        const uint32_t s2cr = rd32(s, 0xc00u + 4u * i);
        if (((s2cr >> 16) & 3u) == 0u) used[(s2cr & 127u) / 64u] |= 1ULL << ((s2cr & 127u) % 64u);
        const uint32_t mask = (smr >> 16) & 0x7fffu;
        if (((smr ^ kAudioSid) & 0xffffu & ~mask) == 0) {
            if (mask || (((s2cr >> 16) & 3u) != 0u)) { native_audio_stats[9] = -3; return false; }
            slot = i;
            bank = s2cr & 127u;
            reuse = true;
            break;
        }
    }
    if (slot == 0xffffffffu) {
        for (unsigned i = 0; i < count; ++i) {
            if (!(rd32(s, 0x800u + 4u * i) & 0x80000000u)) { slot = i; break; }
        }
    }
    if (slot == 0xffffffffu) { native_audio_stats[9] = -4; return false; }
    if (bank == 0xffffffffu) {
        for (unsigned b = 21u; b < banks && b < 28u; ++b) {
            if ((used[b / 64u] >> (b % 64u)) & 1ULL) continue;
            if (rd32(s, (pages + b) * 4096u) & 1u) continue;
            bank = b;
            break;
        }
    }
    if (bank == 0xffffffffu || bank >= 28u) { native_audio_stats[9] = -9; return false; }

    const uint32_t cb = (pages + bank) * 4096u;
    const uint32_t sctlr = rd32(s, cb);
    const uint32_t cbar = rd32(s, 0x1000u + 4u * bank);
    const uint32_t cba2r = rd32(s, 0x1800u + 4u * bank);
    const bool ready = (sctlr == 0u && cbar == 0x10000u && (cba2r & 1u) != 0u);
    if ((sctlr & 1u) != 0u) { native_audio_stats[9] = -5; return false; }
    if (!ready) {
        wr32(s, cb, 0u);
        wr32(s, 0x1800u + 4u * bank, 1u);
        wr32(s, 0x1000u + 4u * bank, 0x10000u);
    }
    if (rd32(s, cb) != 0u || rd32(s, 0x1800u + 4u * bank) != 1u || rd32(s, 0x1000u + 4u * bank) != 0x10000u) {
        native_audio_stats[9] = -6;
        return false;
    }
    if (!reuse) {
        wr32(s, 0xc00u + 4u * slot, bank);
        if (rd32(s, 0xc00u + 4u * slot) != bank) { native_audio_stats[9] = -7; return false; }
        wr32(s, 0x800u + 4u * slot, 0x80000000u | kAudioSid);
    }
    if (rd32(s, 0x800u + 4u * slot) != (0x80000000u | kAudioSid) || rd32(s, 0xc00u + 4u * slot) != bank) {
        native_audio_stats[9] = -8;
        return false;
    }
    native_audio_stats[9] = (int32_t)(1u | (slot << 8) | (bank << 16));
    return true;
}

bool setupBuffer() {
    uint64_t pa = kLowBuffer;
    (void)PE_parse_boot_argn("audio-pa", &pa, sizeof pa);
    if ((pa & 0xfffULL) || pa + kBufferBytes > 0x100000000ULL) return false;
    if (!openWin(gAudio.low, pa, kBufferBytes, kIOMapWriteCombineCache)) return false;
    gAudio.bufferPa = pa;
    gAudio.dspAddr = pa | (1ULL << 32);
    gAudio.bufferVa = reinterpret_cast<uint8_t *>(gAudio.low.va);
    native_audio_pa = pa;
    volatile uint32_t *p32 = reinterpret_cast<volatile uint32_t *>(gAudio.bufferVa);
    for (uint32_t i = 0; i < kBufferBytes / 4u; ++i) p32[i] = 0u;
    return true;
}

bool setupShared() {
    const IOOptionBits shared = static_cast<IOOptionBits>(kIODirectionInOut) | static_cast<IOOptionBits>(kIOMemoryKernelUserShared);
    const size_t page = PAGE_SIZE;
    auto roundPage = [=](size_t bytes) { return (bytes + page - 1u) & ~(page - 1u); };
    const size_t ctlBytes = roundPage(4096u);
    const size_t outBytes = roundPage(kRingFrames * SHENG_AUDIO_OUT_CHANNELS * 2u);
    const size_t inBytes  = roundPage(kRingFrames * SHENG_AUDIO_IN_CHANNELS * 2u);
    gAudio.control = IOBufferMemoryDescriptor::inTaskWithOptions(kernel_task, shared, ctlBytes, page);
    gAudio.outRing = IOBufferMemoryDescriptor::inTaskWithOptions(kernel_task, shared, outBytes, page);
    gAudio.inRing  = IOBufferMemoryDescriptor::inTaskWithOptions(kernel_task, shared, inBytes, page);
    if (!gAudio.control || !gAudio.outRing || !gAudio.inRing) return false;
    gAudio.ctl = static_cast<ShengAudioControl *>(gAudio.control->getBytesNoCopy());
    gAudio.out = static_cast<int16_t *>(gAudio.outRing->getBytesNoCopy());
    gAudio.in  = static_cast<int16_t *>(gAudio.inRing->getBytesNoCopy());
    memset(gAudio.ctl, 0, ctlBytes);
    memset(gAudio.out, 0, outBytes);
    memset(gAudio.in,  0, inBytes);
    mach_timebase_info_data_t tb;
    clock_timebase_info(&tb);
    ShengAudioControl *c = gAudio.ctl;
    c->rate = kRate;
    c->out_channels = SHENG_AUDIO_OUT_CHANNELS;
    c->in_channels = SHENG_AUDIO_IN_CHANNELS;
    c->period_frames = kPeriodFrames;
    c->ring_frames = kRingFrames;
    c->lead_frames = kLeadFrames;
    c->ticks_per_frame_q32 = (uint64_t)(((__uint128_t)1000000000ULL * tb.denom << 32) / ((uint64_t)kRate * tb.numer));
    c->out_anchor_host = mach_absolute_time();
    c->in_anchor_host = c->out_anchor_host;
    c->version = SHENG_AUDIO_VERSION;
    __atomic_store_n(&c->magic, SHENG_AUDIO_MAGIC, __ATOMIC_RELEASE);
    return true;
}

bool setupPins() {
    if (!openWin(gAudio.tlmm, kTlmm, 0xd0000)) return false;
    // Tertiary MI2S: GPIO 121..124 func 1, 8 mA
    for (unsigned g : kI2sPins) tlmmCfg(g, (1u << 2) | (3u << 6), -1);
    // QUP2 SE0 (56/57) + SE2 (64/65) I2C: func 1, pull-up
    for (unsigned g : kI2cPins) tlmmCfg(g, (1u << 2) | 3u, -1);
    if (gAudio.doReset) {
        for (unsigned g : kAmpRst) tlmmCfg(g, (1u << 9), 0);
        IOSleep(2);
        for (unsigned g : kAmpRst) tlmmCfg(g, (1u << 9), 1);
        IOSleep(4);
    }
    return true;
}

bool setupClocks() {
    if (!openWin(gAudio.gcc, kGcc, 0x80000)) return false;
    wr32(gAudio.gcc.va, kQup2Vote, rd32(gAudio.gcc.va, kQup2Vote) | kQup2Bits);
    bool ok = false;
    for (unsigned i = 0; i < 2000 && !ok; ++i) {
        ok = true;
        for (uint32_t reg : kHalts) {
            const uint32_t v = rd32(gAudio.gcc.va, reg);
            if ((v & 0x80000000u) && !(v & 2u)) ok = false;
        }
        if (!ok) IODelay(10);
    }
    return ok;
}

bool setupBus(unsigned b) {
    if (!openWin(gAudio.se[b], kSe[b], 0x4000)) return false;
    const uintptr_t se = gAudio.se[b].va;
    const uint32_t proto = (rd32(se, GENI_FW_REVISION) >> 8) & 0xffu;
    native_audio_stats[10 + b] = (int32_t)((proto << 24) | (rd32(se, GENI_CLK_CFG) & 0xffffffu));
    if (proto != GENI_PROTO_I2C) return false;
    if (!(rd32(se, GENI_CLK_CFG) & 1u) || !rd32(se, GENI_SCL_COUNTERS)) {
        // Find 19.2 MHz DFS level in RCG perf table (exact match to YudiHwProbe.cpp)
        unsigned level = 0xffu;
        for (unsigned l = 0; l < TB_DFS_LEVELS && level == 0xffu; ++l) {
            const uint64_t hz = tb_dfs_level_hz(rd32(gAudio.gcc.va, kRcg[b] + TB_RCG_PERF_CFG(l)),
                                                rd32(gAudio.gcc.va, kRcg[b] + TB_RCG_PERF_M(l)),
                                                rd32(gAudio.gcc.va, kRcg[b] + TB_RCG_PERF_N(l)));
            if (hz == 19200000ULL) level = l;
        }
        if (level == 0xffu) return false;
        wr32(se, 0x28, rd32(se, 0x28) | 0x7fu);
        wr32(se, 0xe30, rd32(se, 0xe30) | 0xfu);
        wr32(se, 0x24, 0x7fu);
        wr32(se, 0x20, 1u);
        wr32(se, 0xe18, 0u);
        wr32(se, 0x7c, level);
        wr32(se, GENI_CLK_CFG, kClkCfg);
        wr32(se, GENI_SCL_COUNTERS, kSclCounters);
    }
    const GeniIo io = {ioRd, ioWr, reinterpret_cast<void *>(se)};
    uint32_t config = 0;
    if (geni_i2c_prepare(&gAudio.bus[b], &io, 0x40, &config)) return false;
    native_audio_stats[10 + b] = (int32_t)config;
    return true;
}

bool transferI2c(unsigned b, uint8_t addr, const YCs35Action &act, uint32_t *val) {
    GeniI2c &g = gAudio.bus[b];
    g.address = addr;
    const int started = act.read_length
        ? geni_i2c_start_read_bytes(&g, act.bytes, act.length, act.read_length)
        : geni_i2c_start_write_bytes(&g, act.bytes, act.length);
    if (started) return false;
    for (int left = 3; left > 0; ) {
        for (unsigned i = 0; i < 1000; ++i) {
            const int r = geni_i2c_poll(&g);
            if (r == GeniDone) { if (val) *val = ycs35_wire_value(g.rx); return true; }
            if (r == GeniFailed) { native_audio_stats[13] = native_audio_stats[13] + 1; return false; }
            IODelay(20);
        }
        if (geni_i2c_timeout(&g) != GeniPending) break;
        --left;
    }
    native_audio_stats[13] = native_audio_stats[13] + 1;
    return false;
}

bool runProgram(unsigned amp, const YCs35Step *steps, unsigned count, YCs35Run &run) {
    const unsigned b = ycs35_bus(amp);
    const uint8_t addr = ycs35_addr(amp);
    ycs35_run_start(&run, steps, count);
    for (;;) {
        YCs35Action act;
        const int k = ycs35_run_next(&run, &act);
        if (k == YCs35Finished) return true;
        if (k == YCs35Wait) { IOSleep(act.delay_ms); continue; }
        uint32_t val = 0;
        if (!transferI2c(b, addr, act, &val)) return false;
        ycs35_run_result(&run, val);
    }
}

bool setupAmps() {
    YCs35Step steps[YUDI_CS35_MAX_STEPS];
    YCs35Run run;
    int32_t found = 0;
    for (unsigned amp = 0; amp < YUDI_CS35_AMPS; ++amp) {
        const unsigned n = ycs35_init_program(steps, ycs35_slot(amp), gAudio.gainDb);
        if (!runProgram(amp, steps, n, run)) continue;
        native_audio_amps[amp][0] = run.reads[0];
        native_audio_amps[amp][1] = run.reads[1];
        found |= (1 << amp);
    }
    native_audio_stats[6] = found;
    return found != 0;
}

void readAmpStatus() {
    YCs35Step steps[YUDI_CS35_MAX_STEPS];
    YCs35Run run;
    int32_t locked = 0, errors = 0;
    for (unsigned amp = 0; amp < YUDI_CS35_AMPS; ++amp) {
        if (!(native_audio_stats[6] & (1 << amp))) continue;
        const unsigned n = ycs35_status_program(steps);
        if (!runProgram(amp, steps, n, run)) continue;
        native_audio_amps[amp][2] = run.reads[0];
        native_audio_amps[amp][3] = run.reads[1];
        if (run.reads[1] & YCS35_EINT2_PLL_LOCK) locked |= (1 << amp);
        if (run.reads[0] & YCS35_EINT1_ERRORS) errors |= (1 << amp);
    }
    native_audio_stats[7] = locked;
    native_audio_stats[8] = errors;
}

void powerUpAmps() {
    YCs35Step steps[YUDI_CS35_MAX_STEPS];
    YCs35Run run;
    for (unsigned amp = 0; amp < YUDI_CS35_AMPS; ++amp) {
        if (native_audio_stats[6] & (1 << amp))
            (void)runProgram(amp, steps, ycs35_power_up_program(steps), run);
    }
}

void powerDownAmps() {
    YCs35Step steps[YUDI_CS35_MAX_STEPS];
    YCs35Run run;
    for (unsigned amp = 0; amp < YUDI_CS35_AMPS; ++amp) {
        if (native_audio_stats[6] & (1 << amp))
            (void)runProgram(amp, steps, ycs35_power_down_program(steps), run);
    }
}

bool waitUp(uint32_t ms) {
    const uint64_t end = nowMs() + ms;
    while (!__atomic_load_n(&gAudio.up, __ATOMIC_ACQUIRE)) {
        if (nowMs() >= end) return false;
        IOSleep(10);
    }
    return true;
}

bool dspReady() {
    uint8_t b[GPR_MAX_PACKET];
    for (unsigned q = 0; q < 100; ++q) {
        const GprPacket pkt = {
            .dst_domain = GPR_DOMAIN_ADSP, .src_domain = GPR_DOMAIN_APPS,
            .src_port = kPort, .dst_port = GPR_PORT_APM,
            .token = ++gAudio.token, .opcode = GPR_OP_APM_GET_SPF_STATE
        };
        if (sendPkt(b, gpr_encode(b, sizeof b, &pkt, nullptr, 0))) {
            const uint64_t end = nowMs() + 1000;
            YArAnswer a;
            while (nowMs() < end && nextAnswer(a, 1000)) {
                if (a.opcode == GPR_OP_APM_SPF_STATE) {
                    native_audio_stats[1] = (int32_t)a.status;
                    if (a.status == 1) return true;
                    break;
                }
                if (a.opcode == GPR_OP_BASIC_RESULT && a.result_opcode == GPR_OP_APM_GET_SPF_STATE) {
                    native_audio_stats[1] = (int32_t)a.status;
                    break;
                }
            }
        }
        IOSleep(100);
    }
    fail(51);
    return false;
}

void setBitClock(bool enable) {
    if (gAudio.bitClock == enable) return;
    uint8_t b[GPR_MAX_PACKET];
    // 48 kHz * 16-bit * 2 channels = 1.536 MHz BCLK on SM8475 Tertiary MI2S
    const uint32_t n = yar_prm_clock(b, sizeof b, YAR_PRM_IID, ++gAudio.token,
                                     YAR_CLK_TER_MI2S_IBIT, enable ? 1536000u : 0u, 1u);
    if (command(n, b, enable ? YAR_OP_PRM_REQUEST : YAR_OP_PRM_RELEASE)) {
        gAudio.bitClock = enable;
    }
}

bool openGraphs() {
    uint8_t b[GPR_MAX_PACKET];
    const YArFormat f = {kRate, 16, kChannels};
    if (!command(yar_open_speaker_device(b, sizeof b, kPort, ++gAudio.token), b, YAR_OP_GRAPH_OPEN)) { fail(54); return false; }
    if (!command(yar_config_speaker_device(b, sizeof b, kPort, ++gAudio.token, &f, gAudio.sdLine), b, YAR_OP_SET_CFG)) { fail(55); return false; }
    if (!command(yar_open_playback_stream(b, sizeof b, kPort, ++gAudio.token), b, YAR_OP_GRAPH_OPEN)) { fail(56); return false; }
    if (!command(yar_config_playback_stream(b, sizeof b, kPort, ++gAudio.token, &f), b, YAR_OP_SET_CFG)) { fail(57); return false; }
    if (!command(yar_config_playback_shmem(b, sizeof b, kPort, ++gAudio.token, &f), b, YAR_OP_SET_CFG)) { fail(58); return false; }
    if (gAudio.smmuApproved) {
        if (!command(yar_map(b, sizeof b, kPort, ++gAudio.token, gAudio.dspAddr, kBufferBytes), b, YAR_OP_MEM_MAP)) { fail(53); return false; }
    }
    return true;
}

void notePeak(const int16_t *p, uint32_t count, unsigned shift) {
    int32_t peak = 0;
    for (uint32_t i = 0; i < count; ++i) {
        const int32_t v = p[i] < 0 ? -p[i] : p[i];
        if (v > peak) peak = v;
    }
    if (peak > 0x7fff) peak = 0x7fff;
    const uint32_t now = (uint32_t)native_audio_service[7];
    const uint32_t mine = (now >> shift) & 0xffffu;
    if ((uint32_t)peak > mine)
        native_audio_service[7] = (int32_t)((now & ~(0xffffu << shift)) | ((uint32_t)peak << shift));
}

uint64_t framesNow() {
    const uint64_t now = mach_absolute_time(), anchor = gAudio.ctl->out_anchor_host;
    return now > anchor ? (uint64_t)(((__uint128_t)(now - anchor) << 32) / gAudio.ctl->ticks_per_frame_q32) : 0;
}

void syncPlayback() {
    const uint64_t now = framesNow(), played = gAudio.done - gAudio.first;
    const int64_t lead = (int64_t)(gAudio.next * kPeriodFrames) - (int64_t)now;
    if (played < 2 * kInFlight) return;
    if (played == 2 * kInFlight) {
        gAudio.baseLead = lead;
        native_audio_sync[4] = (int32_t)lead;
        const int64_t want = lead + 2 * (int64_t)kPeriodFrames;
        gAudio.ctl->lead_frames = (uint32_t)(want < (int64_t)kLeadFrames ? kLeadFrames : (want > 24000 ? 24000 : want));
        return;
    }
    const int64_t drift = lead - gAudio.baseLead;
    if (drift < native_audio_sync[1]) native_audio_sync[1] = (int32_t)drift;
    if (drift > native_audio_sync[2]) native_audio_sync[2] = (int32_t)drift;
    if (drift > kDriftLimit || drift < -kDriftLimit) {
        gAudio.next = (uint64_t)((int64_t)now + gAudio.baseLead + kPeriodFrames / 2) / kPeriodFrames;
        native_audio_sync[0] = native_audio_sync[0] + 1;
    }
}

void syncCapture() {
    const int64_t gap = (int64_t)framesNow() - (int64_t)gAudio.capPos;
    if (gAudio.capDone < 2 * kInFlight) return;
    if (gAudio.capDone == 2 * kInFlight) { gAudio.baseCapture = gap; return; }
    if (gap - gAudio.baseCapture > kDriftLimit || gAudio.baseCapture - gap > kDriftLimit) {
        gAudio.capPos = (uint64_t)((int64_t)gAudio.capPos + gap - gAudio.baseCapture);
        native_audio_sync[3] = native_audio_sync[3] + 1;
    }
}

bool submit(uint64_t n) {
    if (!gAudio.handle) return false;
    uint8_t b[GPR_MAX_PACKET];
    const uint32_t slot = (uint32_t)(n % kSlots);
    int16_t *dst = reinterpret_cast<int16_t *>(gAudio.bufferVa + slot * kPeriodBytes);
    const uint32_t at = (uint32_t)((n * kPeriodFrames) % kRingFrames);
    const uint32_t head = (kRingFrames - at < kPeriodFrames) ? (kRingFrames - at) : kPeriodFrames;
    memcpy(dst, gAudio.out + at * kChannels, head * kChannels * 2);
    if (head < kPeriodFrames) memcpy(dst + head * kChannels, gAudio.out, (kPeriodFrames - head) * kChannels * 2);
    if (!gAudio.tone) {
        memset(gAudio.out + at * kChannels, 0, head * kChannels * 2);
        if (head < kPeriodFrames) memset(gAudio.out, 0, (kPeriodFrames - head) * kChannels * 2);
        notePeak(dst, kPeriodFrames * kChannels, 0);
    }
    cacheClean(dst, kPeriodBytes);
    if (!sendPkt(b, yar_write(b, sizeof b, kPort, (uint32_t)n, gAudio.dspAddr + slot * kPeriodBytes, gAudio.handle, kPeriodBytes)))
        return false;
    native_audio_stats[4] = native_audio_stats[4] + 1;
    gAudio.inFlight++;
    return true;
}

bool graphs(uint32_t opcode) {
    uint8_t b[GPR_MAX_PACKET];
    const uint32_t first = (opcode == YAR_OP_GRAPH_STOP) ? YAR_SG_PLAY : YAR_SG_SPEAKER;
    const uint32_t second = (first == YAR_SG_PLAY) ? YAR_SG_SPEAKER : YAR_SG_PLAY;
    const bool a = command(yar_graph_command(b, sizeof b, kPort, ++gAudio.token, opcode, first), b, opcode);
    const bool c = command(yar_graph_command(b, sizeof b, kPort, ++gAudio.token, opcode, second), b, opcode);
    return a && c;
}

void startOutput() {
    if (gAudio.running || !gAudio.handle) return;
    setBitClock(true);
    powerUpAmps();
    if (!graphs(YAR_OP_GRAPH_PREPARE) || !graphs(YAR_OP_GRAPH_START)) {
        powerDownAmps();
        setBitClock(false);
        return;
    }
    ShengAudioControl *c = gAudio.ctl;
    if (!gAudio.tone) memset(gAudio.out, 0, kRingFrames * kChannels * 2);
    gAudio.next = gAudio.done = gAudio.first = (framesNow() + kPeriodFrames - 1) / kPeriodFrames;
    c->out_frames = 0;
    gAudio.inFlight = 0;
    gAudio.statusRead = false;
    gAudio.running = true;
    while (gAudio.inFlight < kInFlight && submit(gAudio.next)) gAudio.next++;
    __atomic_or_fetch(&c->state, ShengAudioOutputRunning, __ATOMIC_ACQ_REL);
    native_audio_stats[14] = native_audio_stats[14] + 1;
}

void stopOutput() {
    if (!gAudio.running) return;
    gAudio.running = false;
    graphs(YAR_OP_GRAPH_STOP);
    powerDownAmps();
    setBitClock(false);
    __atomic_and_fetch(&gAudio.ctl->state, ~static_cast<uint32_t>(ShengAudioOutputRunning), __ATOMIC_ACQ_REL);
    native_audio_stats[14] = native_audio_stats[14] + (1 << 16);
}

bool askCapture(uint64_t n) {
    if (!gAudio.handle) return false;
    uint8_t b[GPR_MAX_PACKET];
    const uint32_t slot = (uint32_t)(n % kCapSlots);
    if (!sendPkt(b, yar_read(b, sizeof b, kPort, (uint32_t)n, gAudio.dspAddr + kCapOffset + slot * kCapBytes, gAudio.handle, kCapBytes)))
        return false;
    gAudio.capInFlight++;
    return true;
}

void startInput() {
    if (gAudio.capturing || !gAudio.micReady || !gAudio.handle) return;
    uint8_t b[GPR_MAX_PACKET];
    for (uint32_t sg : kMicUp) command(yar_graph_command(b, sizeof b, kPort, ++gAudio.token, YAR_OP_GRAPH_PREPARE, sg), b, YAR_OP_GRAPH_PREPARE);
    for (uint32_t sg : kMicUp) {
        if (!command(yar_graph_command(b, sizeof b, kPort, ++gAudio.token, YAR_OP_GRAPH_START, sg), b, YAR_OP_GRAPH_START))
            return;
    }
    ShengAudioControl *c = gAudio.ctl;
    gAudio.capPos = framesNow();
    c->in_written = gAudio.capPos;
    c->in_frames = 0;
    memset(gAudio.in, 0, kRingFrames * 2);
    gAudio.capNext = gAudio.capDone = 0;
    gAudio.capInFlight = 0;
    gAudio.capturing = true;
    while (gAudio.capInFlight < kInFlight && askCapture(gAudio.capNext)) gAudio.capNext++;
    __atomic_or_fetch(&c->state, ShengAudioInputRunning, __ATOMIC_ACQ_REL);
    native_audio_stats[14] = native_audio_stats[14] + (1 << 8);
}

void stopInput() {
    if (!gAudio.capturing) return;
    gAudio.capturing = false;
    uint8_t b[GPR_MAX_PACKET];
    for (uint32_t sg : kMicDown) command(yar_graph_command(b, sizeof b, kPort, ++gAudio.token, YAR_OP_GRAPH_STOP, sg), b, YAR_OP_GRAPH_STOP);
    __atomic_and_fetch(&gAudio.ctl->state, ~static_cast<uint32_t>(ShengAudioInputRunning), __ATOMIC_ACQ_REL);
    native_audio_stats[14] = native_audio_stats[14] + (1 << 24);
}

void captured(const YArAnswer &a) {
    if (gAudio.capInFlight) gAudio.capInFlight--;
    const uint32_t slot = (uint32_t)((a.address - (gAudio.dspAddr + kCapOffset)) / kCapBytes) % kCapSlots;
    const uint32_t offset = a.offset < kCapBytes ? (a.offset & ~1u) : 0;
    const uint32_t bytes = a.data_bytes < (kCapBytes - offset) ? a.data_bytes : (kCapBytes - offset);
    const int16_t *src = reinterpret_cast<const int16_t *>(gAudio.bufferVa + kCapOffset + slot * kCapBytes + offset);
    const uint32_t count = bytes / 2;
    syncCapture();
    const uint64_t t = gAudio.capPos;
    for (uint32_t i = 0; i < count; ++i) gAudio.in[(t + i) % kRingFrames] = src[i];
    if (count) notePeak(src, count, 16);
    gAudio.capPos = t + count;
    gAudio.ctl->in_written = gAudio.capPos;
    gAudio.capDone++;
    gAudio.ctl->in_frames = gAudio.ctl->in_frames + count;
    native_mic_capture[3] = native_mic_capture[3] + 1;
    if (gAudio.capturing) {
        while (gAudio.capInFlight < kInFlight && askCapture(gAudio.capNext)) gAudio.capNext++;
    }
}

void handle(const YArAnswer &a) {
    if (a.opcode == YAR_OP_WRITE_DONE) {
        native_audio_stats[5] = native_audio_stats[5] + 1;
        if (a.status) native_audio_stats[1] = (int32_t)a.status;
        if (gAudio.inFlight) gAudio.inFlight--;
        gAudio.done++;
        gAudio.ctl->out_frames = (gAudio.done - gAudio.first) * kPeriodFrames;
        if (gAudio.running) {
            if (!gAudio.tone) syncPlayback();
            while (gAudio.inFlight < kInFlight && submit(gAudio.next)) gAudio.next++;
        }
        if (gAudio.running && !gAudio.statusRead && gAudio.done - gAudio.first == 10) {
            readAmpStatus();
            gAudio.statusRead = true;
        }
    } else if (a.opcode == YAR_OP_READ_DONE) {
        captured(a);
    } else if (a.opcode == GPR_OP_BASIC_RESULT && a.status) {
        native_audio_stats[1] = (int32_t)a.status;
    }
}

void serve(uint32_t ms) {
    const uint64_t end = ms ? nowMs() + ms : 0;
    for (;;) {
        const uint32_t want = __atomic_load_n(&gAudio.want, __ATOMIC_ACQUIRE);
        if (!ms) {
            if (want & ShengAudioOutputRunning) {
                gAudio.stopAsked = 0;
                if (!gAudio.running) startOutput();
            } else if (gAudio.running && !gAudio.stopAsked) {
                gAudio.stopAsked = nowMs();
            } else if (gAudio.running && nowMs() - gAudio.stopAsked >= kKeepMs) {
                gAudio.stopAsked = 0;
                stopOutput();
            }
            if ((want & ShengAudioInputRunning) && !gAudio.capturing) startInput();
            if (!(want & ShengAudioInputRunning) && gAudio.capturing) stopInput();
        }
        YArAnswer a;
        if (nextAnswer(a, (gAudio.running || gAudio.capturing) ? 100 : 1000)) handle(a);
        if (end && nowMs() >= end) return;
    }
}

void playTone() {
    if (!gAudio.handle) return;
    const unsigned shift = gAudio.atten / 6 > 15 ? 15 : gAudio.atten / 6;
    for (uint32_t i = 0; i < kRingFrames; ++i)
        gAudio.out[2 * i] = gAudio.out[2 * i + 1] = (int16_t)(kSine[i % 64] >> shift);
    gAudio.tone = true;
    startOutput();
    serve(gAudio.toneMs);
    memset(gAudio.out, 0, kRingFrames * kChannels * 2);
    serve(80);
    stopOutput();
    gAudio.tone = false;
    memset(gAudio.out, 0, kRingFrames * kChannels * 2);
    native_audio_service[7] = 0;
    stage(57);
}

// ---- SM8475 4x DMIC + WCD938x microphone path (audio bit 2) ----
void micStage(int s) { native_mic_stats[0] = s; }
void micFail(int s)  { native_mic_stats[0] = -s; }

bool micRailS10b() {
    // Vote smpb10 (1.8 V) on SM8475 Active TCS 4 under AppsSmmuLock.
    constexpr size_t kDbSize = 0x20000;
    uint8_t *db = static_cast<uint8_t *>(IOMallocData(kDbSize));
    if (!db) return false;
    RawWin dbw = {}, rsc = {};
    bool ok = false;
    if (openWin(dbw, kCmdDbPa, kDbSize)) {
        for (size_t i = 0; i < kDbSize; i += 4) {
            const uint32_t w = rd32(dbw.va, (uint32_t)i);
            memcpy(db + i, &w, 4);
        }
        QcomRpmhResource res;
        if (qcom_cmd_db_find(db, kDbSize, "smpb10", &res) == 0) {
            native_mic_stats[2] = 1;
            if (openWin(rsc, kRscDrv2Pa, 0x10000)) {
                const QcomRscLayout layout = qcom_rsc_layout(rd32(rsc.va, 0));
                AppsSmmuLock tcsGuard;
                if (tcsGuard.ready()) {
                    const uint32_t addrs[3] = {res.address + 8u, res.address, res.address + 4u};
                    const uint32_t vals[3]  = {7u, 1800u, 1u};
                    for (unsigned k = 0; k < 3; ++k) {
                        QcomRpmhWrite wrs[16];
                        const unsigned n = qcom_rpmh_active_request(&layout, 4, &addrs[k], &vals[k], 1, wrs, 16);
                        for (unsigned i = 0; i < n; ++i) wr32(rsc.va, 0xd00u + wrs[i].offset, wrs[i].value);
                        IOSleep(2);
                        const unsigned m = qcom_rpmh_finish(&layout, 4, wrs, 16);
                        for (unsigned i = 0; i < m; ++i) wr32(rsc.va, 0xd00u + wrs[i].offset, wrs[i].value);
                    }
                    native_mic_stats[2] = 3;
                    ok = true;
                }
            }
        }
    }
    closeWin(rsc);
    closeWin(dbw);
    IOFreeData(db, kDbSize);
    return ok;
}

bool micPrm() {
    uint8_t b[GPR_MAX_PACKET];
    uint32_t statuses = 0;
    auto runPrm = [&](uint32_t n) -> uint32_t {
        native_mic_stats[1] = -1;
        const bool ok = command(n, b, YAR_OP_PRM_REQUEST);
        if (ok) return 0u;
        return native_mic_stats[1] == -1 ? 0xffu : (((uint32_t)native_mic_stats[1] & 0xffu) ? ((uint32_t)native_mic_stats[1] & 0xffu) : 0xfeu);
    };
    statuses |= runPrm(yar_prm_vote(b, sizeof b, YAR_PRM_IID, ++gAudio.token, YAR_HW_MACRO, 1));
    statuses |= runPrm(yar_prm_vote(b, sizeof b, YAR_PRM_IID, ++gAudio.token, YAR_HW_DCODEC, 1)) << 8;
    static const struct { uint32_t hz, attr; } clocks[3] = {{19200000u, 1u}, {9600000u, 1u}, {19200000u, 0u}};
    uint32_t taken = 0, clk = 0;
    for (unsigned i = 0; i < 3 && !taken; ++i) {
        clk = runPrm(yar_prm_clock(b, sizeof b, YAR_PRM_IID, ++gAudio.token, YAR_CLK_TX_CORE_MCLK, clocks[i].hz, clocks[i].attr));
        if (!clk) taken = i + 1;
    }
    (void)runPrm(yar_prm_clock(b, sizeof b, YAR_PRM_IID, ++gAudio.token, YAR_CLK_VA_CORE_MCLK, 19200000u, 1u));
    statuses |= (clk << 16) | (taken << 24);
    native_mic_stats[1] = (int32_t)statuses;
    return (statuses & 0xffffu) == 0;
}

uint32_t swrPack(uint8_t data, uint8_t dev, uint8_t id, uint16_t reg) {
    return (uint32_t)reg | ((uint32_t)id << 16) | ((uint32_t)dev << 20) | ((uint32_t)data << 24);
}
uint8_t nextSwrId() { gAudio.swrCmdId = gAudio.swrCmdId < 14 ? (uint8_t)(gAudio.swrCmdId + 1) : 0; return gAudio.swrCmdId; }
bool swrWrite(uint8_t dev, uint16_t reg, uint8_t val) {
    for (unsigned i = 0; i < 100 && ((rd32(gAudio.swr.va, 0x5050) >> 8) & 0x1fu) >= 8u; ++i) IODelay(50);
    wr32(gAudio.swr.va, 0x5020, swrPack(val, dev, nextSwrId(), reg));
    return true;
}
bool swrRead(uint8_t dev, uint16_t reg, uint8_t *val) {
    const uint8_t id = nextSwrId();
    wr32(gAudio.swr.va, 0x5024, swrPack(1, dev, id, reg));
    for (unsigned i = 0; i < 200; ++i) {
        if ((rd32(gAudio.swr.va, 0x5050) >> 16) & 0x1fu) {
            const uint32_t v = rd32(gAudio.swr.va, 0x5040);
            if (((v >> 8) & 0xfu) == id) { *val = (uint8_t)v; return true; }
            wr32(gAudio.swr.va, 0x308, 1);
            break;
        }
        IODelay(50);
    }
    native_mic_stats[14] = native_mic_stats[14] + 1;
    return false;
}
bool swrUpdate(uint8_t dev, uint16_t reg, uint8_t mask, uint8_t val) {
    uint8_t v = 0;
    if (!swrRead(dev, reg, &v)) return false;
    return swrWrite(dev, reg, (uint8_t)((v & ~mask) | (val & mask)));
}

bool micBringUp() {
    const uint64_t t0 = nowMs();
    micStage(1);
    if (!micRailS10b()) { micFail(1); return false; }
    // Release WCD938x reset (TLMM GPIO 43, active low) for DMIC MIC BIAS1/3
    tlmmCfg(kWcdReset, (1u << 9) | (7u << 6), 0);
    IOSleep(20);
    tlmmCfg(kWcdReset, (1u << 9) | (7u << 6), 1);
    IOSleep(20);
    micStage(3);
    if (!micPrm()) { micFail(3); return false; }
    micStage(4);

    // SM8475 LPI TLMM: DMIC01 (LPI GPIO 6/7 func 1) + DMIC23 (LPI GPIO 8/9 func 1) + TX SWR (0/1/2 func 1)
    if (!openWin(gAudio.lpi, kLpiTlmm, 0x10000)) { micFail(4); return false; }
    for (unsigned p : (const unsigned[]){0, 1, 2, 6, 7, 8, 9}) {
        const uint32_t pull = (p == 0 || p == 6 || p == 8) ? 0u : 2u; // clk no-pull, data keeper
        wr32(gAudio.lpi.va, p * 0x1000u, (1u << 2) | pull);
    }
    micStage(5);

    // VA macro + TX macro clocks & DMIC0 PDM decimator
    if (!openWin(gAudio.vam, kVaMacro, 0x1000) || !openWin(gAudio.txm, kTxMacro, 0x1000)) { micFail(5); return false; }
    wr32(gAudio.vam.va, 0x0, rd32(gAudio.vam.va, 0x0) | 1u);
    wr32(gAudio.vam.va, 0x4, rd32(gAudio.vam.va, 0x4) | 3u);
    wr32(gAudio.vam.va, 0x4, (rd32(gAudio.vam.va, 0x4) & ~2u) | 1u);
    wr32(gAudio.vam.va, 0x80, rd32(gAudio.vam.va, 0x80) | 2u);
    wr32(gAudio.vam.va, 0x8, rd32(gAudio.vam.va, 0x8) | 2u);
    wr32(gAudio.vam.va, 0x8, rd32(gAudio.vam.va, 0x8) | 1u);
    wr32(gAudio.vam.va, 0x8, rd32(gAudio.vam.va, 0x8) & ~2u);

    wr32(gAudio.txm.va, 0x90, rd32(gAudio.txm.va, 0x90) | 1u);
    wr32(gAudio.txm.va, 0x0, rd32(gAudio.txm.va, 0x0) | 1u);
    wr32(gAudio.txm.va, 0x4, rd32(gAudio.txm.va, 0x4) | 1u);
    wr32(gAudio.txm.va, 0x8, rd32(gAudio.txm.va, 0x8) | 2u);
    wr32(gAudio.txm.va, 0x8, rd32(gAudio.txm.va, 0x8) | 1u);
    wr32(gAudio.txm.va, 0x8, rd32(gAudio.txm.va, 0x8) & ~2u);
    native_mic_stats[10] = (int32_t)rd32(gAudio.txm.va, 0x0);
    native_mic_stats[11] = (int32_t)rd32(gAudio.vam.va, 0x0);
    micStage(6);

    // Probe VA/TX SoundWire master (0x033b0000) to power WCD938x MIC BIAS1/3 for DMIC0..3
    if (openWin(gAudio.swr, kSwrVa, 0x10000)) {
        const uintptr_t m = gAudio.swr.va;
        native_mic_stats[3] = (int32_t)rd32(m, 0x00);
        if ((rd32(m, 0x00) >> 24) >= 1u) {
            wr32(m, 0x008, 1u);
            IOSleep(1);
            wr32(m, 0x101c, (1u << 3) | 7u);
            wr32(m, 0x500, 1u);
            wr32(m, 0x018, 1u);
            wr32(m, 0x5060, 1u);
            wr32(m, 0x314, 7u | (1u << 31));
            wr32(m, 0x004, 3u);
            for (unsigned i = 0; i < 200 && !(rd32(m, 0x5064) & 1u); ++i) IOSleep(1);
            native_mic_stats[4] = (int32_t)rd32(m, 0x5064);
            uint32_t slaves = 0;
            for (unsigned i = 0; i < 100 && !((slaves = rd32(m, 0x1090)) & 0x3fffcu); ++i) IOSleep(5);
            native_mic_stats[5] = (int32_t)slaves;
            if (slaves & 0x3fffcu) {
                unsigned dev = 1;
                while (dev < 11 && (((slaves >> (2 * dev)) & 3u) == 0)) ++dev;
                uint8_t id0 = 0, id1 = 0;
                if (swrRead((uint8_t)dev, 0x50, &id0) && swrRead((uint8_t)dev, 0x51, &id1))
                    native_mic_stats[9] = (int32_t)(id0 | ((uint32_t)id1 << 8));
                // Enable WCD938x MIC BIAS3 (DMIC0/1) + MIC BIAS1 (DMIC2/3) at 1.8V
                (void)swrUpdate((uint8_t)dev, 0x3025, 0xc0, 0x40); // MICB3 enable
                (void)swrUpdate((uint8_t)dev, 0x3023, 0xc0, 0x40); // MICB1 enable
            }
        }
    }
    micStage(7);

    // Configure TX macro DMIC0 clock & TX decimator 0 -> DMIC0, 48 kHz, 150 Hz HPF
    wr32(gAudio.txm.va, 0x100, (rd32(gAudio.txm.va, 0x100) & ~0xfu) | 1u); // DMIC0 source
    wr32(gAudio.txm.va, 0x104, (rd32(gAudio.txm.va, 0x104) & ~3u) | 1u);
    wr32(gAudio.txm.va, 0x404, (rd32(gAudio.txm.va, 0x404) & ~((3u << 5) | (3u << 1))) | (2u << 5));
    wr32(gAudio.txm.va, 0x400, (rd32(gAudio.txm.va, 0x400) & ~0x3fu) | 4u | 0x20u); // 48k + clk on

    if (!gAudio.handle) {
        native_mic_stats[15] = (int32_t)(nowMs() - t0);
        micStage(8);
        return true;
    }

    // Open AudioReach mic capture graphs
    uint8_t b[GPR_MAX_PACKET];
    const YArFormat f = {kRate, 16, 1};
    native_mic_capture[0] = 5;
    if (!command(yar_open_mic_device(b, sizeof b, kPort, ++gAudio.token), b, YAR_OP_GRAPH_OPEN)) { native_mic_capture[0] = -6; return false; }
    if (!command(yar_config_mic_device(b, sizeof b, kPort, ++gAudio.token, &f, gAudio.micDma, 1u), b, YAR_OP_SET_CFG)) { native_mic_capture[0] = -7; return false; }
    if (!command(yar_open_capture_stream(b, sizeof b, kPort, ++gAudio.token), b, YAR_OP_GRAPH_OPEN)) { native_mic_capture[0] = -8; return false; }
    if (!command(yar_config_capture_stream(b, sizeof b, kPort, ++gAudio.token, &f), b, YAR_OP_SET_CFG)) { native_mic_capture[0] = -9; return false; }
    native_mic_capture[0] = 7;
    gAudio.micReady = true;
    native_mic_stats[15] = (int32_t)(nowMs() - t0);
    micStage(9);
    return true;
}

bool publishService() {
    if (!gAudio.classesLoaded) {
        void *handle = OSMetaClass::preModLoad(g_kernel_kmod_info.name);
        if (!handle) return false;
        native_audio_service_static_init();
        if (OSMetaClass::postModLoad(handle)) return false;
        gAudio.classesLoaded = true;
    }
    sheng_audio_service_start();
    return true;
}

void audioThread(void *, wait_result_t) {
    thread_set_thread_name(current_thread(), "yudi-audio");
    const uint64_t t0 = nowMs();
    stage(10);
    if (!setupBuffer() || !setupShared()) { fail(10); thread_terminate(current_thread()); return; }
    if (!setupSmmu()) { fail(11); thread_terminate(current_thread()); return; }
    stage(20);
    if (!setupPins()) { fail(20); thread_terminate(current_thread()); return; }
    stage(30);
    if (!setupClocks()) { fail(30); thread_terminate(current_thread()); return; }
    if (!setupBus(0) || !setupBus(1)) { fail(31); thread_terminate(current_thread()); return; }
    stage(40);
    if (!setupAmps()) { fail(40); thread_terminate(current_thread()); return; }
    stage(50);
    static const ShengAdspClient client = {dspState, dspReceive};
    gAudio.channel = sheng_adsp_channel ? sheng_adsp_channel("adsp_apps", kIntentSize, kIntentCount, 0, &client, nullptr) : nullptr;
    if (!gAudio.channel) { fail(50); thread_terminate(current_thread()); return; }
    if (!waitUp(60000)) { fail(51); thread_terminate(current_thread()); return; }
    stage(51);
    if (!dspReady()) { thread_terminate(current_thread()); return; }
    stage(52);
    if (!openGraphs()) { thread_terminate(current_thread()); return; }
    stage(56);
    if (gAudio.toneMs && gAudio.smmuApproved) playTone();
    if (gAudio.mode & 4u) (void)micBringUp();
    if (!publishService()) { fail(58); thread_terminate(current_thread()); return; }
    __atomic_store_n(&gAudio.ctl->state, gAudio.ctl->state | ShengAudioOutputReady, __ATOMIC_RELEASE);
    __atomic_store_n(&gAudio.serving, 1u, __ATOMIC_RELEASE);
    native_audio_stats[15] = (int32_t)(nowMs() - t0);
    stage(60);
    serve(0);
    thread_terminate(current_thread());
}

} // namespace

extern "C" const ShengAudioDiag *sheng_audio_diag(void) {
    return gAudio.ctl
        ? reinterpret_cast<const ShengAudioDiag *>(reinterpret_cast<const uint8_t *>(gAudio.ctl) + SHENG_AUDIO_DIAG_OFFSET)
        : nullptr;
}

extern "C" IOBufferMemoryDescriptor *sheng_audio_memory(uint32_t type) {
    if (!__atomic_load_n(&gAudio.serving, __ATOMIC_ACQUIRE)) return nullptr;
    IOBufferMemoryDescriptor *m = (type == ShengAudioMemoryControl) ? gAudio.control
                                : (type == ShengAudioMemoryOutput)  ? gAudio.outRing
                                : (type == ShengAudioMemoryInput)   ? gAudio.inRing : nullptr;
    if (m) m->retain();
    return m;
}

extern "C" int sheng_audio_request(uint32_t selector) {
    if (!__atomic_load_n(&gAudio.serving, __ATOMIC_ACQUIRE)) return -1;
    const uint64_t slot = __atomic_fetch_add(&native_audio_requests[16], 1, __ATOMIC_RELAXED) % 16;
    native_audio_requests[slot] = (nowMs() << 4) | (selector & 15u);
    switch (selector) {
    case ShengAudioStartOutput: __atomic_or_fetch(&gAudio.want, ShengAudioOutputRunning, __ATOMIC_ACQ_REL); break;
    case ShengAudioStopOutput:  __atomic_and_fetch(&gAudio.want, ~static_cast<uint32_t>(ShengAudioOutputRunning), __ATOMIC_ACQ_REL); break;
    case ShengAudioStartInput:  __atomic_or_fetch(&gAudio.want, static_cast<uint32_t>(ShengAudioInputRunning), __ATOMIC_ACQ_REL); break;
    case ShengAudioStopInput:   __atomic_and_fetch(&gAudio.want, ~static_cast<uint32_t>(ShengAudioInputRunning), __ATOMIC_ACQ_REL); break;
    default: return -1;
    }
    IOLockWakeup(gAudio.lock, &gAudio.ringCount, false);
    return 0;
}

extern "C" int yudi_audio_launch(unsigned mode, unsigned smmuOk, unsigned sdLine) {
    if (!mode || mode > 15u) return -22;
    if (__atomic_exchange_n(&gAudioLaunched, 1u, __ATOMIC_ACQ_REL)) return 0;
    if (!sheng_adsp_channel || !sheng_adsp_send) { fail(1); return -2; }
    gAudio.mode = mode;
    gAudio.smmuApproved = smmuOk ? 1u : 0u;
    gAudio.sdLine = (sdLine == 1u || sdLine == 2u) ? sdLine : 2u;
    gAudio.micDma = 4u; // CODEC_TX3
    gAudio.toneMs = (mode & 2u) ? 1500u : 0u;
    gAudio.atten = 12u;
    gAudio.gainDb = 16u;
    gAudio.doReset = 1u;
    (void)PE_parse_boot_argn("audio-tone-ms", &gAudio.toneMs, sizeof gAudio.toneMs);
    (void)PE_parse_boot_argn("audio-atten", &gAudio.atten, sizeof gAudio.atten);
    (void)PE_parse_boot_argn("audio-gain", &gAudio.gainDb, sizeof gAudio.gainDb);
    (void)PE_parse_boot_argn("audio-sd", &gAudio.sdLine, sizeof gAudio.sdLine);
    (void)PE_parse_boot_argn("audio-mic-dma", &gAudio.micDma, sizeof gAudio.micDma);
    (void)PE_parse_boot_argn("audio-reset", &gAudio.doReset, sizeof gAudio.doReset);
    native_audio_stats[0] = 1;
    gAudio.lock = IOLockAlloc();
    gAudio.ringLock = IOSimpleLockAlloc();
    if (!gAudio.lock || !gAudio.ringLock) { fail(2); return -12; }
    thread_t th = nullptr;
    if (kernel_thread_start(audioThread, nullptr, &th) != KERN_SUCCESS) { fail(3); return -5; }
    thread_deallocate(th);
    return 0;
}

extern "C" int yudi_audio_status_text(char *out, size_t cap) {
    if (!out || !cap) return -22;
    snprintf(out, cap,
             "st=%d dsp=%d ans=%d hdl=0x%x wr=%d/%d amps=0x%02x pll=0x%02x err=0x%02x smmu=0x%x i2c_err=%d svc=%d mic=(st=%d prm=0x%x s10b=%d swr=0x%x cap=%d)",
             (int)native_audio_stats[0], (int)native_audio_stats[1], (int)native_audio_stats[2],
             (unsigned)native_audio_stats[3], (int)native_audio_stats[4], (int)native_audio_stats[5],
             (unsigned)native_audio_stats[6], (unsigned)native_audio_stats[7], (unsigned)native_audio_stats[8],
             (unsigned)native_audio_stats[9], (int)native_audio_stats[13], (int)native_audio_service[0],
             (int)native_mic_stats[0], (unsigned)native_mic_stats[1], (int)native_mic_stats[2],
             (unsigned)native_mic_stats[5], (int)native_mic_capture[0]);
    return 0;
}

extern "C" int yudi_audio_step(uint32_t step, char *out, size_t cap) {
    if (!out || !cap) return -22;
    out[0] = 0;
    if (!gAudio.lock) gAudio.lock = IOLockAlloc();
    if (!gAudio.ringLock) gAudio.ringLock = IOSimpleLockAlloc();
    gAudio.gainDb = YUDI_CS35_DEFAULT_GAIN;
    gAudio.sdLine = 2u;
    gAudio.doReset = 1u;
    if (step == 1u || step == 11u) {
        const uint64_t pa = (step == 11u) ? 0xf9000000ULL : kLowBuffer;
        if (!openWin(gAudio.low, pa, kBufferBytes, kIOMapWriteCombineCache)) {
            snprintf(out, cap, "step%u openWin(0x%llx) fail", step, (unsigned long long)pa);
            return -12;
        }
        gAudio.bufferPa = pa;
        gAudio.dspAddr = pa | (1ULL << 32);
        gAudio.bufferVa = reinterpret_cast<uint8_t *>(gAudio.low.va);
        native_audio_pa = pa;
        volatile uint32_t *p32 = reinterpret_cast<volatile uint32_t *>(gAudio.bufferVa);
        for (uint32_t i = 0; i < kBufferBytes / 4u; ++i) p32[i] = 0u;
        snprintf(out, cap, "step%u buf pa=0x%llx zeroed OK", step, (unsigned long long)pa);
        return 0;
    } else if (step == 2u) {
        const bool ok = setupShared();
        snprintf(out, cap, "step2 shared ok=%d", ok ? 1 : 0);
        return ok ? 0 : -12;
    } else if (step == 3u) {
        gAudio.smmuApproved = 1u;
        const bool ok = setupSmmu();
        snprintf(out, cap, "step3 smmu ok=%d val=0x%x", ok ? 1 : 0, (unsigned)native_audio_stats[9]);
        return ok ? 0 : -5;
    } else if (step == 4u) {
        const bool ok = setupPins();
        snprintf(out, cap, "step4 pins ok=%d g121=%x g56=%x g64=%x", ok ? 1 : 0,
                 gAudio.tlmm.va ? rd32(gAudio.tlmm.va, 121u * 0x1000u) : 0u,
                 gAudio.tlmm.va ? rd32(gAudio.tlmm.va, 56u * 0x1000u) : 0u,
                 gAudio.tlmm.va ? rd32(gAudio.tlmm.va, 64u * 0x1000u) : 0u);
        return ok ? 0 : -5;
    } else if (step == 5u) {
        const bool okc = setupClocks();
        const bool ok0 = okc && setupBus(0);
        const bool ok1 = ok0 && setupBus(1);
        snprintf(out, cap, "step5 clk=%d bus0=%d bus1=%d", okc ? 1 : 0, ok0 ? 1 : 0, ok1 ? 1 : 0);
        return ok1 ? 0 : -5;
    } else if (step == 6u) {
        const bool ok = setupAmps();
        snprintf(out, cap, "step6 amps ok=%d mask=0x%02x pll=0x%02x err=0x%02x i2c=%d",
                 ok ? 1 : 0, (unsigned)native_audio_stats[6], (unsigned)native_audio_stats[7],
                 (unsigned)native_audio_stats[8], (int)native_audio_stats[13]);
        return ok ? 0 : -5;
    }
    snprintf(out, cap, "unknown audio step=%u", step);
    return -22;
}

extern "C" void sheng_audio_probe(void) {
    unsigned mode = 0;
    if (!PE_parse_boot_argn("audio", &mode, sizeof mode) || !mode) return;
    unsigned smmuOk = 0, sdLine = 2;
    (void)PE_parse_boot_argn("audio-smmu", &smmuOk, sizeof smmuOk);
    (void)PE_parse_boot_argn("audio-sd", &sdLine, sizeof sdLine);
    (void)yudi_audio_launch(mode, smmuOk, sdLine);
}
