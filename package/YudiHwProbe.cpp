// SPDX-License-Identifier: BSD-2-Clause-Patent
// Xiaomi Pad 6 Max 14 (yudi, SM8475) opt-in Port 0 hardware probes:
//   kind=1 ("audio probe"): 8x Cirrus Logic CS35L43 I2C DEVID/REVID probe on
//          qupv3_se15_i2c (0x00880000, pins 56/57) + qupv3_se17_i2c (0x00888000, pins 64/65).
//   kind=2 ("wifi status"): 100% read-only PCIe0 GDSC/clocks/TLMM/SPMI v7 observer status.
//   kind=3 ("wifi link"):   Stage-1 SM8475 QCA6490 cold PCIe0 link + BAR0 0x110317cb
//          + TCSR HW rev probe (ZERO SMMU writes, bus master OFF).

#include <IOKit/IODeviceMemory.h>
#include <IOKit/IOLib.h>
#include <kern/clock.h>
#include <mach/vm_param.h>
#include <libkern/libkern.h>
#include <string.h>

extern "C" {
#include "GeniI2c.h"
#include "QcomRpmh.h"
#include "TouchBoard.h"
bool sm8550_apps_smmu_lock(void) __attribute__((weak_import));
void sm8550_apps_smmu_unlock(void) __attribute__((weak_import));
}

namespace {

struct Win {
    IOMemoryMap *map = nullptr;
    volatile uint8_t *va = nullptr;
    size_t len = 0;

    bool open(uint64_t pa, size_t n, IOOptionBits cache = kIOMapInhibitCache) {
        const uint64_t mask = static_cast<uint64_t>(PAGE_SIZE) - 1ull;
        const uint64_t off = pa & mask;
        const uint64_t span = (static_cast<uint64_t>(n) + off + mask) & ~mask;
        IODeviceMemory *m = IODeviceMemory::withRange(pa - off, span);
        map = m ? m->map(kIOMapAnywhere | cache) : nullptr;
        if (m) m->release();
        va = map ? reinterpret_cast<volatile uint8_t *>(map->getVirtualAddress() + off) : nullptr;
        len = va ? n : 0;
        return va != nullptr;
    }
    void close() {
        if (map) map->release();
        map = nullptr;
        va = nullptr;
        len = 0;
    }
    uint32_t r(size_t o) const {
        const uint32_t v = *reinterpret_cast<volatile uint32_t *>(va + o);
        __asm__ volatile("dmb oshld" ::: "memory");
        return v;
    }
    void w(size_t o, uint32_t v) {
        *reinterpret_cast<volatile uint32_t *>(va + o) = v;
        __asm__ volatile("dsb oshst" ::: "memory");
    }
    ~Win() { close(); }
};

uint64_t nowMs() {
    uint64_t ns = 0;
    absolutetime_to_nanoseconds(mach_absolute_time(), &ns);
    return ns / 1000000ULL;
}

bool waitReg(Win &w, size_t off, uint32_t mask, uint32_t val, unsigned ms) {
    const uint64_t end = nowMs() + ms;
    do {
        if ((w.r(off) & mask) == val) return true;
        IOSleep(1);
    } while (nowMs() < end);
    return false;
}

uint32_t geniIoRd(void *ctx, uint32_t reg) {
    return static_cast<Win *>(ctx)->r(reg);
}
void geniIoWr(void *ctx, uint32_t reg, uint32_t v) {
    static_cast<Win *>(ctx)->w(reg, v);
}

// SM8475 Active TCS 4 single-rail vote (exact PongPlatformResources sequence).
bool rpmhVoteTcs4(Win &rsc, uint32_t addr, uint32_t value) {
    bool locked = false;
    for (unsigned w = 0; w < 200 && !locked; ++w) {
        if (!sm8550_apps_smmu_lock || !sm8550_apps_smmu_unlock) { locked = true; break; }
        if (sm8550_apps_smmu_lock()) { locked = true; break; }
        IOSleep(1);
    }
    if (!locked) return false;

    bool ok = false;
    const uint32_t b = 0xd00u + 4u * 0x2a0u;
    const uint32_t other = 0xd00u + 3u * 0x2a0u;
    const uint32_t caps = rsc.r(0xcu);
    const uint32_t count = (caps >> 12) & 63u;
    const uint32_t ncpt = (caps >> 27) & 31u;
    if (((rsc.r(0) >> 16) & 255u) < 3u && count >= 8u && ncpt >= 1u && rsc.r(b + 0x18u)) {
        bool conflict = false;
        if (!rsc.r(other + 0x18u)) {
            const uint32_t mask = rsc.r(other + 0x1cu);
            for (unsigned i = 0; i < ncpt && i < 16u; ++i) {
                if ((mask & (1u << i)) && rsc.r(other + 0x34u + 20u * i) == addr) {
                    conflict = true;
                    break;
                }
            }
        }
        if (!conflict) {
            rsc.w(0xd00u, rsc.r(0xd00u) & ~(1u << 4));
            rsc.w(b + 0x14u, rsc.r(b + 0x14u) & ~((1u << 24) | (1u << 16)));
            rsc.w(b + 0x1cu, 0u);
            rsc.w(0xd08u, 1u << 4);
            for (unsigned w = 0; w < 20 && (rsc.r(0xd04u) & (1u << 4)); ++w) IOSleep(1);
            if (!(rsc.r(0xd04u) & (1u << 4))) {
                rsc.w(b + 0x30u, 0x10108u);
                rsc.w(b + 0x34u, addr);
                rsc.w(b + 0x38u, value);
                rsc.w(b + 0x10u, 1u);
                rsc.w(b + 0x1cu, 1u);
                rsc.w(b + 0x14u, 1u << 16);
                rsc.w(b + 0x14u, (1u << 16) | (1u << 24));
                bool progressed = false, done = false;
                for (unsigned w = 0; w < 10000; ++w) {
                    const uint32_t st = rsc.r(b + 0x3cu), idle = rsc.r(b + 0x18u);
                    if ((st & 0x10100u) != 0x10100u || !idle) progressed = true;
                    if ((st & 0x10100u) == 0x10100u && idle && (progressed || (rsc.r(0xd04u) & (1u << 4)))) {
                        done = true;
                        break;
                    }
                    IODelay(10);
                }
                if (done) {
                    rsc.w(b + 0x1cu, 0u);
                    rsc.w(0xd08u, 1u << 4);
                    rsc.w(b + 0x14u, rsc.r(b + 0x14u) & ~(1u << 24));
                    ok = true;
                }
            }
        }
    }
    if (sm8550_apps_smmu_unlock) sm8550_apps_smmu_unlock();
    return ok;
}

void tlmmPin(Win &tlmm, unsigned p, uint32_t conf, int val) {
    const size_t reg = static_cast<size_t>(p) * 0x1000u;
    const uint32_t old = tlmm.r(reg);
    conf = (old & ~0x3ffu) | (conf & 0x3ffu);
    if (old & (1u << 11)) conf |= (1u << 12); // claim EGPIO ownership for APPS
    if (val >= 0) tlmm.w(reg + 4u, val ? 2u : 0u);
    tlmm.w(reg, conf);
    if (val >= 0) tlmm.w(reg + 4u, val ? 2u : 0u);
}

// ---- Track 3: 8x Cirrus Logic CS35L43 I2C DEVID/REVID probe ----
bool cs35Read32(GeniI2c &g, uint8_t addr, uint32_t regBe, uint32_t *out) {
    uint8_t tx[4] = {
        static_cast<uint8_t>(regBe >> 24),
        static_cast<uint8_t>(regBe >> 16),
        static_cast<uint8_t>(regBe >> 8),
        static_cast<uint8_t>(regBe),
    };
    g.address = addr;
    if (geni_i2c_start_read_bytes(&g, tx, 4u, 4u)) return false;
    for (int stageLeft = 3; stageLeft > 0;) {
        for (unsigned i = 0; i < 1000; ++i) {
            const int r = geni_i2c_poll(&g);
            if (r == GeniDone) {
                const uint32_t rx = g.rx;
                *out = (rx >> 24) | ((rx >> 8) & 0xff00u) | ((rx << 8) & 0xff0000u) | (rx << 24);
                return true;
            }
            if (r == GeniFailed) return false;
            IODelay(20);
        }
        if (geni_i2c_timeout(&g) != GeniPending) break;
        --stageLeft;
    }
    return false;
}

int probeAudioCs35l43(char *out, size_t cap) {
    Win gcc, tlmm, se[2];
    if (!gcc.open(0x00100000ULL, 0xa0000u) || !tlmm.open(0x0f100000ULL, 0xd0000u) ||
        !se[0].open(0x00880000ULL, 0x4000u) || !se[1].open(0x00888000ULL, 0x4000u)) {
        snprintf(out, cap, "map fail");
        return -12;
    }

    // SM8450/SM8475 QUPv3 Wrap2 (GCC 0x62010): bits 0(core),1(s_ahb),2(m_ahb),3(core_2x),4(se0/qup15),6(se2/qup17)
    gcc.w(0x62018u, gcc.r(0x62018u) | 1u); // GPLL0
    gcc.w(0x62010u, gcc.r(0x62010u) | 0x5fu);
    static const uint32_t kHalts[6] = {0x33280u, 0x3328cu, 0x2e004u, 0x2e008u, 0x2e00cu, 0x2e274u};
    bool clksOk = false;
    for (unsigned i = 0; i < 2000 && !clksOk; ++i) {
        clksOk = true;
        for (uint32_t h : kHalts) {
            const uint32_t v = gcc.r(h);
            if ((v & (1u << 31)) && !(v & 2u)) clksOk = false;
        }
        if (!clksOk) IODelay(10);
    }
    if (!clksOk) {
        snprintf(out, cap, "qup2 clk halt fail vote=0x%x h=(%x,%x,%x,%x,%x,%x)",
                 gcc.r(0x62010u), gcc.r(kHalts[0]), gcc.r(kHalts[1]), gcc.r(kHalts[2]),
                 gcc.r(kHalts[3]), gcc.r(kHalts[4]), gcc.r(kHalts[5]));
        return -5;
    }

    // TLMM pins: qupv3_se15_i2c = GPIO 56/57 (func 1), qupv3_se17_i2c = GPIO 64/65 (func 1), pull-up + 2mA
    const unsigned i2cPins[4] = {56u, 57u, 64u, 65u};
    for (unsigned p : i2cPins) tlmmPin(tlmm, p, 3u | (1u << 2), -1);

    // 8x CS35L43 reset GPIOs from yudi-dtbo.dts: TLH=1, TLL=3, TRL=103, TRH=106, BLH=87, BLL=108, BRL=92, BRH=128
    const unsigned rstPins[8] = {1u, 3u, 103u, 106u, 87u, 108u, 92u, 128u};
    for (unsigned p : rstPins) tlmmPin(tlmm, p, (1u << 9), 0);
    IOSleep(3);
    for (unsigned p : rstPins) tlmmPin(tlmm, p, (1u << 9), 1);
    IOSleep(6);

    static const uint32_t kRcg[2] = {0x2e014u, 0x2e27cu};
    constexpr uint32_t kClkCfg = (2u << 4) | 1u;
    constexpr uint32_t kSclCounters = (5u << 20) | (11u << 10) | 22u;
    GeniI2c bus[2] = {};
    uint32_t cfg[2] = {};
    bool busOk[2] = {false, false};
    for (unsigned b = 0; b < 2; ++b) {
        const uint32_t proto = (se[b].r(GENI_FW_REVISION) >> 8) & 0xffu;
        cfg[b] = (proto << 24) | (se[b].r(GENI_CLK_CFG) & 0xffffffu);
        if (proto != GENI_PROTO_I2C) continue;
        if (!(se[b].r(GENI_CLK_CFG) & 1u) || !se[b].r(GENI_SCL_COUNTERS)) {
            unsigned level = 0xffu;
            for (unsigned l = 0; l < TB_DFS_LEVELS && level == 0xffu; ++l) {
                const uint64_t hz = tb_dfs_level_hz(gcc.r(kRcg[b] + TB_RCG_PERF_CFG(l)),
                                                    gcc.r(kRcg[b] + TB_RCG_PERF_M(l)),
                                                    gcc.r(kRcg[b] + TB_RCG_PERF_N(l)));
                if (hz == 19200000ULL) level = l;
            }
            if (level == 0xffu) continue;
            se[b].w(0x28u, se[b].r(0x28u) | 0x7fu);
            se[b].w(0xe30u, se[b].r(0xe30u) | 0xfu);
            se[b].w(0x24u, 0x7fu);
            se[b].w(0x20u, 1u);
            se[b].w(0xe18u, 0u);
            se[b].w(0x7cu, level);
            se[b].w(GENI_CLK_CFG, kClkCfg);
            se[b].w(GENI_SCL_COUNTERS, kSclCounters);
        }
        const GeniIo io = {geniIoRd, geniIoWr, &se[b]};
        if (geni_i2c_prepare(&bus[b], &io, 0x40u, &cfg[b]) == 0) busOk[b] = true;
    }

    static const char *const kNames[8] = {"TLH", "TLL", "TRL", "TRH", "BLH", "BLL", "BRL", "BRH"};
    size_t pos = static_cast<size_t>(snprintf(out, cap, "se15=%x(%d) se17=%x(%d)", cfg[0], busOk[0], cfg[1], busOk[1]));
    unsigned found = 0;
    for (unsigned i = 0; i < 8; ++i) {
        const unsigned b = i / 4u;
        const uint8_t addr = static_cast<uint8_t>(0x40u + (i % 4u));
        uint32_t devid = 0, revid = 0;
        if (busOk[b] && cs35Read32(bus[b], addr, 0x00000000u, &devid) && cs35Read32(bus[b], addr, 0x00000004u, &revid)) {
            ++found;
            if (pos < cap) {
                pos += static_cast<size_t>(snprintf(out + pos, cap - pos, " %s=%x/%x", kNames[i], devid, revid));
            }
        } else if (pos < cap) {
            pos += static_cast<size_t>(snprintf(out + pos, cap - pos, " %s=ERR", kNames[i]));
        }
    }
    return found > 0 ? 0 : -2;
}

// ---- Track 2: QCA6490 / PCIe0 read-only status + Stage-1 cold link (ZERO SMMU writes) ----
struct PhyEntry { uint16_t off, val, dly; };
// Exact 82-entry qcom,phy-sequence from yudi stock capep.dts (100% identical to SM8475 Pong).
static const PhyEntry kYudiPcie0Phy[82] = {
    {576,3,0},{192,1,0},{204,49,0},{208,1,0},{96,255,0},{100,6,0},{0,76,0},{4,6,0},
    {224,144,0},{228,130,0},{244,7,0},{112,2,0},{16,2,0},{116,22,0},{20,22,0},{120,54,0},
    {24,54,0},{272,8,0},{188,14,0},{288,66,0},{128,10,0},{132,26,0},{32,20,0},{36,52,0},
    {136,130,0},{40,104,0},{144,171,0},{148,234,0},{152,2,0},{48,171,0},{52,170,0},{56,2,0},
    {320,20,0},{356,52,0},{60,1,0},{28,4,0},{372,22,0},{444,15,0},{368,160,0},{4516,56,0},
    {4316,17,0},{4448,191,0},{4452,191,0},{4456,183,0},{4460,234,0},{4444,63,0},{4468,92,0},{4472,156,0},
    {4476,26,0},{4480,137,0},{4464,220,0},{4488,148,0},{4492,91,0},{4496,26,0},{4500,137,0},{4300,240,0},
    {4104,9,0},{4116,5,0},{4172,8,0},{4176,8,0},{4312,15,0},{4376,28,0},{4344,7,0},{4600,8,0},
    {3716,21,0},{3728,63,0},{3812,2,0},{3648,6,0},{3644,24,0},{732,5,0},{904,119,0},{920,11,0},
    {992,15,0},{1548,29,0},{1556,7,0},{1568,193,0},{1684,0,0},{976,140,0},{5156,1,0},{5160,1,0},
    {512,0,0},{580,3,0}
};

int probeWifiStatus(char *out, size_t cap) {
    Win gcc, tlmm, spmi;
    if (!gcc.open(0x00100000ULL, 0xa0000u) || !tlmm.open(0x0f100000ULL, 0xd0000u) ||
        !spmi.open(0x0c400000ULL, 0x3000u)) {
        snprintf(out, cap, "map fail");
        return -12;
    }
    snprintf(out, cap,
             "gdsc=0x%x col=0x%x mux=0x%x ref=%x g80=%x/%x g81=%x/%x g94=%x/%x g95=%x/%x g96=%x/%x g204=%x/%x spmi=%x/%u",
             gcc.r(0x7b004u), gcc.r(0x62128u), gcc.r(0x7b060u), gcc.r(0x9c004u),
             tlmm.r(80u * 0x1000u), tlmm.r(80u * 0x1000u + 4u),
             tlmm.r(81u * 0x1000u), tlmm.r(81u * 0x1000u + 4u),
             tlmm.r(94u * 0x1000u), tlmm.r(94u * 0x1000u + 4u),
             tlmm.r(95u * 0x1000u), tlmm.r(95u * 0x1000u + 4u),
             tlmm.r(96u * 0x1000u), tlmm.r(96u * 0x1000u + 4u),
             tlmm.r(204u * 0x1000u), tlmm.r(204u * 0x1000u + 4u),
             spmi.r(0), spmi.r(4) & 0x7ffu);
    return 0;
}

bool bcmVoteSn7(Win &rsc, const uint8_t *copy) {
    auto u16 = [](const uint8_t *v) { return unsigned(v[0]) | (unsigned(v[1]) << 8); };
    auto u32 = [](const uint8_t *v) { return unsigned(v[0]) | (unsigned(v[1]) << 8) | (unsigned(v[2]) << 16) | (unsigned(v[3]) << 24); };
    for (unsigned s = 0; s < 8; ++s) {
        const uint8_t *h = copy + 8u + s * 16u;
        if (!u16(h)) break;
        const size_t heads = 144u + u16(h + 2), data = 144u + u16(h + 4), cnt = u16(h + 6);
        if (heads > 0x20000u || cnt > (0x20000u - heads) / 24u) return false;
        for (size_t i = 0; i < cnt; ++i) {
            const uint8_t *e = copy + heads + 24u * i;
            if (strncmp(reinterpret_cast<const char *>(e), "SN7", 8)) continue;
            const size_t aux = data + u16(e + 22), len = u16(e + 20);
            if (len < 8 || aux > 0x20000u || len > 0x20000u - aux) return false;
            const unsigned unit = u32(copy + aux), width = u16(copy + aux + 4), addr = u32(e + 16);
            if (!unit || !width || !addr) return false;
            const uint64_t scaled = (2000000ULL * width + 15ULL) / 16ULL;
            uint64_t x = (scaled * 1000ULL + unit - 1ULL) / unit;
            if (!x) x = 1;
            if (x > 0x3fffULL) x = 0x3fffULL;
            return rpmhVoteTcs4(rsc, addr, (1u << 30) | (1u << 29) | (static_cast<uint32_t>(x) << 14) | static_cast<uint32_t>(x));
        }
    }
    return false;
}

int probeWifiColdLink(char *out, size_t cap) {
    Win gcc, tlmm, rsc, dbw, parf, phy, dbi, atu, cfg, bar;
    if (!gcc.open(0x00100000ULL, 0xa0000u) || !tlmm.open(0x0f100000ULL, 0xd0000u) ||
        !rsc.open(0x17a20000ULL, 0x10000u) || !dbw.open(0x80860000ULL, 0x20000u)) {
        snprintf(out, cap, "map fail");
        return -12;
    }

    // Hold PERST# (94) & WLAN_EN (80) low first; configure CLKREQ# (95, func1) & WAKE# (96)
    tlmmPin(tlmm, 94u, 1u | (1u << 9), 0);
    tlmmPin(tlmm, 95u, 3u | (1u << 2), -1);
    tlmmPin(tlmm, 96u, 3u, -1);
    tlmmPin(tlmm, 80u, 1u | (1u << 9), 0);
    IOSleep(150);

    // Vote SM8475 QCA6490 & PCIe0 supplies via Active TCS 4
    uint8_t *copy = static_cast<uint8_t *>(IOMallocData(0x20000u));
    if (!copy) { snprintf(out, cap, "cmddb alloc fail"); return -12; }
    for (uint32_t i = 0; i < 0x20000u; i += 4u) {
        const uint32_t w = dbw.r(i);
        memcpy(copy + i, &w, 4u);
    }
    static const struct { const char *name; uint32_t mv; } kRails[8] = {
        {"smpe2", 1012u}, {"smpb11", 966u}, {"smpb10", 1800u}, {"smpc1", 1900u},
        {"smpb12", 1350u}, {"ldoe7", 2800u}, {"ldoc10", 1200u}, {"ldob5", 880u},
    };
    const char *badRail = nullptr;
    for (const auto &r : kRails) {
        QcomRpmhResource res = {};
        if (qcom_cmd_db_find(copy, 0x20000u, r.name, &res) ||
            !rpmhVoteTcs4(rsc, res.address + 8u, 7u) ||
            !rpmhVoteTcs4(rsc, res.address, r.mv) ||
            !rpmhVoteTcs4(rsc, res.address + 4u, 1u)) {
            badRail = r.name;
            break;
        }
    }
    if (!badRail) {
        QcomRpmhResource xo = {};
        if (qcom_cmd_db_find(copy, 0x20000u, "xo.lvl", &xo) || !rpmhVoteTcs4(rsc, xo.address, 3u)) badRail = "xo.lvl";
    }
    if (!badRail && !bcmVoteSn7(rsc, copy)) badRail = "SN7";
    IOFreeData(copy, 0x20000u);
    if (badRail) {
        snprintf(out, cap, "rail fail=%s", badRail);
        return -5;
    }
    IOSleep(20);

    // QCA6490 XO_CLK (204) + WLAN_EN (80) latch
    if (!(tlmm.r(81u * 0x1000u + 4u) & 1u)) IOSleep(100);
    tlmmPin(tlmm, 204u, (tlmm.r(204u * 0x1000u) & ~0x3cu) | (1u << 9), 1);
    IODelay(200);
    tlmmPin(tlmm, 80u, 3u | (7u << 6) | (1u << 9), 1);
    IODelay(1000);
    IOSleep(3);
    tlmmPin(tlmm, 204u, (tlmm.r(204u * 0x1000u) & ~0x3cu) | (1u << 9), 0);
    IOSleep(60);

    // PCIe0 GDSC + clocks (exact SM8475 sequence)
    gcc.w(0x62008u, gcc.r(0x62008u) & ~(1u << 4));
    gcc.w(0x7b060u, (gcc.r(0x7b060u) & ~3u) | 2u);
    gcc.w(0x62128u, gcc.r(0x62128u) & ~1u);
    gcc.w(0x7b004u, gcc.r(0x7b004u) & ~1u);
    if (!waitReg(gcc, 0x7b004u, 1u << 31, 1u << 31, 100)) {
        snprintf(out, cap, "pcie0 gdsc fail 0x%x", gcc.r(0x7b004u));
        return -5;
    }
    gcc.w(0x7b068u, 1u);
    gcc.w(0x7b064u, gcc.r(0x7b064u) | 1u);
    gcc.w(0x62018u, gcc.r(0x62018u) | 1u);
    if (!waitReg(gcc, 0u, 1u << 31, 1u << 31, 100)) { snprintf(out, cap, "gpll0 lock fail"); return -5; }
    gcc.w(0x7b04cu, (1u << 8) | 11u);
    gcc.w(0x7b048u, gcc.r(0x7b048u) | 1u);
    if (!waitReg(gcc, 0x7b064u, 1u, 0u, 20) || !waitReg(gcc, 0x7b048u, 1u, 0u, 20)) {
        snprintf(out, cap, "rcg update fail");
        return -5;
    }
    gcc.w(0x62008u, gcc.r(0x62008u) | 0x3fu);
    gcc.w(0x62000u, gcc.r(0x62000u) | (1u << 11) | (1u << 12) | (1u << 19) | (1u << 22));
    gcc.w(0x9c004u, gcc.r(0x9c004u) | 1u);
    static const uint32_t kBranches[5] = {0x7b01cu, 0x7b020u, 0x7b028u, 0x7b030u, 0x7b034u};
    for (uint32_t o : kBranches) {
        if (!waitReg(gcc, o, 1u << 31, 0u, 100)) {
            snprintf(out, cap, "branch 0x%x halted=0x%x", o, gcc.r(o));
            return -5;
        }
    }
    auto pulseRst = [&](uint32_t off) {
        gcc.w(off, gcc.r(off) | 1u); IODelay(1000);
        gcc.w(off, gcc.r(off) & ~1u); IODelay(1000);
    };
    pulseRst(0x7b000u);
    pulseRst(0x7c01cu);

    if (!parf.open(0x01c00000ULL, 0x3000u) || !phy.open(0x01c06000ULL, 0x2000u) ||
        !dbi.open(0x60000000ULL, 0x1000u) || !atu.open(0x60001000ULL, 0x1000u)) {
        snprintf(out, cap, "pcie mmio map fail");
        return -12;
    }

    parf.w(0x1b0u, parf.r(0x1b0u) & ~(1u << 8));
    phy.w(0x200u, 1u); phy.w(0x244u, 0u); phy.w(0x240u, 0u); IODelay(1000);
    parf.w(0x1000u, 4u); parf.w(0x40u, parf.r(0x40u) & ~1u); parf.w(0x350u, 0u); parf.w(0x358u, 0x04000000u);
    parf.w(0u, 0x365eu); parf.w(0x174u, parf.r(0x174u) | (1u << 4));
    parf.w(0x2b0u, 0u); parf.w(0x20u, parf.r(0x20u) & ~(1u << 5));
    parf.w(0x1a8u, parf.r(0x1a8u) | (1u << 31));
    for (const auto &e : kYudiPcie0Phy) {
        if (e.off == 0x200u && !(e.val & 1u)) gcc.w(0x7b060u, gcc.r(0x7b060u) & ~3u);
        phy.w(e.off, e.val);
        if (e.dly) IODelay(e.dly);
    }
    IODelay(1000);
    if (!waitReg(phy, 0x214u, 1u << 6, 0u, 200)) {
        snprintf(out, cap, "phy not ready st=0x%x", phy.r(0x214u));
        return -5;
    }

    // DesignWare x1 root port setup (target Gen2, NO SMMU changes!)
    dbi.w(0x8bcu, dbi.r(0x8bcu) | 1u);
    dbi.w(0x710u, (dbi.r(0x710u) & ~((0x3fu << 16) | (1u << 7))) | (1u << 16) | (1u << 5));
    dbi.w(0x80cu, (dbi.r(0x80cu) & ~0x1f00u) | 0x100u);
    dbi.w(0xb40u, 20u);
    const unsigned maxSpeed = dbi.r(0x7cu) & 15u;
    for (unsigned sp = 3; sp <= maxSpeed && sp <= 4; ++sp) {
        dbi.w(0x890u, (dbi.r(0x890u) & ~((3u << 24) | 1u)) | ((sp - 3u) << 24));
        dbi.w(0x8a8u, dbi.r(0x8a8u) & ~0x00ffff00u);
        dbi.w(0x8acu, dbi.r(0x8acu) & ~31u);
    }
    if (maxSpeed >= 3u) dbi.w(0x154u, 0x55555555u);
    if (maxSpeed >= 4u) dbi.w(0x178u, 0x55555555u);
    dbi.w(0x8bcu, dbi.r(0x8bcu) & ~1u);
    parf.w(0x2c4u, parf.r(0x2c4u) | (1u << 8));
    dbi.w(0x714u, dbi.r(0x714u) | (1u << 5));
    dbi.w(0x78u, (dbi.r(0x78u) & ~0x7000u) | 0x2000u);
    dbi.w(0x80u, dbi.r(0x80u) & ~0x13u);
    dbi.w(0x18u, 0x00010100u);
    *reinterpret_cast<volatile uint16_t *>(dbi.va + 4u) = 6u;
    dbi.w(0xa0u, (dbi.r(0xa0u) & ~15u) | 2u); // target Gen2

    IOSleep(110);
    tlmmPin(tlmm, 94u, 1u | (1u << 9), 1); // deassert PERST#
    IODelay(1000);
    parf.w(0x1b0u, parf.r(0x1b0u) | (1u << 8)); // enable LTSSM

    bool linked = false;
    uint64_t states = 0;
    const uint64_t end = nowMs() + 1000ULL;
    do {
        const uint32_t elbi = dbi.r(0xf28u), lnk = dbi.r(0x80u);
        states |= 1ULL << ((elbi >> 12) & 63u);
        if ((elbi & 0x400u) && (lnk & (1u << 29))) { linked = true; break; }
        IOSleep(2);
    } while (nowMs() < end);
    if (!linked) {
        snprintf(out, cap, "link timeout elbi=0x%x lnk=0x%x phy=0x%x st=0x%llx",
                 dbi.r(0xf28u), dbi.r(0x80u), phy.r(0x214u), (unsigned long long)states);
        tlmmPin(tlmm, 94u, 1u | (1u << 9), 0);
        return -60;
    }

    const uint32_t lnk = dbi.r(0x80u);
    const unsigned gen = (lnk >> 16) & 15u, width = (lnk >> 20) & 63u;
    if (gen == 1u || gen == 2u) {
        gcc.w(0x7b04cu, 1u);
        gcc.w(0x7b048u, gcc.r(0x7b048u) | 1u);
        (void)waitReg(gcc, 0x7b048u, 1u, 0u, 20);
    }
    dbi.w(0x20u, 0x63f06020u);
    atu.w(0u, 4u); atu.w(8u, 0x60100000u); atu.w(12u, 0u); atu.w(16u, 0x60100fffu);
    atu.w(20u, 0x01000000u); atu.w(24u, 0u); atu.w(4u, 0x80000000u);
    if (!waitReg(atu, 4u, 0x80000000u, 0x80000000u, 20) || !cfg.open(0x60100000ULL, 0x1000u)) {
        snprintf(out, cap, "linked Gen%ux%u cfg map fail", gen, width);
        return -12;
    }
    const uint32_t id = cfg.r(0u), sub = cfg.r(0x2cu), rev = cfg.r(8u);
    // Keep bus master OFF (cmd = 2: MEM space only, ZERO DMA!)
    *reinterpret_cast<volatile uint16_t *>(cfg.va + 4u) = 2u;
    cfg.w(0x10u, 0x60200004u);
    cfg.w(0x14u, 0u);
    constexpr size_t b = 0x200u;
    atu.w(b, 0u); atu.w(b + 8u, 0x60200000u); atu.w(b + 12u, 0u); atu.w(b + 16u, 0x63ffffffu);
    atu.w(b + 20u, 0x60200000u); atu.w(b + 24u, 0u); atu.w(b + 4u, 0x80000000u);
    (void)waitReg(atu, b + 4u, 0x80000000u, 0x80000000u, 20);
    unsigned pcieCap = 0, msiCap = 0;
    unsigned capPtr = cfg.r(0x34u) & 0xffu;
    for (unsigned n = 0; capPtr && n < 48; ++n) {
        const uint32_t v = cfg.r(capPtr);
        if ((v & 0xffu) == 0x10u) pcieCap = capPtr;
        if ((v & 0xffu) == 0x05u) msiCap = capPtr;
        capPtr = (v >> 8) & 0xffu;
    }
    uint32_t tcsr = 0xdeadbeefu;
    if (bar.open(0x60200000ULL, 0x200000u)) tcsr = bar.r(0x224u);
    snprintf(out, cap, "LINK_UP Gen%ux%u id=0x%08x sub=0x%08x rev=0x%08x pcie=0x%x msi=0x%x tcsr=0x%08x",
             gen, width, id, sub, rev, pcieCap, msiCap, tcsr);
    return (id == 0x110317cbu) ? 0 : -19;
}

// Trivial POD window (no destructor -> zero __mod_init_func / __cxa_atexit) for persistent 4-step Wi-Fi probe
struct RawWin {
    IOMemoryMap *map;
    volatile uint8_t *va;
    size_t len;
    bool open(uint64_t pa, size_t n, IOOptionBits cache = kIOMapInhibitCache) {
        const uint64_t mask = static_cast<uint64_t>(PAGE_SIZE) - 1ull;
        const uint64_t off = pa & mask;
        const uint64_t span = (static_cast<uint64_t>(n) + off + mask) & ~mask;
        IODeviceMemory *m = IODeviceMemory::withRange(pa - off, span);
        map = m ? m->map(kIOMapAnywhere | cache) : nullptr;
        if (m) m->release();
        va = map ? reinterpret_cast<volatile uint8_t *>(map->getVirtualAddress() + off) : nullptr;
        len = va ? n : 0;
        return va != nullptr;
    }
    uint32_t r(size_t o) const {
        const uint32_t v = *reinterpret_cast<volatile uint32_t *>(va + o);
        __asm__ volatile("dmb oshld" ::: "memory");
        return v;
    }
    void w(size_t o, uint32_t v) {
        *reinterpret_cast<volatile uint32_t *>(va + o) = v;
        __asm__ volatile("dsb oshst" ::: "memory");
    }
};
RawWin gWgcc, gWtlmm, gWrsc, gWdbw, gWparf, gWphy, gWdbi, gWatu, gWcfg, gWbar;

void tlmmPinRaw(RawWin &tlmm, unsigned p, uint32_t conf, int val) {
    const size_t reg = static_cast<size_t>(p) * 0x1000u;
    const uint32_t old = tlmm.r(reg);
    conf = (old & ~0x3ffu) | (conf & 0x3ffu);
    if (old & (1u << 11)) conf |= (1u << 12);
    if (val >= 0) tlmm.w(reg + 4u, val ? 2u : 0u);
    tlmm.w(reg, conf);
    if (val >= 0) tlmm.w(reg + 4u, val ? 2u : 0u);
}

bool waitRegRaw(RawWin &w, size_t off, uint32_t mask, uint32_t val, unsigned ms) {
    const uint64_t end = nowMs() + ms;
    do {
        if ((w.r(off) & mask) == val) return true;
        IOSleep(1);
    } while (nowMs() < end);
    return false;
}

bool rpmhVoteTcs4Raw(RawWin &rsc, uint32_t addr, uint32_t value) {
    Win tmp;
    tmp.va = rsc.va;
    tmp.len = rsc.len;
    const bool ok = rpmhVoteTcs4(tmp, addr, value);
    tmp.va = nullptr;
    tmp.map = nullptr;
    return ok;
}

bool bcmVoteSn7Raw(RawWin &rsc, const uint8_t *copy) {
    Win tmp;
    tmp.va = rsc.va;
    tmp.len = rsc.len;
    const bool ok = bcmVoteSn7(tmp, copy);
    tmp.va = nullptr;
    tmp.map = nullptr;
    return ok;
}

int probeWifiStep(unsigned step, char *out, size_t cap) {
    if (step == 1u) {
        if ((!gWgcc.va && !gWgcc.open(0x00100000ULL, 0xa0000u)) ||
            (!gWtlmm.va && !gWtlmm.open(0x0f100000ULL, 0xd0000u)) ||
            (!gWrsc.va && !gWrsc.open(0x17a20000ULL, 0x10000u)) ||
            (!gWdbw.va && !gWdbw.open(0x80860000ULL, 0x20000u))) {
            snprintf(out, cap, "s1 map fail");
            return -12;
        }
        tlmmPinRaw(gWtlmm, 94u, 1u | (1u << 9), 0);
        tlmmPinRaw(gWtlmm, 95u, 3u | (1u << 2), -1);
        tlmmPinRaw(gWtlmm, 96u, 3u, -1);
        tlmmPinRaw(gWtlmm, 80u, 1u | (1u << 9), 0);
        IOSleep(150);

        uint8_t *copy = static_cast<uint8_t *>(IOMallocData(0x20000u));
        if (!copy) { snprintf(out, cap, "s1 alloc fail"); return -12; }
        for (uint32_t i = 0; i < 0x20000u; i += 4u) {
            const uint32_t w = gWdbw.r(i);
            memcpy(copy + i, &w, 4u);
        }
        static const struct { const char *name; uint32_t mv; } kRails[8] = {
            {"smpe2", 1012u}, {"smpb11", 966u}, {"smpb10", 1800u}, {"smpc1", 1900u},
            {"smpb12", 1350u}, {"ldoe7", 2800u}, {"ldoc10", 1200u}, {"ldob5", 880u},
        };
        const char *badRail = nullptr;
        for (const auto &r : kRails) {
            QcomRpmhResource res = {};
            if (qcom_cmd_db_find(copy, 0x20000u, r.name, &res) ||
                !rpmhVoteTcs4Raw(gWrsc, res.address + 8u, 7u) ||
                !rpmhVoteTcs4Raw(gWrsc, res.address, r.mv) ||
                !rpmhVoteTcs4Raw(gWrsc, res.address + 4u, 1u)) {
                badRail = r.name;
                break;
            }
        }
        static const char *const kParents[2] = {"mx.lvl", "cx.lvl"};
        for (const char *pn : kParents) {
            if (badRail) break;
            QcomRpmhResource res = {};
            if (qcom_cmd_db_find(copy, 0x20000u, pn, &res) || !res.level_count) { badRail = pn; break; }
            unsigned idx = 0;
            for (unsigned i = 1; i < res.level_count; ++i) if (res.levels[i] > res.levels[idx]) idx = i;
            if (!rpmhVoteTcs4Raw(gWrsc, res.address, idx)) { badRail = pn; break; }
        }
        if (!badRail) {
            QcomRpmhResource xo = {};
            if (qcom_cmd_db_find(copy, 0x20000u, "xo.lvl", &xo) || !rpmhVoteTcs4Raw(gWrsc, xo.address, 3u)) badRail = "xo.lvl";
        }
        if (!badRail && !bcmVoteSn7Raw(gWrsc, copy)) badRail = "SN7";
        IOFreeData(copy, 0x20000u);
        if (badRail) { snprintf(out, cap, "s1 rail fail=%s", badRail); return -5; }
        IOSleep(20);
        snprintf(out, cap, "s1 rails+mx+cx+xo+SN7 OK");
        return 0;
    } else if (step == 2u) {
        if (!gWgcc.va || !gWtlmm.va) { snprintf(out, cap, "s2 run s1 first"); return -22; }
        if (!(gWtlmm.r(81u * 0x1000u + 4u) & 1u)) IOSleep(100);
        tlmmPinRaw(gWtlmm, 204u, (gWtlmm.r(204u * 0x1000u) & ~0x3cu) | (1u << 9), 1);
        IODelay(200);
        tlmmPinRaw(gWtlmm, 80u, 3u | (7u << 6) | (1u << 9), 1);
        IODelay(1000);
        IOSleep(3);
        tlmmPinRaw(gWtlmm, 204u, (gWtlmm.r(204u * 0x1000u) & ~0x3cu) | (1u << 9), 0);
        IOSleep(60);

        gWgcc.w(0x62008u, gWgcc.r(0x62008u) & ~(1u << 4));
        gWgcc.w(0x7b060u, (gWgcc.r(0x7b060u) & ~3u) | 2u);
        gWgcc.w(0x62128u, gWgcc.r(0x62128u) & ~1u);
        gWgcc.w(0x7b004u, gWgcc.r(0x7b004u) & ~1u);
        if (!waitRegRaw(gWgcc, 0x7b004u, 1u << 31, 1u << 31, 100)) {
            snprintf(out, cap, "s2 gdsc fail 0x%x", gWgcc.r(0x7b004u));
            return -5;
        }
        gWgcc.w(0x7b068u, 1u);
        gWgcc.w(0x7b064u, gWgcc.r(0x7b064u) | 1u);
        gWgcc.w(0x62018u, gWgcc.r(0x62018u) | 1u);
        if (!waitRegRaw(gWgcc, 0u, 1u << 31, 1u << 31, 100)) { snprintf(out, cap, "s2 gpll0 fail"); return -5; }
        gWgcc.w(0x7b04cu, (1u << 8) | 11u);
        gWgcc.w(0x7b048u, gWgcc.r(0x7b048u) | 1u);
        if (!waitRegRaw(gWgcc, 0x7b064u, 1u, 0u, 20) || !waitRegRaw(gWgcc, 0x7b048u, 1u, 0u, 20)) {
            snprintf(out, cap, "s2 rcg update fail");
            return -5;
        }
        gWgcc.w(0x62008u, gWgcc.r(0x62008u) | 0x3fu);
        gWgcc.w(0x62000u, gWgcc.r(0x62000u) | (1u << 11) | (1u << 12) | (1u << 19) | (1u << 22));
        gWgcc.w(0x9c004u, gWgcc.r(0x9c004u) | 1u);
        static const uint32_t kBranches[5] = {0x7b01cu, 0x7b020u, 0x7b028u, 0x7b030u, 0x7b034u};
        for (uint32_t o : kBranches) {
            if (!waitRegRaw(gWgcc, o, 1u << 31, 0u, 100)) {
                snprintf(out, cap, "s2 branch 0x%x halted=0x%x", o, gWgcc.r(o));
                return -5;
            }
        }
        auto pulseRst = [&](uint32_t off) {
            gWgcc.w(off, gWgcc.r(off) | 1u); IODelay(1000);
            gWgcc.w(off, gWgcc.r(off) & ~1u); IODelay(1000);
        };
        pulseRst(0x7b000u);
        pulseRst(0x7c01cu);
        snprintf(out, cap, "s2 gdsc=0x%x mux=0x%x g80=%x/%x OK",
                 gWgcc.r(0x7b004u), gWgcc.r(0x7b060u), gWtlmm.r(80u * 0x1000u), gWtlmm.r(80u * 0x1000u + 4u));
        return 0;
    } else if (step == 3u) {
        if (!gWgcc.va) { snprintf(out, cap, "s3 run s1..2 first"); return -22; }
        if ((!gWparf.va && !gWparf.open(0x01c00000ULL, 0x3000u)) ||
            (!gWphy.va && !gWphy.open(0x01c06000ULL, 0x2000u)) ||
            (!gWdbi.va && !gWdbi.open(0x60000000ULL, 0x1000u)) ||
            (!gWatu.va && !gWatu.open(0x60001000ULL, 0x1000u))) {
            snprintf(out, cap, "s3 mmio map fail");
            return -12;
        }
        gWparf.w(0x1b0u, gWparf.r(0x1b0u) & ~(1u << 8));
        gWphy.w(0x200u, 1u); gWphy.w(0x244u, 0u); gWphy.w(0x240u, 0u); IODelay(1000);
        gWparf.w(0x1000u, 4u); gWparf.w(0x40u, gWparf.r(0x40u) & ~1u); gWparf.w(0x350u, 0u); gWparf.w(0x358u, 0x04000000u);
        gWparf.w(0u, 0x365eu); gWparf.w(0x174u, gWparf.r(0x174u) | (1u << 4));
        gWparf.w(0x2b0u, 0u); gWparf.w(0x20u, gWparf.r(0x20u) & ~(1u << 5));
        gWparf.w(0x1a8u, gWparf.r(0x1a8u) | (1u << 31));
        for (const auto &e : kYudiPcie0Phy) {
            if (e.off == 0x200u && !(e.val & 1u)) gWgcc.w(0x7b060u, gWgcc.r(0x7b060u) & ~3u);
            gWphy.w(e.off, e.val);
            if (e.dly) IODelay(e.dly);
        }
        IODelay(1000);
        if (!waitRegRaw(gWphy, 0x214u, 1u << 6, 0u, 200)) {
            snprintf(out, cap, "s3 phy not ready st=0x%x", gWphy.r(0x214u));
            return -5;
        }
        for (unsigned i = 0; i < 256; ++i) gWparf.w(0x2000u + 4u * i, 0u);
        const unsigned bdfBytes[2] = {1u, 0u};
        unsigned crc = 0;
        for (unsigned byte : bdfBytes) {
            crc ^= byte;
            for (unsigned bit = 0; bit < 8; ++bit) crc = (crc & 0x80u) ? (((crc << 1) ^ 7u) & 255u) : ((crc << 1) & 255u);
        }
        gWparf.w(0x2000u + crc * 4u, 0x01000100u);
        gWparf.w(0x2c00u, gWparf.r(0x2c00u) & ~1u);
        snprintf(out, cap, "s3 phy_ready st=0x%x dbi0=0x%x OK", gWphy.r(0x214u), gWdbi.r(0u));
        return 0;
    } else if (step == 4u) {
        if (!gWparf.va || !gWdbi.va || !gWatu.va) { snprintf(out, cap, "s4 run s1..3 first"); return -22; }
        gWdbi.w(0x8bcu, gWdbi.r(0x8bcu) | 1u);
        gWdbi.w(0x710u, (gWdbi.r(0x710u) & ~((0x3fu << 16) | (1u << 7))) | (1u << 16) | (1u << 5));
        gWdbi.w(0x80cu, (gWdbi.r(0x80cu) & ~0x1f00u) | 0x100u);
        gWdbi.w(0xb40u, 20u);
        const unsigned maxSpeed = gWdbi.r(0x7cu) & 15u;
        for (unsigned sp = 3; sp <= maxSpeed && sp <= 4; ++sp) {
            gWdbi.w(0x890u, (gWdbi.r(0x890u) & ~((3u << 24) | 1u)) | ((sp - 3u) << 24));
            gWdbi.w(0x8a8u, gWdbi.r(0x8a8u) & ~0x00ffff00u);
            gWdbi.w(0x8acu, gWdbi.r(0x8acu) & ~31u);
        }
        if (maxSpeed >= 3u) gWdbi.w(0x154u, 0x55555555u);
        if (maxSpeed >= 4u) gWdbi.w(0x178u, 0x55555555u);
        gWdbi.w(0x8bcu, gWdbi.r(0x8bcu) & ~1u);
        gWparf.w(0x2c4u, gWparf.r(0x2c4u) | (1u << 8));
        gWdbi.w(0x714u, gWdbi.r(0x714u) | (1u << 5));
        gWdbi.w(0x78u, (gWdbi.r(0x78u) & ~0x7000u) | 0x2000u);
        gWdbi.w(0x80u, gWdbi.r(0x80u) & ~0x13u);
        gWdbi.w(0x18u, 0x00010100u);
        *reinterpret_cast<volatile uint16_t *>(gWdbi.va + 4u) = 6u;
        gWdbi.w(0xa0u, (gWdbi.r(0xa0u) & ~15u) | 2u);

        IOSleep(110);
        tlmmPinRaw(gWtlmm, 94u, 1u | (1u << 9), 1);
        IODelay(1000);
        gWparf.w(0x1b0u, gWparf.r(0x1b0u) | (1u << 8));

        bool linked = false;
        uint64_t states = 0;
        const uint64_t end = nowMs() + 1000ULL;
        do {
            const uint32_t elbi = gWdbi.r(0xf28u), lnk = gWdbi.r(0x80u);
            states |= 1ULL << ((elbi >> 12) & 63u);
            if ((elbi & 0x400u) && (lnk & (1u << 29))) { linked = true; break; }
            IOSleep(2);
        } while (nowMs() < end);
        if (!linked) {
            snprintf(out, cap, "s4 timeout elbi=0x%x lnk=0x%x phy=0x%x st=0x%llx",
                     gWdbi.r(0xf28u), gWdbi.r(0x80u), gWphy.r(0x214u), (unsigned long long)states);
            tlmmPinRaw(gWtlmm, 94u, 1u | (1u << 9), 0);
            return -60;
        }
        const uint32_t lnk = gWdbi.r(0x80u);
        const unsigned gen = (lnk >> 16) & 15u, width = (lnk >> 20) & 63u;
        if (gen == 1u || gen == 2u) {
            gWgcc.w(0x7b04cu, 1u);
            gWgcc.w(0x7b048u, gWgcc.r(0x7b048u) | 1u);
            (void)waitRegRaw(gWgcc, 0x7b048u, 1u, 0u, 20);
        }
        gWdbi.w(0x20u, 0x63f06020u);
        gWatu.w(0u, 4u); gWatu.w(8u, 0x60100000u); gWatu.w(12u, 0u); gWatu.w(16u, 0x60100fffu);
        gWatu.w(20u, 0x01000000u); gWatu.w(24u, 0u); gWatu.w(4u, 0x80000000u);
        if (!waitRegRaw(gWatu, 4u, 0x80000000u, 0x80000000u, 20) || (!gWcfg.va && !gWcfg.open(0x60100000ULL, 0x1000u))) {
            snprintf(out, cap, "s4 Gen%ux%u cfg fail", gen, width);
            return -12;
        }
        const uint32_t id = gWcfg.r(0u), sub = gWcfg.r(0x2cu), rev = gWcfg.r(8u);
        *reinterpret_cast<volatile uint16_t *>(gWcfg.va + 4u) = 2u; // bus master OFF
        gWcfg.w(0x10u, 0x60200004u);
        gWcfg.w(0x14u, 0u);
        constexpr size_t b = 0x200u;
        gWatu.w(b, 0u); gWatu.w(b + 8u, 0x60200000u); gWatu.w(b + 12u, 0u); gWatu.w(b + 16u, 0x63ffffffu);
        gWatu.w(b + 20u, 0x60200000u); gWatu.w(b + 24u, 0u); gWatu.w(b + 4u, 0x80000000u);
        (void)waitRegRaw(gWatu, b + 4u, 0x80000000u, 0x80000000u, 20);
        unsigned pcieCap = 0, msiCap = 0, capPtr = gWcfg.r(0x34u) & 0xffu;
        for (unsigned n = 0; capPtr && n < 48; ++n) {
            const uint32_t v = gWcfg.r(capPtr);
            if ((v & 0xffu) == 0x10u) pcieCap = capPtr;
            if ((v & 0xffu) == 0x05u) msiCap = capPtr;
            capPtr = (v >> 8) & 0xffu;
        }
        uint32_t tcsr = 0xdeadbeefu;
        if (gWbar.va || gWbar.open(0x60200000ULL, 0x200000u)) tcsr = gWbar.r(0x224u);
        snprintf(out, cap, "s4 LINK_UP Gen%ux%u id=0x%08x sub=0x%08x rev=0x%08x pcie=0x%x msi=0x%x tcsr=0x%08x",
                 gen, width, id, sub, rev, pcieCap, msiCap, tcsr);
        return (id == 0x110317cbu) ? 0 : -19;
    }
    snprintf(out, cap, "unknown wifi step=%u", step);
    return -22;
}

int probeWifiRail(uint32_t idx, char *out, size_t cap) {
    if ((!gWgcc.va && !gWgcc.open(0x00100000ULL, 0xa0000u)) ||
        (!gWtlmm.va && !gWtlmm.open(0x0f100000ULL, 0xd0000u)) ||
        (!gWrsc.va && !gWrsc.open(0x17a20000ULL, 0x10000u)) ||
        (!gWdbw.va && !gWdbw.open(0x80860000ULL, 0x20000u))) {
        snprintf(out, cap, "rail%u map fail", idx);
        return -12;
    }
    if (idx == 0u) {
        tlmmPinRaw(gWtlmm, 94u, 1u | (1u << 9), 0);
        tlmmPinRaw(gWtlmm, 95u, 3u | (1u << 2), -1);
        tlmmPinRaw(gWtlmm, 96u, 3u, -1);
        tlmmPinRaw(gWtlmm, 80u, 1u | (1u << 9), 0);
        IOSleep(150);
        snprintf(out, cap, "rail0 gpios(94,95,96,80) OK");
        return 0;
    }
    uint8_t *copy = static_cast<uint8_t *>(IOMallocData(0x20000u));
    if (!copy) { snprintf(out, cap, "rail%u alloc fail", idx); return -12; }
    for (uint32_t i = 0; i < 0x20000u; i += 4u) {
        const uint32_t w = gWdbw.r(i);
        memcpy(copy + i, &w, 4u);
    }
    int rc = 0;
    if (idx >= 1u && idx <= 8u) {
        static const struct { const char *name; uint32_t mv; } kRails[8] = {
            {"smpe2", 1012u}, {"smpb11", 966u}, {"smpb10", 1800u}, {"smpc1", 1900u},
            {"smpb12", 1350u}, {"ldoe7", 2800u}, {"ldoc10", 1200u}, {"ldob5", 880u},
        };
        const auto &r = kRails[idx - 1u];
        QcomRpmhResource res = {};
        if (qcom_cmd_db_find(copy, 0x20000u, r.name, &res)) {
            snprintf(out, cap, "rail%u %s not found", idx, r.name);
            rc = -2;
        } else if (!rpmhVoteTcs4Raw(gWrsc, res.address + 8u, 7u) ||
                   !rpmhVoteTcs4Raw(gWrsc, res.address, r.mv) ||
                   !rpmhVoteTcs4Raw(gWrsc, res.address + 4u, 1u)) {
            snprintf(out, cap, "rail%u %s addr=0x%x vote fail", idx, r.name, res.address);
            rc = -5;
        } else {
            snprintf(out, cap, "rail%u %s addr=0x%x mv=%u OK", idx, r.name, res.address, r.mv);
        }
    } else if (idx == 10u) {
        static const char *const kParents[2] = {"mx.lvl", "cx.lvl"};
        for (const char *pn : kParents) {
            QcomRpmhResource res = {};
            if (qcom_cmd_db_find(copy, 0x20000u, pn, &res) || !res.level_count) {
                snprintf(out, cap, "rail10 %s not found", pn);
                rc = -2;
                break;
            }
            unsigned best = 0;
            for (unsigned i = 1; i < res.level_count; ++i) if (res.levels[i] > res.levels[best]) best = i;
            if (!rpmhVoteTcs4Raw(gWrsc, res.address, best)) {
                snprintf(out, cap, "rail10 %s vote fail", pn);
                rc = -5;
                break;
            }
        }
        if (!rc) snprintf(out, cap, "rail10 mx.lvl+cx.lvl OK");
    } else if (idx == 11u) {
        QcomRpmhResource xo = {};
        if (qcom_cmd_db_find(copy, 0x20000u, "xo.lvl", &xo) || !rpmhVoteTcs4Raw(gWrsc, xo.address, 3u)) {
            snprintf(out, cap, "rail11 xo.lvl fail");
            rc = -5;
        } else {
            snprintf(out, cap, "rail11 xo.lvl addr=0x%x OK", xo.address);
        }
    } else if (idx == 12u) {
        if (!bcmVoteSn7Raw(gWrsc, copy)) {
            snprintf(out, cap, "rail12 SN7 fail");
            rc = -5;
        } else {
            snprintf(out, cap, "rail12 SN7 OK");
        }
    } else {
        snprintf(out, cap, "unknown rail=%u", idx);
        rc = -22;
    }
    IOFreeData(copy, 0x20000u);
    return rc;
}

} // namespace

extern "C" int yudi_hw_probe(uint32_t kind, char *out, size_t cap) {
    if (!out || !cap) return -22;
    out[0] = 0;
    if (kind == 1u) return probeAudioCs35l43(out, cap);
    if (kind == 2u) return probeWifiStatus(out, cap);
    if (kind == 3u) return probeWifiColdLink(out, cap);
    if (kind >= 11u && kind <= 14u) return probeWifiStep(kind - 10u, out, cap);
    if (kind >= 20u && kind <= 32u) return probeWifiRail(kind - 20u, out, cap);
    snprintf(out, cap, "unknown kind=%u", kind);
    return -22;
}
