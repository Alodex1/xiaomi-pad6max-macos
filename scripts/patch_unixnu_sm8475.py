#!/usr/bin/env python3
"""Apply SM8475 (Xiaomi Pad 6 Max 14 / yudi) patches idempotently to a UniXNU tree.

Single source of truth shared by both GitHub-hosted (`build-yudi-xnu-oss.yml`)
and self-hosted M1 Pro (`build-yudi-selfhosted.yml`) workflows.
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
from pathlib import Path


USB_NCM_ROOTS = (
    '"com.apple.driver.AppleUSBDeviceMux", '
    '"com.apple.driver.usb.networking", '
    '"com.apple.driver.AppleUSBDeviceNCM", '
    '"com.apple.driver.usb.cdc", '
    '"com.apple.driver.usb.cdc.ncm", '
    '"com.apple.driver.usb.cdc.ecm", '
    '"com.apple.driver.usb.ethernet.asix", '
    '"com.apple.driver.usb.realtek8153patcher",'
)

SMBFS_ROOTS = (
    '"com.apple.kec.Compression", '
    '"com.apple.kext.triggers", '
    '"com.apple.filesystems.smbfs",'
)

A730_HWCG_REPLS = [
    ("{0x000b4,0x22022222},", "{0x000b4,0x02022222},"),
    ("{0x000bc,0x003cf3cf},", "{0x000bc,0x0000f3cf},"),
    ("{0x000c8,0x22222222},", "{0x000c8,0x22220222},"),
    ("{0x00110,0x00000444},", "{0x00110,0x00000004},"),
    ("{0x0010f,0x00000222},", "{0x0010f,0x00000002},"),
    ("{0x00111,0x00222222},", "{0x00111,0x00002222},"),
    ("{0x00109,0x00000000},", "{0x00109,0x00004000},"),
    ("{0x00112,0x00000000},", "{0x00112,0x00002222},"),
    ("{0x00260,0x00000222},", "{0x00260,0x00000223},"),
]

SHENG_GMU_REPLS = [
    (
        '#include "ShengGmuSource.h"',
        '#include "ShengGmuSource.h"\nextern void IOLog(const char *format, ...);',
    ),
    (
        "if(now-start>=10000)return ShengGmuTimeout;",
        "if(now-start>=100000)return ShengGmuTimeout;",
    ),
    (
        "    r->phase=1;uint32_t value;",
        '    IOLog("[YUDI-GMU] p1 check\\n");\n    r->phase=1;uint32_t value;',
    ),
    (
        "    for(unsigned i=0;i<SHENG_GMU_RSC_SETUP_COUNT;++i) {",
        '    IOLog("[YUDI-GMU] p2 rsc/pdc\\n");\n    for(unsigned i=0;i<SHENG_GMU_RSC_SETUP_COUNT;++i) {\n        if(i==17)IOLog("[YUDI-GMU] p2 pdc\\n");',
    ),
    (
        "    if(core_write(d,REG_GPU_GMU_CX_GMU_CX_FALNEXT_INTF,1,r) ||",
        '    IOLog("[YUDI-GMU] p2 fal/tcm\\n");\n    if(core_write(d,REG_GPU_GMU_CX_GMU_CX_FALNEXT_INTF,1,r) ||',
    ),
    ("    r->phase=3;", '    IOLog("[YUDI-GMU] p3 fw load\\n");\n    r->phase=3;'),
    ("    r->phase=4;", '    IOLog("[YUDI-GMU] p4 cfg\\n");\n    r->phase=4;'),
    (
        "    for(unsigned i=0;i<4;++i)if(write32(d,ShengGmuGpu,(REG_GBIF_QSB_SIDE0+i)*4,0x71620,r)) {status=ShengGmuIoError;goto failed;}",
        '    IOLog("[YUDI-GMU] p4 gbif_halt=0\\n");\n    if(write32(d,ShengGmuGpu,0x3c45u*4,0,r) || d->io.barrier(d->io.cookie) || read32(d,ShengGmuGpu,0x3c45u*4,&value,r) || value) {status=ShengGmuIoError;goto failed;}',
    ),
    (
        "    if(core_write(d,REG_GMU_CM3_SYSRESET,0,r) || d->io.barrier(d->io.cookie)) {status=ShengGmuIoError;goto failed;}",
        '    IOLog("[YUDI-GMU] p5 reset=0\\n");\n    if(core_write(d,REG_GMU_CM3_SYSRESET,0,r) || d->io.barrier(d->io.cookie)) {status=ShengGmuIoError;goto failed;}',
    ),
    (
        "    r->firmware_ready_observed=1;",
        '    IOLog("[YUDI-GMU] p5 fwok=0x%x\\n", r->firmware_init_result);\n    r->firmware_ready_observed=1;',
    ),
    (
        "    r->hfi_ready_observed=1;r->phase=7;return ShengGmuSuccess;",
        '    IOLog("[YUDI-GMU] p6 hfiok=0x%x\\n", r->hfi_status);\n    r->hfi_ready_observed=1;r->phase=7;return ShengGmuSuccess;',
    ),
]


def patch_profile_toml(unixnu: Path) -> bool:
    prof = unixnu / "profiles" / "os" / "macos-27.3-26C5035r" / "profile.toml"
    txt = prof.read_text(encoding="utf-8")
    changed = False

    mux_anchor = '"com.apple.driver.AppleUSBDeviceMux",'
    assert mux_anchor in txt, f"{prof} missing AppleUSBDeviceMux root"
    if '"com.apple.driver.AppleUSBDeviceNCM"' not in txt:
        txt = txt.replace(mux_anchor, USB_NCM_ROOTS, 1)
        changed = True

    lifs_anchor = '"com.apple.filesystems.lifs",'
    if lifs_anchor in txt and '"com.apple.filesystems.smbfs"' not in txt:
        txt = txt.replace(lifs_anchor, f"{lifs_anchor} {SMBFS_ROOTS}", 1)
        changed = True

    if changed:
        prof.write_text(txt, encoding="utf-8")
        print(f"Patched {prof} (USB NCM/Ethernet + smbfs prelink roots)")
    return changed


def patch_native_ufs_and_smmu(unixnu: Path) -> None:
    ufs_files = list(unixnu.rglob("NativeUfs.cpp"))
    smmu_files = list(unixnu.rglob("SmmuTakeover.h"))
    assert ufs_files and smmu_files, f"ShengUfs not found under {unixnu}"

    for native_ufs in ufs_files:
        txt = native_ufs.read_text(encoding="utf-8")
        modified = False
        # Upstream ShengUfs PR #21 (9e9e055d): use PAGE_SIZE instead of hardcoded 4096
        # in configureVerification() so kmem_alloc/mach_vm_protect stay page-aligned on 16K kernels.
        if "UINT64_MAX - 4096" in txt:
            txt = txt.replace("UINT64_MAX - 4096", "UINT64_MAX - PAGE_SIZE", 1)
            modified = True
        if "verifiedStorageBytes = tableBytes + 4096;" in txt:
            txt = txt.replace(
                "verifiedStorageBytes = tableBytes + 4096;",
                "verifiedStorageBytes = tableBytes + PAGE_SIZE;",
                1,
            )
            modified = True
        if "gDpuAttrs" in txt:
            if modified:
                native_ufs.write_text(txt, encoding="utf-8")
                print(f"Patched {native_ufs} (16K PAGE_SIZE verification storage)")
            continue
        txt = txt.replace("smmuBypassStream (0x60,", "smmuBypassStream (0xe0,")
        txt = txt.replace("(((smr ^ 0x60U)", "(((smr ^ 0xe0U)")
        assert "const unsigned groups = (idr0 & 255) > 128 ? 128 : (idr0 & 255)" in txt
        txt = txt.replace(
            "const unsigned groups = (idr0 & 255) > 128 ? 128 : (idr0 & 255)",
            "const unsigned groups = (idr0 & 255) > 120 ? 120 : (idr0 & 255)",
            1,
        )
        assert "((smr ^ (0x1c00U + 2 * k)) & 0x7fff & ~mask)" in txt
        txt = txt.replace(
            "((smr ^ (0x1c00U + 2 * k)) & 0x7fff & ~mask)",
            "((smr ^ (0x2800U + 2 * k)) & 0x7fff & ~mask)",
            1,
        )
        assert "static uintptr_t gDpuLiveCb;" in txt
        txt = txt.replace(
            "static uintptr_t gDpuLiveCb;",
            "static uintptr_t gDpuLiveCb;\nstatic uint64_t gDpuAttrs = (1ULL << 10) | (1ULL << 6);",
            1,
        )
        old_en_attrs = (
            "  // Normal non-cacheable (attribute 0 = 0x44), not shareable, access flag, readable and writable at both privilege levels.\n"
            "  const uint64_t attrs = (1ULL << 10) | (1ULL << 6);"
        )
        assert old_en_attrs in txt
        txt = txt.replace(
            old_en_attrs,
            '  uint32_t dpuCoh = 0;\n'
            '  PE_parse_boot_argn ("dpu-coherent", &dpuCoh, sizeof (dpuCoh));\n'
            '  const uint64_t attrs = dpuCoh ? ((1ULL << 10) | (3ULL << 8) | (1ULL << 6)) : ((1ULL << 10) | (1ULL << 6));\n'
            '  gDpuAttrs = attrs;',
            1,
        )
        old_mair = "  write32 (cb, 0x38, 0x44);                           // MAIR attribute 0: normal non-cacheable"
        assert old_mair in txt
        txt = txt.replace(
            old_mair,
            "  write32 (cb, 0x38, dpuCoh ? 0xff : 0x44);           // MAIR attribute 0: NC or WB-RWA (dpu-coherent=1)",
            1,
        )
        v1 = "  const uint64_t attrs = (1ULL << 10) | (1ULL << 6);\n  for (unsigned i = 0; i < kDpuSlotTables * 512; ++i) {"
        v2 = "  const uint64_t attrs = (1ULL << 10) | (1ULL << 6);\n  for (unsigned i = 0; i < count; ++i) {"
        if v1 in txt:
            txt = txt.replace(v1, "  const uint64_t attrs = gDpuAttrs;\n  for (unsigned i = 0; i < kDpuSlotTables * 512; ++i) {", 1)
        elif v2 in txt:
            txt = txt.replace(v2, "  const uint64_t attrs = gDpuAttrs;\n  for (unsigned i = 0; i < count; ++i) {", 1)
        else:
            raise AssertionError(f"{native_ufs} missing native_ufs_dpu_map attrs")
        native_ufs.write_text(txt, encoding="utf-8")
        print(f"Patched {native_ufs}")

    for smmu_h in smmu_files:
        stxt = smmu_h.read_text(encoding="utf-8")
        ntxt = stxt.replace("if (count > 128) count = 128;", "if (count > 120) count = 120;").replace(
            "p.bank = banks - 1 - bankFromTop;",
            "p.bank = (banks > 28) ? (20 + bankFromTop) : (banks - 1 - bankFromTop);",
        )
        if ntxt != stxt:
            smmu_h.write_text(ntxt, encoding="utf-8")
            print(f"Patched {smmu_h}")


def patch_adreno_and_gmu(unixnu: Path) -> None:
    for hwinit in unixnu.rglob("NativeAdrenoA740HwInit.h"):
        htxt = hwinit.read_text(encoding="utf-8")
        ntxt = htxt
        for old, new in A730_HWCG_REPLS:
            ntxt = ntxt.replace(old, new)
        if ntxt != htxt:
            hwinit.write_text(ntxt, encoding="utf-8")
            print(f"Patched {hwinit}")

    gmu_files = list(unixnu.rglob("ShengGmu.c"))
    assert gmu_files, f"ShengGmu.c not found under {unixnu}"
    for gmu_c in gmu_files:
        gtxt = gmu_c.read_text(encoding="utf-8")
        if "[YUDI-GMU]" in gtxt:
            continue
        for old, new in SHENG_GMU_REPLS:
            assert old in gtxt, f"{gmu_c} missing: {old}"
            gtxt = gtxt.replace(old, new, 1)
        gmu_c.write_text(gtxt, encoding="utf-8")
        print(f"Patched {gmu_c}")

    for gmu_ctx in unixnu.rglob("NativeAdrenoGmuContext.cpp"):
        ctxt = gmu_ctx.read_text(encoding="utf-8")
        old = "        const ArmSmmu4KStream route{slot,sid};\n        status=smmu_.attach(&route,1);"
        new = "        const ArmSmmu4KStream route[2]={{slot,sid},{slot+1,uint16_t(sid|0x400u)}};\n        status=smmu_.attach(route,2);"
        if old in ctxt:
            gmu_ctx.write_text(ctxt.replace(old, new, 1), encoding="utf-8")
            print(f"Patched {gmu_ctx}")

    for gpu_ctx in unixnu.rglob("NativeAdrenoGpuContext.cpp"):
        ctxt = gpu_ctx.read_text(encoding="utf-8")
        old = "        const ArmSmmu4KStream routes[2]={{slots[0],sids[0]},{slots[1],sids[1]}};\n        status=smmu_.attach(routes,2);"
        new = "        const ArmSmmu4KStream routes[4]={{slots[0],sids[0]},{slots[1],sids[1]},{slots[0]+4,uint16_t(sids[0]|0x400u)},{slots[1]+4,uint16_t(sids[1]|0x400u)}};\n        status=smmu_.attach(routes,4);"
        if old in ctxt:
            gpu_ctx.write_text(ctxt.replace(old, new, 1), encoding="utf-8")
            print(f"Patched {gpu_ctx}")

    # Upstream Adreno740 PR #43 (7bc4d61c): disable IFPC (CP_SET_MARKER 0x101) at start of emitPrologue
    # before context reset / SMMU table switch / WFI so GMU cannot collapse GX mid-prologue.
    for ring_cpp in unixnu.rglob("NativeAdrenoRing.cpp"):
        rtxt = ring_cpp.read_text(encoding="utf-8")
        if "RingPrologueWords = 11," in rtxt and "size_t n=packet(words,0,RingThreadControl,&br,1);" in rtxt:
            rtxt = rtxt.replace("RingPrologueWords = 11,", "RingPrologueWords = 13,", 1)
            rtxt = rtxt.replace(
                "    size_t n=packet(words,0,RingThreadControl,&br,1);",
                "    /* Disable IFPC BEFORE context reset / SMMU table switch / WFI (Adreno740 PR #43). */\n"
                "    size_t n=packet(words,0,RingThreadControl,&both,1);\n"
                "    if(n)n=packet(words,n,RingSetMarker,&marker,1);\n"
                "    if(n)n=packet(words,n,RingThreadControl,&br,1);",
                1,
            )
            rtxt = rtxt.replace(
                "    if(n)n=packet(words,n,RingThreadControl,&both,1);\n"
                "    if(n)n=packet(words,n,RingSetMarker,&marker,1);",
                "    if(n)n=packet(words,n,RingThreadControl,&both,1);",
                1,
            )
            ring_cpp.write_text(rtxt, encoding="utf-8")
            print(f"Patched {ring_cpp} (Adreno740 PR #43 IFPC-off before prologue)")


def patch_bootstrap_and_sectalign(unixnu: Path) -> None:
    for bp in (
        unixnu / "patches" / "xnu-12377" / "native-4k-bootstrap-capacity.patch",
        unixnu / "patches" / "xnu" / "native-4k-bootstrap-capacity.patch",
    ):
        if bp.is_file():
            btxt = bp.read_text(encoding="utf-8")
            if "ARM_PGBYTES * 16" in btxt:
                bp.write_text(btxt.replace("ARM_PGBYTES * 16", "ARM_PGBYTES * 32"), encoding="utf-8")
                print(f"Patched {bp}: 16 -> 32 pages")

    out_dir = unixnu / "out"
    if out_dir.is_dir():
        for pmap_h in out_dir.rglob("osfmk/arm/pmap/pmap.h"):
            ptxt = pmap_h.read_text(encoding="utf-8")
            if "ARM_PGBYTES * 16" in ptxt:
                pmap_h.write_text(ptxt.replace("ARM_PGBYTES * 16", "ARM_PGBYTES * 32"), encoding="utf-8")
                print(f"Patched cached {pmap_h}: 16 -> 32 pages")

    bx_candidates = [unixnu / "scripts" / "build-xnu-4k-baseline.sh"]
    if out_dir.is_dir():
        bx_candidates.extend(out_dir.rglob("build-xnu-4k-baseline.sh"))
    anchor = '  EXTRA_MAKE_ARGS+=("LD_KERNEL_ARCHIVES=$KERNEL_EXTRA_ARCHIVES")'
    fix = (
        '  KERNEL_EXTRA_ARCHIVES="$KERNEL_EXTRA_ARCHIVES '
        '-Wl,-sectalign,__TEXT,__copyio_vectors,0x8 -Wl,-sectalign,__TEXT,__fips_hmacs,0x8"\n'
        + anchor
    )
    for bx in bx_candidates:
        if bx.is_file():
            btxt = bx.read_text(encoding="utf-8")
            if anchor in btxt and "__copyio_vectors,0x8" not in btxt:
                bx.write_text(btxt.replace(anchor, fix, 1), encoding="utf-8")
                print(f"Patched {bx}: 8-byte sectalign")


def patch_prepare_xnu_source_mirrors(unixnu: Path) -> None:
    """Allow prepare-xnu-source.py to fetch raw.githubusercontent.com via CN mirrors when direct resets."""
    candidates = [unixnu / "scripts" / "prepare-xnu-source.py"]
    out_dir = unixnu / "out"
    if out_dir.is_dir():
        candidates.extend(out_dir.rglob("prepare-xnu-source.py"))
    old = """def fetch(url):
    request = urllib.request.Request(url, headers={'User-Agent': 'unixnu-prepare-xnu-source'})
    if TOKEN and urllib.parse.urlsplit(url).hostname in ('api.github.com', 'raw.githubusercontent.com'):
        request.add_header('Authorization', f'Bearer {TOKEN}')
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=45) as response:
                return response.read()
        except (OSError, EOFError, http.client.IncompleteRead) as error:
            if isinstance(error, urllib.error.HTTPError) and error.code not in (429, 500, 502, 503, 504):
                raise
            if attempt == 2:
                raise
            time.sleep(attempt + 1)"""
    new = """def fetch(url):
    urls = [url]
    if url.startswith(('https://raw.githubusercontent.com/', 'https://codeload.github.com/')):
        urls = [
            'https://gh-proxy.org/' + url,
            'https://ghfast.top/' + url,
            'https://hk.gh-proxy.com/' + url,
            url,
        ]
    last_err = None
    for candidate in urls:
        request = urllib.request.Request(candidate, headers={'User-Agent': 'unixnu-prepare-xnu-source'})
        if TOKEN and urllib.parse.urlsplit(candidate).hostname in ('api.github.com', 'raw.githubusercontent.com'):
            request.add_header('Authorization', f'Bearer {TOKEN}')
        for attempt in range(2):
            try:
                with urllib.request.urlopen(request, timeout=20) as response:
                    return response.read()
            except (OSError, EOFError, http.client.IncompleteRead) as error:
                last_err = error
                if isinstance(error, urllib.error.HTTPError) and error.code not in (429, 500, 502, 503, 504):
                    break
                time.sleep(attempt + 1)
    raise last_err"""
    for p in candidates:
        if p.is_file():
            txt = p.read_text(encoding="utf-8")
            if old in txt:
                p.write_text(txt.replace(old, new, 1), encoding="utf-8")
                print(f"Patched {p}: CN mirror fallback for raw.githubusercontent.com")


def patch_outside_window_cache_sync(unixnu: Path) -> None:
    """Apply UniXNU PR #388: synchronize adopted outside-window RAM pages by VA instead of single-CPU set/way flush."""
    patch_dir = unixnu / "profiles" / "os" / "macos-27.3-26C5035r" / "patches"
    pfile = patch_dir / "xnu-12377" / "window-outside-page-cache-sync.patch"
    series = patch_dir / "xnu" / "series"
    if pfile.parent.is_dir() and not pfile.is_file():
        pfile.write_text(
            "Synchronize adopted outside-window pages by address (UniXNU PR #388).\n\n"
            "diff --git a/osfmk/arm/caches.c b/osfmk/arm/caches.c\n"
            "--- a/osfmk/arm/caches.c\n"
            "+++ b/osfmk/arm/caches.c\n"
            "@@ -314,7 +314,7 @@\n"
            " {\n"
            " \tpmap_paddr_t    paddr = ptoa(pp);\n"
            " \n"
            "-\tif (isphysmem(paddr)) {\n"
            "+\tif (isphysmem(paddr) || pmap_valid_page(pp)) {\n"
            " \t\tvm_offset_t     vaddr = phystokv(paddr);\n"
            " \t\tInvalidatePoU_IcacheRegion(vaddr, PAGE_SIZE);\n"
            " \t} else {\n",
            encoding="utf-8",
        )
        print(f"Created {pfile}")
    if series.is_file():
        stxt = series.read_text(encoding="utf-8")
        anchor = "../xnu-12377/window-outside-memory-adoption.patch"
        entry = "../xnu-12377/window-outside-page-cache-sync.patch"
        if anchor in stxt and entry not in stxt:
            series.write_text(stxt.replace(anchor, f"{anchor}\n{entry}", 1), encoding="utf-8")
            print(f"Updated {series} with {entry}")
    # Also patch any already-extracted incremental XNU build tree in out/
    out_dir = unixnu / "out"
    if out_dir.is_dir():
        old_c = "\tif (isphysmem(paddr)) {\n\t\tvm_offset_t     vaddr = phystokv(paddr);\n\t\tInvalidatePoU_IcacheRegion(vaddr, PAGE_SIZE);"
        new_c = "\tif (isphysmem(paddr) || pmap_valid_page(pp)) {\n\t\tvm_offset_t     vaddr = phystokv(paddr);\n\t\tInvalidatePoU_IcacheRegion(vaddr, PAGE_SIZE);"
        for caches_c in out_dir.rglob("osfmk/arm/caches.c"):
            ctxt = caches_c.read_text(encoding="utf-8")
            if old_c in ctxt:
                caches_c.write_text(ctxt.replace(old_c, new_c, 1), encoding="utf-8")
                print(f"Patched cached {caches_c} (UniXNU PR #388 by-address cache sync)")


def patch_apple_keystore_pr10(unixnu: Path) -> None:
    """Apply upstream UniXNU/AppleKeyStoreState PR #10 (macOS 27.3 keybag passcode + cku/dku classes).

    Fixes `mapProtectionClass()` missing class 10 (cku) and 11 (dku) and mis-mapped 7..9,
    selector 9 scalar passcode copyin, selector 42 ACM handle guard, and uptime backoff deadline
    so macOS 27.3 Apple Account & App Store sign-in succeed with `aks-keybag=1`.
    """
    aks_dir = unixnu / "drivers" / "AppleKeyStoreState"
    kb_h = aks_dir / "NativeKeyStoreKeybag.h"
    if not kb_h.is_file():
        return
    if "AfterFirstUnlock (3, 7, 10)" in kb_h.read_text(encoding="utf-8"):
        return
    patch_file = Path(__file__).resolve().parents[1] / "patches" / "applekeystore" / "01-pr10-macos27-keybag-passcode-classes.patch"
    assert patch_file.is_file(), f"Missing AKS PR #10 patch: {patch_file}"
    subprocess.run(["git", "-C", str(aks_dir), "apply", str(patch_file)], check=True)
    # Invalidate cached AppleKeyStoreState archive under out/ so incremental builds recompile it.
    out_dir = unixnu / "out"
    if out_dir.is_dir():
        for arc in out_dir.rglob("libAppleKeyStoreState.a"):
            shutil.rmtree(arc.parent, ignore_errors=True)
            print(f"Cleared cached AKS archive dir {arc.parent}")
    print(f"Patched {aks_dir} with AppleKeyStoreState PR #10 (keyclass 6..12 + sel 9/42)")


def patch_vmm_hide_1024_and_plus_space(unixnu: Path) -> None:
    """Enlarge vmm_hide buffer from 256 -> 1024 B and match '+' to ' ' for 'App Store'."""
    pfile = (
        unixnu
        / "profiles"
        / "os"
        / "macos-27.3-26C5035r"
        / "patches"
        / "xnu-12377"
        / "macos-vmm-present-proc-filter.patch"
    )
    old_p_h2 = (
        "@@ -132,6 +134,31 @@ sysctl_get_bootsessionuuid(__unused struct sysctl_oid *oidp,\n"
        " \treturn SYSCTL_OUT(req, &uuid, sizeof(uuid));\n"
        " }\n"
        " \n"
        "+extern const char *proc_best_name(proc_t p);\n"
        "+volatile uint32_t native_vmm_hide_hits = 0;\n"
        "+\n"
        "+static bool\n"
        "+native_vmm_present_hidden_in_list(const char *list, const char *pname)\n"
        "+{\n"
        "+\tif (list == NULL || pname == NULL || pname[0] == '\\0' ||\n"
        "+\t    list[0] == '\\0' || strcmp(list, \"0\") == 0 || strcmp(list, \"none\") == 0) {\n"
        "+\t\treturn false;\n"
        "+\t}\n"
        "+\tsize_t plen = strlen(pname);\n"
        "+\tfor (const char *item = list; *item != '\\0';) {\n"
        "+\t\tconst char *comma = strchr(item, ',');\n"
        "+\t\tsize_t len = comma != NULL ? (size_t)(comma - item) : strlen(item);\n"
        "+\t\tif (len == plen && strncmp(item, pname, len) == 0) {\n"
        "+\t\t\treturn true;\n"
        "+\t\t}\n"
    )
    new_p_h2 = (
        "@@ -132,6 +134,37 @@ sysctl_get_bootsessionuuid(__unused struct sysctl_oid *oidp,\n"
        " \treturn SYSCTL_OUT(req, &uuid, sizeof(uuid));\n"
        " }\n"
        " \n"
        "+extern const char *proc_best_name(proc_t p);\n"
        "+volatile uint32_t native_vmm_hide_hits = 0;\n"
        "+\n"
        "+static bool\n"
        "+native_vmm_present_hidden_in_list(const char *list, const char *pname)\n"
        "+{\n"
        "+\tif (list == NULL || pname == NULL || pname[0] == '\\0' ||\n"
        "+\t    list[0] == '\\0' || strcmp(list, \"0\") == 0 || strcmp(list, \"none\") == 0) {\n"
        "+\t\treturn false;\n"
        "+\t}\n"
        "+\tsize_t plen = strlen(pname);\n"
        "+\tfor (const char *item = list; *item != '\\0';) {\n"
        "+\t\tconst char *comma = strchr(item, ',');\n"
        "+\t\tsize_t len = comma != NULL ? (size_t)(comma - item) : strlen(item);\n"
        "+\t\tif (len == plen) {\n"
        "+\t\t\tsize_t k = 0;\n"
        "+\t\t\twhile (k < len && (item[k] == pname[k] || (item[k] == '+' && pname[k] == ' '))) {\n"
        "+\t\t\t\tk++;\n"
        "+\t\t\t}\n"
        "+\t\t\tif (k == len) {\n"
        "+\t\t\t\treturn true;\n"
        "+\t\t\t}\n"
        "+\t\t}\n"
    )
    old_p_h3 = (
        "@@ -147,6 +174,38 @@ sysctl_vmm_present(__unused struct sysctl_oid *oidp,\n"
        " #endif\n"
        " \n"
        " \tvmm_present = !!vmm_present;\n"
        "+\tif (vmm_present != 0 && req != NULL && req->p != NULL) {\n"
        "+\t\tstatic char vmm_hide[256];\n"
        "+\t\tstatic int vmm_hide_state; /* 0 unread, 1 reading, 2 absent, 3 present */\n"
        "+\t\tint state = __atomic_load_n(&vmm_hide_state, __ATOMIC_ACQUIRE);\n"
        "+\t\tconst char *active_list = NULL;\n"
        "+\t\tchar fallback[256];\n"
        "+\t\tif (state < 2) {\n"
        "+\t\t\tint expected = 0;\n"
        "+\t\t\tif (__atomic_compare_exchange_n(&vmm_hide_state, &expected, 1, false,\n"
        "+\t\t\t    __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) {\n"
        "+\t\t\t\tbool has_arg = PE_parse_boot_arg_str(\"vmm-hide\", vmm_hide, sizeof(vmm_hide));\n"
        "+\t\t\t\tvmm_hide[sizeof(vmm_hide) - 1] = '\\0';\n"
        "+\t\t\t\tstate = has_arg ? 3 : 2;\n"
        "+\t\t\t\t__atomic_store_n(&vmm_hide_state, state, __ATOMIC_RELEASE);\n"
        "+\t\t\t} else if (expected < 2) {\n"
        "+\t\t\t\tif (PE_parse_boot_arg_str(\"vmm-hide\", fallback, sizeof(fallback))) {\n"
        "+\t\t\t\t\tfallback[sizeof(fallback) - 1] = '\\0';\n"
        "+\t\t\t\t\tactive_list = fallback;\n"
        "+\t\t\t\t}\n"
        "+\t\t\t} else {\n"
        "+\t\t\t\tstate = expected;\n"
        "+\t\t\t}\n"
        "+\t\t}\n"
    )
    new_p_h3 = (
        "@@ -147,6 +180,33 @@ sysctl_vmm_present(__unused struct sysctl_oid *oidp,\n"
        " #endif\n"
        " \n"
        " \tvmm_present = !!vmm_present;\n"
        "+\tif (vmm_present != 0 && req != NULL && req->p != NULL) {\n"
        "+\t\tstatic char vmm_hide[1024];\n"
        "+\t\tstatic int vmm_hide_state; /* 0 unread, 1 reading, 2 absent, 3 present */\n"
        "+\t\tint state = __atomic_load_n(&vmm_hide_state, __ATOMIC_ACQUIRE);\n"
        "+\t\tconst char *active_list = NULL;\n"
        "+\t\tif (state < 2) {\n"
        "+\t\t\tint expected = 0;\n"
        "+\t\t\tif (__atomic_compare_exchange_n(&vmm_hide_state, &expected, 1, false,\n"
        "+\t\t\t    __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) {\n"
        "+\t\t\t\tbool has_arg = PE_parse_boot_arg_str(\"vmm-hide\", vmm_hide, sizeof(vmm_hide));\n"
        "+\t\t\t\tvmm_hide[sizeof(vmm_hide) - 1] = '\\0';\n"
        "+\t\t\t\tstate = has_arg ? 3 : 2;\n"
        "+\t\t\t\t__atomic_store_n(&vmm_hide_state, state, __ATOMIC_RELEASE);\n"
        "+\t\t\t} else {\n"
        "+\t\t\t\twhile ((state = __atomic_load_n(&vmm_hide_state, __ATOMIC_ACQUIRE)) < 2) {\n"
        "+\t\t\t\t}\n"
        "+\t\t\t}\n"
        "+\t\t}\n"
    )
    if pfile.is_file():
        ptxt = pfile.read_text(encoding="utf-8")
        if "vmm_hide[1024]" not in ptxt:
            assert old_p_h2 in ptxt and old_p_h3 in ptxt, f"Unexpected format in {pfile}"
            ptxt = ptxt.replace(old_p_h2, new_p_h2, 1).replace(old_p_h3, new_p_h3, 1)
            pfile.write_text(ptxt, encoding="utf-8")
            print(f"Patched {pfile} (vmm_hide[1024] + '+'->' ' matching)")

    out_dir = unixnu / "out"
    if out_dir.is_dir():
        old_c1 = (
            "\t\tif (len == plen && strncmp(item, pname, len) == 0) {\n"
            "\t\t\treturn true;\n"
            "\t\t}"
        )
        new_c1 = (
            "\t\tif (len == plen) {\n"
            "\t\t\tsize_t k = 0;\n"
            "\t\t\twhile (k < len && (item[k] == pname[k] || (item[k] == '+' && pname[k] == ' '))) {\n"
            "\t\t\t\tk++;\n"
            "\t\t\t}\n"
            "\t\t\tif (k == len) {\n"
            "\t\t\t\treturn true;\n"
            "\t\t\t}\n"
            "\t\t}"
        )
        old_c2 = (
            "\t\tstatic char vmm_hide[256];\n"
            "\t\tstatic int vmm_hide_state; /* 0 unread, 1 reading, 2 absent, 3 present */\n"
            "\t\tint state = __atomic_load_n(&vmm_hide_state, __ATOMIC_ACQUIRE);\n"
            "\t\tconst char *active_list = NULL;\n"
            "\t\tchar fallback[256];\n"
            "\t\tif (state < 2) {\n"
            "\t\t\tint expected = 0;\n"
            "\t\t\tif (__atomic_compare_exchange_n(&vmm_hide_state, &expected, 1, false,\n"
            "\t\t\t    __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) {\n"
            "\t\t\t\tbool has_arg = PE_parse_boot_arg_str(\"vmm-hide\", vmm_hide, sizeof(vmm_hide));\n"
            "\t\t\t\tvmm_hide[sizeof(vmm_hide) - 1] = '\\0';\n"
            "\t\t\t\tstate = has_arg ? 3 : 2;\n"
            "\t\t\t\t__atomic_store_n(&vmm_hide_state, state, __ATOMIC_RELEASE);\n"
            "\t\t\t} else if (expected < 2) {\n"
            "\t\t\t\tif (PE_parse_boot_arg_str(\"vmm-hide\", fallback, sizeof(fallback))) {\n"
            "\t\t\t\t\tfallback[sizeof(fallback) - 1] = '\\0';\n"
            "\t\t\t\t\tactive_list = fallback;\n"
            "\t\t\t\t}\n"
            "\t\t\t} else {\n"
            "\t\t\t\tstate = expected;\n"
            "\t\t\t}\n"
            "\t\t}"
        )
        new_c2 = (
            "\t\tstatic char vmm_hide[1024];\n"
            "\t\tstatic int vmm_hide_state; /* 0 unread, 1 reading, 2 absent, 3 present */\n"
            "\t\tint state = __atomic_load_n(&vmm_hide_state, __ATOMIC_ACQUIRE);\n"
            "\t\tconst char *active_list = NULL;\n"
            "\t\tif (state < 2) {\n"
            "\t\t\tint expected = 0;\n"
            "\t\t\tif (__atomic_compare_exchange_n(&vmm_hide_state, &expected, 1, false,\n"
            "\t\t\t    __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) {\n"
            "\t\t\t\tbool has_arg = PE_parse_boot_arg_str(\"vmm-hide\", vmm_hide, sizeof(vmm_hide));\n"
            "\t\t\t\tvmm_hide[sizeof(vmm_hide) - 1] = '\\0';\n"
            "\t\t\t\tstate = has_arg ? 3 : 2;\n"
            "\t\t\t\t__atomic_store_n(&vmm_hide_state, state, __ATOMIC_RELEASE);\n"
            "\t\t\t} else {\n"
            "\t\t\t\twhile ((state = __atomic_load_n(&vmm_hide_state, __ATOMIC_ACQUIRE)) < 2) {\n"
            "\t\t\t\t}\n"
            "\t\t\t}\n"
            "\t\t}"
        )
        for hvg_c in out_dir.rglob("bsd/kern/hvg_sysctl.c"):
            ctxt = hvg_c.read_text(encoding="utf-8")
            if "vmm_hide[1024]" in ctxt:
                continue
            if old_c1 in ctxt and old_c2 in ctxt:
                hvg_c.write_text(
                    ctxt.replace(old_c1, new_c1, 1).replace(old_c2, new_c2, 1),
                    encoding="utf-8",
                )
                print(f"Patched cached {hvg_c} (vmm_hide[1024] + '+'->' ' matching)")


def patch_launchd_removable_view(unixnu: Path) -> None:
    """Idempotently patch cached bsd/vfs/vfs_syscalls.c for incremental builds (UniXNU-sheng#296)."""
    out_dir = unixnu / "out"
    if not out_dir.is_dir():
        return
    old = (
        "open_nocancel(__unused proc_t p, struct open_nocancel_args *uap,\n"
        "    int32_t *retval)\n"
        "{\n"
        "\treturn openat_internal(vfs_context_current(), uap->path, uap->flags,\n"
        "\t           uap->mode, AT_FDCWD, UIO_USERSPACE, retval, NULL, NULL);\n"
        "}"
    )
    new = (
        "open_nocancel(__unused proc_t p, struct open_nocancel_args *uap,\n"
        "    int32_t *retval)\n"
        "{\n"
        "#if XNU_TARGET_OS_OSX\n"
        "\t/* The board's copy of launchd's list of jobs that may be disabled, for pid 1 alone. When it cannot be opened, Apple's is. */\n"
        "\textern const char *sheng_launchd_open_view(user_addr_t) __attribute__((weak_import));\n"
        "\tif (proc_getpid(p) == 1 && (uap->flags & O_ACCMODE) == O_RDONLY && sheng_launchd_open_view) {\n"
        "\t\tconst char *view = sheng_launchd_open_view(uap->path);\n"
        "\t\tif (view && !openat_internal(vfs_context_current(), CAST_USER_ADDR_T(view), uap->flags, 0, AT_FDCWD,\n"
        "\t\t    UIO_SYSSPACE, retval, NULL, NULL)) {\n"
        "\t\t\treturn 0;\n"
        "\t\t}\n"
        "\t}\n"
        "#endif\n"
        "\treturn openat_internal(vfs_context_current(), uap->path, uap->flags,\n"
        "\t           uap->mode, AT_FDCWD, UIO_USERSPACE, retval, NULL, NULL);\n"
        "}"
    )
    for vfs_c in out_dir.rglob("bsd/vfs/vfs_syscalls.c"):
        txt = vfs_c.read_text(encoding="utf-8")
        if "sheng_launchd_open_view" in txt:
            continue
        if old in txt:
            vfs_c.write_text(txt.replace(old, new, 1), encoding="utf-8")
            print(f"Patched cached {vfs_c} (UniXNU-sheng#296 launchd removable view)")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--unixnu", type=Path, default=Path.cwd())
    ap.add_argument("--mode", choices=("pre-fetch", "post-fetch", "all"), default="all")
    args = ap.parse_args()
    unixnu = args.unixnu.resolve()

    if args.mode in ("pre-fetch", "all"):
        patch_profile_toml(unixnu)
        patch_outside_window_cache_sync(unixnu)
        patch_apple_keystore_pr10(unixnu)
        patch_vmm_hide_1024_and_plus_space(unixnu)
    if args.mode in ("post-fetch", "all"):
        patch_native_ufs_and_smmu(unixnu)
        patch_adreno_and_gmu(unixnu)
        patch_bootstrap_and_sectalign(unixnu)
        patch_outside_window_cache_sync(unixnu)
        patch_apple_keystore_pr10(unixnu)
        patch_vmm_hide_1024_and_plus_space(unixnu)
        patch_launchd_removable_view(unixnu)
        patch_prepare_xnu_source_mirrors(unixnu)
    print(f"SM8475 UniXNU patches ({args.mode}) complete.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
