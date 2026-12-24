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
