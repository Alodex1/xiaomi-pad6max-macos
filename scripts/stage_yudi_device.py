#!/usr/bin/env python3
"""Stage the Xiaomi Pad 6 Max 14 (yudi, SM8475) device tree for UniXNU builds.

Single source of truth shared by both GitHub-hosted (`build-yudi-xnu-oss.yml`)
and self-hosted M1 Pro (`build-yudi-selfhosted.yml`) workflows.
"""
from __future__ import annotations

import argparse
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path


GPU_POWER_BOARD_REPLS: list[tuple[str, str]] = [
    ("#define GPB_GCC_GPU_PAGE 0x00171000ULL", "#define GPB_GCC_GPU_PAGE 0x00181000ULL"),
    ("#define GPB_GCC_VOTE_PAGE 0x00152000ULL", "#define GPB_GCC_VOTE_PAGE 0x00162000ULL"),
    (
        "#define GPB_CC_CXO_AON_CLK 0x9004",
        "#define GPB_CC_CXO_AON_CLK 0x9004\n"
        "#define GPB_CC_XO_RCGR 0x9010\n"
        "#define GPB_CC_HUB_AON_CLK 0x93e8\n"
        "#define GPB_CC_CAPE_PROBE_REG 0x9534",
    ),
    (
        "io->write32(io->cookie, GPB_WIN_GPUCC, rcgr + 4, (cfg & ~GPB_RCG_CFG_CLEAR) | sel << 8 | div)",
        "io->write32(io->cookie, GPB_WIN_GPUCC, rcgr + 4, (cfg & ~GPB_RCG_CFG_CLEAR) | (1u << 20) | sel << 8 | div)",
    ),
    (
        "\n".join([
            "    if (!gpb_pll_running(k->pll1_mode, k->pll1_opmode)) {",
            "        uint32_t m0 = 0, op0 = 0;",
            "        if (gpb_rd(io, r, GPB_WIN_GPUCC, GPB_CC_PLL0 + GPB_PLL_MODE, &m0) || gpb_rd(io, r, GPB_WIN_GPUCC, GPB_CC_PLL0 + GPB_PLL_OPMODE, &op0)) goto io;",
            "        if (!gpb_pll_running(m0, op0) && gpb_pll_configure(io, r, GPB_CC_PLL0, 0x1e, 0xbaaa)) goto io;",
            "        if (gpb_pll_configure(io, r, GPB_CC_PLL1, 0x16, 0xeaaa)) goto io;",
            "        o->step = 3;",
            "        if (gpb_rd(io, r, GPB_WIN_GPUCC, GPB_CC_PLL1 + GPB_PLL_MODE, &v) ||",
            "            io->write32(io->cookie, GPB_WIN_GPUCC, GPB_CC_PLL1 + GPB_PLL_MODE, v | GPB_PLL_RESET_N) ||",
            "            io->write32(io->cookie, GPB_WIN_GPUCC, GPB_CC_PLL1 + GPB_PLL_OPMODE, GPB_PLL_RUN)) goto io;",
            "        e = 1;",
            "        for (unsigned i = 0; i < 1500; ++i) {",
            "            ++o->lock_polls;",
            "            if (gpb_rd(io, r, GPB_WIN_GPUCC, GPB_CC_PLL1 + GPB_PLL_MODE, &v)) goto io;",
            "            if (v & GPB_PLL_LOCK_DET) {e = 0; break;}",
            "            if (io->delay_us) io->delay_us(io->cookie, 1);",
            "        }",
            "        if (e) {o->failed = 1; goto out;}",
            "        if (gpb_rd(io, r, GPB_WIN_GPUCC, GPB_CC_PLL1 + GPB_PLL_USER_CTL, &v) ||",
            "            io->write32(io->cookie, GPB_WIN_GPUCC, GPB_CC_PLL1 + GPB_PLL_USER_CTL, v | GPB_PLL_OUT_MASK) ||",
            "            gpb_rd(io, r, GPB_WIN_GPUCC, GPB_CC_PLL1 + GPB_PLL_MODE, &v) ||",
            "            io->write32(io->cookie, GPB_WIN_GPUCC, GPB_CC_PLL1 + GPB_PLL_MODE, v | GPB_PLL_OUTCTRL)) goto io;",
            "    }",
            "    o->step = 4;",
            "    e = gpb_rcg_set(io, r, GPB_CC_HUB_RCGR, 5, 5, &o->hub_cfg, &o->hub_polls);",
            "    if (e) {o->failed = e < 0 ? 2 : 1; goto out;}",
            "    o->step = 5;",
            "    e = gpb_rcg_set(io, r, GPB_CC_GMU_RCGR, 3, 3, &o->gmu_cfg, &o->gmu_polls);",
            "    if (e) {o->failed = e < 0 ? 2 : 1; goto out;}",
            "    o->step = 6;",
            "    if (gpb_set_bit0(io, r, GPB_WIN_GPUCC, GPB_CC_CXO_AON_CLK) || gpb_set_bit0(io, r, GPB_WIN_GPUCC, GPB_CC_DEMET_CLK) ||",
            "        gpb_set_bit0(io, r, GPB_WIN_GPUCC, GPB_CC_AHB_CLK) || gpb_set_bit0(io, r, GPB_WIN_GPUCC, GPB_CC_CX_GMU_CLK) ||",
            "        gpb_set_bit0(io, r, GPB_WIN_GPUCC, GPB_CC_CXO_CLK) || gpb_set_bit0(io, r, GPB_WIN_GCC_GPU, GPB_GCC_DDRSS_GPU_AXI) ||",
            "        gpb_set_bit0(io, r, GPB_WIN_GCC_GPU, GPB_GCC_GPU_MEMNOC_GFX) || gpb_set_bit0(io, r, GPB_WIN_GPUCC, GPB_CC_HUB_CX_INT_CLK)) goto io;",
        ]),
        "\n".join([
            "    /* SM8475 (Cape): enable GCC SNOC DVM GFX clock, configure PLL0/PLL1 in STANDBY with RESET_N asserted,",
            "     * write Cape probe 0x9534=0, set HW_CLK_CTRL RCGs (GMU/HUB/XO), and enable hub_aon_clk (0x93e8). */",
            "    if (gpb_set_bit0(io, r, GPB_WIN_GCC_GPU, GPB_GCC_GPU_SNOC_DVM_GFX)) goto io;",
            "    if (io->delay_us) io->delay_us(io->cookie, 10);",
            "    if (!gpb_pll_running(k->pll1_mode, k->pll1_opmode)) {",
            "        uint32_t m0 = 0, op0 = 0;",
            "        if (gpb_rd(io, r, GPB_WIN_GPUCC, GPB_CC_PLL0 + GPB_PLL_MODE, &m0) || gpb_rd(io, r, GPB_WIN_GPUCC, GPB_CC_PLL0 + GPB_PLL_OPMODE, &op0)) goto io;",
            "        if (!gpb_pll_running(m0, op0) && gpb_pll_configure(io, r, GPB_CC_PLL0, 0x1d, 0xb000)) goto io;",
            "        if (gpb_pll_configure(io, r, GPB_CC_PLL1, 0x34, 0x1555)) goto io;",
            "    }",
            "    o->step = 3;",
            "    if (io->write32(io->cookie, GPB_WIN_GPUCC, GPB_CC_CAPE_PROBE_REG, 0)) goto io;",
            "    o->step = 4;",
            "    e = gpb_rcg_set(io, r, GPB_CC_HUB_RCGR, 6, 3, &o->hub_cfg, &o->hub_polls);",
            "    if (e) {o->failed = e < 0 ? 2 : 1; goto out;}",
            "    o->step = 5;",
            "    e = gpb_rcg_set(io, r, GPB_CC_GMU_RCGR, 6, 2, &o->gmu_cfg, &o->gmu_polls);",
            "    if (e) {o->failed = e < 0 ? 2 : 1; goto out;}",
            "    { uint32_t xo_cfg = 0; unsigned xo_polls = 0; e = gpb_rcg_set(io, r, GPB_CC_XO_RCGR, 0, 1, &xo_cfg, &xo_polls); if (e) {o->failed = e < 0 ? 2 : 1; goto out;} }",
            "    o->step = 6;",
            "    if (gpb_set_bit0(io, r, GPB_WIN_GPUCC, GPB_CC_CXO_AON_CLK) || gpb_set_bit0(io, r, GPB_WIN_GPUCC, GPB_CC_DEMET_CLK) ||",
            "        gpb_set_bit0(io, r, GPB_WIN_GPUCC, GPB_CC_HUB_AON_CLK) ||",
            "        gpb_set_bit0(io, r, GPB_WIN_GPUCC, GPB_CC_AHB_CLK) || gpb_set_bit0(io, r, GPB_WIN_GPUCC, GPB_CC_CX_GMU_CLK) ||",
            "        gpb_set_bit0(io, r, GPB_WIN_GPUCC, GPB_CC_CXO_CLK) || gpb_set_bit0(io, r, GPB_WIN_GCC_GPU, GPB_GCC_DDRSS_GPU_AXI) ||",
            "        gpb_set_bit0(io, r, GPB_WIN_GCC_GPU, GPB_GCC_GPU_MEMNOC_GFX) || gpb_set_bit0(io, r, GPB_WIN_GPUCC, GPB_CC_HUB_CX_INT_CLK)) goto io;",
        ]),
    ),
]

GPU_POWER_PROBE_REPLS: list[tuple[str, str]] = [
    (
        "    if (w == GPB_WIN_GCC_GPU) return off == GPB_GCC_DDRSS_GPU_AXI || off == GPB_GCC_GPU_MEMNOC_GFX;",
        "    if (w == GPB_WIN_GCC_GPU) return off == GPB_GCC_DDRSS_GPU_AXI || off == GPB_GCC_GPU_MEMNOC_GFX || off == GPB_GCC_GPU_SNOC_DVM_GFX;",
    ),
    (
        "           off == GPB_CC_CXO_CLK || off == GPB_CC_HUB_CX_INT_CLK;",
        "           off == GPB_CC_CXO_CLK || off == GPB_CC_HUB_CX_INT_CLK || off == GPB_CC_XO_RCGR || off == GPB_CC_XO_RCGR + 4 || off == GPB_CC_HUB_AON_CLK || off == GPB_CC_CAPE_PROBE_REG;",
    ),
    (
        "    base[(bank0 + 0x4) / 4] = 0x301;",
        "    { uint32_t yActlr = 0x301u; PE_parse_boot_argn(\"gpu-actlr\", &yActlr, sizeof yActlr); base[(bank0 + 0x4) / 4] = yActlr; }",
    ),
    (
        "    gActlrSet = base[(bank0 + 0x4) / 4];",
        "    gActlrSet = base[(bank0 + 0x4) / 4];\n    IOLog(\"[YUDI-GPU-ACTLR] pre=0x%x set=0x%x sacr=0x%x\\n\", gActlr, gActlrSet, gSacr);",
    ),
    (
        "    coherenceProbe(vm);",
        "    coherenceProbe(vm);\n    IOLog(\"[YUDI-GPU-COH] %s | %s\\n\", native_gpu_coherence_row, native_gpu_walk_row);",
    ),
    (
        "    gpuWr(A740_RBBM_GBIF_HALT, 0); (void)gpuRd(A740_RBBM_GBIF_HALT);",
        "    gpuWr(A740_RBBM_GBIF_HALT, 0); (void)gpuRd(A740_RBBM_GBIF_HALT);\n    for (uint32_t qi = 0; qi < 4; ++qi) gpuWr(0x3c03u + qi, 0x00071620u);",
    ),
    (
        "    gpuWr(A740_CP_LPAC_APRIV_CNTL, 0x0f);",
        "    gpuWr(A740_CP_LPAC_APRIV_CNTL, 0x0f);\n    gpuWr(0x00841u, 1u); gpuWr(0x00adau, 1u); gpuWr(0x00b30u, 1u);",
    ),
    (
        "constexpr uint64_t kCmdDbBase = 0x81c60000, kCmdDbBytes = 0x20000;",
        "constexpr uint64_t kCmdDbBase = 0x80860000, kCmdDbBytes = 0x20000;",
    ),
    (
        "constexpr uint64_t kColdPhys[5] = {0x03d6a000, 0x03d50000, 0x0b280000, 0x03d00000, 0x03d9e000};",
        "constexpr uint64_t kColdPhys[5] = {0x03d6a000, 0x03d50000, 0x0b290000, 0x03d00000, 0x03d9e000};",
    ),
    (
        "constexpr uint64_t kZapPhys = 0x9b09a000, kZapBytes = 0x2000;",
        "constexpr uint64_t kZapPhys = 0x8b91a000, kZapBytes = 0x2000;",
    ),
    (
        "r = scmCall(kScmPil(0x02), 3, kGpuPasId, kZapPhys, hi - lo);",
        "r = scmCall(kScmPil(0x02), 3, kGpuPasId, kZapPhys, (hi - lo + 0xfff) & ~0xfffull);",
    ),
    (
        "gmuWr(A740_GPU_GMU_AO_GMU_CGC_MODE_CNTL, 0x00020202);",
        "gmuWr(A740_GPU_GMU_AO_GMU_CGC_MODE_CNTL, 0x00020000);",
    ),
    (
        "\n".join([
            "    if (gpuRd(A740_RBBM_CLOCK_CNTL) != 0x8aa8aa82) {",
            "        for (unsigned i = 0; i < NATIVE_ADRENO_A740_HWCG_COUNT; ++i) gpuWr(NativeAdrenoA740Hwcg[i][0], NativeAdrenoA740Hwcg[i][1]);",
            "        gpuWr(A740_RBBM_CLOCK_CNTL, 0x8aa8aa82);",
            "    }",
        ]),
        "\n".join([
            "    /* SM8475 Adreno 730v3 exact Linux mainline a730_hwcg (fixes RBBM_CLOCK_CNTL3_TP0=0x22220222 & SP0/UCHE/HLSQ_2). */",
            "    (void)NativeAdrenoA740Hwcg;",
            "    static const uint32_t kYudiA730Hwcg[][2] = {",
            "        {0x000b0, 0x02222222}, {0x000b4, 0x02022222}, {0x000bc, 0x0000f3cf}, {0x000b8, 0x00000080},",
            "        {0x000c0, 0x22222220}, {0x000c4, 0x22222222}, {0x000c8, 0x22220222}, {0x000cc, 0x00222222},",
            "        {0x000e0, 0x77777777}, {0x000e4, 0x77777777}, {0x000e8, 0x77777777}, {0x000ec, 0x00077777},",
            "        {0x000d0, 0x11111111}, {0x000d4, 0x11111111}, {0x000d8, 0x11111111}, {0x000dc, 0x00011111},",
            "        {0x0010b, 0x22222222}, {0x00110, 0x00000004}, {0x0010f, 0x00000002},",
            "        {0x000f0, 0x22222222}, {0x000f4, 0x01002222}, {0x000f8, 0x00002220}, {0x00100, 0x44000f00},",
            "        {0x00104, 0x25222022}, {0x00105, 0x00555555}, {0x00106, 0x00000011}, {0x00107, 0x00440044},",
            "        {0x00108, 0x04222222}, {0x00286, 0x00000222}, {0x00285, 0x00222222}, {0x00114, 0x02222223},",
            "        {0x00111, 0x00002222}, {0x00288, 0x00222222}, {0x00287, 0x00002222}, {0x0010a, 0x00000000},",
            "        {0x00116, 0x04104004}, {0x00113, 0x00000000}, {0x00109, 0x00004000}, {0x00115, 0x00000200},",
            "        {0x00112, 0x00002222}, {0x0011b, 0x00002222}, {0x0011c, 0x00000000}, {0x0011d, 0x00000000},",
            "        {0x00117, 0x00000002}, {0x00284, 0x55555552}, {0x00260, 0x00000223}, {0x000ae, 0x8aa8aa82},",
            "        {0x00533, 0x00000182}, {0x00044, 0x00000000}, {0x00042, 0x00000000},",
            "        {0x00118, 0x00000222}, {0x00119, 0x00000111}, {0x0011a, 0x00000555},",
            "    };",
            "    if (bootArg(\"gpu-hwcg\", 1) == 0) {",
            "        gpuWr(A740_RBBM_CLOCK_CNTL, 0);",
            "    } else if (gpuRd(A740_RBBM_CLOCK_CNTL) != 0x8aa8aa82) {",
            "        for (unsigned i = 0; i < sizeof(kYudiA730Hwcg) / sizeof(kYudiA730Hwcg[0]); ++i) gpuWr(kYudiA730Hwcg[i][0], kYudiA730Hwcg[i][1]);",
            "        gpuWr(A740_RBBM_CLOCK_CNTL, 0x8aa8aa82);",
            "    }",
        ]),
    ),
    (
        "    gpuWr64(A740_UCHE_GMEM_RANGE_MIN, 0x1000000);                    // a740 family: SZ_16M\n"
        "    gpuWr64(A740_UCHE_GMEM_RANGE_MAX, 0x1000000 + 3 * 0x100000 - 1);  // gmem 3 MiB",
        "    /* SM8475 Adreno 730: mainline a6xx_gpu.c skips UCHE_GMEM_RANGE_MIN/MAX on adreno_is_a730(). */",
    ),
    (
        "NativeAdrenoAbiDeviceInfo gDeviceInfo = {0x43050a01u, 3u << 20,",
        "NativeAdrenoAbiDeviceInfo gDeviceInfo = {0x07030002u, 2u << 20,",
    ),
    (
        "step(info.chip_id == 0x43050a01u && info.gmem_bytes == (3u << 20) ? 0 : kIOReturnError);",
        "step(info.chip_id == gDeviceInfo.chip_id && info.gmem_bytes == (2u << 20) ? 0 : kIOReturnError);",
    ),
    ("gColdConfig.chip_id = 0x43050a01;", "gColdConfig.chip_id = 0x07030002;"),
    ("gVoteInputs.chip_id = 0x43050a01;", "gVoteInputs.chip_id = 0x07030002;"),
    (
        "constexpr uint32_t kGpuMHz[9] = {0, 220, 295, 348, 401, 475, 550, 615, 680};\nconstexpr unsigned kGpuTop = 8;",
        "constexpr uint32_t kGpuMHz[12] = {0, 220, 317, 439, 515, 580, 645, 710, 765, 815, 862, 900};\nconstexpr unsigned kGpuTop = 11;",
    ),
    (
        "for (unsigned l = 1; l <= kGpuTop; ++l) {native_gpu_dcvs[4 + l] = (uint32_t)(atLevel[l] * 100 / winNs); atLevel[l] = 0;}",
        "for (unsigned l = 1; l <= kGpuTop; ++l) {if (l <= 8) native_gpu_dcvs[4 + l] = (uint32_t)(atLevel[l] * 100 / winNs); atLevel[l] = 0;}",
    ),
    (
        "void setRow(unsigned slot, const char *text) {\n",
        "void setRow(unsigned slot, const char *text) {\n"
        "    static int yGpuLog = -1;\n"
        "    if (yGpuLog < 0) { uint32_t v = 0; yGpuLog = (PE_parse_boot_argn(\"gpu-log\", &v, sizeof(v)) && v != 0) ? 1 : 0; }\n"
        "    if (yGpuLog) IOLog(\"[YUDI-GPU r%u] %s\\n\", slot, text);\n",
    ),
    (
        "    IOSleep(10000);\n    native_gpu_power_stage = 1;",
        "    IOSleep(500);\n    native_gpu_power_stage = 1;",
    ),
    (
        "    if (!accelerator->attach(attachParent)) {accelerator->release(); gMetalStatus = kIOReturnNotAttached; return;}\n"
        "    accelerator->registerService();",
        "#if defined(XNU_TARGET_OS_OSX) && XNU_TARGET_OS_OSX\n"
        "    accelerator->setProperty(\"model\", \"Adreno 730\");\n"
        "    accelerator->setProperty(\"gpu-core-count\", 4, 32);\n"
        "    IOService *gpuNode = new IOService;\n"
        "    if (gpuNode && gpuNode->init()) {\n"
        "        gpuNode->setName(\"sgx\");\n"
        "        if (gpuNode->attach(attachParent)) attachParent = gpuNode;\n"
        "    }\n"
        "    const bool gpuNodeUp = (attachParent == gpuNode);\n"
        "    OSSafeReleaseNULL(gpuNode);\n"
        "#endif\n"
        "    if (!accelerator->attach(attachParent)) {accelerator->release(); gMetalStatus = kIOReturnNotAttached; return;}\n"
        "    accelerator->registerService();\n"
        "#if defined(XNU_TARGET_OS_OSX) && XNU_TARGET_OS_OSX\n"
        "    if (gpuNodeUp) attachParent->registerService();\n"
        "#endif",
    ),
    (
        "    if (bootArg(\"gpu-metal\", 0) == 1) publishMetal();",
        "    if (bootArg(\"gpu-metal\", 0) == 1) { publishMetal(); IOLog(\"[YUDI-GPU-METAL] st=%u kx=%x err=%x reg=%u\\n\", (unsigned)gMetalStage, (unsigned)gMetalKext, (unsigned)gMetalStatus, (unsigned)gMetalRegistered); }",
    ),
    (
        "uint32_t gpuFsr() {",
        "void gpuFaultLog() {\n"
        "    static uint32_t lastFsr = 0xdeadbeefu;\n"
        "    static uint64_t lastFar = 0;\n"
        "    const uint32_t id1 = native_gpu_context.id1;\n"
        "    if (!gSmmuMap || !id1) return;\n"
        "    const size_t page = (id1 >> 31) ? 0x10000 : 0x1000, bank0 = page << (((id1 >> 28) & 7) + 1);\n"
        "    if (bank0 + 0x70 > kSmmuWindow) return;\n"
        "    const volatile uint32_t *b = reinterpret_cast<const volatile uint32_t *>(gSmmuMap->getVirtualAddress() + bank0);\n"
        "    const uint32_t fsr = b[0x58 / 4];\n"
        "    const uint64_t far = (uint64_t(b[0x64 / 4]) << 32) | b[0x60 / 4];\n"
        "    const uint32_t syn0 = b[0x68 / 4], syn1 = b[0x6c / 4];\n"
        "    if ((fsr & 0x800001feu) && (fsr != lastFsr || far != lastFar)) {\n"
        "        lastFsr = fsr; lastFar = far;\n"
        "        IOLog(\"[YUDI-GPU-FAULT] fsr=0x%x far=0x%llx syn0=0x%x syn1=0x%x\\n\", fsr, (unsigned long long)far, syn0, syn1);\n"
        "    }\n"
        "}\n"
        "uint32_t gpuFsr() {",
    ),
    (
        "        setRow(4, row);\n        metalRows();",
        "        gpuFaultLog();\n        setRow(4, row);\n        metalRows();",
    ),
    (
        "    gpuWr(A740_RB_NC_MODE_CNTL, (1u << 11) | (1u << 4) | (3u << 1));\n"
        "    gpuWr(A740_TPL1_NC_MODE_CNTL, 3u << 1);\n"
        "    gpuWr(A740_SP_NC_MODE_CNTL, (2u << 4) | (3u << 1));\n"
        "    for (uint32_t pipe = 1; pipe <= 2; ++pipe) {   // PIPE_BR, PIPE_BV\n"
        "        gpuWr(A740_CP_APERTURE_CNTL_HOST, pipe << 12);\n"
        "        gpuWr(A740_GRAS_NC_MODE_CNTL, 3u << 5);\n"
        "    }\n"
        "    gpuWr(A740_CP_APERTURE_CNTL_HOST, 0);           // PIPE_NONE\n"
        "    gpuWr(A740_UCHE_MODE_CNTL, 3u << 21);\n"
        "    gpuWr(A740_RBBM_NC_MODE_CNTL, 1);",
        "    { uint32_t yHbb = uint32_t(bootArg(\"gpu-hbb\", 16));\n"
        "      if (yHbb < 13 || yHbb > 17) yHbb = 16;\n"
        "      uint32_t yChip = uint32_t(bootArg(\"gpu-chip-id\", 0x07030002));\n"
        "      gDeviceInfo.highest_bank_bit = yHbb;\n"
        "      gDeviceInfo.chip_id = yChip;\n"
        "      const uint32_t hbbLo = (yHbb - 13u) & 3u, hbbHi = ((yHbb - 13u) >> 2) & 1u;\n"
        "      IOLog(\"[YUDI-GPU-CFG] chip=0x%x hbb=%u lo=%u hi=%u\\n\", yChip, yHbb, hbbLo, hbbHi);\n"
        "      gpuWr(A740_RB_NC_MODE_CNTL, (1u << 11) | (hbbHi << 10) | (1u << 4) | (hbbLo << 1));\n"
        "      gpuWr(A740_TPL1_NC_MODE_CNTL, (hbbHi << 4) | (hbbLo << 1));\n"
        "      gpuWr(A740_SP_NC_MODE_CNTL, (hbbHi << 10) | (2u << 4) | (hbbLo << 1));\n"
        "      for (uint32_t pipe = 1; pipe <= 2; ++pipe) {\n"
        "          gpuWr(A740_CP_APERTURE_CNTL_HOST, pipe << 12);\n"
        "          gpuWr(A740_GRAS_NC_MODE_CNTL, hbbLo << 5);\n"
        "      }\n"
        "      gpuWr(A740_CP_APERTURE_CNTL_HOST, 0);\n"
        "      gpuWr(A740_UCHE_MODE_CNTL, hbbLo << 21);\n"
        "      gpuWr(A740_RBBM_NC_MODE_CNTL, 1); }",
    ),
    (
        "bool physRead64(uint64_t pa, uint64_t *out) {\n"
        "    const vm_offset_t va = ml_io_map_unmappable(vm_offset_t(pa & ~uint64_t(0xfff)), 0x1000, 0x7 /* VM_WIMG_IO */);\n"
        "    if (!va) return false;\n"
        "    *out = *reinterpret_cast<volatile uint64_t *>(va + (pa & 0xff8));\n"
        "    ml_io_unmap(va, 0x1000);\n"
        "    return true;\n"
        "}",
        "bool physRead64(uint64_t pa, uint64_t *out) {\n"
        "    const uint64_t pageMask = uint64_t(PAGE_SIZE) - 1u;\n"
        "    const vm_offset_t va = ml_io_map_unmappable(vm_offset_t(pa & ~pageMask), PAGE_SIZE, 0x7 /* VM_WIMG_IO */);\n"
        "    if (!va) return false;\n"
        "    *out = *reinterpret_cast<volatile uint64_t *>(va + ((pa & pageMask) & ~uint64_t(7)));\n"
        "    ml_io_unmap(va, PAGE_SIZE);\n"
        "    return true;\n"
        "}",
    ),
    (
        "int lineAudit(uint64_t pa, size_t bytes, uint32_t *dirty, uint32_t *stale) {\n"
        "    if (!bytes || ((pa | bytes) & 63) || (pa & 0xfff) + bytes > 0x1000 || !pmap_valid_address(pa)) return 1;\n"
        "    const uint64_t began = mach_absolute_time();\n"
        "    const vm_offset_t page = ml_io_map_unmappable(vm_offset_t(pa & ~uint64_t(0xfff)), 0x1000, 0x7 /* VM_WIMG_IO */);\n"
        "    const vm_offset_t cached = phystokv(pa);\n"
        "    if (!page || !cached) {if (page) ml_io_unmap(page, 0x1000); return 1;}\n"
        "    const vm_offset_t dram = page + vm_offset_t(pa & 0xfff);",
        "int lineAudit(uint64_t pa, size_t bytes, uint32_t *dirty, uint32_t *stale) {\n"
        "    const uint64_t pageMask = uint64_t(PAGE_SIZE) - 1u;\n"
        "    if (!bytes || ((pa | bytes) & 63) || (pa & pageMask) + bytes > PAGE_SIZE || !pmap_valid_address(pa)) return 1;\n"
        "    const uint64_t began = mach_absolute_time();\n"
        "    const vm_offset_t page = ml_io_map_unmappable(vm_offset_t(pa & ~pageMask), PAGE_SIZE, 0x7 /* VM_WIMG_IO */);\n"
        "    const vm_offset_t cached = phystokv(pa);\n"
        "    if (!page || !cached) {if (page) ml_io_unmap(page, PAGE_SIZE); return 1;}\n"
        "    const vm_offset_t dram = page + vm_offset_t(pa & pageMask);",
    ),
    (
        "            if (!*dirty && !native_adreno_audit_attr) native_adreno_audit_attr = 0x100 | (pmap_cache_attributes(unsigned(pa >> 12)) & 0xff);\n"
        "            ++*dirty;\n"
        "        } else {\n"
        "            ++*stale;\n"
        "        }\n"
        "    }\n"
        "    ml_io_unmap(page, 0x1000);",
        "            if (!*dirty && !native_adreno_audit_attr) native_adreno_audit_attr = 0x100 | (pmap_cache_attributes(unsigned(pa >> PAGE_SHIFT)) & 0xff);\n"
        "            ++*dirty;\n"
        "        } else {\n"
        "            ++*stale;\n"
        "        }\n"
        "    }\n"
        "    ml_io_unmap(page, PAGE_SIZE);",
    ),
    (
        "bool dramPage(uint64_t pa, uint32_t *out) {\n"
        "    const vm_offset_t page = ml_io_map_unmappable(vm_offset_t(pa), 0x1000, 0x7 /* VM_WIMG_IO */);\n"
        "    if (!page) return false;\n"
        "    for (unsigned i = 0; i < 1024; ++i) out[i] = reinterpret_cast<const volatile uint32_t *>(page)[i];\n"
        "    ml_io_unmap(page, 0x1000);\n"
        "    return true;\n"
        "}",
        "bool dramPage(uint64_t pa, uint32_t *out) {\n"
        "    const uint64_t pageMask = uint64_t(PAGE_SIZE) - 1u;\n"
        "    const vm_offset_t page = ml_io_map_unmappable(vm_offset_t(pa & ~pageMask), PAGE_SIZE, 0x7 /* VM_WIMG_IO */);\n"
        "    if (!page) return false;\n"
        "    const volatile uint32_t *src = reinterpret_cast<const volatile uint32_t *>(page + vm_offset_t(pa & pageMask));\n"
        "    for (unsigned i = 0; i < 1024; ++i) out[i] = src[i];\n"
        "    ml_io_unmap(page, PAGE_SIZE);\n"
        "    return true;\n"
        "}",
    ),
]

BOOT_RESET_16K_REPLS: list[tuple[str, str]] = [
    (
        "enum {SpmiCore = 0xc400000, SpmiCoreSize = 0x3000, SpmiObsrvr = 0xc440000, SpmiChnls = 0xc500000, SpmiCnfg = 0xc42d000, SpmiCnfgSize = 0x4000};",
        "enum {SpmiCore = 0xc400000, SpmiCoreSize = 0x3000, SpmiObsrvr = 0xc440000, SpmiChnls = 0xc500000, SpmiCnfg = 0xc42d000, SpmiCnfgSize = 0x4000};\n"
        "static uint64_t boot_reset_page_size(void) {return (uint64_t)PAGE_SIZE;}\n"
        "static uint64_t boot_reset_page_round(uint64_t size) {\n"
        "  const uint64_t mask = boot_reset_page_size() - 1u;\n"
        "  return (size + mask) & ~mask;\n"
        "}",
    ),
    (
        "struct reset_maps {\n"
        "  struct br_arbiter a;\n"
        "  struct br_found f;\n"
        "  volatile uint32_t *obs, *chn;\n"
        "  uint64_t obs_size, chn_size;\n"
        "  int find;   // br_find's result, -1 before it ran\n"
        "};\n"
        "static void unmap_all(struct reset_maps *m) {\n"
        "  if (m->a.core) ml_io_unmap((vm_offset_t)m->a.core, SpmiCoreSize);\n"
        "  if (m->a.cnfg) ml_io_unmap((vm_offset_t)m->a.cnfg, SpmiCnfgSize);\n"
        "  if (m->obs) ml_io_unmap((vm_offset_t)m->obs, (vm_size_t)m->obs_size);\n"
        "  if (m->chn) ml_io_unmap((vm_offset_t)m->chn, (vm_size_t)m->chn_size);\n"
        "  memset(m, 0, sizeof *m);\n"
        "}\n"
        "// Maps the arbiter, finds the SDAM's APID and maps its observer (and, when asked, read/write) channels. 0 = ready.\n"
        "static int open_maps(struct reset_maps *m, int want_write) {\n"
        "  memset(m, 0, sizeof *m);\n"
        "  m->find = -1;\n"
        "  m->a.ee = 0;   // qcom,ee = <0>\n"
        "  m->a.core = map(SpmiCore, SpmiCoreSize);\n"
        "  m->a.cnfg = map(SpmiCnfg, SpmiCnfgSize);\n"
        "  if (!m->a.core || !m->a.cnfg) return 1;\n"
        "  m->find = br_find(&m->a, &m->f);\n"
        "  if (m->find) return 2;\n"
        "  m->obs_size = ((uint64_t)BR_OBS_APID_STRIDE * ((uint64_t)m->f.apid + 1) + 0xfff) & ~0xfffull;\n"
        "  m->obs = map(SpmiObsrvr, m->obs_size);\n"
        "  if (!m->obs) return 3;\n"
        "  if (want_write) {\n"
        "    m->chn_size = (uint64_t)BR_CHNL_APID_STRIDE * ((uint64_t)m->f.apid + 1);\n"
        "    m->chn = map(SpmiChnls, m->chn_size);\n"
        "    if (!m->chn) return 4;\n"
        "  }\n"
        "  return 0;\n"
        "}",
        "struct reset_maps {\n"
        "  struct br_arbiter a;\n"
        "  struct br_found f;\n"
        "  volatile uint32_t *core_map, *cnfg_map, *obs, *chn;\n"
        "  uint64_t core_size, cnfg_size, obs_size, chn_size;\n"
        "  int find;   // br_find's result, -1 before it ran\n"
        "};\n"
        "static void unmap_all(struct reset_maps *m) {\n"
        "  if (m->core_map) ml_io_unmap((vm_offset_t)m->core_map, (vm_size_t)m->core_size);\n"
        "  if (m->cnfg_map) ml_io_unmap((vm_offset_t)m->cnfg_map, (vm_size_t)m->cnfg_size);\n"
        "  if (m->obs) ml_io_unmap((vm_offset_t)m->obs, (vm_size_t)m->obs_size);\n"
        "  if (m->chn) ml_io_unmap((vm_offset_t)m->chn, (vm_size_t)m->chn_size);\n"
        "  memset(m, 0, sizeof *m);\n"
        "}\n"
        "// Maps the arbiter, finds the SDAM's APID and maps its observer (and, when asked, read/write) channels. 0 = ready.\n"
        "static int open_maps(struct reset_maps *m, int want_write) {\n"
        "  const uint64_t mask = boot_reset_page_size() - 1u;\n"
        "  const uint64_t cnfg_off = (uint64_t)SpmiCnfg & mask;\n"
        "  const uint64_t cnfg_base = (uint64_t)SpmiCnfg & ~mask;\n"
        "  memset(m, 0, sizeof *m);\n"
        "  m->find = -1;\n"
        "  m->a.ee = 0;   // qcom,ee = <0>\n"
        "  m->core_size = boot_reset_page_round(SpmiCoreSize);\n"
        "  m->cnfg_size = boot_reset_page_round(cnfg_off + SpmiCnfgSize);\n"
        "  m->core_map = map(SpmiCore, m->core_size);\n"
        "  m->cnfg_map = map(cnfg_base, m->cnfg_size);\n"
        "  if (!m->core_map || !m->cnfg_map) return 1;\n"
        "  m->a.core = m->core_map;\n"
        "  m->a.cnfg = (volatile uint32_t *)((volatile uint8_t *)m->cnfg_map + cnfg_off);\n"
        "  m->find = br_find(&m->a, &m->f);\n"
        "  if (m->find) return 2;\n"
        "  m->obs_size = boot_reset_page_round((uint64_t)BR_OBS_APID_STRIDE * ((uint64_t)m->f.apid + 1));\n"
        "  m->obs = map(SpmiObsrvr, m->obs_size);\n"
        "  if (!m->obs) return 3;\n"
        "  if (want_write) {\n"
        "    m->chn_size = boot_reset_page_round((uint64_t)BR_CHNL_APID_STRIDE * ((uint64_t)m->f.apid + 1));\n"
        "    m->chn = map(SpmiChnls, m->chn_size);\n"
        "    if (!m->chn) return 4;\n"
        "  }\n"
        "  return 0;\n"
        "}",
    ),
]

ADSP_PROBE_16K_REPLS: list[tuple[str, str]] = [
    (
        "bool mapWindow(Window &w, uint64_t base, uint64_t size, IOOptionBits cache = kIOMapInhibitCache) {\n"
        "    IODeviceMemory *memory = IODeviceMemory::withRange(base, size);\n"
        "    w.map = memory ? memory->map(kIOMapAnywhere | cache) : nullptr;\n"
        "    if (memory) memory->release();\n"
        "    w.va = w.map ? reinterpret_cast<volatile uint8_t *>(w.map->getVirtualAddress()) : nullptr;\n"
        "    return w.va != nullptr;\n"
        "}",
        "bool mapWindow(Window &w, uint64_t base, uint64_t size, IOOptionBits cache = kIOMapInhibitCache) {\n"
        "    const uint64_t granule = PAGE_SIZE;\n"
        "    const uint64_t offset = base & (granule - 1u);\n"
        "    const uint64_t span = (size + offset + granule - 1u) & ~(granule - 1u);\n"
        "    IODeviceMemory *memory = IODeviceMemory::withRange(base - offset, span);\n"
        "    w.map = memory ? memory->map(kIOMapAnywhere | cache) : nullptr;\n"
        "    if (memory) memory->release();\n"
        "    w.va = w.map ? reinterpret_cast<volatile uint8_t *>(w.map->getVirtualAddress() + offset) : nullptr;\n"
        "    return w.va != nullptr;\n"
        "}",
    ),
]

DISPLAY_TIMING_16K_REPLS: list[tuple[str, str]] = [
    (
        "    IODeviceMemory *memory = IODeviceMemory::withRange(kMdp, kMdpBytes);\n"
        "    IOMemoryMap *map = memory ? memory->map(kIOMapAnywhere | kIOMapInhibitCache) : nullptr;\n"
        "    if (memory) memory->release();\n"
        "    if (!map) {native_dpu_stats[0] = uint32_t(-1); return;}\n"
        "    volatile uint32_t *mdp = reinterpret_cast<volatile uint32_t *>(map->getVirtualAddress());",
        "    const uint64_t pageMask = uint64_t(PAGE_SIZE) - 1u;\n"
        "    const uint64_t offset = kMdp & pageMask;\n"
        "    const uint64_t span = (kMdpBytes + offset + pageMask) & ~pageMask;\n"
        "    IODeviceMemory *memory = IODeviceMemory::withRange(kMdp - offset, span);\n"
        "    IOMemoryMap *map = memory ? memory->map(kIOMapAnywhere | kIOMapInhibitCache) : nullptr;\n"
        "    if (memory) memory->release();\n"
        "    if (!map) {native_dpu_stats[0] = uint32_t(-1); return;}\n"
        "    volatile uint32_t *mdp = reinterpret_cast<volatile uint32_t *>(map->getVirtualAddress() + offset);",
    ),
]

GPU_DCVS_POLICY_REPLS: list[tuple[str, str]] = [
    ("    SHENG_GPU_TOP = 8u,", "    SHENG_GPU_TOP = 11u,"),
    (
        "static const uint32_t sheng_gpu_mhz[SHENG_GPU_TOP + 1u] SHENG_GPU_RO_CONST = {0u, 220u, 295u, 348u, 401u, 475u, 550u, 615u, 680u};",
        "static const uint32_t sheng_gpu_mhz[SHENG_GPU_TOP + 1u] SHENG_GPU_RO_CONST = {0u, 220u, 317u, 439u, 515u, 580u, 645u, 710u, 765u, 815u, 862u, 900u};",
    ),
]

# SM8475 Adreno 730v3 + 14-inch aluminum chassis thermal/DCVS tuning for UniXNU-sheng@632d260 ThermalPolicy.h:
# - Cap sustained GPU ceiling at OPP 8 (765 MHz, cx-level=0x100 NOM, 12.5% faster than SM8550 680 MHz):
#   capep.dts requires ACD (0x882b5ffd) + CX TURBO_L2 (0x1a0) above OPP 8 (815..900 MHz), and OPP 11 + ACV=8
#   starved DPU VIG0/VIG1 scanout during App Store/Safari 3600x2100 video rendering, whereas OPP 8 is 100% stable!
# - Preserve progressive GPU thermal safety at 88/92/96 C (8 -> 7 -> 6 -> 4) and SLEEPING (4) -> 1 (220 MHz)
# - Lower GPU turbo jump busy threshold 85% -> 70% for snappier 765 MHz boost
# - Uncap A510 E-cluster (d0) framing throttle on 14-inch tablet unless d2 is severely clipped (full 2.02 GHz XPC/app launch)
THERMAL_POLICY_REPLS: list[tuple[str, str]] = [
    (
        "static const uint8_t kTierCap[4] SHENG_THERMAL_RO_CONST = {8u, 7u, 6u, 4u};",
        "static const uint8_t kTierCap[4] SHENG_THERMAL_RO_CONST = {8u, 7u, 6u, 4u};",
    ),
    (
        "if (sum_ns && (sum_busy * 100ull > sum_ns * 85ull || run_ns >= 32000000ull || display_bound)) {",
        "if (sum_ns && (sum_busy * 100ull > sum_ns * 70ull || run_ns >= 32000000ull || display_bound)) {",
    ),
    (
        "    uint32_t cap = 1344000u;\n"
        "    if (d2_severe_clip) cap = 902400u;\n"
        "    else if (d2_clipped || p_lmh_active) cap = 1017600u;",
        "    if (!d2_severe_clip) return non_turbo_max_khz;\n"
        "    uint32_t cap = 1344000u;",
    ),
]

BOOT_DIAG_EXPORT_C = """\
#include <sys/param.h>
#include <sys/systm.h>
#include <sys/errno.h>
#include <sys/sysctl.h>
#include <IOKit/IOLib.h>
#include <stdint.h>
#include <string.h>
#include "AksDiagExport.h"

volatile uint32_t boot_diag_files = 0;
volatile uint32_t boot_diag_alloc = 0;
volatile uint32_t boot_diag_skipped = 0;
volatile uint32_t boot_diag_errors = 0;
uint64_t boot_diag_scan(uint64_t budget) { (void)budget; return 0; }
int boot_diag_stream(int (*emit)(const void *, uint32_t, void *), void *ctx) { (void)emit; (void)ctx; return 0; }
void boot_diag_shot_tick(unsigned sec) { (void)sec; }

SYSCTL_DECL(_kern);
#define YUDI_LOAD32(sym) (&(sym) ? __atomic_load_n(&(sym), __ATOMIC_RELAXED) : 0u)
extern _Bool native_aks_state_enabled(void) __attribute__((weak_import));
extern uint32_t native_aks_lock_state(void) __attribute__((weak_import));
extern int native_aks_per_user_not_found(void) __attribute__((weak_import));
extern volatile uint32_t native_keyevents_stage __attribute__((weak_import));
extern volatile uint32_t native_keyevents_refused_opens __attribute__((weak_import));
extern volatile uint32_t native_aks_opens __attribute__((weak_import));
extern volatile uint32_t native_aks_calls __attribute__((weak_import));
extern volatile uint32_t native_aks_user_calls __attribute__((weak_import));
extern volatile uint32_t native_aks_overflow_calls __attribute__((weak_import));
extern volatile uint32_t native_aks_last_overflow_sel __attribute__((weak_import));
extern volatile uint32_t native_aks_sel_count[SHENG_AKS_DIAG_SELECTORS] __attribute__((weak_import));
extern volatile int32_t native_aks_sel_rc[SHENG_AKS_DIAG_SELECTORS] __attribute__((weak_import));
extern volatile uint32_t native_aks_user_sel_count[SHENG_AKS_DIAG_SELECTORS] __attribute__((weak_import));
extern volatile int32_t native_aks_user_sel_rc[SHENG_AKS_DIAG_SELECTORS] __attribute__((weak_import));
extern volatile uint32_t native_aks_ring_seq __attribute__((weak_import));
extern struct sheng_aks_ring_entry native_aks_ring[SHENG_AKS_DIAG_RING] __attribute__((weak_import));

static int unixnu_aks_diag SYSCTL_HANDLER_ARGS {
#pragma unused(oidp, arg1, arg2)
  struct sheng_aks_diag *diag = IOMallocData(sizeof *diag);
  char *text = IOMallocData(SHENG_AKS_DIAG_TEXT);
  int error = ENOMEM;
  if (diag && text) {
    memset(diag, 0, sizeof *diag);
    diag->enabled = &native_aks_state_enabled ? (uint32_t)native_aks_state_enabled() : 0u;
    diag->stage = YUDI_LOAD32(native_keyevents_stage);
    diag->lock_state = &native_aks_lock_state ? native_aks_lock_state() : 0u;
    diag->per_user_not_found = &native_aks_per_user_not_found ? (uint32_t)(native_aks_per_user_not_found() > 0) : 0u;
    diag->opens = YUDI_LOAD32(native_aks_opens);
    diag->refused_opens = YUDI_LOAD32(native_keyevents_refused_opens);
    diag->calls = YUDI_LOAD32(native_aks_calls);
    diag->user_calls = YUDI_LOAD32(native_aks_user_calls);
    diag->overflow_calls = YUDI_LOAD32(native_aks_overflow_calls);
    diag->last_overflow_sel = YUDI_LOAD32(native_aks_last_overflow_sel);
    for (unsigned s = 0; s < SHENG_AKS_DIAG_SELECTORS; ++s) {
      if (&native_aks_sel_count) diag->count[s] = __atomic_load_n(&native_aks_sel_count[s], __ATOMIC_RELAXED);
      if (&native_aks_sel_rc) diag->last_rc[s] = __atomic_load_n(&native_aks_sel_rc[s], __ATOMIC_RELAXED);
      if (&native_aks_user_sel_count) diag->user_count[s] = __atomic_load_n(&native_aks_user_sel_count[s], __ATOMIC_RELAXED);
      if (&native_aks_user_sel_rc) diag->last_user_rc[s] = __atomic_load_n(&native_aks_user_sel_rc[s], __ATOMIC_RELAXED);
    }
    if (&native_aks_ring_seq && &native_aks_ring) {
      diag->ring_seq = __atomic_load_n(&native_aks_ring_seq, __ATOMIC_ACQUIRE);
      for (unsigned i = 0; i < SHENG_AKS_DIAG_RING; ++i) {
        const uint32_t seq = __atomic_load_n(&native_aks_ring[i].seq, __ATOMIC_ACQUIRE);
        struct sheng_aks_ring_entry copy = {
            .pid = __atomic_load_n(&native_aks_ring[i].pid, __ATOMIC_RELAXED),
            .selector = __atomic_load_n(&native_aks_ring[i].selector, __ATOMIC_RELAXED),
            .in_count = __atomic_load_n(&native_aks_ring[i].in_count, __ATOMIC_RELAXED),
            .in0_i32 = __atomic_load_n(&native_aks_ring[i].in0_i32, __ATOMIC_RELAXED),
            .rc = __atomic_load_n(&native_aks_ring[i].rc, __ATOMIC_RELAXED),
        };
        __atomic_thread_fence(__ATOMIC_ACQUIRE);
        if (seq && __atomic_load_n(&native_aks_ring[i].seq, __ATOMIC_RELAXED) == seq) {
          copy.seq = seq;
          diag->ring[i] = copy;
        }
      }
    }
    const size_t length = sheng_aks_diag_text(diag, text, SHENG_AKS_DIAG_TEXT);
    error = SYSCTL_OUT(req, text, length);
  }
  if (diag) IOFreeData(diag, sizeof *diag);
  if (text) IOFreeData(text, SHENG_AKS_DIAG_TEXT);
  return error;
}
SYSCTL_PROC(_kern, OID_AUTO, unixnu_aks_diag, CTLTYPE_STRING | CTLFLAG_RD | CTLFLAG_LOCKED, NULL, 0, unixnu_aks_diag, "A",
            "AppleKeyStoreState selector, per-user handle and recent-call telemetry");

extern uint8_t *volatile boot_log_prev __attribute__((weak_import));
extern volatile uint32_t boot_log_prev_bytes __attribute__((weak_import));
static int unixnu_prev_log SYSCTL_HANDLER_ARGS {
#pragma unused(oidp, arg1, arg2)
  if (!&boot_log_prev || !&boot_log_prev_bytes) return ENOENT;
  const uint8_t *blob = __atomic_load_n(&boot_log_prev, __ATOMIC_ACQUIRE);
  if (!blob) return ENOENT;
  return SYSCTL_OUT(req, blob, __atomic_load_n(&boot_log_prev_bytes, __ATOMIC_RELAXED));
}
SYSCTL_PROC(_kern, OID_AUTO, unixnu_prev_log, CTLTYPE_OPAQUE | CTLFLAG_RD | CTLFLAG_LOCKED, NULL, 0, unixnu_prev_log, "S",
            "Previous run UFS boot/panic log snapshot");

extern volatile int sheng_launchd_view_status __attribute__((weak_import));
extern volatile int sheng_launchd_view_served __attribute__((weak_import));
extern volatile int sheng_launchd_view_labels __attribute__((weak_import));
extern volatile int sheng_launchd_user_files __attribute__((weak_import));
static int unixnu_launchd_lists SYSCTL_HANDLER_ARGS {
#pragma unused(oidp, arg1, arg2)
  if (!&sheng_launchd_view_status) return ENOTSUP;
  char text[96];
  const int len = snprintf(text, sizeof(text), "error=%d served=%d labels=%d user_files=%d",
                           sheng_launchd_view_status, sheng_launchd_view_served,
                           sheng_launchd_view_labels, sheng_launchd_user_files);
  return SYSCTL_OUT(req, text, (size_t)len + 1);
}
SYSCTL_PROC(_kern, OID_AUTO, unixnu_launchd_lists, CTLTYPE_STRING | CTLFLAG_RD | CTLFLAG_LOCKED, NULL, 0, unixnu_launchd_lists, "A",
            "launchd RemovableServices view status and disabled label counts");

extern int sheng_cpufreq_snapshot_text(char *buf, size_t cap) __attribute__((weak_import));
extern volatile uint32_t native_gpu_perf_vote[2] __attribute__((weak_import));
extern volatile uint32_t native_gpu_dcvs[6] __attribute__((weak_import));
extern volatile int32_t native_thermal_now[8] __attribute__((weak_import));
extern volatile uint32_t native_thermal_info[9] __attribute__((weak_import));
extern volatile uint32_t native_vmm_hide_hits __attribute__((weak_import));
static int yudi_telemetry SYSCTL_HANDLER_ARGS {
#pragma unused(oidp, arg1, arg2)
  char *buf = IOMallocData(2048);
  if (!buf) return ENOMEM;
  size_t off = 0;
  if (&native_vmm_hide_hits) {
    int n = snprintf(buf + off, 2048 - off, "vmm_hide_hits=%u\\n",
                     __atomic_load_n(&native_vmm_hide_hits, __ATOMIC_RELAXED));
    if (n > 0 && (size_t)n < 2048 - off) off += (size_t)n;
  }
  if (&native_thermal_now && &native_thermal_info) {
    int n = snprintf(buf + off, 2048 - off,
                     "thermal st=%u samp=%u d0=%d d1=%d d2=%d cpuss=%d gpu=%d other=%d\\n",
                     native_thermal_info[0], native_thermal_info[1],
                     native_thermal_now[0], native_thermal_now[1], native_thermal_now[2],
                     native_thermal_now[3], native_thermal_now[4], native_thermal_now[6]);
    if (n > 0 && (size_t)n < 2048 - off) off += (size_t)n;
  }
  if (&native_gpu_perf_vote) {
    static const uint32_t kMHz[12] = {0, 220, 317, 439, 515, 580, 645, 710, 765, 815, 862, 900};
    const uint32_t opp = native_gpu_perf_vote[0];
    const uint32_t dcvs_on = &native_gpu_dcvs ? native_gpu_dcvs[0] : 0u;
    const uint32_t dcvs_lvl = &native_gpu_dcvs ? native_gpu_dcvs[1] : opp;
    const uint32_t dcvs_busy = &native_gpu_dcvs ? native_gpu_dcvs[4] : 0u;
    const uint32_t mhz = (dcvs_lvl < 12u) ? kMHz[dcvs_lvl] : 0u;
    int n = snprintf(buf + off, 2048 - off,
                     "gpu opp=%u bw=%u dcvs_on=%u dcvs_lvl=%u mhz=%u busy=%u\\n",
                     opp, native_gpu_perf_vote[1], dcvs_on, dcvs_lvl, mhz, dcvs_busy);
    if (n > 0 && (size_t)n < 2048 - off) off += (size_t)n;
  }
  if (&sheng_cpufreq_snapshot_text) {
    int n = sheng_cpufreq_snapshot_text(buf + off, 2048 - off);
    if (n > 0) {
      size_t used = strlen(buf + off);
      off += used;
    }
  }
  buf[off < 2048 ? off : 2047] = 0;
  int err = SYSCTL_OUT(req, buf, off + 1);
  IOFreeData(buf, 2048);
  return err;
}
SYSCTL_PROC(_kern, OID_AUTO, yudi_telemetry, CTLTYPE_STRING | CTLFLAG_RD | CTLFLAG_LOCKED, NULL, 0, yudi_telemetry, "A",
            "SM8475 live TSENS thermal (CPU/GPU/SoC mC), Adreno 730 DCVS, and EPSS CPU cluster clocks");
"""

DIAG_STUBS_PY = """\
#!/usr/bin/env python3
\"\"\"Provide weak stubs for multi-line weak_import diagnostic counters in BootLog.c.\"\"\"
import argparse, json, subprocess
from pathlib import Path

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tree", default=".")
    args, _ = ap.parse_known_args()
    out = Path(args.tree).resolve() / "build" / "yudi-diag-stubs"
    out.mkdir(parents=True, exist_ok=True)
    src = out / "YudiDiagStubs.c"
    obj = out / "YudiDiagStubs.o"
    arc = out / "libYudiDiagStubs.a"
    src.write_text(
        "#include <stdint.h>\\n#include <stddef.h>\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) void sheng_touch_trace_freeze(void) {}\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) void boot_cache_input_capture(void) {}\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) int native_gpu_role_thread(void) { return 0; }\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) int nw_awdl_diag_rxcfg(void) { return 0; }\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) uint64_t *native_legacy_vsync_ring = 0;\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) volatile uint32_t vt_paravirt_stage = 0;\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) volatile uint32_t vt_paravirt_opens = 0;\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) volatile uint32_t vt_paravirt_messages = 0;\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) volatile uint32_t vt_paravirt_refused = 0;\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) volatile uint32_t vt_host_sessions = 0;\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) volatile uint32_t vt_host_frames_in = 0;\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) volatile uint32_t vt_host_frames_out = 0;\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) volatile uint32_t vt_host_frames_dropped = 0;\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) volatile uint32_t vt_host_errors = 0;\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) volatile uint32_t vt_host_error_stage = 0;\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) volatile int32_t vt_host_error_value = 0;\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) void sheng_thermal_level_probe(void) {}\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) void sheng_board_clock_probe(void) {}\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) void sheng_video_probe(void) {}\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) void sheng_wifi_probe(void) {}\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) void sheng_adsp_probe(void) {}\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) void sheng_battery_probe(void) {}\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) void sheng_audio_probe(void) {}\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) int boot_kthread_report_nth(const char *p, unsigned n, char *nm, unsigned ns, char *o, unsigned s) { (void)p;(void)n;(void)nm;(void)ns;(void)o;(void)s; return -1; }\\n"
        "static volatile uint32_t yudi_apps_smmu_held;\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) _Bool sm8550_apps_smmu_lock(void) { return __atomic_exchange_n(&yudi_apps_smmu_held, 1u, __ATOMIC_ACQUIRE) == 0; }\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) void sm8550_apps_smmu_unlock(void) { __atomic_store_n(&yudi_apps_smmu_held, 0u, __ATOMIC_RELEASE); }\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) _Bool sm8550_gcc_update32(volatile uint32_t *reg, uint32_t clear, uint32_t set) { *reg = (*reg & ~clear) | set; __asm__ volatile(\\"dsb sy\\" ::: \\"memory\\"); return 1; }\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) void sheng_battery_keyboard_attached(int on) { (void)on; }\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) int sheng_devauth_offline_token(const uint8_t *u, const uint8_t *c, uint8_t *t) { (void)u;(void)c;(void)t; return -1; }\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) void sheng_thermal_level_tick(void) {}\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) volatile uint32_t sheng_thermal_pressure_level = 0;\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) unsigned sheng_wifi_tx_room(void) { return 32; }\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) uint64_t cs_native4k_read_ticks = 0;\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) uint64_t cs_native4k_hash_ticks = 0;\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) uint64_t cs_native4k_bytes = 0;\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) unsigned long cs_native4k_ready_blobs = 0;\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) uint64_t cs_native4k_digest_wall[2] = {0, 0};\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) uint64_t cs_native4k_digest_cpu[2] = {0, 0};\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) uint64_t cs_native4k_digest_bytes[2] = {0, 0};\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) uint64_t cs_native4k_chunk_ticks = 0;\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) uint64_t cs_native4k_record_ticks = 0;\\n"
        "__attribute__((weak, visibility(\\"hidden\\"))) unsigned long cs_native4k_chunks_made = 0;\\n",
        encoding="utf-8",
    )
    rc_path = Path(args.tree).resolve() / "build/xnu/ios-obj/DEVELOPMENT_ARM64_BCM2837/osfmk/DEVELOPMENT/startup.o.json"
    if rc_path.is_file():
        rc = json.loads(rc_path.read_text().strip().rstrip(","))
        cmd, cargs, idx = [], rc["arguments"], 0
        while idx < len(cargs):
            val = cargs[idx]
            if val == rc["file"]:
                cmd.append(str(src))
            elif val in ("-o", "-MF", "-MT", "-MJ"):
                if val == "-o":
                    cmd += ["-o", str(obj)]
                idx += 1
            elif val == "-Xclang" and idx + 1 < len(cargs) and cargs[idx + 1].startswith("-W"):
                idx += 1
            elif not val.startswith("-W"):
                cmd.append(val)
            idx += 1
        subprocess.check_call(cmd, cwd=rc["directory"])
    else:
        clang = subprocess.check_output(["xcrun", "--sdk", "iphoneos", "--find", "clang"], text=True).strip()
        sdk = subprocess.check_output(["xcrun", "--sdk", "iphoneos", "--show-sdk-path"], text=True).strip()
        subprocess.check_call([clang, "-target", "arm64e-apple-ios27.0", "-mkernel", "-mbranch-protection=bti", "-isysroot", sdk, "-ffreestanding", "-fno-stack-protector", "-Os", "-c", str(src), "-o", str(obj)])
    ar = subprocess.check_output(["xcrun", "--sdk", "iphoneos", "--find", "ar"], text=True).strip()
    arc.unlink(missing_ok=True)
    subprocess.check_call([ar, "rcs", str(arc), str(obj)])
    print(f"Built {arc}")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
"""

FEEDS_TOML = """\
# xnu-12377 patch base (SM8550 GPU/Wi-Fi stay off on yudi; UFS 0x1d84000 + VROOTB01 + RamBlock enabled).
[[source]]
name = "sm8550"
kind = "soc"
git = "https://github.com/UniXNU/UniXNU-sm8550-common.git"
commit = "2dc650ca76ae38715cd0712e60a44b14fe251745"
"""

BOARD_TOML = """\
schema_version = 2

[board]
name = "yudi"
soc = "SM8475"
kit = "sheng"
soc_source = "sm8550"
os_profile = "macos-27.3-26C5035r"
description = "Xiaomi Pad 6 Max 14 (yudi, SM8475 / CapeP 0x213): XNU 12377.121.6 macOS 27.3 with Adreno 730v3 Metal, SM8475 EPSS CpuFreq (4+3+1), NT36532 Touch, Buttons, Dual KTZ8866 Backlight, QcomDwc3 USB-C, Native Rotation, WCN6855 ath11k Wi-Fi"

[components]
include = ["ArmDTPlatform", "ArmCpu", "XnuPrelink", "ShengUfs", "RamBlock", "GopFramebuffer", "AppleKeyStoreState", "SoftwareAES", "Adreno740", "AdrenoMetal", "VerifiedRoot"]

[userdata]
first_lba = 3413504
last_lba = 61731834
lba_bytes = 4096

[kernel]
defconfig = "yudi_macos27_defconfig"
config_fragments = ["arch:configs/common.config", "os:configs/macos.config"]
patch_series = ["arch:patches/xnu/series", "soc:patches/xnu-12377/series", "os:patches/xnu/series", "device:patches/xnu-12377/series"]
archives = [
  "build-corecrypto-14.py",
  "build-corecrypto-14.py --namespace",
  "component:ArmDTPlatform",
  "component:ArmCpu",
  "build-libpthread-kernel.py",
  "component:ShengUfs",
  "build-sheng-source-storage.py --policy-dir scripts/policies/macos-27.3-26C5035r",
  "component:RamBlock",
  "component:Adreno740",
  "build-yudi-adreno730-kits.py",
  "build-adreno740-accelerator.py",
  "component:SoftwareAES",
  "component:AppleKeyStoreState",
  "build-yudi-legacy-display-27.py",
  "build-yudi-diag-stubs.py"
]
"""

DEFCONFIG_TXT = """\
# Xiaomi Pad 6 Max 14 (yudi) XNU 12377.121.6 macOS 27.3 (26C5035r) defconfig
# Security red line: NO signature/AMFI relaxation; CONFIG_XNU_NATIVE_AES stays unset.
CONFIG_XNU_BUILD_ARCHIVES=y
CONFIG_XNU_CRYPTO_BOOTSTRAP="source"
CONFIG_XNU_DT_PANIC_REGION=y
CONFIG_XNU_ARMVIRT_PLATFORM=n
CONFIG_XNU_EXTRA_LD_ARCHIVES="-Wl,-force_load,{tree}/build/sheng-source-storage/libShengSourceStorage.a -Wl,-force_load,{tree}/build/yudi-diag-stubs/libYudiDiagStubs.a"
CONFIG_XNU_KERNEL_CHAINED_FIXUPS=y
CONFIG_XNU_SOURCE_STORAGE_TABLES="userdata"
CONFIG_XNU_SOURCE_STORAGE=y
CONFIG_XNU_OWNER_ROOT_AUDIT=y
CONFIG_XNU_OWNER_ROOT_TRUST=y
CONFIG_XNU_NATIVE_RAM_BLOCK=y
CONFIG_XNU_OWNER_CACHE_MOUNT=y
CONFIG_XNU_OWNER_CACHE_STARTUP=y
CONFIG_XNU_OWNER_BOOT_MANIFEST=y
CONFIG_XNU_OWNER_DATA_MOUNT=y
CONFIG_XNU_OWNER_UNION_SYSTEMOS=y
CONFIG_XNU_OWNER_DATA_VOLUME_UUID="79157BD4-6A8C-45D6-A0EB-11FEA89BDE46"
CONFIG_XNU_NATIVE_LEGACY_DISPLAY=y
CONFIG_XNU_NATIVE_ADRENO=y
CONFIG_XNU_ARMCPU_NO_PLATFORM_SLEEP=y
"""


DEFCONFIG_16K_TXT = """\
# Xiaomi Pad 6 Max 14 (yudi) XNU 12377.121.6 macOS 27.3 (26C5035r) 16K-page hybrid defconfig
# CPU uses 16 KiB pages (eliminates 4K cs_native4k SHA-256 boot overhead), GPU/SMMU keep 4 KiB pages.
# Security red line: NO signature/AMFI relaxation; CONFIG_XNU_NATIVE_AES stays unset.
CONFIG_XNU_BUILD_ARCHIVES=y
CONFIG_XNU_ARM64_16K_PAGES=y
CONFIG_XNU_NATIVE_CS_HASH_CACHE=n
CONFIG_XNU_CRYPTO_BOOTSTRAP="source"
CONFIG_XNU_DT_PANIC_REGION=y
CONFIG_XNU_ARMVIRT_PLATFORM=n
CONFIG_XNU_EXTRA_LD_ARCHIVES="-Wl,-force_load,{tree}/build/sheng-source-storage/libShengSourceStorage.a -Wl,-force_load,{tree}/build/yudi-diag-stubs/libYudiDiagStubs.a"
CONFIG_XNU_KERNEL_CHAINED_FIXUPS=y
CONFIG_XNU_SOURCE_STORAGE_TABLES="userdata"
CONFIG_XNU_SOURCE_STORAGE=y
CONFIG_XNU_OWNER_ROOT_AUDIT=y
CONFIG_XNU_OWNER_ROOT_TRUST=y
CONFIG_XNU_NATIVE_RAM_BLOCK=y
CONFIG_XNU_OWNER_CACHE_MOUNT=y
CONFIG_XNU_OWNER_CACHE_STARTUP=y
CONFIG_XNU_OWNER_BOOT_MANIFEST=y
CONFIG_XNU_OWNER_DATA_MOUNT=y
CONFIG_XNU_OWNER_UNION_SYSTEMOS=y
CONFIG_XNU_OWNER_DATA_VOLUME_UUID="79157BD4-6A8C-45D6-A0EB-11FEA89BDE46"
CONFIG_XNU_NATIVE_LEGACY_DISPLAY=y
CONFIG_XNU_NATIVE_ADRENO=y
CONFIG_XNU_ARMCPU_NO_PLATFORM_SLEEP=y
"""


def apply_replacements(path: Path, repls: list[tuple[str, str]], label: str) -> bool:
    """Apply exact 1:1 replacements idempotently; returns True if modified."""
    txt = path.read_text(encoding="utf-8")
    changed = False
    for old, new in repls:
        if new in txt:
            continue
        if old not in txt:
            raise AssertionError(f"{label} ({path}) missing anchor: {old[:120]!r}")
        txt = txt.replace(old, new, 1)
        changed = True
    if changed:
        path.write_text(txt, encoding="utf-8")
    return changed


def patch_gpu_sources(yudi_dev: Path, unixnu_dir: Path | None = None) -> None:
    apply_replacements(yudi_dev / "package" / "GpuPowerBoard.h", GPU_POWER_BOARD_REPLS, "GpuPowerBoard.h")
    apply_replacements(yudi_dev / "package" / "GpuPowerProbe.cpp", GPU_POWER_PROBE_REPLS, "GpuPowerProbe.cpp")
    dcvs_h = yudi_dev / "package" / "GpuDcvsPolicy.h"
    if dcvs_h.is_file():
        apply_replacements(dcvs_h, GPU_DCVS_POLICY_REPLS, "GpuDcvsPolicy.h")
    therm_pol_h = yudi_dev / "package" / "ThermalPolicy.h"
    if therm_pol_h.is_file():
        apply_replacements(therm_pol_h, THERMAL_POLICY_REPLS, "ThermalPolicy.h")
    if unixnu_dir is not None:
        vm_cpp = unixnu_dir / "drivers" / "Adreno740" / "NativeAdrenoVm.cpp"
        if vm_cpp.is_file():
            apply_replacements(
                vm_cpp,
                [(
                    "static bool coherentMapping(unsigned writeback) {return writeback && native_adreno_io_coherent;}",
                    "static bool maintainAll();\nstatic bool coherentMapping(unsigned writeback) {return writeback && native_adreno_io_coherent && !maintainAll();}",
                )],
                "NativeAdrenoVm.cpp",
            )


def copy_tree_contents(src: Path, dst: Path) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    for item in src.iterdir():
        target = dst / item.name
        if item.is_dir():
            shutil.copytree(item, target, dirs_exist_ok=True)
        else:
            shutil.copy2(item, target)


def stage_device(
    ws_root: Path,
    yudi_lab: Path,
    sheng_dir: Path,
    unixnu_dir: Path,
    linux_ath11k: Path | None,
    build_ath11k: bool = True,
    github_env: Path | None = None,
    page_size: str = "4k",
) -> Path:
    yudi_dev = ws_root / "yudi-device"
    if yudi_dev.exists():
        shutil.rmtree(yudi_dev)
    for sub in (
        "configs",
        "scripts/policies/macos-27.3-26C5035r",
        "package",
        "patches/xnu-12377",
        "drivers",
        "firmware/novatek",
    ):
        (yudi_dev / sub).mkdir(parents=True, exist_ok=True)

    copy_tree_contents(sheng_dir / "package", yudi_dev / "package")
    copy_tree_contents(sheng_dir / "patches" / "xnu-12377", yudi_dev / "patches" / "xnu-12377")
    (yudi_dev / "patches" / "xnu-12377" / "sheng-wifi-association-event.patch").unlink(missing_ok=True)
    series = yudi_dev / "patches" / "xnu-12377" / "series"
    if series.is_file():
        lines = [ln for ln in series.read_text().splitlines() if "sheng-wifi-association-event.patch" not in ln]
        # Copy yudi's board-level XNU patches (e.g. sheng-launchd-removable-view.patch from UniXNU-sheng#296)
        yudi_xnu_patches = yudi_lab / "patches" / "xnu-12377"
        if yudi_xnu_patches.is_dir():
            for pf in sorted(yudi_xnu_patches.glob("*.patch")):
                shutil.copy2(pf, yudi_dev / "patches" / "xnu-12377" / pf.name)
                if pf.name not in lines:
                    lines.append(pf.name)
        series.write_text("\n".join(lines) + "\n")

    # Backport upstream UniXNU-sheng c04659c8: guard 4K-only stack.c ptoa(3) alignment padding
    # with #if !__ARM_16K_PG__ so 16K kernels keep native 16 KiB kernel_stack_size alignment.
    bringup_patch = yudi_dev / "patches" / "xnu-12377" / "zzzz-sheng-ipados27-bringup.patch"
    if bringup_patch.is_file():
        apply_replacements(
            bringup_patch,
            [(
                "@@ -173,8 +180,14 @@ stack_init(void)\n"
                " \t\t    (void *) kernel_stack_size, PAGE_SIZE);\n"
                " \t}\n"
                " \n"
                "-\tstack_addr_mask = roundup_pow2(kernel_stack_size) - 1;\n"
                "+\t/*\n"
                "+\t * Align the whole allocation (two guard pages below the stack, one above) rather than the stack size alone:\n"
                "+\t * with 4 KiB pages the stack then starts at least 8 KiB above an aligned address, so sp & stack_addr_mask\n"
                "+\t * never comes near zero inside a stack (see unixnu_kernel_stack_shift).\n"
                "+\t */\n"
                "+\tstack_addr_mask = roundup_pow2(kernel_stack_size + ptoa(3)) - 1;\n",
                "@@ -173,8 +180,18 @@ stack_init(void)\n"
                " \t\t    (void *) kernel_stack_size, PAGE_SIZE);\n"
                " \t}\n"
                " \n"
                "-\tstack_addr_mask = roundup_pow2(kernel_stack_size) - 1;\n"
                "+#if !__ARM_16K_PG__\n"
                "+\t/*\n"
                "+\t * Align the whole allocation (two guard pages below the stack, one above) rather than the stack size alone:\n"
                "+\t * with 4 KiB pages the stack then starts at least 8 KiB above an aligned address, so sp & stack_addr_mask\n"
                "+\t * never comes near zero inside a stack (see unixnu_kernel_stack_shift).\n"
                "+\t */\n"
                "+\tstack_addr_mask = roundup_pow2(kernel_stack_size + ptoa(3)) - 1;\n"
                "+#else\n"
                "+\tstack_addr_mask = roundup_pow2(kernel_stack_size) - 1;\n"
                "+#endif\n",
            )],
            "zzzz-sheng-ipados27-bringup.patch",
        )

    cam_sub = sheng_dir / "drivers" / "QcomCamera"
    if not (cam_sub / "include" / "QcomCamPipeline.h").is_file():
        cam_cache = ws_root / ".cache-qcom-camera"
        if not (cam_cache / "include" / "QcomCamPipeline.h").is_file():
            if cam_cache.exists():
                shutil.rmtree(cam_cache)
            subprocess.run(
                ["git", "clone", "https://github.com/UniXNU/QcomCamera.git", str(cam_cache)],
                check=True,
            )
            subprocess.run(
                ["git", "-C", str(cam_cache), "checkout", "--force", "e84684dd850a3c9e4bd5dd3c1ed680af861c92af"],
                check=True,
            )
        cam_sub = cam_cache

    for drv in ("ShengHidInput", "QcomDwc3", "QcaBluetooth"):
        src_drv = sheng_dir / "drivers" / drv
        if src_drv.is_dir():
            shutil.copytree(src_drv, yudi_dev / "drivers" / drv, dirs_exist_ok=True)
    if (cam_sub / "include" / "QcomCamPipeline.h").is_file():
        shutil.copytree(cam_sub, yudi_dev / "drivers" / "QcomCamera", dirs_exist_ok=True)

    pol_src = yudi_lab / "policies" / "macos-27.3-26C5035r"
    if pol_src.is_dir():
        copy_tree_contents(pol_src, yudi_dev / "scripts" / "policies" / "macos-27.3-26C5035r")

    for js in (
        "legacy-display-26C5035r.json",
        "software-aes-26C5035r.json",
        "net-ether-26C5035r.json",
        "hid-device-26C5035r.json",
        "usb-xdci-26C5035r.json",
        "usb-xhci-26C5035r.json",
    ):
        shutil.copy2(sheng_dir / "scripts" / js, yudi_dev / "scripts" / js)
    for cam_sc in ("usb-uvc-26C5035r.json", "build-qcom-camera.py", "build-sheng-uvc.py"):
        src_sc = (yudi_lab / "scripts" / cam_sc) if (yudi_lab / "scripts" / cam_sc).is_file() else (sheng_dir / "scripts" / cam_sc)
        dst_sc = yudi_dev / "scripts" / cam_sc
        shutil.copy2(src_sc, dst_sc)
        if cam_sc.endswith(".py"):
            dst_sc.chmod(dst_sc.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    pkg_src = yudi_lab / "package"
    for pat in ("Yudi*.c", "Yudi*.cpp", "Yudi*.h"):
        for f in pkg_src.glob(pat):
            shutil.copy2(f, yudi_dev / "package" / f.name)
    for extra in (
        "AksDiagExport.h",
        "FairPlayIdentity.cpp",
        "FairPlayIdentity.h",
        "BootWatchdogPolicy.c",
        "LaunchdJobLists.h",
        "ShengVirtualUvc.cpp",
        "ShengUvcProto.h",
    ):
        shutil.copy2(pkg_src / extra, yudi_dev / "package" / extra)

    shutil.copytree(yudi_lab / "drivers" / "YudiAth11k", yudi_dev / "drivers" / "YudiAth11k", dirs_exist_ok=True)

    for sc in ("build-yudi-legacy-display-27.py", "build-yudi-adreno730-kits.py", "build-yudi-ath11k.py"):
        dst = yudi_dev / "scripts" / sc
        shutil.copy2(yudi_lab / "scripts" / sc, dst)
        dst.chmod(dst.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    shutil.copytree(yudi_lab / "scripts" / "yudi_patches", yudi_dev / "scripts" / "yudi_patches", dirs_exist_ok=True)

    patch_gpu_sources(yudi_dev, unixnu_dir)

    # Upstream 16K page-alignment fixes (UniXNU-sheng main) for BootReset.c, AdspProbe.cpp,
    # and DisplayTimingProbe.cpp so ml_io_unmap and IODeviceMemory::withRange work on both 4K and 16K.
    for rel, repls in (
        ("package/BootReset.c", BOOT_RESET_16K_REPLS),
        ("package/AdspProbe.cpp", ADSP_PROBE_16K_REPLS),
        ("package/DisplayTimingProbe.cpp", DISPLAY_TIMING_16K_REPLS),
    ):
        p = yudi_dev / rel
        if p.is_file():
            apply_replacements(p, repls, rel)

    # Branding: report WCN6855 (SM8475 ath11k) instead of upstream sheng's WCN7850,
    # gate the 10-second 13-line wifi-net traffic dump behind log-wifi=1, and apply Wave 4 Wi-Fi
    # RX/TX throughput optimizations (64-mbuf bulk RX alloc, 128-pkt RX coalescing, 512/64 TX credits,
    # and QCA6490 hardware RX IPv4 TCP/UDP checksum offload).
    for rel, old_s, new_s in (
        ("package/WifiAwdlCore.h", 'static const char kHwVer[] SHENG_AWDL_DC = "WCN7850";', 'static const char kHwVer[] SHENG_AWDL_DC = "WCN6855";'),
        ("package/WifiNet.cpp", 'type == kDriverVersion ? "nativewifi 1" : "WCN7850";', 'type == kDriverVersion ? "nativewifi 1" : "WCN6855";'),
        ("package/WifiNet.cpp", 'check_input(); if (second % 10 == 0) log_traffic();', 'check_input(); if (diagnostics && second % 10 == 0) log_traffic();'),
        ("package/WifiNet.cpp", 'if (!mbuf_allocpacket_list(16, MBUF_DONTWAIT, 2048, &chunks, &gRxSpare)) gRxBulkAllocations++;', 'if (!mbuf_allocpacket_list(64, MBUF_DONTWAIT, 2048, &chunks, &gRxSpare)) gRxBulkAllocations++;'),
        ("package/WifiNet.cpp", 'constexpr unsigned kTxLimit = 256, kTxBatch = 32;\nstatic_assert(kTxLimit * 2000 <= 512 * 1024, "frame credits fit the byte limit");', 'constexpr unsigned kTxLimit = 512, kTxBatch = 64;\nstatic_assert(kTxLimit * 2000 <= 1024 * 1024, "frame credits fit the byte limit");'),
        (
            "package/WifiNet.cpp",
            'extern "C" unsigned sheng_receive_ethernet_batch(mbuf_t packets);',
            'extern "C" unsigned sheng_receive_ethernet_batch(mbuf_t packets);\n'
            'extern "C" int nw_wifi_take_rx_csum_valid(void) __attribute__((weak_import));',
        ),
        (
            "package/WifiNet.cpp",
            '  const uint8_t *frame = static_cast<const uint8_t *>(mbuf_data(m)); const size_t held = mbuf_len(m);\n  note_frame(frame, held, false);',
            '  const uint8_t *frame = static_cast<const uint8_t *>(mbuf_data(m)); const size_t held = mbuf_len(m);\n'
            '  note_frame(frame, held, false);\n'
            '  if (&nw_wifi_take_rx_csum_valid && nw_wifi_take_rx_csum_valid() && held >= 34u) {\n'
            '    const unsigned ethType = (static_cast<unsigned>(frame[12]) << 8) | frame[13];\n'
            '    if (ethType == 0x0800u) {\n'
            '      const uint8_t *ip = frame + 14;\n'
            '      const unsigned ihl = static_cast<unsigned>(ip[0] & 0x0fu) * 4u;\n'
            '      const unsigned frag = (static_cast<unsigned>(ip[6]) << 8) | ip[7];\n'
            '      if ((ip[0] >> 4) == 4u && ihl >= 20u && (frag & 0x3fffu) == 0u && (ip[9] == 6u || ip[9] == 17u) && length >= 14u + ihl + 8u) {\n'
            '        mbuf_set_csum_performed(m, MBUF_CSUM_DID_IP | MBUF_CSUM_IP_GOOD | MBUF_CSUM_DID_DATA | MBUF_CSUM_PSEUDO_HDR, 0xffffu);\n'
            '      }\n'
            '    }\n'
            '  }',
        ),
    ):
        p = yudi_dev / rel
        if p.is_file():
            apply_replacements(p, [(old_s, new_s)], rel)

    (yudi_dev / "package" / "BootDiagExport.c").write_text(BOOT_DIAG_EXPORT_C, encoding="utf-8")
    diag_py = yudi_dev / "scripts" / "build-yudi-diag-stubs.py"
    diag_py.write_text(DIAG_STUBS_PY, encoding="utf-8")
    diag_py.chmod(diag_py.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    (yudi_dev / "feeds.toml").write_text(FEEDS_TOML, encoding="utf-8")
    board_txt = BOARD_TOML
    if page_size == "16k":
        board_txt = board_txt.replace(
            'defconfig = "yudi_macos27_defconfig"',
            'defconfig = "yudi_macos27_16k_defconfig"',
            1,
        )
    (yudi_dev / "board.toml").write_text(board_txt, encoding="utf-8")
    (yudi_dev / "configs" / "yudi_macos27_defconfig").write_text(DEFCONFIG_TXT, encoding="utf-8")
    (yudi_dev / "configs" / "yudi_macos27_16k_defconfig").write_text(DEFCONFIG_16K_TXT, encoding="utf-8")

    if build_ath11k:
        assert linux_ath11k is not None, "--linux-ath11k required when building YudiAth11k"
        ath_out = ws_root / "build-ath11k"
        if ath_out.exists():
            shutil.rmtree(ath_out)
        subprocess.run(
            [
                sys.executable,
                str(yudi_lab / "scripts" / "build-yudi-ath11k.py"),
                "--linux", str(linux_ath11k),
                "--shared", str(sheng_dir / "drivers" / "Ath12kWifi"),
                "--output-dir", str(ath_out),
            ],
            check=True,
        )
        obj = ath_out / "YudiAth11k-linked.o"
        inc = sheng_dir / "drivers" / "Ath12kWifi" / "include"
        if github_env is not None:
            with github_env.open("a", encoding="utf-8") as fh:
                fh.write(f"YUDI_ATH11K_OBJ={obj}\n")
                fh.write(f"YUDI_ATH12K_INC={inc}\n")
        print(f"Built YudiAth11k: {obj}")

    print(f"Staged yudi-device cleanly at {yudi_dev}")
    return yudi_dev


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--ws-root", type=Path, default=Path.cwd())
    ap.add_argument("--yudi-lab", type=Path, default=None)
    ap.add_argument("--sheng", type=Path, default=None)
    ap.add_argument("--unixnu", type=Path, default=None)
    ap.add_argument("--linux-ath11k", type=Path, default=None)
    ap.add_argument("--skip-ath11k", action="store_true")
    ap.add_argument("--page-size", choices=("4k", "16k"), default="4k")
    args = ap.parse_args()

    ws = args.ws_root.resolve()
    gh_env_str = os.environ.get("GITHUB_ENV")
    stage_device(
        ws_root=ws,
        yudi_lab=(args.yudi_lab or ws / "yudi-port-lab").resolve(),
        sheng_dir=(args.sheng or ws / "UniXNU-sheng").resolve(),
        unixnu_dir=(args.unixnu or ws / "UniXNU").resolve(),
        linux_ath11k=(args.linux_ath11k or ws / "linux-ath11k").resolve() if not args.skip_ath11k else None,
        build_ath11k=not args.skip_ath11k,
        github_env=Path(gh_env_str) if gh_env_str else None,
        page_size=args.page_size,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
