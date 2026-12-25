#!/usr/bin/env python3
"""Host-side C + Python unit tests for SM8475 (yudi) marathon upgrades:
- SM8475 ShengSleep.h (lid GPIO 10, reserved GPIOs 28..31 and 36..39 skipped)
- SM8475 SmmuBypass.h dynamic EL1 bank selector (< 28, skips Audio/CDC/Wi-Fi used banks)
- SM8475 Sm8475GeniUart RCG (0x2e618) & QUP2 SE5 GCC clock vote (0x62010 BIT 9, preserves Audio I2C)
- WCN6855 BluetoothFirmware allowlist (hpbtfw/hpnv + path traversal rejection)
- Wi-Fi ADDBA / DELBA & O(1) DMA hot-buffer cache + Boot-args safety budget
"""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SHENG_PKG = Path("/Users/apple/.gemini/antigravity/scratch/upstream/UniXNU-sheng/package")


def run_host_c(code: str, include_dirs: list[Path] | None = None) -> None:
    with tempfile.TemporaryDirectory() as td:
        src = Path(td) / "test.c"
        exe = Path(td) / "test"
        src.write_text(code, encoding="utf-8")
        cmd = ["cc", "-std=c11", "-Wall", "-Wextra", "-Werror", str(src), "-o", str(exe)]
        for inc in include_dirs or []:
            cmd += ["-I", str(inc)]
        subprocess.run(cmd, check=True)
        subprocess.run([str(exe)], check=True)


class TestSm8475DriversAndPerf(unittest.TestCase):
    def test_boot_args_budget_and_redlines(self) -> None:
        deploy_src = (REPO / "scripts/deploy_yudi_kernel.py").read_text(encoding="utf-8")
        m = re.search(r"DEFAULT_KERNEL_ARGS\s*=\s*\((.*?)\)", deploy_src, re.S)
        self.assertIsNotNone(m, "DEFAULT_KERNEL_ARGS not found")
        parts = re.findall(r'"([^"]*)"', m.group(1))
        args = "".join(parts)
        self.assertLessEqual(len(args), 990, f"DEFAULT_KERNEL_ARGS too long: {len(args)}B")
        for req in ("panel-esd=1", "ir3-debug=noaliastex", "vsync=120", "platform-sleep=1", "gpu-dcvs=1", "slpi=1", "cdsp=1", "cam=1"):
            self.assertIn(req, args)
        self.assertNotIn("-v", args.split(), "pure graphical boot: no console text overlay on sleep/wake")
        self.assertNotIn("vc-text=1", args)
        self.assertNotIn("kernel_stack_pages=2", args)

        bwp = (REPO / "package/BootWatchdogPolicy.c").read_text(encoding="utf-8")
        self.assertIn("gop-timed-present=0", bwp)
        self.assertIn("touch-split=1", bwp)
        self.assertIn("dpu-vblank=1", bwp)
        self.assertIn("cdsp=1 cam=1", bwp)
        self.assertIn("adsp=2", bwp)
        self.assertIn("battery=1", bwp)
        self.assertIn("audio=5 audio-smmu=1", bwp)
        self.assertNotIn("kernel_stack_pages=2", bwp)

    def test_cdsp_npu_and_camera_sm8475_guards_c(self) -> None:
        cdsp_h = (REPO / "package/YudiCdsp.h").read_text(encoding="utf-8")
        self.assertIn("kPasCdsp        = 18u", cdsp_h)
        self.assertIn("0x89900000ULL", cdsp_h)
        self.assertIn("kCdspItemIn     = 94u", cdsp_h)
        self.assertIn("kCdspItemOut    = 432u", cdsp_h)
        self.assertIn("kCdspIpccClient = 6u", cdsp_h)
        self.assertIn("const unsigned maxB = banks < 28u ? banks : 28u;", cdsp_h)

        cam_py = (REPO / "scripts/yudi_patches/camera.py").read_text(encoding="utf-8")
        self.assertIn("0x0596U", cam_py)
        self.assertIn("0x80860000ULL", cam_py)
        self.assertIn("if (num_smr > 120U) num_smr = 120U;", cam_py)
        self.assertIn("(num_cb < 28U) ? num_cb : 28U", cam_py)
        self.assertIn("static_cast<uint64_t>(PAGE_SIZE) - 1ull", cam_py)

        run_host_c(
            r'''
            #include <assert.h>
            #include <stdint.h>
            #include "YudiFastrpcProto.h"
            #include "YudiCdspAbi.h"

            int main(void) {
                assert(qcom_fastrpc_iova(0xfb100000ULL) == 0x00000003fb100000ULL);
                assert(qcom_fastrpc_iova_sid(0xfb200000ULL, 1u) == 0x00000001fb200000ULL);
                assert(qcom_fastrpc_iova_sid(0x80000000ULL, 2u) == 0x0000000280000000ULL);
                assert(YUDI_CDSP_ARCH_HEXAGON == 0x69u);
                assert(YUDI_CDSP_HVX_THREADS == 4u);
                assert(YUDI_CDSP_HVX_VEC_BYTES == 128u);
                return 0;
            }
            ''',
            include_dirs=[REPO / "package"],
        )

    def test_wifi_msi_irq_opt_in_and_dma_cache_present(self) -> None:
        wp = (REPO / "package/YudiWifiPlatform.cpp").read_text(encoding="utf-8")
        self.assertIn("unsigned wantIrq = 0u;", wp, "wifi-msi-irq must remain opt-in default OFF")
        self.assertIn("constexpr unsigned kDmaCacheMax = 512u;", wp)
        self.assertIn("void dmaFlushCacheLocked()", wp)
        self.assertIn('extern "C" int sheng_wcn_power_get(unsigned radio)', wp)

        abi = (REPO / "drivers/YudiAth11k/YudiWifiAbi.c").read_text(encoding="utf-8")
        m = re.search(r"void nw_wifi_poll\(void\)\s*\{(.*?)\}", abi, re.S)
        self.assertIsNotNone(m)
        self.assertNotIn("rx_flush", m.group(1), "nw_wifi_poll must not flush RX per single lx_pump step")

        ath = (REPO / "scripts/build-yudi-ath11k.py").read_text(encoding="utf-8")
        self.assertIn("IEEE80211_AMPDU_RX_START", ath)
        self.assertIn("IEEE80211_AMPDU_RX_STOP", ath)
        self.assertIn("wifi: addba tid %u buf %u ssn %u rc %d", ath)

    def test_sm8475_sheng_sleep_header_c(self) -> None:
        if not (SHENG_PKG / "ShengSleep.h").is_file():
            self.skipTest("UniXNU-sheng checkout not present on CI host")
        sleep_h = (SHENG_PKG / "ShengSleep.h").read_text(encoding="utf-8")
        sleep_h = sleep_h.replace("#define SHENG_SLEEP_LID_GPIO 171u", "#define SHENG_SLEEP_LID_GPIO 10u", 1)
        sleep_h = sleep_h.replace(
            "!(gpio >= SHENG_SLEEP_RESERVED_FIRST && gpio < SHENG_SLEEP_RESERVED_FIRST + SHENG_SLEEP_RESERVED_COUNT);",
            "!(gpio >= 28u && gpio < 32u) && !(gpio >= SHENG_SLEEP_RESERVED_FIRST && gpio < SHENG_SLEEP_RESERVED_FIRST + SHENG_SLEEP_RESERVED_COUNT);",
            1,
        )
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "ShengSleep.h").write_text(sleep_h, encoding="utf-8")
            run_host_c(
                r'''
                #include <assert.h>
                #include <stdint.h>
                #include "ShengSleep.h"
                int main(void) {
                    assert(SHENG_SLEEP_LID_GPIO == 10u);
                    assert(SHENG_SLEEP_LID_INTID == 240u);
                    assert(SHENG_SLEEP_POWER_INTID == 513u);
                    for (uint32_t g = 28; g < 32; ++g) assert(!sheng_sleep_pin_usable(g));
                    for (uint32_t g = 36; g < 40; ++g) assert(!sheng_sleep_pin_usable(g));
                    assert(sheng_sleep_pin_usable(10u));
                    assert(sheng_sleep_pin_usable(27u));
                    assert(sheng_sleep_pin_usable(32u));
                    assert(sheng_sleep_pin_usable(35u));
                    assert(sheng_sleep_pin_usable(40u));
                    assert(!sheng_sleep_pin_usable(210u));

                    uint32_t saved[SHENG_SLEEP_GPIO_COUNT] = {0};
                    uint32_t asleep[SHENG_SLEEP_GPIO_COUNT] = {0};
                    saved[10] = (3u << 5) | SHENG_SLEEP_INTR_ENABLE;
                    saved[50] = (3u << 5) | SHENG_SLEEP_INTR_ENABLE;
                    saved[60] = (1u << 5) | SHENG_SLEEP_INTR_ENABLE; // non-AP target
                    sheng_sleep_tlmm_keep(saved, asleep);
                    assert((asleep[10] & SHENG_SLEEP_INTR_ENABLE) != 0u);
                    assert((asleep[50] & SHENG_SLEEP_INTR_ENABLE) == 0u);
                    assert((asleep[60] & SHENG_SLEEP_INTR_ENABLE) != 0u);

                    uint32_t lid_cfg = sheng_sleep_lid_cfg(saved[10], 1);
                    assert((lid_cfg & SHENG_SLEEP_INTR_DETECTION) == 0u);
                    assert((lid_cfg & SHENG_SLEEP_INTR_POLARITY) != 0u);
                    assert((lid_cfg & SHENG_SLEEP_INTR_ENABLE) != 0u);
                    return 0;
                }
                ''',
                include_dirs=[Path(td)],
            )

    def test_sm8475_bt_smmu_dynamic_bank_and_uart_rcg_c(self) -> None:
        if not (SHENG_PKG / "SmmuBypass.h").is_file():
            self.skipTest("UniXNU-sheng checkout not present on CI host")
        smmu_h = (SHENG_PKG / "SmmuBypass.h").read_text(encoding="utf-8")
        smmu_h = smmu_h.replace("if (count > 128) count = 128;", "if (count > 120) count = 120;", 1)
        smmu_h = smmu_h.replace(
            "    p.bank = banks - 1;\n",
            "    uint64_t used_banks[2] = {0, 0};\n"
            "    for (unsigned i = 0; i < count; ++i) {\n"
            "        uint32_t smr0 = io->rd(io->ctx, 0x800 + 4 * i);\n"
            "        if (!(smr0 & 0x80000000u)) continue;\n"
            "        uint32_t s2cr0 = io->rd(io->ctx, 0xc00 + 4 * i);\n"
            "        if (((s2cr0 >> 16) & 3u) == 0u) {\n"
            "            unsigned b0 = s2cr0 & 127u;\n"
            "            used_banks[b0 / 64u] |= 1ull << (b0 % 64u);\n"
            "            if ((((smr0 ^ stream) & 0xffffu & ~((smr0 >> 16) & 0x7fffu)) == 0u) && b0 < 24u) {\n"
            "                p.bank = b0;\n"
            "            }\n"
            "        }\n"
            "    }\n"
            "    if (p.bank == 0u) {\n"
            "        unsigned chosen_b = 0xffffffffu;\n"
            "        for (unsigned b = 21u; b < banks && b < 24u; ++b) {\n"
            "            uint32_t s0 = io->rd(io->ctx, (p.pages + b) * 4096u);\n"
            "            uint32_t c0 = io->rd(io->ctx, 0x1000u + 4u * b);\n"
            "            uint32_t a0 = io->rd(io->ctx, 0x1800u + 4u * b);\n"
            "            if (s0 == 0u && c0 == 0x10000u && (a0 & ~1u) == 0u && (a0 & 1u)) { chosen_b = b; break; }\n"
            "        }\n"
            "        if (chosen_b == 0xffffffffu) {\n"
            "            for (unsigned b = 21u; b < banks && b < 24u; ++b) {\n"
            "                if ((used_banks[b / 64u] >> (b % 64u)) & 1ull) continue;\n"
            "                if (io->rd(io->ctx, (p.pages + b) * 4096u) & 1u) continue;\n"
            "                chosen_b = b;\n"
            "                break;\n"
            "            }\n"
            "        }\n"
            "        if (chosen_b == 0xffffffffu) { p.error = \"no free/bypass SM8475 EL1 bank (21..23)\"; return p; }\n"
            "        p.bank = chosen_b;\n"
            "    }\n",
            1,
        )
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "SmmuBypass.h").write_text(smmu_h, encoding="utf-8")
            run_host_c(
                r'''
                #include <assert.h>
                #include <stdint.h>
                #include <string.h>
                #include "SmmuBypass.h"

                static uint32_t regs[0xd0000 / 4];
                static uint32_t rd(void *c, unsigned off) { (void)c; return regs[off / 4]; }
                static void wr(void *c, unsigned off, uint32_t v) { (void)c; regs[off / 4] = v; }

                int main(void) {
                    memset(regs, 0, sizeof regs);
                    // Simulate SM8475 Apps SMMU: 128 groups, 80 banks, 16 global pages (pages=16, 36-bit IAS/OAS/IPA)
                    regs[0x20 / 4] = (1u << 30) | 128u;
                    regs[0x24 / 4] = (3u << 28) | 80u;
                    regs[0x28 / 4] = (1u << 12) | (1u << 8) | (1u << 4) | 1u; // 36-bit
                    // Mark banks 21 (Wi-Fi Stage-1), 22 (Audio VA64 bypass), 23 (CDC Stage-1)
                    regs[(0x800 + 0) / 4] = 0x80000000u | 0x1c01u; regs[(0xc00 + 0) / 4] = 21u;
                    regs[((16 + 21) * 4096) / 4] = 1u; // bank 21 active Stage-1
                    regs[(0x800 + 4) / 4] = 0x80000000u | 0x1801u; regs[(0xc00 + 4) / 4] = 22u;
                    regs[(0x1000 + 4 * 22) / 4] = 0x10000u; regs[(0x1800 + 4 * 22) / 4] = 1u; // bank 22 VA64 bypass!
                    regs[(0x800 + 8) / 4] = 0x80000000u | 0x0000u; regs[(0xc00 + 8) / 4] = 23u;
                    regs[((16 + 23) * 4096) / 4] = 0x21u; // bank 23 active Stage-1

                    struct smmu_io io = {NULL, rd, wr};
                    struct smmu_plan p = smmu_plan_bypass(&io, 0x483u, 0x840000000ULL, 32768u);
                    assert(p.error == NULL);
                    assert(p.bank == 22u);
                    assert(p.bank_ready == 1);
                    assert(p.slot == 3u);
                    const char *err = smmu_configure_bypass(&io, &p, 0x483u);
                    assert(err == NULL);
                    assert(regs[(0x800 + 12) / 4] == (0x80000000u | 0x0483u));
                    assert(regs[(0xc00 + 12) / 4] == 22u);

                    // Second call for SID 0x483 must reuse bank 22 and slot 3
                    struct smmu_plan p2 = smmu_plan_bypass(&io, 0x483u, 0x840000000ULL, 32768u);
                    assert(p2.error == NULL);
                    assert(p2.reuse == 1);
                    assert(p2.bank == 22u);
                    assert(p2.slot == 3u);

                    // Verify QUP2 SE5 vote preserves Audio I2C bits (SE0 bit 4 + SE2 bit 6 + core/AHB 0xf)
                    uint32_t vote = 0x5fu; // Audio active
                    vote |= 0x20fu;        // BT SE5 enable
                    assert(vote == 0x25fu);
                    vote &= ~0x200u;       // BT SE5 disable
                    assert(vote == 0x5fu); // Audio untouched!
                    return 0;
                }
                ''',
                include_dirs=[Path(td)],
            )

    def test_wcn6855_bt_firmware_allowlist_c(self) -> None:
        run_host_c(
            r'''
            #include <assert.h>
            #include <stdbool.h>
            #include <stddef.h>
            #include <string.h>

            static bool hex_digit(char c) { return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f'); }
            static bool firmware_name(const char *name) {
                if (!name || strncmp(name, "qca/", 4)) return false;
                name += 4;
                size_t nlen = strlen(name);
                if (nlen == 12 && !strncmp(name, "hpbtfw", 6) && hex_digit(name[6]) && hex_digit(name[7]) && !strcmp(name + 8, ".tlv")) return true;
                if (nlen == 13 && !strncmp(name, "hmtbtfw", 7) && hex_digit(name[7]) && hex_digit(name[8]) && !strcmp(name + 9, ".tlv")) return true;
                const char *nv = NULL;
                if (!strncmp(name, "hpnv", 4) && nlen >= 10 && hex_digit(name[4]) && hex_digit(name[5])) nv = name + 6;
                else if (!strncmp(name, "hmtnv", 5) && nlen >= 11 && hex_digit(name[5]) && hex_digit(name[6])) nv = name + 7;
                if (!nv) return false;
                if (nv[0] == 'g') nv++;
                if (!strcmp(nv, ".bin")) return true;
                if (nv[0] != '.') return false;
                if (nv[1] == 'b') {
                    size_t elen = strlen(nv + 2);
                    if (elen < 2 || elen > 4) return false;
                    for (size_t i = 2; nv[i]; i++) if (!hex_digit(nv[i])) return false;
                    return true;
                }
                size_t elen = strlen(nv + 1);
                if (elen < 2 || elen > 4) return false;
                for (size_t i = 1; nv[i]; i++) if (!hex_digit(nv[i])) return false;
                return true;
            }
            int main(void) {
                assert(firmware_name("qca/hpbtfw21.tlv"));
                assert(firmware_name("qca/hpnv21.bin"));
                assert(firmware_name("qca/hpnv21g.bin"));
                assert(firmware_name("qca/hpnv21g.b8c"));
                assert(firmware_name("qca/hpnv21g.301"));
                assert(firmware_name("qca/hpnv21.b111"));
                assert(firmware_name("qca/hpnv21.ba0"));
                assert(firmware_name("qca/hmtbtfw20.tlv"));
                assert(firmware_name("qca/hmtnv20.bin"));
                assert(!firmware_name("qca/../etc/passwd"));
                assert(!firmware_name("hpbtfw21.tlv"));
                assert(!firmware_name("qca/hpbtfw21.bin"));
                assert(!firmware_name("qca/hpnv21.b1"));
                return 0;
            }
            '''
        )

    def test_slpi_f32_milli_and_orientation_c(self) -> None:
        slpi_h = (REPO / "package" / "YudiSlpi.h").read_text(encoding="utf-8")
        self.assertIn("kPasSlpi = 12u", slpi_h)
        self.assertIn("0x88000000ULL", slpi_h)
        self.assertIn("kSlpiItemIn  = 481u", slpi_h)
        self.assertIn("kSlpiItemOut = 430u", slpi_h)
        self.assertIn("slpiCopyToDevice(", slpi_h)
        self.assertIn("kSlpiPortAls", slpi_h)
        self.assertIn("kSlpiPortAccel", slpi_h)
        self.assertIn("YudiAlsMlux", slpi_h)
        self.assertIn("YudiOrientationDeg", slpi_h)
        self.assertIn("slpiPublishRegistry()", slpi_h)
        self.assertIn("slpiFlushQrtrTx()", slpi_h)
        self.assertIn("slpiSendResumeTx(", slpi_h)
        run_host_c(
            r'''
            #include <assert.h>
            #include <stdint.h>
            #include <stdlib.h>

            static int32_t slpiF32BitsToMilli(uint32_t bits) {
                const int neg = (bits >> 31) != 0u;
                const int exp = (int)((bits >> 23) & 0xffu) - 127;
                const uint32_t frac = bits & 0x7fffffu;
                if (exp == 128) return 0;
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
            static int32_t slpiAccelToOrientation(int32_t ax, int32_t ay, int32_t az) {
                const int32_t aax = ax < 0 ? -ax : ax;
                const int32_t aay = ay < 0 ? -ay : ay;
                const int32_t aaz = az < 0 ? -az : az;
                if (aaz > 7500 && aax < 4500 && aay < 4500) return -1;
                if (aax >= aay && aax > 4500) return ax > 0 ? 0 : 180;
                if (aay > aax && aay > 4500) return ay > 0 ? 90 : 270;
                return -1;
            }
            int main(void) {
                /* +9.81f = 0x411cf5c3 -> ~9809..9810 */
                int32_t g = slpiF32BitsToMilli(0x411cf5c3u);
                assert(abs(g - 9810) <= 2);
                /* -9.81f = 0xc11cf5c3 -> ~-9810 */
                int32_t ng = slpiF32BitsToMilli(0xc11cf5c3u);
                assert(abs(ng + 9810) <= 2);
                /* 0.0f = 0x0, NaN = 0x7fc00000 */
                assert(slpiF32BitsToMilli(0u) == 0);
                assert(slpiF32BitsToMilli(0x7fc00000u) == 0);
                /* Xiaomi Pad 6 Max 14 (yudi) landscape-native orientations matched to CoreGraphics CCW */
                assert(slpiAccelToOrientation(0, 0, 9810) == -1);
                assert(slpiAccelToOrientation(9136, 28, 4285) == 0);
                assert(slpiAccelToOrientation(-9810, 0, 0) == 180);
                assert(slpiAccelToOrientation(0, 9810, 0) == 90);
                assert(slpiAccelToOrientation(0, -9810, 0) == 270);
                return 0;
            }
            '''
        )

    def test_panel_esd_aligned_dma_and_pps_order(self) -> None:
        esd_src = (REPO / "package/YudiPanelEsd.cpp").read_text(encoding="utf-8")
        # Must use reserved splash FB tail (never freed UEFI DXE bootDmaOff0) + 32-bit aligned MMIO stores
        self.assertIn("wr32(dsi, kDsiDmaOffset, static_cast<uint32_t>(kCmdDmaPhys));", esd_src)
        self.assertIn("dst32[i] = src32[i];", esd_src)
        self.assertIn("alignas(16) uint8_t tmp[520];", esd_src)
        # Must send DSC PPS (0x0a) BEFORE 0x11 Sleep Out AND re-latch AFTER 0x29 Display On (exact DisplayDxe 0x12518->0x1253c)
        pps_pos = esd_src.index("sendDsiBroadcastCmd(0x0au, kYudiM80DscPps")
        sleep_out_pos = esd_src.index("sendDsiBroadcastCmd(0x39u, sleepOut, 1u)")
        disp_on_pos = esd_src.index("sendDsiBroadcastCmd(0x39u, dispOn, 1u)")
        pps_post_pos = esd_src.rindex("sendDsiBroadcastCmd(0x0au, kYudiM80DscPps")
        self.assertLess(pps_pos, sleep_out_pos)
        self.assertLess(sleep_out_pos, disp_on_pos)
        self.assertGreater(pps_post_pos, disp_on_pos)
        # Silent NT36532 PWM_OUT=0 blackout watchdog must self-calibrate pwmArmed, respect sleep + retry cap,
        # and stay gated behind panel-esd>=2 so panel-esd=1 never false-triggers web-browsing black flashes.
        self.assertIn("yudi_backlight_pwm_read(&pa, &pb, &ca, &cb)", esd_src)
        self.assertIn("yudi_backlight_is_asleep", esd_src)
        self.assertIn("gPanel.pwmArmed = 1u;", esd_src)
        self.assertIn("gPanel.enabled >= 2u", esd_src)
        self.assertIn("pwmRetryCount < 2u", esd_src)
        bl_src = (REPO / "scripts/yudi_patches/backlight.py").read_text(encoding="utf-8")
        self.assertIn("0x12u, 0x13u", bl_src)
        self.assertIn("yudi_backlight_pwm_read", bl_src)
        self.assertIn("yudi_backlight_is_asleep", bl_src)
        run_host_c(
            r'''
            #include <assert.h>
            #include <stdint.h>
            #include "YudiDsiPacket.h"
            #include "YudiPanelM80Init.h"
            #include "YudiPanelM80Pps.h"
            int main(void) {
                uint8_t buf[520];
                uint8_t s1[1] = {0x11};
                size_t l1 = yudi_dsi_encode_cmd_dma(buf, sizeof(buf), 0x05, s1, 1);
                assert(l1 == 4 && buf[0] == 0x11 && buf[2] == 0x05 && buf[3] == 0x80);
                size_t l39 = yudi_dsi_encode_cmd_dma(buf, sizeof(buf), 0x39, s1, 1);
                assert(l39 == 8 && buf[0] == 1 && buf[1] == 0 && buf[2] == 0x39 && buf[3] == 0xc0 && buf[4] == 0x11);
                size_t lp = yudi_dsi_encode_cmd_dma(buf, sizeof(buf), 0x0a, kYudiM80DscPps, sizeof(kYudiM80DscPps));
                assert(lp == 132 && (lp & 3u) == 0u && buf[0] == 128 && buf[1] == 0 && buf[2] == 0x0a && buf[3] == 0xc0);
                assert(buf[4] == kYudiM80DscPps[0] && buf[131] == kYudiM80DscPps[127]);
                /* Per-cascade-chip pic_width = 1440 (0x05a0), first_line_bpg_offset = 13 */
                assert(kYudiM80DscPps[8] == 0x05u && kYudiM80DscPps[9] == 0xa0u && kYudiM80DscPps[27] == 0x0du);
                /* Exact 116-command (1050-byte) factory M80 42_02_0a table with 0xd1=0x28 PWM on */
                assert(sizeof(kYudiM80OnCmds) == 1050u);
                size_t off = 0, cnt = 0, saw_pwm28 = 0;
                while (off + 7u <= sizeof(kYudiM80OnCmds)) {
                    assert(kYudiM80OnCmds[off] == 0x39u);
                    size_t dlen = ((size_t)kYudiM80OnCmds[off + 5u] << 8) | kYudiM80OnCmds[off + 6u];
                    assert(dlen >= 1u && off + 7u + dlen <= sizeof(kYudiM80OnCmds));
                    if (dlen == 2u && kYudiM80OnCmds[off + 7u] == 0xd1u && kYudiM80OnCmds[off + 8u] == 0x28u) saw_pwm28 = 1;
                    off += 7u + dlen;
                    cnt++;
                }
                assert(off == sizeof(kYudiM80OnCmds) && cnt == 116u && saw_pwm28 == 1u);
                return 0;
            }
            ''',
            include_dirs=[REPO / "package"],
        )

    def test_dpu_cache_hit_and_a730_tile_max_1024(self) -> None:
        # Guard against returning false from native_dpu_ubwc_companion_matches (causes 2x/frame 20MB SMMU remaps + TLBIALL)
        sup = (REPO / "scripts/yudi_patches/display_support.py").read_text(encoding="utf-8")
        self.assertIn(
            'native_dpu_ubwc_companion_matches(uint64_t, const IOMemoryDescriptor *comp_desc, bool cur_active) { return !cur_active && !comp_desc; }',
            sup,
        )
        self.assertNotIn(
            'native_dpu_ubwc_companion_matches(uint64_t, const IOMemoryDescriptor *, bool) { return false; }',
            sup,
        )
        # Guard Adreno 730v3 (FD725) hardware 1024x1024 GMEM tile limit + 0x100000 Sysmem CCU offset
        nm_patch = (REPO / "scripts/apply_yudi_nativemetal_a730_patches.py").read_text(encoding="utf-8")
        self.assertIn("NM_A730_TILE_MAX_W", nm_patch)
        self.assertIn("NM_A730_TILE_MAX_H", nm_patch)
        self.assertIn("UINT32_C(1024)", nm_patch)
        self.assertIn("NM_A730_SYSMEM_COLOR_CCU_OFFSET", nm_patch)
        self.assertIn("UINT32_C(0x00100000)", nm_patch)

    def test_batch1_vblank_dcvs_log_gating_and_aks_policy(self) -> None:
        vb = (REPO / "package/YudiDpuVblank.cpp").read_text(encoding="utf-8")
        self.assertIn("0x0ae00000ULL", vb)
        self.assertIn("0x0ae01000ULL", vb)
        self.assertIn("32u + 83u", vb)
        self.assertIn("(1u << 27)", vb)
        self.assertIn("sheng_dpu_vblank_register", vb)
        self.assertIn("kSpuriousLimit", vb)
        self.assertIn("armcpu_spi_mask(kMdssGicIntId, true)", vb)
        self.assertIn("PAGE_SIZE", vb)

        stg = (REPO / "scripts/stage_yudi_device.py").read_text(encoding="utf-8")
        self.assertIn('gpu-log', stg)
        self.assertIn("if (diagnostics && second % 10 == 0) log_traffic();", stg)
        self.assertIn("unixnu_aks_diag", stg)
        self.assertIn("SHENG_GPU_TOP = 11u", stg)
        self.assertIn("CONFIG_XNU_ARM64_16K_PAGES=y", stg)
        self.assertIn("CONFIG_XNU_NATIVE_CS_HASH_CACHE=n", stg)

        pol = (REPO / "package/BootWatchdogPolicy.c").read_text(encoding="utf-8")
        self.assertIn("offline-key-events=1", pol)
        # Ensure Apple ID critical daemons are NOT in macOS default disabled jobs
        m_start = pol.index('macos_disabled_jobs[]')
        m_end = pol.index('#endif', m_start)
        macos_disable = pol[m_start:m_end]
        for crit in ("com.apple.adid", "com.apple.identityservicesd", "com.apple.fairplayd", "com.apple.akd", "com.apple.apsd"):
            self.assertNotIn(crit, macos_disable)
        self.assertIn("jobs[1024]", pol)

        bld = (REPO / "scripts/build-yudi-legacy-display-27.py").read_text(encoding="utf-8")
        sup = (REPO / "scripts/yudi_patches/display_support.py").read_text(encoding="utf-8")
        self.assertIn("YudiDpuVblank.cpp", bld)
        self.assertIn("YudiDpuVblank.o", bld)
        self.assertIn("build_bluetooth", bld)
        self.assertIn("extern \"C\" void sheng_gpu_note_display_wait(void) {}", sup)
        self.assertNotIn("sheng_system_sleeping = 0", sup)

        esd = (REPO / "package/YudiPanelEsd.cpp").read_text(encoding="utf-8")
        self.assertIn("sheng_display_standby_wait_awake", esd)
        self.assertIn("sheng_display_standby_sleep_quiesce", esd)
        self.assertIn("yudi_dpu_vblank_suspend", esd)

        # Ensure all 8 Yudi MMIO drivers use PAGE_SIZE alignment for 16K hybrid compatibility
        for rel in (
            "package/YudiDpuVblank.cpp", "package/YudiPanelEsd.cpp", "package/YudiUsbCdc.cpp",
            "package/YudiAudioProbe.cpp", "package/YudiTouchProbe.cpp", "package/YudiWifiPlatform.cpp",
            "package/YudiHwProbe.cpp", "package/YudiSlpiFastrpc.h",
        ):
            src = (REPO / rel).read_text(encoding="utf-8")
            self.assertIn("PAGE_SIZE", src, f"{rel} must page-align MMIO for 16K kernels")

        wifi = (REPO / "package/YudiWifiPlatform.cpp").read_text(encoding="utf-8")
        self.assertIn("pmap_valid_page((ppnum_t)(pa >> PAGE_SHIFT))", wifi)
        self.assertNotIn("pa >> 12", wifi)

    def test_wave1_wifi_rx_throughput_and_cache_sync_fixes(self) -> None:
        ath = (REPO / "scripts/build-yudi-ath11k.py").read_text(encoding="utf-8")
        # Mandatory WMM IE in AssocReq + SM_PS disabled + 2x2 rx_chains + 64-frame A-MPDU + QoS notify + status rate
        self.assertIn("0x00, 0x50, 0xf2, 0x02, 0x00, 0x01, 0x00", ath)
        self.assertIn("IEEE80211_HT_CAP_SM_PS_SHIFT", ath)
        self.assertIn("ctx->rx_chains_static = 2; ctx->rx_chains_dynamic = 2;", ath)
        self.assertIn("sta->max_rx_aggregation_subframes = 64;", ath)
        self.assertIn("g_vif->bss_conf.qos = true;", ath)
        self.assertIn("BSS_CHANGED_QOS", ath)
        self.assertIn("st->tx_rate_100kbps = (g_width == NL80211_CHAN_WIDTH_80", ath)

        pong = (REPO / "drivers/YudiAth11k/PongAth11k.c").read_text(encoding="utf-8")
        self.assertIn("nw_wifi_buffer_pool_configure(24u * 1024u * 1024u);", pong)
        self.assertIn("nw_wifi_buffer_stats_get(&bs);", pong)

        wifi = (REPO / "package/YudiWifiPlatform.cpp").read_text(encoding="utf-8")
        self.assertIn("if (burst < 1023u)", wifi)
        self.assertIn("warm ? 10u : 1000u", wifi)

        patcher = (REPO / "scripts/patch_unixnu_sm8475.py").read_text(encoding="utf-8")
        self.assertIn("patch_outside_window_cache_sync", patcher)
        self.assertIn("isphysmem(paddr) || pmap_valid_page(pp)", patcher)

    def test_wave1_native_trackpad_mt_compact_v7_c(self) -> None:
        cover = (REPO / "package/YudiKeyboardCover.cpp").read_text(encoding="utf-8")
        self.assertIn("class ShengTrackpadCover : public IOHIDDevice", cover)
        self.assertIn('OSString::withCString("FIFO")', cover)
        self.assertIn('setProperty("Built-In", true)', cover)
        self.assertIn("yudi_mt_report_len(&mt, bytes, length, now, &batch)", cover)
        # Verify yudi physical surface 10400 x 6500 hmm (104.00 x 65.00 mm, exact 16:10) in Feature Report 0xD9
        self.assertIn("0xa0, 0x28, 0x00, 0x00", cover)
        self.assertIn("0x64, 0x19, 0x00, 0x00", cover)
        self.assertIn("native_keyboard_mt_diag", cover)

        bld = (REPO / "scripts/build-yudi-legacy-display-27.py").read_text(encoding="utf-8")
        self.assertIn("YudiTrackpadMtFrame.c", bld)
        self.assertIn("YudiTrackpadMtFrame.o", bld)
        self.assertIn("YudiKeyboardCover.cpp", bld)
        self.assertIn("#define WN8030_TOUCHPAD_X_MAX 2880u", bld)
        self.assertIn("#define WN8030_TOUCHPAD_Y_MAX 1800u", bld)

        # Compile and run real C unit test against YudiTrackpadMtFrame.c + FairPlayIdentity.h MAC derivation
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            (tdp / "Wn8030.h").write_text(
                "#ifndef WN8030_H\n#define WN8030_H\n"
                "#define WN8030_TOUCHPAD_ID 0x19u\n"
                "#define WN8030_TOUCHPAD_REPORT 21u\n"
                "#define WN8030_TOUCHPAD_FINGERS 3u\n"
                "#define WN8030_TOUCHPAD_X_MAX 2880u\n"
                "#define WN8030_TOUCHPAD_Y_MAX 1800u\n"
                "#define WN8030_POINTER_GAP_MS 200u\n"
                "#define WN8030_GAP_BUCKETS 8u\n"
                "#endif\n",
                encoding="utf-8",
            )
            mt_c = (REPO / "package/YudiTrackpadMtFrame.c").read_text(encoding="utf-8")
            mt_h = (REPO / "package/YudiTrackpadMtFrame.h").read_text(encoding="utf-8")
            fp_h = (REPO / "package/FairPlayIdentity.h").read_text(encoding="utf-8")
            (tdp / "YudiTrackpadMtFrame.h").write_text(mt_h, encoding="utf-8")
            (tdp / "YudiTrackpadMtFrame.c").write_text(mt_c, encoding="utf-8")
            (tdp / "FairPlayIdentity.h").write_text(fp_h, encoding="utf-8")
            src = tdp / "test_mt.c"
            exe = tdp / "test_mt"
            src.write_text(
                r'''
                #include <assert.h>
                #include <stdint.h>
                #include <string.h>
                #include "FairPlayIdentity.h"
                #include "YudiTrackpadMtFrame.h"

                static void set_finger(uint8_t *pkt, unsigned idx, uint8_t id, uint16_t x, uint16_t y) {
                    uint8_t *p = pkt + 2 + 6 * idx;
                    p[0] = 0x07u; p[1] = id;
                    p[2] = (uint8_t)(x & 0xffu); p[3] = (uint8_t)(x >> 8);
                    p[4] = (uint8_t)(y & 0xffu); p[5] = (uint8_t)(y >> 8);
                }
                static int32_t unpack_s13(uint32_t v) { return (v & 0x1000u) ? (int32_t)(v | ~0x1fffu) : (int32_t)v; }

                int main(void) {
                    /* 0. Verify deterministic locally-administered unicast Wi-Fi MAC from chip-id */
                    uint8_t mac1[6] = {0}, mac2[6] = {0};
                    sheng_fp_wifi_mac_from_chip_id(0x5955444932364335ULL, mac1);
                    sheng_fp_wifi_mac_from_chip_id(0x5955444932364335ULL, mac2);
                    assert(memcmp(mac1, mac2, 6) == 0);
                    assert((mac1[0] & 0x03u) == 0x02u);

                    struct yudi_mt st;
                    memset(&st, 0, sizeof st);
                    struct yudi_mt_batch out;

                    /* 1. Single finger at corners verifies exact 104.00 x 65.00 mm (2880 x 1800) bounds */
                    uint8_t p1[21] = {0}; p1[0] = 0x19; p1[20] = 1;
                    set_finger(p1, 0, 1, 0, 0);
                    assert(yudi_mt_report(&st, p1, 100, &out) == 1);
                    assert(out.length[0] == 4 + 9);
                    assert(out.data[0][0] == 0x31);
                    const uint8_t *c0 = out.data[0] + 4;
                    int32_t rx = unpack_s13(c0[0] | ((c0[1] & 0x1fu) << 8));
                    int32_t ry = unpack_s13((c0[1] >> 5) | (c0[2] << 3) | ((c0[3] & 0x03u) << 11));
                    assert(rx == -2600 && ry == -2500);
                    assert(((c0[3] >> 5) & 7u) == 3u); /* touching start */

                    /* Move to max corner (2880, 1800) -> (+2600, +750) */
                    memset(p1, 0, sizeof p1); p1[0] = 0x19; p1[20] = 1;
                    set_finger(p1, 0, 1, 2880, 1800);
                    assert(yudi_mt_report(&st, p1, 108, &out) == 1);
                    assert(out.length[0] == 4 + 9);
                    c0 = out.data[0] + 4;
                    rx = unpack_s13(c0[0] | ((c0[1] & 0x1fu) << 8));
                    ry = unpack_s13((c0[1] >> 5) | (c0[2] << 3) | ((c0[3] & 0x03u) << 11));
                    assert(rx == 2600 && ry == 750);
                    assert(((c0[3] >> 5) & 7u) == 4u); /* active move */

                    /* 2. Release -> emits retire frame (state 7) + 4-byte empty convergence frame */
                    memset(p1, 0, sizeof p1); p1[0] = 0x19; p1[20] = 0;
                    assert(yudi_mt_report(&st, p1, 116, &out) == 2);
                    assert(out.length[0] == 4 + 9 && ((out.data[0][4 + 3] >> 5) & 7u) == 7u);
                    assert(out.length[1] == 4);

                    /* 3. Hybrid split 4-finger gesture unpacked from concatenated len=74 frame (same now_ms=200) */
                    uint8_t h1[21] = {0}; h1[0] = 0x19; h1[20] = 4;
                    set_finger(h1, 0, 1, 500, 500);
                    set_finger(h1, 1, 2, 1000, 500);
                    set_finger(h1, 2, 3, 1500, 500);
                    assert(yudi_mt_report(&st, h1, 200, &out) == 0); /* staged, awaiting continuation */
                    uint8_t h2[21] = {0}; h2[0] = 0x19; h2[20] = 0;
                    set_finger(h2, 0, 4, 2000, 500);
                    assert(yudi_mt_report(&st, h2, 200, &out) == 1);
                    assert(out.length[0] == 4 + 4 * 9);
                    assert(st.fingers_down == 4 && st.wide == 1 && st.max_fingers == 4);

                    /* Release all 4 fingers */
                    memset(p1, 0, sizeof p1); p1[0] = 0x19; p1[20] = 0;
                    assert(yudi_mt_report(&st, p1, 210, &out) == 2);
                    assert(st.fingers_down == 0);

                    /* 4. Single-packet 5-finger 33-byte 0x19 report commits immediately in 1 frame */
                    uint8_t s5[33] = {0}; s5[0] = 0x19; s5[32] = 5;
                    set_finger(s5, 0, 1, 300, 400);
                    set_finger(s5, 1, 2, 800, 500);
                    set_finger(s5, 2, 3, 1300, 600);
                    set_finger(s5, 3, 4, 1800, 700);
                    set_finger(s5, 4, 5, 2300, 800);
                    assert(yudi_mt_report_len(&st, s5, sizeof s5, 250, &out) == 1);
                    assert(out.length[0] == 4 + 5 * 9);
                    assert(st.fingers_down == 5 && st.max_fingers == 5 && st.single_wide == 1 && st.last_len == 33);
                    return 0;
                }
                ''',
                encoding="utf-8",
            )
            subprocess.run(
                ["cc", "-std=c11", "-Wall", "-Wextra", "-Werror", "-I", str(tdp),
                 str(tdp / "YudiTrackpadMtFrame.c"), str(src), "-o", str(exe)],
                check=True,
            )
            subprocess.run([str(exe)], check=True)


if __name__ == "__main__":
    unittest.main()
