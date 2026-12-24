// SPDX-License-Identifier: BSD-2-Clause-Patent
// Xiaomi Pad 6 Max 14 (yudi, SM8475) Novatek NT36532 SPI touchscreen driver for macOS 27.3.
// Hardware verified from stock yudi DTBO (dtbo_40.dts), base CapeP DTB, and sm8450-mainline:
//   - QUP0 SE4 SPI @ 0x00990000 (GCC vote 0x62008 bits 6,7,8,9,14; RCG 0x274e4; CBCR 0x274dc)
//   - TLMM @ 0x0f100000: MISO=16, MOSI=17, CLK=18, CS=19 (func 1 qup4, 6mA), IRQ=21 (rising, SPI 208)
//   - Flashless Novatek NT36532 cascade IC (novatek_nt36532_m80_fw_csot.bin, 65-byte point reports @ 0x125800)
//   - Feeds NativeHidInput.cpp via the native_touch_seq / native_touch_set_sink contract (28800 x 18000 landscape).
#include <IOKit/IODeviceMemory.h>
#include <IOKit/IOLib.h>
#include <IOKit/IOMemoryDescriptor.h>
#include <IOKit/IOService.h>
#include <kern/clock.h>
#include <kern/sched_prim.h>
#include <kern/thread.h>
#include <mach/mach_time.h>
#include <mach/vm_param.h>
#include <pexpert/pexpert.h>
#include <stdint.h>
#include <string.h>

extern "C" {
extern const uint8_t native_touch_firmware[];
extern const uint32_t native_touch_firmware_size;
extern int armcpu_spi_attach(uint32_t, bool, void (*)(void *), void *, uint32_t *, uint64_t *) __attribute__((weak_import));
extern int armcpu_spi_share(uint32_t, void (*)(void *), void *) __attribute__((weak_import));

char native_touch_rows[4][120];
char native_touch_trace[8][120];
volatile uint32_t native_touch_loop_step;
volatile uint32_t native_touch_stage_req, native_touch_stage_done, native_touch_step, native_touch_frames,
    native_touch_valid, native_touch_contacts, native_touch_hid_reports;
volatile int native_touch_error;
volatile int native_touch_last_x = -1, native_touch_last_y = -1;
volatile int native_touch_raw_x = -1, native_touch_raw_y = -1;
volatile int32_t native_touch_raw_extent[4] = {0x7fffffff, -1, 0x7fffffff, -1};
volatile uint32_t native_touch_seq;
volatile uint32_t native_touch_count;
volatile int native_touch_xs[12], native_touch_ys[12], native_touch_ids[12];
volatile int32_t native_touch_strokes[16][7];
volatile uint32_t native_touch_stroke_count;
volatile int32_t native_touch_extent[4] = {0x7fffffff, -1, 0x7fffffff, -1};
volatile uint32_t native_touch_irq_stats[4];
volatile uint32_t native_touch_spi_wait[8];
volatile uint32_t native_touch_jitter[3];
volatile uint32_t native_touch_hold[14];
volatile uint32_t native_touch_doze[4];
volatile uint32_t native_touch_cost[9];
}

namespace {

constexpr uint64_t kGccBase = 0x00100000ULL, kGccSize = 0x70000ULL;
constexpr uint64_t kTlmmBase = 0x0f100000ULL, kTlmmSize = 0x20000ULL;
constexpr uint64_t kSeBase = 0x00990000ULL, kSeSize = 0x4000ULL;

constexpr uint32_t kGccGpll0Mode = 0x00000;
constexpr uint32_t kGccVote = 0x62008;
constexpr uint32_t kGccGpll0Vote = 0x62018;
constexpr uint32_t kVoteQup0MAhb = 1u << 6;
constexpr uint32_t kVoteQup0SAhb = 1u << 7;
constexpr uint32_t kVoteQup0Core = 1u << 8;
constexpr uint32_t kVoteQup0Core2x = 1u << 9;
constexpr uint32_t kVoteQup0Se4 = 1u << 14;
constexpr uint32_t kCbcrMAhb = 0x27004;
constexpr uint32_t kCbcrSAhb = 0x27008;
constexpr uint32_t kCbcrCore = 0x33000;
constexpr uint32_t kCbcrCore2x = 0x3300c;
constexpr uint32_t kCbcrSe4 = 0x274dc;
constexpr uint32_t kSe4Cmd = 0x274e4;
constexpr uint32_t kSe4Cfg = 0x274e8;
constexpr uint32_t kSe4Dfsr = 0x274f8;
constexpr uint32_t kSe4PerfCfg = 0x27500;
constexpr uint32_t kSe4PerfM = 0x27540;
constexpr uint32_t kSe4PerfN = 0x27580;
constexpr uint32_t kClkOff = 1u << 31;
constexpr uint32_t kXoHz = 19200000u;

constexpr unsigned kPinMiso = 16, kPinMosi = 17, kPinClk = 18, kPinCs = 19, kPinIrq = 21;
constexpr unsigned kPinFuncSpi = 1;
constexpr uint32_t kTlmmSpiIntid = 32u + 208u;

// GENI SPI registers
constexpr uint32_t kGeniForceDefault = 0x020;
constexpr uint32_t kGeniOutputCtrl = 0x024;
constexpr uint32_t kGeniCgcCtrl = 0x028;
constexpr uint32_t kGeniSerMClkCfg = 0x048;
constexpr uint32_t kGeniIfDisableRo = 0x064;
constexpr uint32_t kGeniFwRevisionRo = 0x068;
constexpr uint32_t kGeniClkSel = 0x07c;
constexpr uint32_t kSpiCpha = 0x224;
constexpr uint32_t kSpiLoopback = 0x22c;
constexpr uint32_t kSpiCpol = 0x230;
constexpr uint32_t kSpiDemuxOutputInv = 0x24c;
constexpr uint32_t kSpiDemuxSel = 0x250;
constexpr uint32_t kGeniByteGran = 0x254;
constexpr uint32_t kGeniDmaModeEn = 0x258;
constexpr uint32_t kSpiTransCfg = 0x25c;
constexpr uint32_t kGeniTxPackCfg0 = 0x260;
constexpr uint32_t kGeniTxPackCfg1 = 0x264;
constexpr uint32_t kSpiWordLen = 0x268;
constexpr uint32_t kSpiTxTransLen = 0x26c;
constexpr uint32_t kSpiRxTransLen = 0x270;
constexpr uint32_t kSpiDelayCounters = 0x278;
constexpr uint32_t kGeniRxPackCfg0 = 0x284;
constexpr uint32_t kGeniRxPackCfg1 = 0x288;
constexpr uint32_t kGeniMCmd0 = 0x600;
constexpr uint32_t kGeniMCmdCtrl = 0x604;
constexpr uint32_t kGeniMIrqStatus = 0x610;
constexpr uint32_t kGeniMIrqEn = 0x614;
constexpr uint32_t kGeniMIrqClear = 0x618;
constexpr uint32_t kGeniSIrqClear = 0x648;
constexpr uint32_t kGeniTxFifo = 0x700;
constexpr uint32_t kGeniRxFifo = 0x780;
constexpr uint32_t kGeniTxFifoStatus = 0x800;
constexpr uint32_t kGeniRxFifoStatus = 0x804;
constexpr uint32_t kGeniTxWatermark = 0x80c;
constexpr uint32_t kGeniRxWatermark = 0x810;
constexpr uint32_t kGeniRxRfrWatermark = 0x814;
constexpr uint32_t kSeDmaTxIrqClr = 0xc44;
constexpr uint32_t kSeDmaRxIrqClr = 0xd44;
constexpr uint32_t kSeGsiEventEn = 0xe18;
constexpr uint32_t kSeIrqEn = 0xe1c;
constexpr uint32_t kSeHwParam0 = 0xe24;
constexpr uint32_t kSeDmaGeneralCfg = 0xe30;

constexpr uint32_t kMCmdDone = 1u << 0;
constexpr uint32_t kMCmdCancel = 1u << 4;
constexpr uint32_t kMCmdAbort = 1u << 5;
constexpr uint32_t kMErrors = (1u << 1) | (1u << 2) | (1u << 3) | (1u << 24) | (1u << 25) | (1u << 28) | (1u << 29);
// SM8475 QUP0 SE4 full-duplex TX|RX opcode is 3 (matches Linux spi-geni-qcom and verified on SM8475 liuqin).
constexpr uint32_t kSpiFullDuplex = 3u << 27;

// NT36532 register map (verified against yudi nt36xxx_mem_map.h and novatek_nt36532_m80_fw_csot.bin)
constexpr uint32_t kNvtEventBuf = 0x125800;
constexpr uint32_t kNvtEngRst = 0x7fff80;
constexpr uint32_t kNvtChipVerTrim = 0x1fb104;
constexpr uint32_t kNvtEnbCasc = 0x1fb12c;
constexpr uint32_t kNvtSwRstSif = 0x1fb43e;
constexpr uint32_t kNvtCrcErrFlag = 0x1fb535;
constexpr uint32_t kNvtGIlmCrc = 0x1fb500;
constexpr uint32_t kNvtGDlmCrc = 0x1fb504;
constexpr uint32_t kNvtBootRdy = 0x1fb50d;
constexpr uint32_t kNvtIlmLen = 0x1fb518;
constexpr uint32_t kNvtIlmDes = 0x1fb528;
constexpr uint32_t kNvtDlmDes = 0x1fb52c;
constexpr uint32_t kNvtDlmLen = 0x1fb530;
constexpr uint32_t kNvtTxAutoCopyEn = 0x1fc925;

constexpr uint32_t kEventHostCmd = 0x50;
constexpr uint32_t kEventFwStatus = 0x51;
constexpr uint32_t kEventResetComplete = 0x60;
constexpr uint32_t kEventFwInfo = 0x78;
constexpr uint8_t kResetStateInit = 0xa0;
constexpr uint8_t kResetStateRek = 0xa1;
constexpr uint8_t kResetStateMax = 0xaf;

constexpr uint32_t kNvtChunk = 4096;
constexpr uint32_t kNvtPointLen = 65;
constexpr unsigned kNvtFingers = 10;
constexpr unsigned kNvtMaxParts = 64;

struct Region {
    IOMemoryMap *map = nullptr;
    volatile uint8_t *va = nullptr;
    bool open(uint64_t phys, uint64_t size) {
        const uint64_t mask = static_cast<uint64_t>(PAGE_SIZE) - 1ull;
        const uint64_t off = phys & mask;
        const uint64_t span = (size + off + mask) & ~mask;
        IODeviceMemory *mem = IODeviceMemory::withRange(phys - off, span);
        map = mem ? mem->map(kIOMapAnywhere | kIOMapInhibitCache) : nullptr;
        OSSafeReleaseNULL(mem);
        va = map ? reinterpret_cast<volatile uint8_t *>(map->getVirtualAddress() + off) : nullptr;
        return va != nullptr;
    }
    uint32_t r(uint32_t off) const { return *reinterpret_cast<volatile uint32_t *>(va + off); }
    void w(uint32_t off, uint32_t val) {
        *reinterpret_cast<volatile uint32_t *>(va + off) = val;
        __asm__ volatile("dsb sy" ::: "memory");
    }
};

struct NvtPart {
    uint32_t bin, sram, size, crc;
};

Region gGcc, gTlmm, gSe;
uint32_t gSeSourceHz, gSeClockSelect, gSpiHz, gFifoDepth;
bool gUseBitbang;
unsigned gBbIn = kPinMiso, gBbOut = kPinMosi;
uint8_t gTrim[6];
bool gCascade;
NvtPart gParts[kNvtMaxParts];
unsigned gPartCount;
bool gImageCascadeHeader;
uint32_t gSpanX = 28800, gSpanY = 18000; // yudi NT36532 FW reports 28800 x 18000 (0x7080 x 0x4650)
uint32_t gRot = 1;                        // 1: landscape X=sy (0..28799), Y=17999-sx (0..17999)
int32_t gOffX = 0, gOffY = 0;             // optional pixel offsets (touch-x-off / touch-y-off)
uint32_t gScaleX = 1000, gScaleY = 1000;  // optional per-mille scales (touch-x-scale / touch-y-scale)
uint32_t gPollMs = 4, gIdleMs = 8;        // 250 Hz active (above 120 Hz vsync, lift-debounced), 125 Hz idle
uint8_t gFwInfo[16];
uint8_t *gTxBuf, *gRxBuf;

void (*volatile gTouchSink)(void *);
void *volatile gTouchSinkContext;
volatile uint32_t gTouchIrqEvents;
volatile uint32_t gTouchReloadReq;
volatile uint32_t gTouchAliveCheckReq;
volatile uint32_t *gTouchPinVa;

inline uint32_t le32(const uint8_t *p) {
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

void spinUs(uint32_t us) {
    if (us > 100) { IODelay(us); return; }
    uint64_t freq = 0, start = 0, now = 0;
    __asm__ volatile("mrs %0, cntfrq_el0" : "=r"(freq));
    __asm__ volatile("isb\n\tmrs %0, cntpct_el0" : "=r"(start));
    const uint64_t ticks = (freq ? freq : kXoHz) * us / 1000000ull + 1;
    do { __asm__ volatile("isb\n\tmrs %0, cntpct_el0" : "=r"(now)); } while (now - start < ticks);
}

void gpioCfg(unsigned pin, unsigned func, unsigned pull, unsigned ma, bool out) {
    const uint32_t off = pin * 0x1000u;
    const uint32_t val = (pull & 3u) | ((func & 0xfu) << 2) | (((ma / 2u - 1u) & 7u) << 6) | (out ? (1u << 9) : 0u);
    gTlmm.w(off, (gTlmm.r(off) & ~0x3ffu) | val);
}
void gpioSet(unsigned pin, bool high) { gTlmm.w(pin * 0x1000u + 4u, high ? 2u : 0u); }
bool gpioGet(unsigned pin) { return (gTlmm.r(pin * 0x1000u + 4u) & 1u) != 0; }

uint32_t rcgRate(uint32_t cfg, uint32_t m, uint32_t notNMinusM) {
    static const uint32_t kParent[8] = {kXoHz, 600000000u, 0, 0, 0, 0, 300000000u, 0};
    uint64_t hz = kParent[(cfg >> 8) & 7u];
    const uint32_t div = cfg & 0x1fu, mode = (cfg >> 12) & 3u;
    if (div) hz = (hz * 2u) / (div + 1u);
    if (mode) {
        const uint32_t n = ((~notNMinusM) & 0xffffu) + (m & 0xffffu);
        if (n) hz = (hz * (m & 0xffffu)) / n;
    }
    return (uint32_t)hz;
}

bool clocksOn(uint32_t wantHz) {
    gGcc.w(kGccGpll0Vote, gGcc.r(kGccGpll0Vote) | 1u);
    for (unsigned i = 0; i < 10000 && !(gGcc.r(kGccGpll0Mode) & (1u << 31)); ++i) spinUs(10);
    gGcc.w(kGccVote, gGcc.r(kGccVote) | kVoteQup0Core2x | kVoteQup0Core | kVoteQup0MAhb | kVoteQup0SAhb);
    gSeSourceHz = 0;
    gSeClockSelect = 0;
    if (gGcc.r(kSe4Dfsr) & 1u) {
        uint32_t fastest = 0, fastestLevel = 0;
        for (uint32_t l = 0; l < 8; ++l) {
            const uint32_t hz = rcgRate(gGcc.r(kSe4PerfCfg + 4 * l), gGcc.r(kSe4PerfM + 4 * l), gGcc.r(kSe4PerfN + 4 * l));
            if (hz > fastest) { fastest = hz; fastestLevel = l; }
            if (hz >= wantHz && (gSeSourceHz == 0 || hz < gSeSourceHz)) { gSeSourceHz = hz; gSeClockSelect = l; }
        }
        if (gSeSourceHz == 0) { gSeSourceHz = fastest; gSeClockSelect = fastestLevel; }
        if (gSeSourceHz == 0) { IOLog("[YUDI-TOUCH] no usable SE4 DFS rate\n"); return false; }
    } else {
        gGcc.w(kSe4Cfg, (gGcc.r(kSe4Cfg) & ~0x371fu) | 1u);
        gGcc.w(kSe4Cmd, gGcc.r(kSe4Cmd) | 1u);
        for (unsigned i = 0; i < 500 && (gGcc.r(kSe4Cmd) & 1u); ++i) spinUs(10);
        if (gGcc.r(kSe4Cmd) & 1u) { IOLog("[YUDI-TOUCH] SE4 RCG timeout\n"); return false; }
        gSeSourceHz = kXoHz;
        gSeClockSelect = 0;
    }
    gGcc.w(kGccVote, gGcc.r(kGccVote) | kVoteQup0Se4);
    auto running = [](uint32_t cbcr) { return !(cbcr & kClkOff) || (cbcr & 2u); };
    for (unsigned i = 0; i < 2000; ++i) {
        if (running(gGcc.r(kCbcrMAhb)) && running(gGcc.r(kCbcrSAhb)) &&
            !(gGcc.r(kCbcrCore) & kClkOff) && !(gGcc.r(kCbcrCore2x) & kClkOff) &&
            !(gGcc.r(kCbcrSe4) & kClkOff)) {
            return true;
        }
        spinUs(10);
    }
    IOLog("[YUDI-TOUCH] clocks stay off mahb=%x sahb=%x core=%x core2x=%x se4=%x\n",
          gGcc.r(kCbcrMAhb), gGcc.r(kCbcrSAhb), gGcc.r(kCbcrCore), gGcc.r(kCbcrCore2x), gGcc.r(kCbcrSe4));
    return false;
}

const char *geniSpiInit(uint32_t hz) {
    if (((gSe.r(kGeniFwRevisionRo) >> 8) & 0xffu) != 1u) return "no SPI firmware";
    if (gSe.r(kGeniIfDisableRo) & 1u) return "FIFO disabled";
    gFifoDepth = (gSe.r(kSeHwParam0) >> 16) & 0x3fu;
    if (gFifoDepth < 4) return "no FIFO";
    gSe.w(kSeGsiEventEn, 0);
    gSe.w(kGeniMIrqClear, 0xffffffffu);
    gSe.w(kGeniSIrqClear, 0xffffffffu);
    gSe.w(kSeDmaTxIrqClr, 0xffffffffu);
    gSe.w(kSeDmaRxIrqClr, 0xffffffffu);
    gSe.w(kGeniCgcCtrl, gSe.r(kGeniCgcCtrl) | 0x7fu);
    gSe.w(kSeDmaGeneralCfg, gSe.r(kSeDmaGeneralCfg) | 0xfu);
    gSe.w(kGeniOutputCtrl, 0x7fu);
    gSe.w(kGeniForceDefault, 1u);
    gSe.w(kGeniDmaModeEn, gSe.r(kGeniDmaModeEn) & ~1u);
    gSe.w(kGeniRxWatermark, gFifoDepth - 3u);
    gSe.w(kGeniRxRfrWatermark, gFifoDepth - 2u);
    gSe.w(kGeniTxWatermark, 0);
    gSe.w(kSeIrqEn, gSe.r(kSeIrqEn) | 0xfu);
    gSe.w(kGeniMIrqEn, gSe.r(kGeniMIrqEn) | 0x7fc0007fu);
    gSe.w(kSpiLoopback, 0);
    gSe.w(kSpiDemuxSel, 0);
    gSe.w(kSpiCpha, 0);
    gSe.w(kSpiCpol, 0);
    gSe.w(kSpiDemuxOutputInv, 0);
    gSe.w(kSpiTransCfg, gSe.r(kSpiTransCfg) & ~2u);
    gSe.w(kSpiDelayCounters, 0);
    gSe.w(kGeniTxPackCfg0, 0x0007f8feu);
    gSe.w(kGeniTxPackCfg1, 0x000ffefeu);
    gSe.w(kGeniRxPackCfg0, 0x0007f8feu);
    gSe.w(kGeniRxPackCfg1, 0x000ffefeu);
    gSe.w(kGeniByteGran, 0);
    gSe.w(kSpiWordLen, 8u - 4u);
    uint32_t div = (gSeSourceHz + hz - 1u) / hz;
    if (div == 0) div = 1;
    gSpiHz = gSeSourceHz / div;
    gSe.w(kGeniClkSel, gSeClockSelect & 7u);
    gSe.w(kGeniSerMClkCfg, (div << 4) | 1u);
    return nullptr;
}

void geniDrain(uint8_t *rx, uint32_t len, uint32_t *got) {
    const uint32_t st = gSe.r(kGeniRxFifoStatus);
    const uint32_t words = st & 0x01ffffffu;
    if (words > gFifoDepth) return;
    uint32_t bytes = words * 4u;
    if (st & 0x80000000u) {
        const uint32_t valid = (st >> 28) & 7u;
        if (valid && valid < 4) bytes -= 4u - valid;
    }
    for (uint32_t i = 0; i < words; ++i) {
        const uint32_t w = gSe.r(kGeniRxFifo);
        for (int j = 0; j < 4 && bytes; ++j, --bytes) {
            if (*got < len) {
                if (rx) rx[*got] = (uint8_t)(w >> (8 * j));
                (*got)++;
            }
        }
    }
}

void geniRecover() {
    gSe.w(kGeniMCmdCtrl, 1u << 2);
    for (unsigned i = 0; i < 2000 && !(gSe.r(kGeniMIrqStatus) & kMCmdCancel); ++i) spinUs(100);
    if (!(gSe.r(kGeniMIrqStatus) & kMCmdCancel)) {
        gSe.w(kGeniMCmdCtrl, 1u << 1);
        for (unsigned i = 0; i < 2000 && !(gSe.r(kGeniMIrqStatus) & kMCmdAbort); ++i) spinUs(100);
    }
    for (unsigned i = 0; i < 64 && (gSe.r(kGeniRxFifoStatus) & 0x01ffffffu); ++i) (void)gSe.r(kGeniRxFifo);
    gSe.w(kGeniMIrqClear, 0xffffffffu);
}

bool geniTransfer(const uint8_t *tx, uint8_t *rx, uint32_t len) {
    uint32_t sent = 0, got = 0;
    uint64_t deadline = 0;
    const uint64_t budgetUs = 50000ull + (uint64_t)len * 20ull;
    clock_interval_to_deadline((uint32_t)(budgetUs / 1000ull + 20ull), NSEC_PER_MSEC, &deadline);

    geniDrain(nullptr, 0, &got);
    got = 0;
    gSe.w(kGeniMIrqClear, 0xffffffffu);
    gSe.w(kSpiTxTransLen, len);
    gSe.w(kSpiRxTransLen, len);
    gSe.w(kGeniMCmd0, kSpiFullDuplex);

    while (mach_absolute_time() < deadline) {
        while (sent < len) {
            const uint32_t used = gSe.r(kGeniTxFifoStatus) & 0x01ffffffu;
            if (used >= gFifoDepth) break;
            uint32_t w = 0;
            for (int j = 0; j < 4 && sent < len; ++j, ++sent) {
                if (tx) w |= (uint32_t)tx[sent] << (8 * j);
            }
            gSe.w(kGeniTxFifo, w);
        }
        geniDrain(rx, len, &got);
        const uint32_t st = gSe.r(kGeniMIrqStatus);
        if (st) gSe.w(kGeniMIrqClear, st);
        if (st & kMErrors) { geniRecover(); return false; }
        if (st & kMCmdDone) {
            geniDrain(rx, len, &got);
            return got == len;
        }
        spinUs(1);
    }
    geniRecover();
    return false;
}

void bitbangInit() {
    gpioSet(kPinCs, true); gpioCfg(kPinCs, 0, 0, 6, true);
    gpioSet(kPinClk, false); gpioCfg(kPinClk, 0, 0, 6, true);
    gpioSet(gBbOut, false); gpioCfg(gBbOut, 0, 0, 6, true);
    gpioCfg(gBbIn, 0, 0, 2, false);
}

bool bitbangTransfer(const uint8_t *tx, uint8_t *rx, uint32_t len) {
    gpioSet(kPinCs, false);
    spinUs(1);
    for (uint32_t i = 0; i < len; ++i) {
        const uint8_t out = tx ? tx[i] : 0;
        uint8_t in = 0;
        for (int b = 7; b >= 0; --b) {
            gpioSet(gBbOut, ((out >> b) & 1u) != 0);
            gpioSet(kPinClk, true);
            if (gpioGet(gBbIn)) in |= (uint8_t)(1u << b);
            gpioSet(kPinClk, false);
        }
        if (rx) rx[i] = in;
    }
    spinUs(1);
    gpioSet(kPinCs, true);
    spinUs(1);
    return true;
}

bool spiXfer(const uint8_t *tx, uint8_t *rx, uint32_t len) {
    return gUseBitbang ? bitbangTransfer(tx, rx, len) : geniTransfer(tx, rx, len);
}

bool nvtSetPage(uint32_t addr) {
    uint8_t b[3] = {0xff, (uint8_t)((addr >> 15) & 0xffu), (uint8_t)((addr >> 7) & 0xffu)};
    if (!spiXfer(b, nullptr, 3)) return false;
    spinUs(20);
    return true;
}

bool nvtWrite(uint32_t addr, const uint8_t *data, uint32_t len) {
    if (!len || len > kNvtChunk) return false;
    if (!nvtSetPage(addr)) return false;
    gTxBuf[0] = (uint8_t)((addr & 0x7fu) | 0x80u);
    memcpy(gTxBuf + 1, data, len);
    return spiXfer(gTxBuf, nullptr, len + 1);
}

bool nvtWrite8(uint32_t addr, uint8_t v) { return nvtWrite(addr, &v, 1); }

bool nvtRead(uint32_t addr, uint8_t *out, uint32_t len) {
    if (!len || len > kNvtChunk) return false;
    if (!nvtSetPage(addr)) return false;
    memset(gTxBuf, 0, len + 2);
    gTxBuf[0] = (uint8_t)(addr & 0x7fu);
    if (!spiXfer(gTxBuf, gRxBuf, len + 2)) return false;
    memcpy(out, gRxBuf + 2, len);
    return true;
}

bool nvtWrite3(uint32_t addr, uint32_t v) {
    uint8_t b[3] = {(uint8_t)v, (uint8_t)(v >> 8), (uint8_t)(v >> 16)};
    return nvtWrite(addr, b, 3);
}
bool nvtWrite4(uint32_t addr, uint32_t v) {
    uint8_t b[4] = {(uint8_t)v, (uint8_t)(v >> 8), (uint8_t)(v >> 16), (uint8_t)(v >> 24)};
    return nvtWrite(addr, b, 4);
}

void nvtBootloaderReset() {
    (void)nvtWrite8(kNvtSwRstSif, 0x69);
    IOSleep(5);
}

void nvtStopCrcReboot() {
    uint8_t flag = 0, after = 0, id[4] = {0};
    (void)nvtRead(kNvtCrcErrFlag, &flag, 1);
    (void)nvtRead(kNvtChipVerTrim, id, sizeof(id));
    const bool inLoop = id[0] == 0xfc || (id[0] == 0xff && id[1] == 0xff && id[2] == 0xff);
    if (flag == 0xa5 && !inLoop) return;
    for (int tries = 0; tries < 5; ++tries) {
        (void)nvtWrite8(kNvtSwRstSif, 0xaa);
        (void)nvtWrite8(kNvtSwRstSif, 0xaa);
        IOSleep(1);
        (void)nvtWrite8(kNvtCrcErrFlag, 0xa5);
        if (nvtRead(kNvtCrcErrFlag, &after, 1) && after == 0xa5) break;
    }
}

bool nvtIdentify() {
    (void)nvtWrite8(kNvtEngRst, 0x5a);
    IOSleep(11);
    for (unsigned retry = 0; retry < 5; ++retry) {
        nvtStopCrcReboot();
        nvtBootloaderReset();
        if (!nvtSetPage(kNvtChipVerTrim)) continue;
        uint8_t wr[7] = {(uint8_t)((kNvtChipVerTrim & 0x7fu) | 0x80u), 0, 0, 0, 0, 0, 0};
        if (!spiXfer(wr, nullptr, 7)) continue;
        uint8_t id[6] = {0};
        if (!nvtRead(kNvtChipVerTrim, id, 6)) continue;
        memcpy(gTrim, id, 6);
        if (id[3] == 0x32 && id[4] == 0x65 && id[5] == 0x03) {
            uint8_t casc = 0;
            (void)nvtRead(kNvtEnbCasc, &casc, 1);
            gCascade = (casc & 1u) == 0;
            return true;
        }
        IOSleep(10);
    }
    return false;
}

bool imageParse(const uint8_t *fw, uint32_t size) {
    if (size < 0x40) return false;
    const uint32_t end = le32(fw);
    if (end < 0x30 || end > size) return false;
    gImageCascadeHeader = (fw[0x20] & 0x02) != 0;
    unsigned info = 0, overlay = 0;
    if (gImageCascadeHeader) {
        for (uint32_t pos = 0x30; pos < end / 2; pos += 0x10) info++;
        info++;
    } else {
        for (uint32_t pos = 0x30; pos < end; pos += 0x10) info++;
    }
    if (fw[0x28] & 0x10) overlay = fw[0x28] & 0x0f;
    gPartCount = 2 + info + overlay;
    if (gPartCount > kNvtMaxParts) return false;
    bool foundHeader = false;
    for (unsigned i = 0; i < gPartCount; ++i) {
        NvtPart &p = gParts[i];
        if (i < 2) {
            p.bin = le32(fw + 12 * i);
            p.sram = le32(fw + 12 * i + 4);
            p.size = le32(fw + 12 * i + 8);
            p.crc = le32(fw + 0x18 + 4 * i);
        } else {
            uint32_t pos = 0;
            if (i < 2 + info) {
                pos = (!foundHeader) ? (0x30 + 0x10 * (i - 2)) : (gImageCascadeHeader ? end - 0x10 : 0x30 + 0x10 * (i - 2));
            } else {
                pos = gParts[1].bin + 0x10 * (i - 2 - info);
            }
            if ((uint64_t)pos + 16 > size) return false;
            p.sram = le32(fw + pos);
            p.size = le32(fw + pos + 4);
            p.bin = le32(fw + pos + 8);
            p.crc = le32(fw + pos + 12);
            if (i < 2 + info && p.bin < end && p.size != 0) foundHeader = true;
        }
        if ((uint64_t)p.bin + p.size > size) return false;
    }
    return gParts[0].size != 0 && gParts[1].size != 0;
}

bool waitResetState(uint8_t want, unsigned polls, uint8_t *seen) {
    for (unsigned i = 0; i <= polls; ++i) {
        uint8_t b[5] = {0};
        if (nvtRead(kNvtEventBuf + kEventResetComplete, b, sizeof(b))) {
            *seen = b[0];
            if (b[0] >= want && b[0] <= kResetStateMax) return true;
        }
        IOSleep(10);
    }
    return false;
}

bool imageDownload(const uint8_t *fw, uint32_t size) {
    static const uint8_t kClearReset[6] = {0};
    static const uint8_t kCrcCmd[2] = {0xae, 0x00};
    uint8_t state = 0;
    for (unsigned attempt = 1; attempt <= 3; ++attempt) {
        const char *stage = "reset";
        nvtStopCrcReboot();
        nvtBootloaderReset();
        stage = "crc";
        if (!nvtWrite3(kNvtIlmDes, gParts[0].sram) || !nvtWrite3(kNvtIlmLen, gParts[0].size) ||
            !nvtWrite4(kNvtGIlmCrc, gParts[0].crc) || !nvtWrite3(kNvtDlmDes, gParts[1].sram) ||
            !nvtWrite3(kNvtDlmLen, gParts[1].size) || !nvtWrite4(kNvtGDlmCrc, gParts[1].crc)) {
            goto retry;
        }
        if (gImageCascadeHeader) {
            stage = "autocopy-en";
            if (!nvtWrite8(kNvtTxAutoCopyEn, 0x56)) goto retry;
        }
        stage = "write";
        for (unsigned i = 0; i < gPartCount; ++i) {
            uint32_t left = gParts[i].size, sram = gParts[i].sram, bin = gParts[i].bin;
            if (!left) continue;
            if ((uint64_t)bin + left + 1 <= size) left++;
            while (left) {
                const uint32_t n = left < kNvtChunk ? left : kNvtChunk;
                if (!nvtWrite(sram, fw + bin, n)) goto retry;
                sram += n; bin += n; left -= n;
            }
        }
        if (gImageCascadeHeader) {
            stage = "autocopy-wait";
            uint8_t busy = 0xff;
            for (unsigned i = 0; i < 200 && busy; ++i) {
                if (!nvtRead(kNvtTxAutoCopyEn, &busy, 1)) goto retry;
                if (busy) IOSleep(1);
            }
            if (busy) goto retry;
        }
        stage = "boot";
        if (!nvtWrite(kNvtEventBuf + kEventResetComplete, kClearReset, sizeof(kClearReset)) ||
            !nvtWrite(kNvtEventBuf + kEventHostCmd, kCrcCmd, sizeof(kCrcCmd)) ||
            !nvtWrite8(kNvtBootRdy, 1)) {
            goto retry;
        }
        IOSleep(5);
        stage = "state";
        if (waitResetState(kResetStateInit, 60, &state)) {
            IOLog("[YUDI-TOUCH] fw running state=0x%x attempt=%u\n", state, attempt);
            return true;
        }
retry:
        IOLog("[YUDI-TOUCH] dl attempt %u failed at %s state=0x%x\n", attempt, stage, state);
    }
    return false;
}

void afterBoot() {
    uint8_t state = 0, info[38] = {0}, st = 0xff;
    const uint8_t zero = 0;
    (void)waitResetState(kResetStateRek, 50, &state);
    for (int attempt = 0; attempt < 4; ++attempt) {
        if (nvtRead(kNvtEventBuf + kEventFwInfo, info, sizeof(info)) && (uint8_t)(info[0] + info[1]) == 0xff) break;
        info[0] = info[1] = 0;
        IOSleep(10);
    }
    if ((uint8_t)(info[0] + info[1]) == 0xff) {
        memcpy(gFwInfo, info, sizeof(gFwInfo));
        uint32_t x = ((uint32_t)info[4] << 8) | info[5];
        uint32_t y = ((uint32_t)info[6] << 8) | info[7];
        // Handle either 1x or 10x FW info reporting in landscape (28800x18000 on yudi) or portrait (18000x28800).
        if ((x >= 1700 && x <= 1900 && y >= 2700 && y <= 3100) ||
            (x >= 2700 && x <= 3100 && y >= 1700 && y <= 1900)) { x *= 10; y *= 10; }
        if ((x >= 17000 && x <= 19000 && y >= 27000 && y <= 31000) ||
            (x >= 27000 && x <= 31000 && y >= 17000 && y <= 19000)) { gSpanX = x; gSpanY = y; }
        IOLog("[YUDI-TOUCH] fw=0x%x type=0x%x ch=%ux%u raw_xy=%ux%u span=%ux%u\n",
              info[0], info[13], info[2], info[3],
              (((uint32_t)info[4] << 8) | info[5]), (((uint32_t)info[6] << 8) | info[7]),
              gSpanX, gSpanY);
    } else {
        IOLog("[YUDI-TOUCH] fw info default span=%ux%u\n", gSpanX, gSpanY);
    }
    // Critical NT36532 handshake: clear EVENT_FW_STATUS so firmware does not watchdog-reset ~18s after boot.
    for (int i = 0; i < 20; ++i) {
        if (nvtWrite(kNvtEventBuf + kEventFwStatus, &zero, 1) &&
            nvtRead(kNvtEventBuf + kEventFwStatus, &st, 1) && st == 0) {
            break;
        }
        IOSleep(10);
    }
}

void touchIrq(void *) {
    if (!gTouchPinVa || !(gTouchPinVa[0xc / 4] & 1u)) {
        native_touch_irq_stats[2] = native_touch_irq_stats[2] + 1;
        return;
    }
    gTouchPinVa[0xc / 4] = 0;
    __asm__ volatile("dsb sy" ::: "memory");
    native_touch_irq_stats[1] = native_touch_irq_stats[1] + 1;
    __atomic_fetch_add(&gTouchIrqEvents, 1, __ATOMIC_RELEASE);
    thread_wakeup((event_t)&gTouchIrqEvents);
}

bool armTouchIrq() {
    gTouchPinVa = reinterpret_cast<volatile uint32_t *>(gTlmm.va + kPinIrq * 0x1000u);
    uint32_t cfg = gTouchPinVa[0x8 / 4];
    cfg &= ~((7u << 5) | (3u << 2) | (1u << 1) | 1u);
    cfg |= (3u << 5) | (1u << 2) | (1u << 1) | (1u << 4); // APSS target, rising edge, active high, raw status on
    gTouchPinVa[0x8 / 4] = cfg;
    gTouchPinVa[0xc / 4] = 0;
    __asm__ volatile("dsb sy" ::: "memory");
    if (!armcpu_spi_share && !armcpu_spi_attach) {
        native_touch_irq_stats[0] = 2;
        native_touch_irq_stats[3] = 0xffff;
        return false;
    }
    int rc = kIOReturnNotReady;
    for (unsigned tries = 0; tries < 120; ++tries) {
        rc = armcpu_spi_share ? armcpu_spi_share(kTlmmSpiIntid, touchIrq, nullptr)
                              : armcpu_spi_attach(kTlmmSpiIntid, false, touchIrq, nullptr, nullptr, nullptr);
        if (rc != kIOReturnNotReady) break;
        IOSleep(100);
    }
    native_touch_irq_stats[3] = (uint32_t)rc;
    if (rc) {
        native_touch_irq_stats[0] = 2;
        return false;
    }
    gTouchPinVa[0x8 / 4] = cfg | 1u;
    __asm__ volatile("dsb sy" ::: "memory");
    native_touch_irq_stats[0] = 1;
    return true;
}

void publishFingers(unsigned count, const int *ids, const int *xs, const int *ys) {
    native_touch_seq = native_touch_seq + 1;
    __asm__ volatile("dmb ish" ::: "memory");
    native_touch_count = count;
    for (unsigned i = 0; i < count && i < 12; ++i) {
        native_touch_ids[i] = ids[i];
        native_touch_xs[i] = xs[i];
        native_touch_ys[i] = ys[i];
    }
    if (count > 0) {
        native_touch_last_x = xs[0];
        native_touch_last_y = ys[0];
        native_touch_contacts = native_touch_contacts + count;
    }
    __asm__ volatile("dmb ish" ::: "memory");
    native_touch_seq = native_touch_seq + 1;
    if (void (*sink)(void *) = __atomic_load_n(&gTouchSink, __ATOMIC_ACQUIRE)) sink(gTouchSinkContext);
}

bool busUp(uint32_t hz) {
    gpioCfg(kPinIrq, 0, 0, 2, false);
    if (clocksOn(hz)) {
        const char *err = geniSpiInit(hz);
        if (!err) {
            gpioCfg(kPinMiso, kPinFuncSpi, 0, 6, false);
            gpioCfg(kPinMosi, kPinFuncSpi, 0, 6, false);
            gpioCfg(kPinClk, kPinFuncSpi, 0, 6, false);
            gpioCfg(kPinCs, kPinFuncSpi, 0, 6, false);
            gUseBitbang = false;
            if (nvtIdentify()) {
                IOLog("[YUDI-TOUCH] NT36532 on GENI SPI4 @ %u Hz (src=%u fifo=%u) trim=%02x%02x%02x%02x%02x%02x casc=%u\n",
                      gSpiHz, gSeSourceHz, gFifoDepth, gTrim[0], gTrim[1], gTrim[2], gTrim[3], gTrim[4], gTrim[5], gCascade);
                return true;
            }
        } else {
            IOLog("[YUDI-TOUCH] GENI SPI4 unavailable (%s), trying GPIO SPI\n", err);
        }
    }
    gUseBitbang = true;
    const unsigned pair[2][2] = {{kPinMiso, kPinMosi}, {kPinMosi, kPinMiso}};
    for (int a = 0; a < 2; ++a) {
        gBbIn = pair[a][0];
        gBbOut = pair[a][1];
        bitbangInit();
        if (nvtIdentify()) {
            IOLog("[YUDI-TOUCH] NT36532 on GPIO SPI (in=%u out=%u) trim=%02x%02x%02x%02x%02x%02x casc=%u\n",
                  gBbIn, gBbOut, gTrim[0], gTrim[1], gTrim[2], gTrim[3], gTrim[4], gTrim[5], gCascade);
            return true;
        }
    }
    return false;
}

void touchThread(void *, wait_result_t) {
    thread_set_thread_name(current_thread(), "yudi-touch");
    IOSleep(1500);
    uint32_t hz = 9600000u;
    PE_parse_boot_argn("touch-hz", &hz, sizeof(hz));
    if (hz < 100000u || hz > 9600000u) hz = 9600000u;
    PE_parse_boot_argn("touch-rot", &gRot, sizeof(gRot));
    PE_parse_boot_argn("touch-x-off", &gOffX, sizeof(gOffX));
    PE_parse_boot_argn("touch-y-off", &gOffY, sizeof(gOffY));
    PE_parse_boot_argn("touch-x-scale", &gScaleX, sizeof(gScaleX));
    PE_parse_boot_argn("touch-y-scale", &gScaleY, sizeof(gScaleY));
    PE_parse_boot_argn("touch-poll-ms", &gPollMs, sizeof(gPollMs));
    PE_parse_boot_argn("touch-idle-ms", &gIdleMs, sizeof(gIdleMs));
    if (gScaleX < 500u || gScaleX > 1500u) gScaleX = 1000u;
    if (gScaleY < 500u || gScaleY > 1500u) gScaleY = 1000u;
    if (gPollMs < 2u || gPollMs > 20u) gPollMs = 4u;
    if (gIdleMs < gPollMs || gIdleMs > 50u) gIdleMs = 8u;

    gTxBuf = static_cast<uint8_t *>(IOMallocData(kNvtChunk + 8));
    gRxBuf = static_cast<uint8_t *>(IOMallocData(kNvtChunk + 8));
    if (!gTxBuf || !gRxBuf || !gGcc.open(kGccBase, kGccSize) ||
        !gTlmm.open(kTlmmBase, kTlmmSize) || !gSe.open(kSeBase, kSeSize)) {
        native_touch_error = -12;
        IOLog("[YUDI-TOUCH] mapping/alloc failed\n");
        thread_terminate(current_thread());
        return;
    }
    native_touch_stage_done = 1;
    if (!busUp(hz)) {
        native_touch_error = -19;
        IOLog("[YUDI-TOUCH] no NT36532 answer on SPI4; continuing without touch\n");
        thread_terminate(current_thread());
        return;
    }
    native_touch_stage_done = 3;
    if (native_touch_stage_req < 4) {
        thread_terminate(current_thread());
        return;
    }
    if (!native_touch_firmware_size) {
        native_touch_error = -2;
        IOLog("[YUDI-TOUCH] missing embedded firmware\n");
        thread_terminate(current_thread());
        return;
    }
    if (!imageParse(native_touch_firmware, native_touch_firmware_size)) {
        native_touch_error = -22;
        IOLog("[YUDI-TOUCH] firmware header invalid\n");
        thread_terminate(current_thread());
        return;
    }
    if (!imageDownload(native_touch_firmware, native_touch_firmware_size)) {
        native_touch_error = -5;
        IOLog("[YUDI-TOUCH] firmware download failed\n");
        thread_terminate(current_thread());
        return;
    }
    afterBoot();
    native_touch_stage_done = 4;

    unsigned pollOnly = 0;
    PE_parse_boot_argn("touch-poll", &pollOnly, sizeof(pollOnly));
    const bool irqArmed = !pollOnly && armTouchIrq();
    IOLog("[YUDI-TOUCH] ready irq=%u rot=%u span=%ux%u\n", irqArmed ? 1u : 0u, gRot, gSpanX, gSpanY);

    uint8_t pt[kNvtPointLen];
    uint32_t seenIrq = gTouchIrqEvents;
    bool prevDown = false;
    unsigned zeroStreak = 0;
    unsigned idleLoops = 0;
    unsigned healthTicks = 0;
    unsigned deadStreak = 0;
    unsigned lastPubCount = 0;
    int lastPubIds[kNvtFingers] = {}, lastPubXs[kNvtFingers] = {}, lastPubYs[kNvtFingers] = {};
    for (;;) {
        if (__atomic_exchange_n(&gTouchReloadReq, 0u, __ATOMIC_ACQ_REL)) {
            if (prevDown) { publishFingers(0, nullptr, nullptr, nullptr); prevDown = false; lastPubCount = 0; }
            IOSleep(60);
            IOLog("[YUDI-TOUCH] panel-reset reload requested -> redownloading fw\n");
            if (imageDownload(native_touch_firmware, native_touch_firmware_size)) afterBoot();
            deadStreak = 0;
            healthTicks = 0;
            idleLoops = 0;
            continue;
        }
        if (irqArmed) {
            uint64_t deadline = 0;
            clock_interval_to_deadline(200, NSEC_PER_MSEC, &deadline);
            assert_wait_deadline((event_t)&gTouchIrqEvents, THREAD_UNINT, deadline);
            if (gTouchIrqEvents != seenIrq) clear_wait(current_thread(), THREAD_AWAKENED);
            else thread_block(THREAD_CONTINUE_NULL);
            seenIrq = gTouchIrqEvents;
        } else {
            // Adaptive polling: default 8 ms (~125 Hz) while active or within ~2.4 s of last touch, 14 ms when idle.
            IOSleep((prevDown || idleLoops < 300u) ? gPollMs : gIdleMs);
        }
        if (__atomic_exchange_n(&gTouchAliveCheckReq, 0u, __ATOMIC_ACQ_REL) || (!prevDown && ++healthTicks >= 250u)) {
            healthTicks = 0;
            uint8_t fi[2] = {0, 0};
            const bool alive = nvtRead(kNvtEventBuf + kEventFwInfo, fi, sizeof(fi)) &&
                               fi[0] != 0 && (uint8_t)(fi[0] + fi[1]) == 0xff;
            if (!alive) {
                if (++deadStreak >= 2u) {
                    if (prevDown) { publishFingers(0, nullptr, nullptr, nullptr); prevDown = false; lastPubCount = 0; }
                    IOLog("[YUDI-TOUCH] fw health lost (%02x,%02x) -> redownloading fw\n", fi[0], fi[1]);
                    if (imageDownload(native_touch_firmware, native_touch_firmware_size)) afterBoot();
                    deadStreak = 0;
                    continue;
                }
            } else {
                deadStreak = 0;
            }
        }
        if (!nvtRead(kNvtEventBuf, pt, sizeof(pt))) continue;
        native_touch_frames = native_touch_frames + 1;
        bool esd = true;
        for (int i = 0; i < 6; ++i) esd = esd && (pt[i] == 0x77);
        if (esd) {
            if (prevDown) { publishFingers(0, nullptr, nullptr, nullptr); prevDown = false; }
            idleLoops = 0;
            IOLog("[YUDI-TOUCH] ESD recovery -> redownloading fw\n");
            if (imageDownload(native_touch_firmware, native_touch_firmware_size)) afterBoot();
            continue;
        }
        int ids[kNvtFingers], xs[kNvtFingers], ys[kNvtFingers];
        unsigned count = 0;
        for (unsigned i = 0; i < kNvtFingers; ++i) {
            const uint8_t *t = pt + 6 * i;
            const unsigned id = t[0] >> 3;
            const unsigned st = t[0] & 7u;
            if (id == 0 || id > kNvtFingers || (st != 1 && st != 2)) continue;
            const uint32_t rx = ((uint32_t)t[1] << 8) | t[2];
            const uint32_t ry = ((uint32_t)t[3] << 8) | t[4];
            if (rx == 0u && ry == 0u) continue;
            if (count == 0) {
                native_touch_raw_x = (int)rx;
                native_touch_raw_y = (int)ry;
                if ((int32_t)rx < native_touch_raw_extent[0]) native_touch_raw_extent[0] = (int32_t)rx;
                if ((int32_t)rx > native_touch_raw_extent[1]) native_touch_raw_extent[1] = (int32_t)rx;
                if ((int32_t)ry < native_touch_raw_extent[2]) native_touch_raw_extent[2] = (int32_t)ry;
                if ((int32_t)ry > native_touch_raw_extent[3]) native_touch_raw_extent[3] = (int32_t)ry;
            }
            const uint32_t spanX = gSpanX > 1u ? gSpanX : 18000u;
            const uint32_t spanY = gSpanY > 1u ? gSpanY : 28800u;
            const uint32_t crx = rx < spanX ? rx : (spanX - 1u);
            const uint32_t cry = ry < spanY ? ry : (spanY - 1u);
            // Normalize into landscape 28800 x 18000 (matching NativeHidInput transformCoordinate(28800, 18000)).
            const uint32_t sx = (uint32_t)((uint64_t)crx * 17999ull / (spanX - 1u)); // 0..17999 (portrait X)
            const uint32_t sy = (uint32_t)((uint64_t)cry * 28799ull / (spanY - 1u)); // 0..28799 (portrait Y)
            int outX = 0, outY = 0;
            switch (gRot & 3u) {
            case 0: outX = (int)sy;            outY = (int)sx;            break;
            case 1: outX = (int)sy;            outY = (int)(17999u - sx); break; // matches yudi Linux nt36xxx.c
            case 2: outX = (int)(28799u - sy); outY = (int)sx;            break;
            default: outX = (int)(28799u - sy); outY = (int)(17999u - sx); break;
            }
            if (gScaleX != 1000u || gOffX != 0) {
                int64_t cx = ((int64_t)outX * (int64_t)gScaleX) / 1000 + (int64_t)gOffX * 10;
                if (cx < 0) cx = 0;
                if (cx > 28799) cx = 28799;
                outX = (int)cx;
            }
            if (gScaleY != 1000u || gOffY != 0) {
                int64_t cy = ((int64_t)outY * (int64_t)gScaleY) / 1000 + (int64_t)gOffY * 10;
                if (cy < 0) cy = 0;
                if (cy > 17999) cy = 17999;
                outY = (int)cy;
            }
            ids[count] = (int)(id - 1);
            xs[count] = outX;
            ys[count] = outY;
            count++;
        }
        if (count > 0) {
            zeroStreak = 0;
            bool changed = (count != lastPubCount);
            for (unsigned i = 0; !changed && i < count; ++i) {
                if (ids[i] != lastPubIds[i] || xs[i] != lastPubXs[i] || ys[i] != lastPubYs[i]) changed = true;
            }
            if (changed) {
                native_touch_valid = native_touch_valid + 1;
                publishFingers(count, ids, xs, ys);
                lastPubCount = count;
                for (unsigned i = 0; i < count; ++i) {
                    lastPubIds[i] = ids[i];
                    lastPubXs[i] = xs[i];
                    lastPubYs[i] = ys[i];
                }
            }
            prevDown = true;
            idleLoops = 0;
        } else if (prevDown) {
            /* 2-poll (~8 ms) lift debounce prevents mid-scan SPI empty reads from firing false tip-up (断触). */
            if (++zeroStreak >= 2u) {
                native_touch_valid = native_touch_valid + 1;
                publishFingers(0, nullptr, nullptr, nullptr);
                lastPubCount = 0;
                prevDown = false;
                zeroStreak = 0;
            }
            idleLoops = 0;
        } else if (idleLoops < 1000u) {
            ++idleLoops;
        }
    }
}

} // namespace

extern "C" void native_touch_set_sink(void (*sink)(void *), void *context) {
    gTouchSinkContext = context;
    __atomic_store_n(&gTouchSink, sink, __ATOMIC_RELEASE);
}

extern "C" void yudi_touch_set_cal(uint32_t rot, uint32_t sx, uint32_t sy, int32_t ox, int32_t oy) {
    gRot = rot & 3u;
    if (sx >= 500u && sx <= 1500u) gScaleX = sx;
    if (sy >= 500u && sy <= 1500u) gScaleY = sy;
    if (ox >= -5000 && ox <= 5000) gOffX = ox;
    if (oy >= -5000 && oy <= 5000) gOffY = oy;
}

extern "C" void yudi_touch_set_span(uint32_t spanX, uint32_t spanY) {
    if (spanX >= 1000u && spanX <= 65535u) gSpanX = spanX;
    if (spanY >= 1000u && spanY <= 65535u) gSpanY = spanY;
}

extern "C" void yudi_touch_request_reload(void) {
    __atomic_store_n(&gTouchReloadReq, 1u, __ATOMIC_RELEASE);
    __atomic_fetch_add(&gTouchIrqEvents, 1u, __ATOMIC_RELEASE);
    thread_wakeup((event_t)&gTouchIrqEvents);
}

extern "C" void yudi_touch_check_alive(void) {
    __atomic_store_n(&gTouchAliveCheckReq, 1u, __ATOMIC_RELEASE);
    __atomic_fetch_add(&gTouchIrqEvents, 1u, __ATOMIC_RELEASE);
    thread_wakeup((event_t)&gTouchIrqEvents);
}

extern "C" void yudi_touch_reset_extent(void) {
    native_touch_raw_extent[0] = 0x7fffffff;
    native_touch_raw_extent[1] = -1;
    native_touch_raw_extent[2] = 0x7fffffff;
    native_touch_raw_extent[3] = -1;
}

extern "C" size_t yudi_touch_get_info(char *buf, size_t cap) {
    return (size_t)snprintf(buf, cap,
        "st=%u/%u err=%d fr=%u val=%u hid=%u poll=%u/%ums rot=%u span=%ux%u scale=%u/%u off=%d/%d "
        "raw=%d,%d raw_ext=[%d..%d, %d..%d] out=%d,%d fw=%02x,%02x,%02x%02x,%02x%02x\r\n",
        native_touch_stage_req, native_touch_stage_done, native_touch_error,
        native_touch_frames, native_touch_valid, native_touch_hid_reports,
        gPollMs, gIdleMs, gRot, gSpanX, gSpanY, gScaleX, gScaleY, gOffX, gOffY,
        native_touch_raw_x, native_touch_raw_y,
        native_touch_raw_extent[0], native_touch_raw_extent[1],
        native_touch_raw_extent[2], native_touch_raw_extent[3],
        native_touch_last_x, native_touch_last_y,
        gFwInfo[0], gFwInfo[1], gFwInfo[4], gFwInfo[5], gFwInfo[6], gFwInfo[7]);
}

// wdt-pet=N (diagnostic, default off): the tablet goes black / back to fastboot about 4-5 minutes after boot. This reads and logs the APSS
// watchdog block of SM8475 (qcom kpss-wdt layout at 0x17c10000: RST 0x04, EN 0x08, STS 0x0c, BARK 0x10, BITE 0x14, 32.768 kHz sleep clock) and
// pets it (RST=1) every 3 s. N=2 also clears WDT_EN first (disable). Logs "[YUDI-WDT] ..." with IOLog and printf.
extern "C" int printf(const char *, ...);
static void wdtThread(void *, wait_result_t) {
    thread_set_thread_name(current_thread(), "yudi-wdt");
    unsigned mode = 0;
    PE_parse_boot_argn("wdt-pet", &mode, sizeof(mode));
    IOSleep(3000);
    Region w;
    if (!w.open(0x17c10000u, 0x1000u)) {
        IOLog("[YUDI-WDT] map failed\n");
        return;
    }
    uint32_t en = w.r(0x08), sts = w.r(0x0c), bark = w.r(0x10), bite = w.r(0x14);
    IOLog("[YUDI-WDT] mode=%u en=%u sts=0x%x bark=%u (%u ms) bite=%u (%u ms)\n", mode, en, sts, bark, bark * 1000u / 32768u, bite, bite * 1000u / 32768u);
    printf("[YUDI-WDT] mode=%u en=%u sts=0x%x bark=%u bite=%u\n", mode, en, sts, bark, bite);
    if (mode >= 2) {
        w.w(0x08, 0);
        IOLog("[YUDI-WDT] disabled, en now %u\n", w.r(0x08));
    }
    for (unsigned n = 0;; n++) {
        w.w(0x04, 1);
        if (n % 20 == 0) IOLog("[YUDI-WDT] pet #%u en=%u sts=0x%x\n", n, w.r(0x08), w.r(0x0c));
        IOSleep(3000);
    }
}

extern "C" void native_touch_probe(void) {
    unsigned wdt = 0;
    static bool wdtStarted;
    if (!wdtStarted && PE_parse_boot_argn("wdt-pet", &wdt, sizeof(wdt)) && wdt) {
        wdtStarted = true;
        thread_t wthread = nullptr;
        if (kernel_thread_start(wdtThread, nullptr, &wthread) == KERN_SUCCESS) thread_deallocate(wthread);
    }
    unsigned stage = 0;
    if (!PE_parse_boot_argn("touch", &stage, sizeof(stage)) || !stage) return;
    if (native_touch_stage_req) return;
    native_touch_stage_req = stage;
    thread_t thread = nullptr;
    if (kernel_thread_start(touchThread, nullptr, &thread) == KERN_SUCCESS) thread_deallocate(thread);
}
