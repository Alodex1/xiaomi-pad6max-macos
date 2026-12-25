#!/usr/bin/env python3
"""Apply yudi Adreno 730v3 (0x07030002, 2 MiB GMEM, 4 CCUs) patches to UniXNU/NativeMetal & Mesa ir3."""
import json
import shutil
import sys
from pathlib import Path


def patch_replace(path: Path, old: str, new: str, label: str) -> None:
    text = path.read_text()
    if new in text:
        print(f"SKIP (already applied): {label}")
        return
    if old not in text:
        raise SystemExit(f"ANCHOR MISSING for {label} in {path}")
    path.write_text(text.replace(old, new, 1))
    print(f"PATCHED: {label}")


def main() -> None:
    root = Path.cwd()
    nm = root / "UniXNU/drivers/NativeMetal"
    if not nm.is_dir():
        nm = Path(sys.argv[1]) if len(sys.argv) > 1 else nm
    if not nm.is_dir():
        raise SystemExit(f"NativeMetal directory not found: {nm}")

    # 1. Schema Rust: add ADRENO730_CHIP_ID (0x07030002) and allow it in is_supported_adreno_chip()
    patch_replace(
        nm / "schema/rust/src/resource.rs",
        "pub const ADRENO740_CHIP_ID: u32 = 0x4305_0A01;\n"
        "pub const ADRENO750_CHIP_ID: u32 = 0x4305_1401;\n\n"
        "#[inline]\n"
        "pub const fn is_supported_adreno_chip(chip_id: u32) -> bool {\n"
        "    chip_id == ADRENO740_CHIP_ID || chip_id == ADRENO750_CHIP_ID\n"
        "}",
        "pub const ADRENO730_CHIP_ID: u32 = 0x0703_0002;\n"
        "pub const ADRENO740_CHIP_ID: u32 = 0x4305_0A01;\n"
        "pub const ADRENO750_CHIP_ID: u32 = 0x4305_1401;\n\n"
        "#[inline]\n"
        "pub const fn is_supported_adreno_chip(chip_id: u32) -> bool {\n"
        "    chip_id == ADRENO730_CHIP_ID || chip_id == ADRENO740_CHIP_ID || chip_id == ADRENO750_CHIP_ID\n"
        "}",
        "schema/rust/src/resource.rs ADRENO730_CHIP_ID",
    )

    # 2. Schema C header: add NM_ADRENO730_CHIP_ID
    patch_replace(
        nm / "schema/include/native_metal/resource_contract.h",
        "#define NM_ADRENO740_CHIP_ID              UINT32_C(0x43050a01)",
        "#define NM_ADRENO730_CHIP_ID              UINT32_C(0x07030002)\n"
        "#define NM_ADRENO740_CHIP_ID              UINT32_C(0x43050a01)",
        "schema/include/native_metal/resource_contract.h NM_ADRENO730_CHIP_ID",
    )

    # 3. air-to-nir C ABI header & compiler create: allow NM_AIR_CHIP_ADRENO_730
    patch_replace(
        nm / "cpp/air-to-nir/include/air_to_nir/air_to_nir_cabi.h",
        "#define NM_AIR_CHIP_ADRENO_740      UINT32_C(0x43050a01)",
        "#define NM_AIR_CHIP_ADRENO_730      UINT32_C(0x07030002)\n"
        "#define NM_AIR_CHIP_ADRENO_740      UINT32_C(0x43050a01)",
        "air_to_nir_cabi.h NM_AIR_CHIP_ADRENO_730",
    )
    patch_replace(
        nm / "cpp/air-to-nir/src/air_to_nir_cabi.cpp",
        "if (chip_id != NM_AIR_CHIP_ADRENO_740 && chip_id != NM_AIR_CHIP_ADRENO_750) {",
        "if (chip_id != NM_AIR_CHIP_ADRENO_730 && chip_id != NM_AIR_CHIP_ADRENO_740 && chip_id != NM_AIR_CHIP_ADRENO_750) {",
        "air_to_nir_cabi.cpp allow A730",
    )
    patch_replace(
        nm / "cpp/air-to-nir/src/air_to_nir_cabi.cpp",
        "    } else if (chip_id == NM_AIR_CHIP_ADRENO_740 &&\n"
        "               (!a740_early_preamble_enabled() || early_preamble_disabled())) {",
        "    } else if ((chip_id == NM_AIR_CHIP_ADRENO_740 || chip_id == NM_AIR_CHIP_ADRENO_730) &&\n"
        "               (!a740_early_preamble_enabled() || early_preamble_disabled())) {",
        "air_to_nir_cabi.cpp A730 early_preamble guard",
    )
    patch_replace(
        nm / "cpp/air-to-nir/src/air_to_nir_cabi.cpp",
        "        (chip_id == NM_AIR_CHIP_ADRENO_750 ||\n"
        "         (chip_id == NM_AIR_CHIP_ADRENO_740 && a740_preamble_consts_enabled()))) {",
        "        (chip_id == NM_AIR_CHIP_ADRENO_750 ||\n"
        "         ((chip_id == NM_AIR_CHIP_ADRENO_740 || chip_id == NM_AIR_CHIP_ADRENO_730) && a740_preamble_consts_enabled()))) {",
        "air_to_nir_cabi.cpp A730 preamble_consts parity",
    )

    # 3b. Rust metal-plan layout.rs: exact A730 2 MiB GMEM usable budget (0x1F8000 = 2 MiB - 4*8 KiB CCU)
    patch_replace(
        nm / "rust/metal-plan/src/layout.rs",
        "    ADRENO740_CHIP_ID, ADRENO740_LINEAR_ALIGN_BGRA8, ADRENO740_LINEAR_ALIGN_RGBA16F,\n"
        "    ADRENO750_CHIP_ID, GOP_SCANOUT_HEIGHT, GOP_SCANOUT_STRIDE_BYTES, GOP_SCANOUT_WIDTH,",
        "    ADRENO730_CHIP_ID, ADRENO740_CHIP_ID, ADRENO740_LINEAR_ALIGN_BGRA8, ADRENO740_LINEAR_ALIGN_RGBA16F,\n"
        "    ADRENO750_CHIP_ID, GOP_SCANOUT_HEIGHT, GOP_SCANOUT_STRIDE_BYTES, GOP_SCANOUT_WIDTH,",
        "rust/metal-plan/src/layout.rs import ADRENO730_CHIP_ID",
    )
    patch_replace(
        nm / "rust/metal-plan/src/layout.rs",
        "pub const ADRENO740_GMEM_USABLE_BYTES: u32 = 0x002F_4000; // 3 MiB - 48 KiB color CCU @ 0x2F4000\n"
        "pub const ADRENO750_GMEM_USABLE_BYTES: u32 = 0x002A_C000; // 3 MiB - 6*48 KiB VPC attr buf - 48 KiB color CCU\n\n"
        "#[inline]\n"
        "pub const fn gmem_usable_bytes_for_chip(chip_id: u32) -> u32 {\n"
        "    if chip_id == ADRENO750_CHIP_ID {\n"
        "        ADRENO750_GMEM_USABLE_BYTES\n"
        "    } else {\n"
        "        ADRENO740_GMEM_USABLE_BYTES\n"
        "    }\n"
        "}",
        "pub const ADRENO730_GMEM_USABLE_BYTES: u32 = 0x001F_8000; // 2 MiB - 4*8 KiB color CCU @ 0x1F8000\n"
        "pub const ADRENO740_GMEM_USABLE_BYTES: u32 = 0x002F_4000; // 3 MiB - 48 KiB color CCU @ 0x2F4000\n"
        "pub const ADRENO750_GMEM_USABLE_BYTES: u32 = 0x002A_C000; // 3 MiB - 6*48 KiB VPC attr buf - 48 KiB color CCU\n\n"
        "#[inline]\n"
        "pub const fn gmem_usable_bytes_for_chip(chip_id: u32) -> u32 {\n"
        "    match chip_id {\n"
        "        ADRENO730_CHIP_ID => ADRENO730_GMEM_USABLE_BYTES,\n"
        "        ADRENO750_CHIP_ID => ADRENO750_GMEM_USABLE_BYTES,\n"
        "        _ => ADRENO740_GMEM_USABLE_BYTES,\n"
        "    }\n"
        "}",
        "rust/metal-plan/src/layout.rs A730 2 MiB GMEM usable bytes",
    )

    # 4. compiler-shim: allow NM_ADRENO730_CHIP_ID
    patch_replace(
        nm / "cpp/compiler-shim/src/compiler_shim.cpp",
        "if (chip_id != NM_ADRENO740_CHIP_ID) {",
        "if (chip_id != NM_ADRENO730_CHIP_ID && chip_id != NM_ADRENO740_CHIP_ID) {",
        "compiler_shim.cpp allow A730",
    )

    # 5. pm4-a740 GMEM & CCU constants for Adreno 730 (2 MiB GMEM, 4 CCUs, tile_align_w=64, CCU @ 0x1F8000)
    patch_replace(
        nm / "cpp/pm4-a740/include/pm4_a740/gmem_a740.h",
        "#define NM_A740_GMEM_TOTAL_BYTES        UINT32_C(0x00300000) /* 3 MiB */\n"
        "#define NM_A740_GMEM_COLOR_CCU_OFFSET   UINT32_C(0x002F4000) /* 3 MiB - 6 * 8 KiB */\n"
        "#define NM_A740_GMEM_USABLE_BYTES       UINT32_C(0x002F4000)",
        "#define NM_A730_GMEM_TOTAL_BYTES        UINT32_C(0x00200000) /* 2 MiB */\n"
        "#define NM_A730_GMEM_COLOR_CCU_OFFSET   UINT32_C(0x001F8000) /* 2 MiB - 4 * 8 KiB */\n"
        "#define NM_A730_GMEM_USABLE_BYTES       UINT32_C(0x001F8000)\n"
        "#define NM_A730_SYSMEM_COLOR_CCU_OFFSET UINT32_C(0x00100000) /* 4 CCUs * 256 KiB depth */\n"
        "#define NM_A730_TILE_ALIGN_W            UINT32_C(64)\n"
        "#define NM_A730_TILE_MAX_W              UINT32_C(1024) /* Mesa FD725/A730v3 hardware bin limit */\n"
        "#define NM_A730_TILE_MAX_H              UINT32_C(1024)\n"
        "#define NM_A740_GMEM_TOTAL_BYTES        UINT32_C(0x00300000) /* 3 MiB */\n"
        "#define NM_A740_GMEM_COLOR_CCU_OFFSET   UINT32_C(0x002F4000) /* 3 MiB - 6 * 8 KiB */\n"
        "#define NM_A740_GMEM_USABLE_BYTES       UINT32_C(0x002F4000)",
        "gmem_a740.h A730 2 MiB GMEM & 1024x1024 tile_max constants",
    )
    patch_replace(
        nm / "cpp/pm4-a740/include/pm4_a740/ib_writer.hpp",
        "[[nodiscard]] bool is_a750() const { return limits_.chip_id == NM_ADRENO750_CHIP_ID; }",
        "[[nodiscard]] bool is_a730() const { return limits_.chip_id == NM_ADRENO730_CHIP_ID; }\n"
        "    [[nodiscard]] bool is_a750() const { return limits_.chip_id == NM_ADRENO750_CHIP_ID; }",
        "ib_writer.hpp is_a730()",
    )
    patch_replace(
        nm / "cpp/pm4-a740/src/gmem_a740.cpp",
        "    uint32_t tile_align_w = NM_A740_TILE_ALIGN_W;\n"
        "    uint32_t block_align_shift = 3u;\n"
        "    if (min_cpp == 1u && (tile_align_w % 64u) != 0u) {\n"
        "        tile_align_w *= 2u;\n"
        "        block_align_shift -= 1u;\n"
        "    }\n"
        "    const uint32_t tile_align_h = NM_A740_TILE_ALIGN_H;\n"
        "    const uint32_t gmem_align = (1u << block_align_shift) * tile_align_w * tile_align_h;\n"
        "    const uint32_t usable_gmem_bytes =\n"
        "        (chip_id == NM_ADRENO750_CHIP_ID) ? NM_A750_GMEM_USABLE_BYTES : NM_A740_GMEM_USABLE_BYTES;",
        "    uint32_t tile_align_w = (chip_id == NM_ADRENO730_CHIP_ID) ? NM_A730_TILE_ALIGN_W : NM_A740_TILE_ALIGN_W;\n"
        "    uint32_t block_align_shift = 3u;\n"
        "    if (min_cpp == 1u && (tile_align_w % 64u) != 0u) {\n"
        "        tile_align_w *= 2u;\n"
        "        block_align_shift -= 1u;\n"
        "    }\n"
        "    const uint32_t tile_align_h = NM_A740_TILE_ALIGN_H;\n"
        "    const uint32_t gmem_align = (1u << block_align_shift) * tile_align_w * tile_align_h;\n"
        "    const uint32_t usable_gmem_bytes =\n"
        "        (chip_id == NM_ADRENO750_CHIP_ID) ? NM_A750_GMEM_USABLE_BYTES :\n"
        "        (chip_id == NM_ADRENO730_CHIP_ID) ? NM_A730_GMEM_USABLE_BYTES : NM_A740_GMEM_USABLE_BYTES;",
        "gmem_a740.cpp A730 tile_align_w & usable_gmem_bytes",
    )
    patch_replace(
        nm / "cpp/pm4-a740/src/gmem_a740.cpp",
        "    const uint32_t max_w =\n"
        "        (std::min(NM_A740_TILE_MAX_W, align_up_u32(rp->render_width, tile_align_w)) / tile_align_w) *\n"
        "        tile_align_w;\n"
        "    const uint32_t max_h =\n"
        "        (std::min(NM_A740_TILE_MAX_H, align_up_u32(rp->render_height, tile_align_h)) / tile_align_h) *\n"
        "        tile_align_h;",
        "    const uint32_t tile_max_w = (chip_id == NM_ADRENO730_CHIP_ID) ? NM_A730_TILE_MAX_W : NM_A740_TILE_MAX_W;\n"
        "    const uint32_t tile_max_h = (chip_id == NM_ADRENO730_CHIP_ID) ? NM_A730_TILE_MAX_H : NM_A740_TILE_MAX_H;\n"
        "    const uint32_t max_w =\n"
        "        (std::min(tile_max_w, align_up_u32(rp->render_width, tile_align_w)) / tile_align_w) *\n"
        "        tile_align_w;\n"
        "    const uint32_t max_h =\n"
        "        (std::min(tile_max_h, align_up_u32(rp->render_height, tile_align_h)) / tile_align_h) *\n"
        "        tile_align_h;",
        "gmem_a740.cpp A730 tile_max_w/tile_max_h = 1024x1024",
    )
    patch_replace(
        nm / "cpp/pm4-a740/src/gmem_a740.cpp",
        "        const uint32_t gmem_ccu_offset =\n"
        "            writer.is_a750() ? NM_A750_GMEM_COLOR_CCU_OFFSET : NM_A740_GMEM_COLOR_CCU_OFFSET;",
        "        const uint32_t gmem_ccu_offset =\n"
        "            writer.is_a750() ? NM_A750_GMEM_COLOR_CCU_OFFSET :\n"
        "            writer.is_a730() ? NM_A730_GMEM_COLOR_CCU_OFFSET : NM_A740_GMEM_COLOR_CCU_OFFSET;",
        "gmem_a740.cpp A730 CCU offset 0x1F8000",
    )
    patch_replace(
        nm / "cpp/pm4-a740/src/gmem_a740.cpp",
        "    const auto ccu_sys = RB_CCU_CACHE_CNTL(\n"
        "        A7XX,\n"
        "        .depth_offset_hi = 0,\n"
        "        .color_offset_hi = 0,\n"
        "        .depth_cache_size = CCU_CACHE_SIZE_FULL,\n"
        "        .depth_offset = 0,\n"
        "        .color_cache_size = CCU_CACHE_SIZE_FULL,\n"
        "        .color_offset = 0x180000u,\n"
        "    );",
        "    const auto ccu_sys = RB_CCU_CACHE_CNTL(\n"
        "        A7XX,\n"
        "        .depth_offset_hi = 0,\n"
        "        .color_offset_hi = 0,\n"
        "        .depth_cache_size = CCU_CACHE_SIZE_FULL,\n"
        "        .depth_offset = 0,\n"
        "        .color_cache_size = CCU_CACHE_SIZE_FULL,\n"
        "        .color_offset = writer.is_a730() ? NM_A730_SYSMEM_COLOR_CCU_OFFSET : 0x180000u,\n"
        "    );",
        "gmem_a740.cpp A730 sysmem CCU color_offset 0x100000",
    )
    patch_replace(
        nm / "cpp/pm4-a740/src/sysmem_3d.cpp",
        "    const auto ccu_cache = RB_CCU_CACHE_CNTL(\n"
        "        A7XX,\n"
        "        .depth_offset_hi = 0,\n"
        "        .color_offset_hi = 0,\n"
        "        .depth_cache_size = CCU_CACHE_SIZE_FULL,\n"
        "        .depth_offset = 0,\n"
        "        .color_cache_size = CCU_CACHE_SIZE_FULL,\n"
        "        .color_offset = 0x180000u,\n"
        "    );",
        "    const auto ccu_cache = RB_CCU_CACHE_CNTL(\n"
        "        A7XX,\n"
        "        .depth_offset_hi = 0,\n"
        "        .color_offset_hi = 0,\n"
        "        .depth_cache_size = CCU_CACHE_SIZE_FULL,\n"
        "        .depth_offset = 0,\n"
        "        .color_cache_size = CCU_CACHE_SIZE_FULL,\n"
        "        .color_offset = writer.is_a730() ? NM_A730_SYSMEM_COLOR_CCU_OFFSET : 0x180000u,\n"
        "    );",
        "sysmem_3d.cpp A730 sysmem CCU color_offset 0x100000",
    )

    # 5b. ib_writer.cpp: A730 UCHE_CACHE_WAYS=0 + full A2D sysmem clear-sync blit/UCHE/depth cache coherency
    #     (fixes RenderBox STENCIL8 stencil-then-cover Lock Screen 16:12 Big Clock triangle artifacts!)
    ib_writer_path = nm / "cpp/pm4-a740/src/ib_writer.cpp"
    patch_replace(
        ib_writer_path,
        "    NmEmitStatus st = emit_ev(CCU_CLEAN_COLOR);\n"
        "    if (st != NM_EMIT_OK) return st;\n"
        "    if (ds_cleared) {\n"
        "        st = emit_ev(CCU_CLEAN_DEPTH);\n"
        "        if (st != NM_EMIT_OK) return st;\n"
        "    }\n"
        "    static const bool sSplitAllBarriersClr = []() {\n"
        "        const char *e = getenv(\"NATIVE_METAL_SPLIT_ALL_BARRIERS\");\n"
        "        return e && e[0] != '\\0' && e[0] != '0';\n"
        "    }();\n"
        "    const bool split_clr_sync = sSplitAllBarriersClr || is_a750();\n"
        "    if (split_clr_sync) {\n"
        "        st = emit_pkt7(CP_WAIT_MEM_WRITES, nullptr, 0);\n"
        "        if (st != NM_EMIT_OK) return st;\n"
        "        st = emit_pkt7(CP_WAIT_FOR_IDLE, nullptr, 0);\n"
        "        if (st != NM_EMIT_OK) return st;\n"
        "    }\n"
        "    if (ds_cleared) {\n"
        "        st = emit_ev(CCU_INVALIDATE_DEPTH);\n"
        "        if (st != NM_EMIT_OK) return st;\n"
        "    }\n"
        "    if (color_cleared) {\n"
        "        st = emit_ev(CCU_INVALIDATE_COLOR);\n"
        "        if (st != NM_EMIT_OK) return st;\n"
        "    }\n"
        "    st = emit_pkt7(CP_WAIT_FOR_IDLE, nullptr, 0);\n"
        "    if (st != NM_EMIT_OK) return st;\n"
        "    dirty_domains_ &= ~(NM_DIRTY_CCU_COLOR | NM_DIRTY_BLIT_CACHE);\n"
        "    ccu_color_multi_mrt_or_layered_ = false;\n"
        "    if (ds_cleared) {\n"
        "        dirty_domains_ &= ~NM_DIRTY_CCU_DEPTH;\n"
        "        barrier_depth_ccu_invalidated_ = true;\n"
        "    }\n"
        "    if (color_cleared) {\n"
        "        barrier_color_ccu_invalidated_ = true;\n"
        "    }\n"
        "    if (barrier_color_ccu_invalidated_ && barrier_depth_ccu_invalidated_) {\n"
        "        barrier_ccu_invalidated_ = true;\n"
        "    }\n"
        "    // Keep barrier_uche_invalidated_ = false so a subsequent TPL1 read of a clear-only pass\n"
        "    // still invalidates stale UCHE lines on the next read barrier.\n"
        "    barrier_uche_invalidated_ = false;\n"
        "    barrier_wfi_done_ = true;",
        "    const bool clean_blit = (dirty_domains_ & NM_DIRTY_BLIT_CACHE) != 0u;\n"
        "    const bool a730_inv_uche = is_a730();\n"
        "    const bool clean_depth = ds_cleared || (a730_inv_uche && (dirty_domains_ & NM_DIRTY_CCU_DEPTH) != 0u);\n"
        "    const bool dirty_color = (dirty_domains_ & NM_DIRTY_CCU_COLOR) != 0u;\n"
        "    const bool cp_mem_dirty = (dirty_domains_ & NM_DIRTY_CP_MEM_WRITE) != 0u;\n"
        "    const bool clean_uche = a730_inv_uche && has_dirty_uche();\n"
        "    const bool inv_depth = clean_depth;\n"
        "    const bool inv_color = color_cleared || (a730_inv_uche && dirty_color);\n"
        "    NmEmitStatus st = emit_ev(CCU_CLEAN_COLOR);\n"
        "    if (st != NM_EMIT_OK) return st;\n"
        "    if (clean_depth) {\n"
        "        st = emit_ev(CCU_CLEAN_DEPTH);\n"
        "        if (st != NM_EMIT_OK) return st;\n"
        "    }\n"
        "    if (clean_blit) {\n"
        "        st = emit_ev(CCU_RESOLVE_CLEAN);\n"
        "        if (st != NM_EMIT_OK) return st;\n"
        "    }\n"
        "    if (clean_uche) {\n"
        "        st = emit_ev(cp_mem_dirty ? CACHE_FLUSH7 : CACHE_CLEAN);\n"
        "        if (st != NM_EMIT_OK) return st;\n"
        "    }\n"
        "    static const bool sSplitAllBarriersClr = []() {\n"
        "        const char *e = getenv(\"NATIVE_METAL_SPLIT_ALL_BARRIERS\");\n"
        "        return e && e[0] != '\\0' && e[0] != '0';\n"
        "    }();\n"
        "    const bool split_clr_sync = sSplitAllBarriersClr || is_a750() || clean_uche;\n"
        "    if (split_clr_sync) {\n"
        "        st = emit_pkt7(CP_WAIT_MEM_WRITES, nullptr, 0);\n"
        "        if (st != NM_EMIT_OK) return st;\n"
        "        st = emit_pkt7(CP_WAIT_FOR_IDLE, nullptr, 0);\n"
        "        if (st != NM_EMIT_OK) return st;\n"
        "    }\n"
        "    if (inv_depth) {\n"
        "        st = emit_ev(CCU_INVALIDATE_DEPTH);\n"
        "        if (st != NM_EMIT_OK) return st;\n"
        "    }\n"
        "    if (inv_color) {\n"
        "        st = emit_ev(CCU_INVALIDATE_COLOR);\n"
        "        if (st != NM_EMIT_OK) return st;\n"
        "    }\n"
        "    if (a730_inv_uche) {\n"
        "        st = emit_ev(CACHE_INVALIDATE7);\n"
        "        if (st != NM_EMIT_OK) return st;\n"
        "    }\n"
        "    if (!split_clr_sync) {\n"
        "        st = emit_pkt7(CP_WAIT_MEM_WRITES, nullptr, 0);\n"
        "        if (st != NM_EMIT_OK) return st;\n"
        "    }\n"
        "    st = emit_pkt7(CP_WAIT_FOR_IDLE, nullptr, 0);\n"
        "    if (st != NM_EMIT_OK) return st;\n"
        "    if (a730_inv_uche && cp_mem_dirty) {\n"
        "        st = emit_pkt7(CP_WAIT_FOR_ME, nullptr, 0);\n"
        "        if (st != NM_EMIT_OK) return st;\n"
        "    }\n"
        "    dirty_domains_ &= ~(NM_DIRTY_CCU_COLOR | NM_DIRTY_BLIT_CACHE);\n"
        "    ccu_color_multi_mrt_or_layered_ = false;\n"
        "    barrier_color_ccu_flushed_ = true;\n"
        "    if (clean_uche) {\n"
        "        dirty_domains_ &= ~(NM_DIRTY_UCHE_WRITE | NM_DIRTY_IMAGE_WRITE);\n"
        "        barrier_uche_flushed_ = true;\n"
        "    }\n"
        "    if (a730_inv_uche) {\n"
        "        dirty_domains_ &= ~NM_DIRTY_CP_MEM_WRITE;\n"
        "    }\n"
        "    if (clean_depth) {\n"
        "        dirty_domains_ &= ~NM_DIRTY_CCU_DEPTH;\n"
        "    }\n"
        "    if ((dirty_domains_ & (NM_DIRTY_CCU_COLOR | NM_DIRTY_CCU_DEPTH | NM_DIRTY_BLIT_CACHE)) == 0u) {\n"
        "        barrier_ccu_flushed_ = true;\n"
        "    }\n"
        "    if (inv_depth) {\n"
        "        barrier_depth_ccu_invalidated_ = true;\n"
        "    }\n"
        "    if (inv_color) {\n"
        "        barrier_color_ccu_invalidated_ = true;\n"
        "    }\n"
        "    if (barrier_color_ccu_invalidated_ && barrier_depth_ccu_invalidated_) {\n"
        "        barrier_ccu_invalidated_ = true;\n"
        "    }\n"
        "    barrier_uche_invalidated_ = a730_inv_uche;\n"
        "    if (a730_inv_uche) {\n"
        "        barrier_cche_invalidated_ = true;\n"
        "    }\n"
        "    barrier_wfi_done_ = true;",
        "ib_writer.cpp A730 emit_a740_sysmem_clear_sync blit/UCHE/stencil coherency",
    )
    patch_replace(
        ib_writer_path,
        "        UCHE_CACHE_WAYS(A7XX, .dword = a750 ? sA750UcheWays : 0x00040004u),",
        "        UCHE_CACHE_WAYS(A7XX, .dword = a750 ? sA750UcheWays : (is_a730() ? 0x00000000u : 0x00040004u)),",
        "ib_writer.cpp FD730 UCHE_CACHE_WAYS=0",
    )

    # 5c. emitter.cpp: enable UBWC-UCHE coherent barriers & 2 MiB GMEM-friendly 120 Hz policy on A730
    #     (exclude a740_high_tile_color_early/demote & fb_persistent_1x_ok, keep 2880x1800 linear FB-fetch
    #      Liquid Glass passes in on-chip 2 MiB GMEM SRAM, and reset primitive_restart across tiles!)
    emitter_path = nm / "cpp/pm4-a740/src/emitter.cpp"
    for old_e, new_e, lbl in [
        (
            "    const bool a740_ubwc_uche_ok =\n"
            "        (limits.chip_id == NM_ADRENO740_CHIP_ID) && !sDisableUbwcUcheCoherent;",
            "    const bool a740_ubwc_uche_ok =\n"
            "        (limits.chip_id == NM_ADRENO740_CHIP_ID || limits.chip_id == NM_ADRENO730_CHIP_ID) && !sDisableUbwcUcheCoherent;",
            "emitter.cpp a740_ubwc_uche_ok A730 parity",
        ),
        (
            "                        const bool a740_prefer_sysmem_1x =\n"
            "                            (limits.chip_id == NM_ADRENO740_CHIP_ID) &&",
            "                        const bool a740_prefer_sysmem_1x =\n"
            "                            (limits.chip_id == NM_ADRENO740_CHIP_ID || limits.chip_id == NM_ADRENO730_CHIP_ID) &&",
            "emitter.cpp a740_prefer_sysmem_1x A730 parity",
        ),
        (
            "                                const bool a740_gmem_clear_ubwc =\n"
            "                                    (limits.chip_id == NM_ADRENO740_CHIP_ID) &&",
            "                                const bool a740_gmem_clear_ubwc =\n"
            "                                    (limits.chip_id == NM_ADRENO740_CHIP_ID || limits.chip_id == NM_ADRENO730_CHIP_ID) &&",
            "emitter.cpp a740_gmem_clear_ubwc A730 parity",
        ),
        (
            "                                const bool a740_zero_draw_linear_multi_tile =\n"
            "                                    limits.chip_id == NM_ADRENO740_CHIP_ID && !sDisableZeroDrawSysmem &&",
            "                                const bool a740_zero_draw_linear_multi_tile =\n"
            "                                    (limits.chip_id == NM_ADRENO740_CHIP_ID || limits.chip_id == NM_ADRENO730_CHIP_ID) && !sDisableZeroDrawSysmem &&",
            "emitter.cpp a740_zero_draw_linear_multi_tile A730 parity",
        ),
        (
            "                                const bool a740_3d_sysmem_1x =\n"
            "                                    (limits.chip_id == NM_ADRENO740_CHIP_ID) &&",
            "                                const bool a740_3d_sysmem_1x =\n"
            "                                    (limits.chip_id == NM_ADRENO740_CHIP_ID || limits.chip_id == NM_ADRENO730_CHIP_ID) &&",
            "emitter.cpp a740_3d_sysmem_1x A730 parity",
        ),
        (
            "                        if (limits.chip_id == NM_ADRENO740_CHIP_ID &&\n"
            "                            a740_gmem_clear_ubwc_enabled() &&",
            "                        if ((limits.chip_id == NM_ADRENO740_CHIP_ID || limits.chip_id == NM_ADRENO730_CHIP_ID) &&\n"
            "                            a740_gmem_clear_ubwc_enabled() &&",
            "emitter.cpp post_a740_gmem_clear_ubwc A730 parity",
        ),
        (
            "                        const bool a740_linear_mrt_ls_demote =\n"
            "                            limits.chip_id == NM_ADRENO740_CHIP_ID &&",
            "                        const bool a740_linear_mrt_ls_demote =\n"
            "                            (limits.chip_id == NM_ADRENO740_CHIP_ID || limits.chip_id == NM_ADRENO730_CHIP_ID) &&",
            "emitter.cpp a740_linear_mrt_ls_demote A730 parity",
        ),
        (
            "                                        case NM_CMD_DRAW_PRIMITIVES:\n"
            "                                        case NM_CMD_DRAW_INDEXED_PRIMITIVES:\n"
            "                                        case NM_CMD_DRAW_PRIMITIVES_INDIRECT:\n"
            "                                        case NM_CMD_DRAW_INDEXED_PRIMITIVES_INDIRECT:\n"
            "                                            seen_first_draw = true;\n"
            "                                            break;",
            "                                        case NM_CMD_DRAW_INDEXED_PRIMITIVES:\n"
            "                                        case NM_CMD_DRAW_INDEXED_PRIMITIVES_INDIRECT:\n"
            "                                            mask |= NM_DYN_RESET_PRIM_RESTART;\n"
            "                                            seen_first_draw = true;\n"
            "                                            break;\n"
            "                                        case NM_CMD_DRAW_PRIMITIVES:\n"
            "                                        case NM_CMD_DRAW_PRIMITIVES_INDIRECT:\n"
            "                                            seen_first_draw = true;\n"
            "                                            break;",
            "emitter.cpp compute_tile_reset_mask NM_DYN_RESET_PRIM_RESTART",
        ),
        (
            "                            if (!pre_vsc_fb_guard_disabled() &&\n"
            "                                !a750_linear_heavy_fb_keep_gmem &&\n"
            "                                !a750_vsc_fb_keep_gmem &&",
            "                            const bool a730_linear_fb_keep_gmem =\n"
            "                                (limits.chip_id == NM_ADRENO730_CHIP_ID) &&\n"
            "                                ((rp.sample_count ? rp.sample_count : 1u) == 1u) &&\n"
            "                                !rp.has_depth_stencil &&\n"
            "                                (rp.color_count == 1u) &&\n"
            "                                (rp.colors[0].layout == NM_LAYOUT_LINEAR) &&\n"
            "                                (fb_rp_pixels >= 1500000ULL) &&\n"
            "                                (gmem_active_tiles <= 12u) &&\n"
            "                                (pass_draw_count <= 48u);\n"
            "                            if (!pre_vsc_fb_guard_disabled() &&\n"
            "                                !a730_linear_fb_keep_gmem &&\n"
            "                                !a750_linear_heavy_fb_keep_gmem &&\n"
            "                                !a750_vsc_fb_keep_gmem &&",
            "emitter.cpp keep A730 2880x1800 linear Liquid Glass FB-fetch passes in 2 MiB GMEM",
        ),
    ]:
        patch_replace(emitter_path, old_e, new_e, lbl)

    # 5d. NativeAdrenoMetalV2.mm: report accurate Qualcomm Adreno 730 device & product name + enable TILE6_3 mipmaps
    objc_mm = nm / "objc/NativeAdrenoMetalV2/NativeAdrenoMetalV2.mm"
    patch_replace(
        objc_mm,
        "    return (sEnv >= 0) ? (sEnv != 0 ? YES : NO) : ((chipId == NM_ADRENO750_CHIP_ID) ? YES : NO);\n}",
        "    return (sEnv >= 0) ? (sEnv != 0 ? YES : NO)\n"
        "                       : ((chipId == NM_ADRENO750_CHIP_ID || chipId == NM_ADRENO730_CHIP_ID) ? YES : NO);\n}",
        "NativeAdrenoMetalV2.mm enable TILE6_3 macrotiled mipmaps on A730",
    )
    patch_replace(
        objc_mm,
        "- (NSString *)name {\n"
        "    NMV2DeviceState *st = nm_v2_state(self);\n"
        "    return (st && st->_devInfo.chip_id == NM_ADRENO750_CHIP_ID)\n"
        "        ? @\"Qualcomm Adreno 750 (NativeMetal V2)\"\n"
        "        : @\"Qualcomm Adreno 740 (NativeMetal V2)\";\n"
        "}",
        "- (NSString *)name {\n"
        "    NMV2DeviceState *st = nm_v2_state(self);\n"
        "    if (st && st->_devInfo.chip_id == NM_ADRENO730_CHIP_ID) return @\"Qualcomm Adreno 730 (NativeMetal V2)\";\n"
        "    return (st && st->_devInfo.chip_id == NM_ADRENO750_CHIP_ID)\n"
        "        ? @\"Qualcomm Adreno 750 (NativeMetal V2)\"\n"
        "        : @\"Qualcomm Adreno 740 (NativeMetal V2)\";\n"
        "}",
        "NativeAdrenoMetalV2.mm A730 device name",
    )
    patch_replace(
        objc_mm,
        "- (NSString *)productName {\n"
        "    NMV2DeviceState *st = nm_v2_state(self);\n"
        "    return (st && st->_devInfo.chip_id == NM_ADRENO750_CHIP_ID)\n"
        "        ? @\"Qualcomm Adreno 750\"\n"
        "        : @\"Qualcomm Adreno 740\";\n"
        "}",
        "- (NSString *)productName {\n"
        "    NMV2DeviceState *st = nm_v2_state(self);\n"
        "    if (st && st->_devInfo.chip_id == NM_ADRENO730_CHIP_ID) return @\"Qualcomm Adreno 730\";\n"
        "    return (st && st->_devInfo.chip_id == NM_ADRENO750_CHIP_ID)\n"
        "        ? @\"Qualcomm Adreno 750\"\n"
        "        : @\"Qualcomm Adreno 740\";\n"
        "}",
        "NativeAdrenoMetalV2.mm A730 productName",
    )

    # 6. Register yudi A730 Mesa ir3 errata patch (QCTDD07824087) if running in full CI workspace
    src_patch = root / "yudi-port-lab/patches/yudi-a730-errata.patch"
    pins_path = root / "UniXNU/scripts/data/adreno-compiler-inputs.json"
    if src_patch.is_file() and pins_path.is_file():
        dst_patch = root / "UniXNU/patches/mesa/yudi-a730-errata.patch"
        shutil.copy2(src_patch, dst_patch)
        pins = json.loads(pins_path.read_text())
        if "patches/mesa/yudi-a730-errata.patch" not in pins["patches"]:
            pins["patches"].append("patches/mesa/yudi-a730-errata.patch")
        pins_path.write_text(json.dumps(pins, indent=2) + "\n")
        print("PATCHED: UniXNU/scripts/data/adreno-compiler-inputs.json (+yudi-a730-errata.patch)")

    print("ALL NativeMetal Adreno 730 patches applied cleanly.")


if __name__ == "__main__":
    main()
