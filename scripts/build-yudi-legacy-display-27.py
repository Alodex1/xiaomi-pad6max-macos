#!/usr/bin/env python3
"""yudi-only macOS 27.3 (26C5035r) GopFramebuffer + AppleKeyStoreState + SoftwareAES archive builder.

Derived from UniXNU-sheng/scripts/build-gop-legacy-display-27.py, stripped of all SM8550/sheng-specific
hardware drivers (Adreno 740, Ath12k Wi-Fi, QCA Bluetooth, Iris video, ADSP audio, Wn8030 keyboard,
touch/buttons/USB/Ethernet) so Xiaomi Pad 6 Max 14 (yudi, SM8475) gets clean 2880x1800 GOP scanout,
software AppleKeyStore state, and software IOAESAccelerator (so AppleImage4 does not block IOKit quiet).
"""
import hashlib
import json
import os
from pathlib import Path
import sys as _sys
_sys.path.insert(0, str(Path(__file__).resolve().parent))
from yudi_patches import apply_replacements
from yudi_patches.adsp import ADSP_REPLS
from yudi_patches.backlight import BL_REPLS
from yudi_patches.bluetooth import build_bluetooth
from yudi_patches.buttons import BTN_REPLS
from yudi_patches.camera import SMMU_BYPASS_H_REPLS, build_camera
from yudi_patches.cpufreq_thermal import CF_REPLS, TH_HREPLS, TH_REPLS
from yudi_patches.display_support import LEGACY_DISPLAY_SUPPORT_CPP
from yudi_patches.keyboard import KBP_REPLS
from yudi_patches.usb_dwc3 import DWC_REPLS
import struct
import subprocess
import sys

from kernel_target import ARCH, IOS_VERSION, TRIPLE

BUILD = os.environ.get('UNIXNU_IPSW_BUILD') or '26C5035r'
MACOS = os.environ.get('UNIXNU_XNU_TARGET') == 'macosx'
if ARCH != 'arm64e' or IOS_VERSION.split('.')[0] != '27' or (BUILD, MACOS) != ('26C5035r', True):
    raise SystemExit(f'build-yudi-legacy-display-27.py supports arm64e macOS 27.3 (26C5035r), got {ARCH}/{IOS_VERSION}/{BUILD}/macos={MACOS}.')

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'build/native-legacy-display'
OUT.mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(ROOT / 'kits/XnuPrelink'))

ABI_PATH = Path(__file__).resolve().with_name(f'legacy-display-{BUILD}.json')
abi = json.loads(ABI_PATH.read_text())
BASE = abi.get('base_slots', 168)
slide = int(abi['collection_slide'], 16)
slots = [(int(t, 16), int(d, 16)) for t, d in abi['slots']]
D, R, N = abi['display'], abi['request'], abi.get('notify', {})


def run(cmd, **kw):
    return subprocess.check_output([str(x) for x in cmd], timeout=300, **kw)


def require(v, why):
    if not v:
        raise SystemExit(why)


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def discriminator(name):
    """clang ptrauth_string_discriminator: SipHash-2-4 with fixed key, modulo 0xffff, plus one."""
    mask = (1 << 64) - 1
    rotl = lambda x, b: ((x << b) | (x >> (64 - b))) & mask  # noqa: E731
    key = bytes([0xb5, 0xd4, 0xc9, 0xeb, 0x79, 0x10, 0x4a, 0x79, 0x6f, 0xec, 0x8b, 0x1b, 0x42, 0x87, 0x81, 0xd4])
    k0, k1 = struct.unpack('<2Q', key)
    v = [0x736f6d6570736575 ^ k0, 0x646f72616e646f6d ^ k1, 0x6c7967656e657261 ^ k0, 0x7465646279746573 ^ k1]

    def rounds(n):
        for _ in range(n):
            v[0] = (v[0] + v[1]) & mask; v[1] = rotl(v[1], 13) ^ v[0]; v[0] = rotl(v[0], 32)
            v[2] = (v[2] + v[3]) & mask; v[3] = rotl(v[3], 16) ^ v[2]
            v[0] = (v[0] + v[3]) & mask; v[3] = rotl(v[3], 21) ^ v[0]
            v[2] = (v[2] + v[1]) & mask; v[1] = rotl(v[1], 17) ^ v[2]; v[2] = rotl(v[2], 32)

    data = name.encode()
    full = len(data) & ~7
    for i in range(0, full, 8):
        m = struct.unpack_from('<Q', data, i)[0]
        v[3] ^= m; rounds(2); v[0] ^= m
    b = len(data) << 56 & mask
    for i, c in enumerate(data[full:]):
        b |= c << (8 * i)
    v[3] ^= b; rounds(2); v[0] ^= b; v[2] ^= 0xff; rounds(4)
    return (v[0] ^ v[1] ^ v[2] ^ v[3]) % 0xffff + 1


def macho(data):
    magic, cpu, _, _, count = struct.unpack_from('<5I', data)
    require(magic == 0xfeedfacf and cpu == 0x100000c, 'arm64 Mach-O object')
    commands, segments, offset = [], [], 32
    for _ in range(count):
        command, size = struct.unpack_from('<2I', data, offset)
        commands.append((command, offset, size))
        if command == 0x19:
            nsects = struct.unpack_from('<I', data, offset + 64)[0]
            sections = []
            for i in range(nsects):
                at = offset + 72 + 80 * i
                va, length, fileoff = struct.unpack_from('<QQI', data, at + 32)
                sections.append({'name': data[at:at + 16].rstrip(b'\0').decode(), 'va': va, 'size': length,
                                 'fileoff': fileoff, 'command_offset': at})
            segments.append({'sections': sections})
        offset += size
    return {'commands': commands, 'segments': segments}


def object_symbols(data):
    commands = macho(data)['commands']
    st = next(p for c, p, _ in commands if c == 2)
    sy, count, strings, _ = struct.unpack_from('<4I', data, st + 8)
    found = []
    for i in range(count):
        ix, kind, _, _, va = struct.unpack_from('<IBBHQ', data, sy + i * 16)
        found.append((data[strings + ix:data.index(b'\0', strings + ix)].decode(), va, kind))
    return found


def object_vtable(data, found, name, count):
    va = next(v for n, v, _ in found if n == name)
    entries = {}
    for segment in macho(data)['segments']:
        for sec in segment['sections']:
            if sec['va'] <= va < sec['va'] + sec['size']:
                ro, rc = struct.unpack_from('<2I', data, sec['command_offset'] + 56)
                for i in range(rc):
                    offset, bits = struct.unpack_from('<2I', data, ro + i * 8)
                    if bits >> 27 & 1 and bits >> 25 & 3 == 3 and bits >> 28 == 11:
                        entries[sec['va'] + offset] = (found[bits & 0xffffff][0],
                                                       struct.unpack_from('<Q', data, sec['fileoff'] + offset)[0])
    return [entries.get(va + 16 + i * 8) for i in range(count)]


# 1. Generate OriginalLegacyFramebufferABI.h and compile NativeLegacyDisplay
PROTOTYPES = abi['prototypes']
by_slot = {slot: name for name, slot in abi['methods'].items()}
PURE_TARGET = int(abi['pure_target'], 16)
pure = {i for i, (t, _) in enumerate(slots) if t == PURE_TARGET}
renames = []
for base, (name, suffix) in abi['names'].items():
    mangled = f'_ZN25IOMobileFramebufferLegacy{len(name)}{name}{suffix}'
    slot = abi['methods'].get(base) or int(base[len('opaque'):])
    require(discriminator(mangled) == slots[slot][1], f'Reviewed name {name} has the diversity of slot {slot}')
    renames.append(f'#define {base} {name}\n')
leaves = ' '.join(f'LEAF({i})' for i in abi['leaves'])
MACOS_CONSTANTS = (
    '#define NATIVE_LEGACY_MACOS 1\n'
    f"static constexpr unsigned kLegacyCurrentSwap={D['current']};\n"
    f"static constexpr unsigned kRequestDropReasons={R.get('drop_reasons', 0)},kRequestSwapInfoA={R.get('swap_info_a', 0)},kRequestSwapInfoB={R.get('swap_info_b', 0)};\n"
    f"static constexpr unsigned kLegacySwapInfoTime={D.get('swap_info_time', 0)},kLegacySwapInfoHeld={D.get('swap_info_held', 0)};\n"
    f"static constexpr unsigned kNotifyAsyncReference={N.get('async_reference', 0)},kNotifyMask={N.get('mask', 0)},kNotifyLastTime={N.get('last_time', 0)};\n"
)

header = f'''// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include <IOKit/IOService.h>
#include <libkern/libkern.h>
extern "C" OSObject *native_legacy_default_surface_create(OSObject *,uint32_t,uint32_t);
struct OriginalLegacySwapRequest;
struct OriginalLegacyStateRequest {{uint32_t skipRequested,requested,skipPowered,powered;uint8_t changed;uint8_t pad[11];}};
static constexpr unsigned kLegacyVsyncClients={D['vsync_clients']};
static constexpr unsigned kRequestRect0={R['rect0']},kRequestRect1={R['rect1']},kRequestMasks={R['masks']},kRequestOptions={R['options']},kRequestDims={R['dims']},kRequestSurfaces={R['surfaces']},kRequestNext={R['next']};
#define NATIVE_LEGACY_LEAVES(LEAF) {leaves}
#define NATIVE_LEGACY_DEFAULT_SURFACE 1
#define NATIVE_LEGACY_CANCEL_SWAPS 1
{MACOS_CONSTANTS}static constexpr unsigned kLegacyDefaultSurface={D['default_surface']};
{''.join(renames)}class IOMobileFramebufferLegacy : public IOService {{
 OSDeclareAbstractStructors(IOMobileFramebufferLegacy)
 unsigned char originalPrivate[{abi['instance_size']}-sizeof(IOService)];
public:
 bool installDefaultSurface(uint32_t width,uint32_t height) {{
  auto self=reinterpret_cast<unsigned char *>(this);
  OSObject *root=nullptr,*surface=nullptr;
  memcpy(&surface,self+kLegacyDefaultSurface,sizeof(surface));
  if(surface)return true;
  memcpy(&root,self+{D['surface_root']},sizeof(root));
  if(!root)return false;
  surface=native_legacy_default_surface_create(root,width,height);
  if(!surface)return false;
  memcpy(self+kLegacyDefaultSurface,&surface,sizeof(surface));
  return true;
 }}
 void installBootDimensions(uint32_t width,uint32_t height) {{
  memcpy(reinterpret_cast<unsigned char *>(this)+{D['width']},&width,4);memcpy(reinterpret_cast<unsigned char *>(this)+{D['height']},&height,4);
 }}
 const OriginalLegacySwapRequest *pendingSwapRequest() const {{
  const OriginalLegacySwapRequest *request=nullptr;
  memcpy(&request,reinterpret_cast<const unsigned char *>(this)+{D['head']},sizeof(request));return request;
 }}
 const OriginalLegacySwapRequest *queuedAfter(const OriginalLegacySwapRequest *request) const {{
  if(!request)return nullptr;
  const OriginalLegacySwapRequest *next=nullptr;
  memcpy(&next,reinterpret_cast<const unsigned char *>(request)+kRequestNext,sizeof(next));return next;
 }}
 bool activateOnlyPendingSwap(const OriginalLegacySwapRequest *request) {{
  auto self=reinterpret_cast<unsigned char *>(this);
  auto bytes=reinterpret_cast<const unsigned char *>(request);
  const void *current=nullptr,*head=nullptr,*tail=nullptr,*next=nullptr,*previous=nullptr;
  memcpy(&current,self+{D['current']},8);memcpy(&head,self+{D['head']},8);memcpy(&tail,self+{D['tail']},8);
  if(!request || current || head!=request)return false;
  memcpy(&next,bytes+{R['next']},8);memcpy(&previous,bytes+{R['prev']},8);
  if(previous!=self+{D['head']})return false;
  if(next) {{
   const void *link=self+{D['head']};
   memcpy(const_cast<unsigned char *>(reinterpret_cast<const unsigned char *>(next))+{R['prev']},&link,8);
  }} else if(tail!=bytes+{R['next']})return false;
  memcpy(self+{D['current']},&request,8);
  if(next) {{memcpy(self+{D['head']},&next,8);}}
  else {{const void *empty=nullptr,*emptyTail=self+{D['head']};memcpy(self+{D['head']},&empty,8);memcpy(self+{D['tail']},&emptyTail,8);}}
  return true;
 }}
 void free() override;
 bool init(OSDictionary *properties=nullptr) override;
 IOReturn setProperties(OSObject *) override;
 void systemWillShutdown(IOOptionBits) override;
 IOService *probe(IOService *,SInt32 *) override;
 bool start(IOService *) override;
 void stop(IOService *) override;
 IOWorkLoop *getWorkLoop() const override;
 IOReturn newUserClient(task_t,void *,UInt32,IOUserClient **) override;
 IOReturn setPowerState(unsigned long,IOService *) override;
'''
for i in range(BASE, len(slots)):
    if i in by_slot:
        header += f' virtual {PROTOTYPES[by_slot[i]]};\n'
    elif i in pure:
        header += f' virtual __attribute__((noreturn)) void opaque{i}()=0;\n'
    else:
        header += f' virtual __attribute__((deprecated("Unclassified ABI: never call from source"))) void opaque{i}();\n'
header += f'}};\nstatic_assert(sizeof(IOMobileFramebufferLegacy)=={abi["instance_size"]},"Actual original instance extent");\n'
(OUT / 'OriginalLegacyFramebufferABI.h').write_text(header)
# SM8475 (yudi): DPU 8.0 MDP range is 0xae01000+0x83000 (capep.dts 0xae00000+0x84000) and boot stride is 2880*4 = 0x2d00.
# Also enable Stage-5 Wave 2 rotated-layer support (90/180/270 deg) via cache-tiled BGRA copy when WindowServer rotates.
nld_src = ROOT / 'drivers/GopFramebuffer/NativeLegacyDisplay.cpp'
nld_txt = nld_src.read_text()
if 'kBootStride=0x2fa0;' in nld_txt:
    nld_txt = nld_txt.replace('kBootStride=0x2fa0;', 'kBootStride=0x2d00;', 1)
require('kBootStride=0x2d00;' in nld_txt, 'NativeLegacyDisplay.cpp missing yudi kBootStride=0x2d00')
if 'IODeviceMemory::withRange(0xae01000,0x8f000);' in nld_txt:
    # Align MDP mapping base/length to 16 KiB (0xae00000+0x84000) so both 4K and 16K kernels succeed,
    # then offset mdp by +0x1000 back to 0xae01000 AND upgrade SSPP_VIG_0/1 from UEFI's 60 Hz splash
    # low-priority QoS LUTs (CREQ_LUT_1=0x00112234 priority 0..1, DANGER_LUT=0x3ffff) to SM8475 capep.dts
    # 120 Hz real-time urgent QoS LUTs (DANGER=0x03ffffff, SAFE=0x0000e000, CREQ=0x77777777/0x02366677)
    # so Adreno 730 Metal bursts never starve dual-DSI VIG0/VIG1 scanout or trigger NT36532E ESD_ERR!
    nld_txt = nld_txt.replace('IODeviceMemory::withRange(0xae01000,0x8f000);', 'IODeviceMemory::withRange(0xae00000,0x84000);', 1)
    nld_txt = nld_txt.replace(
        'mdp=reinterpret_cast<volatile uint32_t *>(mdpMap->getVirtualAddress());',
        'mdp=reinterpret_cast<volatile uint32_t *>(mdpMap->getVirtualAddress()+0x1000);\n'
        '        {\n'
        '            const uint32_t preD=mdp[(0x4000+0x60)/4],preS=mdp[(0x4000+0x64)/4],preC0=mdp[(0x4000+0x74)/4],preC1=mdp[(0x4000+0x78)/4],preSt=mdp[0x14/4];\n'
        '            for(uint32_t vig:kVig){\n'
        '                mdp[(vig+0x60)/4]=0x03ffffffu; /* SSPP_DANGER_LUT (120Hz linear urgent) */\n'
        '                mdp[(vig+0x64)/4]=0x0000e000u; /* SSPP_SAFE_LUT */\n'
        '                mdp[(vig+0x74)/4]=0x77777777u; /* SSPP_CREQ_LUT_0 (max RT priority 7) */\n'
        '                mdp[(vig+0x78)/4]=0x02366677u; /* SSPP_CREQ_LUT_1 (capep.dts 120Hz RT) */\n'
        '                mdp[(vig+0x6c)/4]=mdp[(vig+0x6c)/4]|0x1u; /* SSPP_QOS_CTRL DANGER_SAFE_EN */\n'
        '            }\n'
        '            if(preSt)mdp[0x18/4]=preSt; /* clear boot MDP_INTR_STATUS so runtime underruns read cleanly */\n'
        '            __asm__ volatile("dsb sy" ::: "memory");\n'
        '            mdp[kCtlFlush/4]=0x3u;\n'
        '            __asm__ volatile("dsb sy" ::: "memory");\n'
        '            IOLog("[YUDI-DPU-QOS] vig0_1 danger=%x->3ffffff safe=%x->e000 creq=%x/%x->77777777/2366677 pre_st=%x\\n",preD,preS,preC0,preC1,preSt);\n'
        '        }',
        1,
    )
require('IODeviceMemory::withRange(0xae00000,0x84000);' in nld_txt, 'NativeLegacyDisplay.cpp missing yudi 16K-aligned MDP range 0xae00000+0x84000')

ROT_HELPER = '''extern "C" int sheng_dpu_vblank_register(void (*)(void *), void *) __attribute__((weak_import));
extern "C" void sheng_dpu_vblank_arm(bool) __attribute__((weak_import));
extern "C" uint64_t sheng_dpu_vblank_last_abs(void) __attribute__((weak_import));
static IOInterruptEventSource *gYudiHwVsyncSource;
static bool gYudiHwVsyncActive;
static void yudiDpuVblankPrimaryIrq(void *) {
    if (IOInterruptEventSource *src = __atomic_load_n(&gYudiHwVsyncSource, __ATOMIC_ACQUIRE)) {
        src->interruptOccurred(nullptr, nullptr, 0);
    }
}
static bool copyRotatedBgra(volatile void *dst,uint64_t dstLength,uint64_t dstStride,const void *src,uint64_t srcLength,uint64_t srcStride,
                            uint32_t width,uint32_t height,uint32_t rotOpt,bool swapped) {
    const uint32_t srcW=swapped?height:width, srcH=swapped?width:height;
    if(!width || !height || !srcW || !srcH || dstStride<uint64_t(width)*4 || srcStride<uint64_t(srcW)*4 ||
       dstStride*(height-1)+uint64_t(width)*4>dstLength || srcStride*(srcH-1)+uint64_t(srcW)*4>srcLength)return false;
    const uint8_t *sBase=static_cast<const uint8_t *>(src);
    volatile uint8_t *dBase=static_cast<volatile uint8_t *>(dst);
    if(!swapped) {
        const bool flipH=(rotOpt&1u)!=0, flipV=(rotOpt&2u)!=0;
        for(uint32_t y=0;y<height;++y) {
            const uint32_t dy=flipV?(height-1u-y):y;
            const uint32_t *in=reinterpret_cast<const uint32_t *>(sBase+srcStride*y);
            volatile uint32_t *out=reinterpret_cast<volatile uint32_t *>(dBase+dstStride*dy);
            if(flipH) {for(uint32_t x=0;x<width;++x)out[width-1u-x]=in[x];}
            else {for(uint32_t x=0;x<width;++x)out[x]=in[x];}
        }
        return true;
    }
    const bool ccw=(rotOpt==7u || rotOpt==6u || rotOpt==2u);
    constexpr uint32_t kTile=16u;
    for(uint32_t ty=0;ty<srcH;ty+=kTile) {
        const uint32_t ye=(ty+kTile<srcH)?(ty+kTile):srcH;
        for(uint32_t tx=0;tx<srcW;tx+=kTile) {
            const uint32_t xe=(tx+kTile<srcW)?(tx+kTile):srcW;
            if(!ccw) {
                for(uint32_t y=ty;y<ye;++y) {
                    const uint32_t *in=reinterpret_cast<const uint32_t *>(sBase+srcStride*y);
                    const uint32_t dx=width-1u-y;
                    for(uint32_t x=tx;x<xe;++x) {
                        reinterpret_cast<volatile uint32_t *>(dBase+dstStride*x)[dx]=in[x];
                    }
                }
            } else {
                for(uint32_t y=ty;y<ye;++y) {
                    const uint32_t *in=reinterpret_cast<const uint32_t *>(sBase+srcStride*y);
                    for(uint32_t x=tx;x<xe;++x) {
                        reinterpret_cast<volatile uint32_t *>(dBase+dstStride*(height-1u-x))[y]=in[x];
                    }
                }
            }
        }
    }
    return true;
}
'''
if 'copyRotatedBgra(' not in nld_txt:
    anchor_helper = 'static bool convertHalfRows('
    require(anchor_helper in nld_txt, 'NativeLegacyDisplay.cpp missing convertHalfRows anchor')
    nld_txt = nld_txt.replace(anchor_helper, ROT_HELPER + anchor_helper, 1)

    old_val = '''                bool options=true;for(unsigned offset=kRequestOptions;offset<=kRequestOptions+8;offset+=4)options=options && word(offset)==0;
                if(width && height &&
                   native_legacy_rect_in_bounds(srcRect,16384,16384) &&
                   native_legacy_rect_in_bounds(dstRect,width,height) &&
                   options && word(kRequestDims)==width && word(kRequestDims+4)==height) {'''
    new_val = '''                const uint32_t opt0=word(kRequestOptions), opt1=word(kRequestOptions+4), opt2=word(kRequestOptions+8);
                const uint32_t dimW=word(kRequestDims), dimH=word(kRequestDims+4);
                const bool swapRect=(srcRect[0]==0 && srcRect[1]==0 && srcRect[2]==height && srcRect[3]==width);
                const bool options=((opt0 & ~0x7u)==0 && opt1==0 && opt2==0);
                const bool dstOk=native_legacy_rect_in_bounds(dstRect,width,height) ||
                    (swapRect && dstRect[0]==0 && dstRect[1]==0 && dstRect[2]==height && dstRect[3]==width);
                const bool dimsOk=(dimW==width && dimH==height) || (swapRect && dimW==height && dimH==width);
                if(width && height &&
                   native_legacy_rect_in_bounds(srcRect,16384,16384) &&
                   dstOk && options && dimsOk) {'''
    require(old_val in nld_txt, 'NativeLegacyDisplay.cpp missing validateSwap anchor')
    nld_txt = nld_txt.replace(old_val, new_val, 1)

    old_xfer = '''        if(!memory || !memory->metaCast("IOMemoryDescriptor") ||
           !nativeScanoutFormat(format,planes) ||
           !native_legacy_rect_in_bounds(srcRect,surfW,surfH) ||
           !native_legacy_rect_in_bounds(dstRect,width,height) ||
           !native_legacy_surface_bounds_bpp(srcRect[0]+srcRect[2],srcRect[1]+srcRect[3],bpp,sourceStride,allocation,memory->getLength()) ||
           PE_current_console(&video) || video.v_baseAddr!=bootMapping->getPhysicalAddress() ||
           video.v_width!=width || video.v_height!=height || video.v_depth!=32 || video.v_rotate ||
           !native_legacy_surface_bounds(width,height,video.v_rowBytes,bootMapping->getLength(),bootMapping->getLength())) {
            native_legacy_transfer_observed(kIOReturnNotReady,request,0);return;
        }'''
    new_xfer = '''        uint32_t rotOpt=0;memcpy(&rotOpt,reinterpret_cast<const unsigned char *>(request)+kRequestOptions,4);rotOpt&=0x7u;
        const bool swapped=(srcRect[0]==0 && srcRect[1]==0 && srcRect[2]==height && srcRect[3]==width);
        const bool dstOk=native_legacy_rect_in_bounds(dstRect,width,height) ||
            (swapped && dstRect[0]==0 && dstRect[1]==0 && dstRect[2]==height && dstRect[3]==width);
        if(!memory || !memory->metaCast("IOMemoryDescriptor") ||
           !nativeScanoutFormat(format,planes) ||
           !native_legacy_rect_in_bounds(srcRect,surfW,surfH) ||
           !dstOk ||
           !native_legacy_surface_bounds_bpp(srcRect[0]+srcRect[2],srcRect[1]+srcRect[3],bpp,sourceStride,allocation,memory->getLength()) ||
           PE_current_console(&video) || video.v_baseAddr!=bootMapping->getPhysicalAddress() ||
           video.v_width!=width || video.v_height!=height || video.v_depth!=32 || video.v_rotate ||
           !native_legacy_surface_bounds(width,height,video.v_rowBytes,bootMapping->getLength(),bootMapping->getLength())) {
            native_legacy_transfer_observed(kIOReturnNotReady,request,0);return;
        }
        if((swapped || rotOpt!=0) && !half) {
            static uint32_t lastRotLog=0xffffffffu;
            const uint32_t rotTag=(swapped?0x100u:0u)|rotOpt;
            if(lastRotLog!=rotTag){lastRotLog=rotTag;IOLog("[YUDI-ROT] active swapped=%u rotOpt=%u surf=%llux%llu\\n",swapped?1u:0u,rotOpt,(unsigned long long)surfW,(unsigned long long)surfH);}
            if(snapshotPin.deferFallbackKickIfActive())return;
            directToBoot();
            noteScanTaken(request,&scanBlank);
            if(!native_legacy_prepare_scanout()){native_legacy_transfer_observed(kIOReturnNotReady,request,0);return;}
            IOMemoryMap *source=memory->map(kIOMapAnywhere|kIOMapReadOnly|kIOMapCopybackCache);
            if(!source || !source->getVirtualAddress() || source->getLength()<allocation){OSSafeReleaseNULL(source);native_legacy_transfer_observed(kIOReturnNoMemory,request,0);return;}
            flush_dcache64((addr64_t)source->getVirtualAddress(),(unsigned)source->getLength(),false);
            if(!copyRotatedBgra(reinterpret_cast<volatile void *>(bootMapping->getVirtualAddress()),bootMapping->getLength(),video.v_rowBytes,
                reinterpret_cast<const void *>(source->getVirtualAddress()),source->getLength(),sourceStride,width,height,rotOpt,swapped)) {
                OSSafeReleaseNULL(source);native_legacy_transfer_observed(kIOReturnBadArgument,request,0);return;
            }
            __asm__ volatile("dsb sy" ::: "memory");
            shadowValid=false;OSSafeReleaseNULL(source);transferred=true;
            native_legacy_transfer_observed(kIOReturnSuccess,request,length);
            finishTransfer(request,false,mach_absolute_time());
            return;
        }'''
    require(old_xfer in nld_txt, 'NativeLegacyDisplay.cpp missing kickOnce transfer anchor')
    nld_txt = nld_txt.replace(old_xfer, new_xfer, 1)

if 'hwVsyncTick()' not in nld_txt:
    old_arm = '''    void armVsync() {
        if(!vsyncTimer || vsyncArmed || !vsyncWanted())return;
        vsyncArmed=true;vsyncNext=mach_absolute_time()+vsyncInterval;
        vsyncTimer->wakeAtTime(vsyncNext);native_legacy_vsync_observed(0,vsyncHz);
    }'''
    new_arm = '''    void armVsync() {
        if(!vsyncTimer || vsyncArmed || !vsyncWanted())return;
        vsyncArmed=true;
        if(gYudiHwVsyncActive && &sheng_dpu_vblank_arm) {
            sheng_dpu_vblank_arm(true);
            vsyncNext=mach_absolute_time()+vsyncInterval*3ull;
            vsyncTimer->wakeAtTime(vsyncNext);
            native_legacy_vsync_observed(0,vsyncHz);
            return;
        }
        vsyncNext=mach_absolute_time()+vsyncInterval;
        vsyncTimer->wakeAtTime(vsyncNext);native_legacy_vsync_observed(0,vsyncHz);
    }
    void hwVsyncTick() {
        if(!vsyncTimer)return;
        if(!vsyncWanted()) {
            if(&sheng_dpu_vblank_arm)sheng_dpu_vblank_arm(false);
            vsyncTimer->cancelTimeout();
            vsyncArmed=false;
            native_legacy_vsync_observed(2,vsyncHz);
            return;
        }
        const uint64_t now=mach_absolute_time();
        const uint64_t irqAbs=(&sheng_dpu_vblank_last_abs)?sheng_dpu_vblank_last_abs():0ull;
        const uint64_t vblankAbs=(irqAbs && irqAbs<=now && (now-irqAbs)<=vsyncInterval)?irqAbs:now;
        vsyncPllAnchor=vblankAbs;
        native_legacy_vsync_notify(this,vblankAbs,mach_continuous_time(),vsyncInterval);
        native_legacy_vsync_observed(1,vsyncHz);
        vsyncArmed=true;
        vsyncNext=now+vsyncInterval*3ull;
        vsyncTimer->wakeAtTime(vsyncNext);
        if(timedKickDeferred){timedKickDeferred=false;kickSwapQueue();}
    }'''
    old_start_vsync = '''        vsyncHz=hz;vsyncTimer=timer;native_legacy_vsync_observed(4,hz);'''
    new_start_vsync = '''        vsyncHz=hz;vsyncTimer=timer;native_legacy_vsync_observed(4,hz);
        if(&sheng_dpu_vblank_register && !gYudiHwVsyncSource) {
            IOInterruptEventSource *hwSrc=IOInterruptEventSource::interruptEventSource(
                this,[](OSObject *owner,IOInterruptEventSource *,int){
                    static_cast<NativeLegacyDisplay *>(owner)->hwVsyncTick();
                });
            if(hwSrc && loop->addEventSource(hwSrc)==kIOReturnSuccess) {
                __atomic_store_n(&gYudiHwVsyncSource,hwSrc,__ATOMIC_RELEASE);
                if(sheng_dpu_vblank_register(&yudiDpuVblankPrimaryIrq,this)==0) {
                    gYudiHwVsyncActive=true;
                } else {
                    __atomic_store_n(&gYudiHwVsyncSource,nullptr,__ATOMIC_RELEASE);
                    loop->removeEventSource(hwSrc);
                    hwSrc->release();
                }
            } else {
                OSSafeReleaseNULL(hwSrc);
            }
        }'''
    old_stop_vsync = '''    void stopVsync() {
        if(latchTimer)latchTimer->cancelTimeout();'''
    new_stop_vsync = '''    void stopVsync() {
        if(gYudiHwVsyncActive && &sheng_dpu_vblank_arm)sheng_dpu_vblank_arm(false);
        if(gYudiHwVsyncSource) {
            IOInterruptEventSource *hwSrc=__atomic_exchange_n(&gYudiHwVsyncSource,nullptr,__ATOMIC_ACQ_REL);
            if(hwSrc) {
                if(IOWorkLoop *loop=getWorkLoop())loop->removeEventSource(hwSrc);
                hwSrc->release();
            }
            gYudiHwVsyncActive=false;
        }
        if(latchTimer)latchTimer->cancelTimeout();'''
    old_htotal = 'uint32_t hTotal=width+160,vTotal=height+23;'
    new_htotal = 'uint32_t hTotal=width+((width>=2800 && hz>=120)?112:160),vTotal=height+23;'
    old_hblank = 'const uint32_t hBlank=160,vBlank=23,hFront=48,hSync=32,vFront=3,vSync=6;'
    new_hblank = 'const uint32_t hBlank=(width>=2800 && hz>=120)?112:160,vBlank=23,hFront=48,hSync=32,vFront=3,vSync=6;'
    for old_v, new_v in (
        (old_arm, new_arm),
        (old_start_vsync, new_start_vsync),
        (old_stop_vsync, new_stop_vsync),
        (old_htotal, new_htotal),
        (old_hblank, new_hblank),
    ):
        require(old_v in nld_txt, f'NativeLegacyDisplay.cpp missing vsync/edid anchor: {old_v[:60]!r}')
        nld_txt = nld_txt.replace(old_v, new_v, 1)

nld_src.write_text(nld_txt)
print(run(['python3', ROOT / 'scripts/build-arm-driver.py', 'NativeLegacyDisplay'], text=True), end='')

obj = OUT / 'NativeLegacyDisplay.o'
raw = obj.read_bytes()
symbols = object_symbols(raw)
compiled = object_vtable(raw, symbols, '__ZTV19NativeLegacyDisplay', len(slots))
require(all(compiled), f'Exact owned {len(slots)}-entry vtable')
for i, (name, word) in enumerate(compiled):
    require(word >> 63 and word >> 48 & 1 and word >> 49 & 3 == 0 and (word >> 32) & 0xffff == slots[i][1],
            f'Slot {i} ({name}) signed with IA, address diversity and original diversity {slots[i][1]:#x}')
family = range(*(int(x, 16) for x in abi['family_text']))
bindings = {name: int(va, 16) + slide for name, va in abi['bindings'].items()}
owned, native = [], []
for i, (name, _) in enumerate(compiled):
    if name.startswith(('__ZN19NativeLegacyDisplay', '__ZNK19NativeLegacyDisplay')):
        owned.append(i)
    elif '25IOMobileFramebufferLegacy' in name:
        require(i not in pure, f'No unresolved original abstract target at slot {i}')
        require(bindings.get(name, slots[i][0] + slide) == slots[i][0] + slide, 'One original address per name')
        bindings[name] = slots[i][0] + slide
    else:
        require(i < BASE and slots[i][0] not in family, f'Slot {i} ({name}) is inherited unchanged')
        native.append(i)
require(pure <= set(owned), 'Every original abstract slot is implemented by the owned backend')
undefined = {n for n, _, k in symbols if k == 1 and 'IOMobileFramebufferLegacy' in n}
require(undefined <= set(bindings), 'Every original-class import is bound: ' + ', '.join(sorted(undefined - set(bindings))))

DATA = {'__ZN25IOMobileFramebufferLegacy10gMetaClassE', '__ZTV25IOMobileFramebufferLegacy'}
text, addresses = '.text\n.p2align 2\n', ''
for name, va in sorted(bindings.items()):
    if name in DATA:
        addresses += f'.globl {name}\n.set {name}, {va:#x}\n'
    else:
        addresses += f'.globl {name}.original\n.set {name}.original, {va:#x}\n'
        text += f'.globl {name}\n{name}:\n bti c\n b {name}.original\n'
(OUT / 'original-bindings.S').write_text(text)
(OUT / 'original-addresses.S').write_text(addresses)
sdk = run(['xcrun', '--sdk', 'iphoneos', '--show-sdk-path'], text=True).strip()
run(['xcrun', 'clang', '-target', TRIPLE, '-isysroot', sdk, '-c', OUT / 'original-bindings.S', '-o', OUT / 'original-bindings.o'])
run(['xcrun', 'clang', '-target', TRIPLE, '-isysroot', sdk, '-c', OUT / 'original-addresses.S', '-o', OUT / 'original-addresses.o'])
llvm = Path(run(['brew', '--prefix', 'llvm'], text=True).strip()) / 'bin'
late = OUT / 'NativeLegacyDisplay.late.o'
run([llvm / 'llvm-objcopy', '--remove-section=__DATA,__mod_init_func', '--globalize-symbol=__GLOBAL__sub_I_NativeLegacyDisplay.cpp', obj, late])

# 2. Compile LegacyDisplayProbe, LegacyDisplaySupport27, KeyStoreProbe, NativeKeyStoreEvents, NativeGOPPresenter
r = json.loads((ROOT / 'build/xnu/ios-obj/DEVELOPMENT_ARM64_BCM2837/iokit/DEVELOPMENT/IOPlatformExpert.cpo.json').read_text().strip().rstrip(','))


def compile_cpp(src, dst, extra=()):
    cmd, args, i = [], r['arguments'], 0
    while i < len(args):
        value = args[i]
        if value == r['file']:
            cmd.append(str(src))
        elif value == '-o':
            cmd += ['-o', str(dst)]
            i += 1
        elif value in ('-MF', '-MT', '-MJ'):
            i += 1
        elif value == '-Xclang' and args[i + 1].startswith('-W'):
            i += 1
        elif not value.startswith('-W'):
            cmd.append(value)
        i += 1
    cmd += ['-Wall', '-Wextra', '-Werror', '-Wno-unused-parameter', '-Wno-unnecessary-virtual-specifier', '-Wno-c99-designator',
            '-Wno-reorder-init-list', '-Wno-deprecated-enum-enum-conversion', '-I', str(ROOT / '.cache/xnu-work/osfmk'), *extra]
    run(cmd, cwd=r['directory'])


def compile_c(src, dst, recipe='osfmk/DEVELOPMENT/startup.o.json', extra=()):
    rc = json.loads((ROOT / 'build/xnu/ios-obj/DEVELOPMENT_ARM64_BCM2837' / recipe).read_text().strip().rstrip(','))
    cmd, args, i = [], rc['arguments'], 0
    while i < len(args):
        value = args[i]
        if value == rc['file']:
            cmd.append(str(src))
        elif value in ('-o', '-MF', '-MT', '-MJ'):
            if value == '-o':
                cmd += ['-o', str(dst)]
            i += 1
        elif value == '-Xclang' and args[i + 1].startswith('-W'):
            i += 1
        elif not value.startswith('-W'):
            cmd.append(value)
        i += 1
    cmd += ['-Wall', '-Wextra', '-Werror', '-mgeneral-regs-only', *extra, '-I', str(ROOT / '.cache/xnu-work/osfmk'), '-I', str(ROOT / 'kits/sheng')]
    run(cmd, cwd=rc['directory'])


KITS = ROOT / 'kits/sheng'
DEVICE = Path(os.environ.get('UNIXNU_DEVICE') or KITS.resolve().parent)
# Set Xiaomi Pad 6 Max 14 (yudi) 14.0" 2880x1800 panel density (242 DPI) + IOLog breadcrumbs + yudi-no-dt-attach=1 bypass
probe_src = OUT / 'YudiLegacyDisplayProbe.cpp'
probe_txt = (KITS / 'LegacyDisplayProbe.cpp').read_text()
probe_txt = probe_txt.replace('const uint32_t dotsPerInch=294;', 'const uint32_t dotsPerInch=242;')
probe_txt = probe_txt.replace(
    'displayTreeParent=IORegistryEntry::fromPath("/arm-io",gIODTPlane);',
    'unsigned noDtAttach=0; PE_parse_boot_argn("yudi-no-dt-attach",&noDtAttach,sizeof(noDtAttach)); '
    'IOLog("YUDI_DISP: 1 phase=4 noDtAttach=%u\\n", noDtAttach); '
    'displayTreeParent=noDtAttach?nullptr:IORegistryEntry::fromPath("/arm-io",gIODTPlane); '
    'IOLog("YUDI_DISP: 2 displayTreeParent=%p\\n", displayTreeParent);'
)
probe_txt = probe_txt.replace(
    'dtAttached=nub->attachToParent(displayTreeParent,gIODTPlane);',
    'IOLog("YUDI_DISP: 3 before attachToParent\\n"); dtAttached=nub->attachToParent(displayTreeParent,gIODTPlane); IOLog("YUDI_DISP: 4 dtAttached=%u\\n", dtAttached);'
)
probe_txt = probe_txt.replace(
    'OSSafeReleaseNULL(data);native_legacy_dt_attached=dtAttached;',
    'if(noDtAttach){dtAttached=true;} OSSafeReleaseNULL(data);native_legacy_dt_attached=dtAttached; IOLog("YUDI_DISP: 4b final dtAttached=%u\\n", dtAttached);'
)
probe_txt = probe_txt.replace(
    'SInt32 score=0;native_legacy_probe_match=(phase!=4 || dtAttached) && display->probe(nub,&score)==display;',
    'IOLog("YUDI_DISP: 5 before probe phase=%u dt=%u\\n", phase, dtAttached); SInt32 score=0;native_legacy_probe_match=(phase!=4 || dtAttached) && display->probe(nub,&score)==display; IOLog("YUDI_DISP: 6 probe=%u\\n", native_legacy_probe_match);'
)
probe_txt = probe_txt.replace(
    'if(attached){native_legacy_stage=5;started=display->start(nub);native_legacy_start_result=started;}',
    'if(attached){IOLog("YUDI_DISP: 7 before display->start\\n"); native_legacy_stage=5;started=display->start(nub);native_legacy_start_result=started; IOLog("YUDI_DISP: 8 after display->start=%u\\n", started);}'
)
probe_txt = probe_txt.replace(
    'if(dtAttached)nub->detachFromParent(displayTreeParent,gIODTPlane);',
    'if(dtAttached && displayTreeParent)nub->detachFromParent(displayTreeParent,gIODTPlane);'
)
# Pull SM8475 ShengSleep.o strongly out of libYudiLegacyDisplay.a (avoid weak_import skipping archive member).
require('extern "C" void sheng_sleep_probe(void) __attribute__((weak_import));' in probe_txt,
        'LegacyDisplayProbe.cpp missing sheng_sleep_probe weak_import declaration')
require('if (sheng_sleep_probe) sheng_sleep_probe();' in probe_txt,
        'LegacyDisplayProbe.cpp missing sheng_sleep_probe call')
probe_txt = probe_txt.replace(
    'extern "C" void sheng_sleep_probe(void) __attribute__((weak_import));',
    'extern "C" void sheng_sleep_probe(void);',
    1,
)
probe_txt = probe_txt.replace(
    'if (sheng_sleep_probe) sheng_sleep_probe();',
    'sheng_sleep_probe();',
    1,
)
# Pull SM8475 WCN6855 BluetoothProbe.o strongly out of libYudiLegacyDisplay.a (opt-in via bluetooth=1).
QBT_DIR = DEVICE / 'drivers/QcaBluetooth'
if QBT_DIR.is_dir():
    require('extern void sheng_bluetooth_probe(void) __attribute__((weak_import));' in probe_txt,
            'LegacyDisplayProbe.cpp missing sheng_bluetooth_probe weak_import declaration')
    require('if (sheng_bluetooth_probe) sheng_bluetooth_probe();' in probe_txt,
            'LegacyDisplayProbe.cpp missing sheng_bluetooth_probe call')
    probe_txt = probe_txt.replace(
        'extern void sheng_bluetooth_probe(void) __attribute__((weak_import));',
        'extern "C" void sheng_bluetooth_probe(void);',
        1,
    )
    probe_txt = probe_txt.replace(
        'if (sheng_bluetooth_probe) sheng_bluetooth_probe();',
        'sheng_bluetooth_probe();',
        1,
    )
CAM_DIR = DEVICE / 'drivers/QcomCamera'
if (CAM_DIR / 'include/QcomCamPipeline.h').is_file():
    if 'sheng_camera_probe' in probe_txt:
        require('extern "C" void sheng_camera_probe(void) __attribute__((weak_import));' in probe_txt,
                'LegacyDisplayProbe.cpp missing sheng_camera_probe weak_import declaration')
        require('if (sheng_camera_probe) sheng_camera_probe();' in probe_txt,
                'LegacyDisplayProbe.cpp missing sheng_camera_probe call')
        probe_txt = probe_txt.replace(
            'extern "C" void sheng_camera_probe(void) __attribute__((weak_import));',
            'extern "C" void sheng_camera_probe(void);',
            1,
        )
        probe_txt = probe_txt.replace(
            'if (sheng_camera_probe) sheng_camera_probe();',
            'sheng_camera_probe();',
            1,
        )
    else:
        require('extern "C" void sheng_video_probe(void) __attribute__((weak_import));' in probe_txt,
                'LegacyDisplayProbe.cpp missing sheng_video_probe anchor for sheng_camera_probe decl')
        require('if (sheng_video_probe) sheng_video_probe();' in probe_txt,
                'LegacyDisplayProbe.cpp missing sheng_video_probe anchor for sheng_camera_probe call')
        probe_txt = probe_txt.replace(
            'extern "C" void sheng_video_probe(void) __attribute__((weak_import));',
            'extern "C" void sheng_video_probe(void) __attribute__((weak_import));\n'
            'extern "C" void sheng_camera_probe(void);',
            1,
        )
        probe_txt = probe_txt.replace(
            'if (sheng_video_probe) sheng_video_probe();',
            'if (sheng_video_probe) sheng_video_probe();\n'
            '    sheng_camera_probe();',
            1,
        )
probe_src.write_text(probe_txt)
compile_cpp(probe_src, OUT / 'LegacyDisplayProbe.o')

support = OUT / 'LegacyDisplaySupport27.cpp'
support.write_text(LEGACY_DISPLAY_SUPPORT_CPP)
compile_cpp(support, OUT / 'LegacyDisplaySupport27.o')

keystore_src = KITS / 'YudiKeyStoreProbe.cpp' if (KITS / 'YudiKeyStoreProbe.cpp').is_file() else KITS / 'KeyStoreProbe.cpp'
compile_cpp(keystore_src, OUT / 'KeyStoreProbe.o', ('-I', str(KITS), '-I', str(ROOT / 'drivers/AppleKeyStoreState'), '-DXNU_TARGET_OS_OSX=1'))
print(run(['python3', ROOT / 'scripts/build-arm-driver.py', 'NativeKeyStoreEvents'], text=True), end='')
keyevents = ROOT / 'build/apple-key-store-state'
keyevents_late = keyevents / 'NativeKeyStoreEvents.late.o'
run([llvm / 'llvm-objcopy', '--remove-section=__DATA,__mod_init_func', '--globalize-symbol=__GLOBAL__sub_I_NativeKeyStoreEvents.cpp',
     keyevents / 'NativeKeyStoreEvents.o', keyevents_late])

print(run(['python3', ROOT / 'scripts/build-arm-driver.py', 'NativeGOPPresenter'], text=True), end='')
gop = ROOT / 'build/native-gop-presenter'
gop_late = gop / 'NativeGOPPresenter.late.o'
run([llvm / 'llvm-objcopy', '--remove-section=__DATA,__mod_init_func', '--globalize-symbol=__GLOBAL__sub_I_NativeGOPPresenter.cpp',
     gop / 'NativeGOPPresenter.o', gop_late])

# 3. Compile SoftwareAES (IOAESAccelerator for AppleImage4; CONFIG_XNU_NATIVE_AES stays unset)
AES_OUT = OUT / 'software-aes'
AES_OUT.mkdir(parents=True, exist_ok=True)
aes_abi = json.loads(Path(__file__).resolve().with_name(f'software-aes-{BUILD}.json').read_text())
require(aes_abi['kernelcache_sha256'] == abi['kernelcache_sha256'], 'AES fixture of the same collection')
require(int(aes_abi['instance_size'], 16) == 0x120, 'IOAESAccelerator instance size of OriginalAESABI.h')
compile_cpp(ROOT / 'drivers/SoftwareAES/NativeAES.cpp', AES_OUT / 'NativeAES.o', ('-DNATIVE_AES_DARWIN26=1',))
aes_raw = (AES_OUT / 'NativeAES.o').read_bytes()
aes_found = object_symbols(aes_raw)
aes_slots = [(int(t, 16), int(d, 16)) for t, d in aes_abi['slots']]
aes_pure = int(aes_abi['pure_target'], 16)
aes_bindings = {n: int(v, 16) + slide for n, v in aes_abi['bindings'].items()}
aes_vt = '__ZTV9NativeAES'
aes_family = ('19IOCryptoAccelerator', '16IOAESAccelerator')
aes_entries = object_vtable(aes_raw, aes_found, aes_vt, len(aes_slots) + 1)
require(all(aes_entries[:len(aes_slots)]) and not aes_entries[len(aes_slots)], f'{aes_vt}: exact {len(aes_slots)} IOAESAccelerator entries')
aes_own = ('__ZN9NativeAES', '__ZNK9NativeAES')
for i, (name, word) in enumerate(aes_entries[:len(aes_slots)]):
    require(word >> 63 and word >> 48 & 1 and word >> 49 & 3 == 0 and (word >> 32) & 0xffff == aes_slots[i][1],
            f'{aes_vt} slot {i} ({name}) signed with original diversity {aes_slots[i][1]:#x}')
    if name.startswith(aes_own):
        continue
    if any(c in name for c in aes_family):
        require(aes_slots[i][0] != aes_pure, f'{aes_vt} slot {i}: abstract original slot implemented')
        require(aes_bindings.setdefault(name, aes_slots[i][0] + slide) == aes_slots[i][0] + slide,
                f'{aes_vt} slot {i} ({name}) is original entry')
    else:
        require(i < BASE, f'{aes_vt} slot {i} ({name}) is a kernel method')
aes_used = {n for n, _, k in aes_found if k == 1 and any(c in n for c in aes_family)}
require(not (aes_used - set(aes_bindings)), f'AES imports bound: {sorted(aes_used - set(aes_bindings))}')
aes_used |= {e[0] for e in aes_entries[:len(aes_slots)] if not e[0].startswith(aes_own) and any(c in e[0] for c in aes_family)}
aes_text, aes_addresses = '.text\n.p2align 2\n', ''
for name in sorted(aes_used):
    va = aes_bindings[name]
    if name.endswith('10gMetaClassE') or name.startswith('__ZTV'):
        aes_addresses += f'.globl {name}\n.set {name}, {va:#x}\n'
    else:
        aes_addresses += f'.globl {name}.original\n.set {name}.original, {va:#x}\n'
        aes_text += f'.globl {name}\n{name}:\n bti c\n b {name}.original\n'
(AES_OUT / 'aes-bindings.S').write_text(aes_text)
(AES_OUT / 'aes-addresses.S').write_text(aes_addresses)
for stem in ('aes-bindings', 'aes-addresses'):
    run(['xcrun', 'clang', '-target', TRIPLE, '-isysroot', sdk, '-c', AES_OUT / (stem + '.S'), '-o', AES_OUT / (stem + '.o')])
aes_late = AES_OUT / 'NativeAES.late.o'
run([llvm / 'llvm-objcopy', '--remove-section=__DATA,__mod_init_func', '--globalize-symbol=__GLOBAL__sub_I_NativeAES.cpp',
     AES_OUT / 'NativeAES.o', aes_late])
compile_cpp(KITS / 'SoftwareAesProbe.cpp', AES_OUT / 'SoftwareAesProbe.o', ())
compile_cpp(KITS / 'FairPlayIdentity.cpp', AES_OUT / 'FairPlayIdentity.o', ('-I', str(KITS)))
print(f'AES: {len(aes_used)} original bindings, {aes_vt} matches {len(aes_slots)} diversities')

# 3b. Compile virtual en0 (ShengEthernet, IOEthernetController for IOTimeSyncFamily / clocksyncd / WindowServer)
ETH_OUT = OUT / 'ethernet'
ETH_OUT.mkdir(parents=True, exist_ok=True)
eth_abi = json.loads(Path(__file__).resolve().with_name(f'net-ether-{BUILD}.json').read_text())
require(eth_abi['kernelcache_sha256'] == abi['kernelcache_sha256'], 'Ethernet fixture of the same collection')
macsdk = run(['xcrun', '--sdk', 'macosx', '--show-sdk-path'], text=True).strip()
ionet = ROOT / '.cache/IONetworkingFamily-188'
if not (ionet / 'IONetworkController.h').is_file():
    subprocess.run(['git', 'clone', '-q', '--depth', '1', '--branch', 'IONetworkingFamily-188',
                    'https://github.com/apple-oss-distributions/IONetworkingFamily.git', str(ionet)], check=True)
ionet_include = ETH_OUT / 'include/IOKit'
ionet_include.mkdir(parents=True, exist_ok=True)
if not (ionet_include / 'network').exists():
    (ionet_include / 'network').symlink_to(ionet)
compile_cpp(KITS / 'ShengEthernet.cpp', ETH_OUT / 'ShengEthernet.o',
            ('-I', str(ETH_OUT / 'include'), '-idirafter', f'{macsdk}/System/Library/Frameworks/Kernel.framework/Headers',
             f'-DSHENG_ETHERNET_CONTROLLER_SIZE={eth_abi["instance_size"]}',
             f'-DSHENG_ETHERNET_INTERFACE_SIZE={eth_abi["interface_instance_size"]}'))
eth_raw = (ETH_OUT / 'ShengEthernet.o').read_bytes()
eth_found = object_symbols(eth_raw)
eth_pure = int(eth_abi['pure_target'], 16)
eth_bindings = {n: int(v, 16) + slide for n, v in eth_abi['bindings'].items()}
eth_family = tuple(f'{len(c)}{c}' for c in ('IONetworkController', 'IOEthernetController', 'IONetworkMedium', 'IONetworkInterface',
                                            'IOEthernetInterface', 'IOOutputQueue'))
eth_used = {n for n, _, k in eth_found if k == 1 and any(c in n for c in eth_family)}


def eth_family_vtable(cls, base, fslots):
    vt = f'__ZTV{len(cls)}{cls}'
    own = (f'__ZN{len(cls)}{cls}', f'__ZNK{len(cls)}{cls}')
    entries = object_vtable(eth_raw, eth_found, vt, len(fslots) + 1)
    require(all(entries[:len(fslots)]) and not entries[len(fslots)], f'{vt}: exact {len(fslots)} {base} entries')
    override_slot = {}
    for i, (name, word) in enumerate(entries[:len(fslots)]):
        require(word >> 63 and word >> 48 & 1 and word >> 49 & 3 == 0 and (word >> 32) & 0xffff == fslots[i][1],
                f'{vt} slot {i} ({name}) signed with original diversity {fslots[i][1]:#x}')
        if name.startswith(own):
            override_slot[name[len(own[0]) if name.startswith(own[0]) else len(own[1]):]] = i
        elif any(c in name for c in eth_family):
            require(fslots[i][0] != eth_pure, f'{vt} slot {i}: abstract original slot implemented')
            require(eth_bindings.setdefault(name, fslots[i][0] + slide) == fslots[i][0] + slide,
                    f'{vt} slot {i} ({name}) is original entry')
        else:
            require(i < BASE, f'{vt} slot {i} ({name}) is a kernel method')
    for name in sorted(eth_used - set(eth_bindings)):
        tail = next((name[len(q):] for q in (f'__ZN{len(base)}{base}', f'__ZNK{len(base)}{base}') if name.startswith(q)), None)
        if tail in override_slot:
            eth_bindings[name] = fslots[override_slot[tail]][0] + slide
    eth_used.update(e[0] for e in entries[:len(fslots)] if not e[0].startswith(own) and any(c in e[0] for c in eth_family))
    return vt


eth_slots = [(int(t, 16), int(d, 16)) for t, d in eth_abi['slots']]
interface_slots = [(int(t, 16), int(d, 16)) for t, d in eth_abi['interface_slots']]
eth_vt = eth_family_vtable('ShengEthernet', 'IOEthernetController', eth_slots)
interface_vt = eth_family_vtable('ShengWifiInterface', 'IOEthernetInterface', interface_slots)
require(not (eth_used - set(eth_bindings)), f'Ethernet imports bound: {sorted(eth_used - set(eth_bindings))}')
eth_text, eth_addresses = '.text\n.p2align 2\n', ''
for name in sorted(eth_used):
    va = eth_bindings[name]
    if name.endswith('10gMetaClassE') or name.startswith('__ZTV'):
        eth_addresses += f'.globl {name}\n.set {name}, {va:#x}\n'
    else:
        eth_addresses += f'.globl {name}.original\n.set {name}.original, {va:#x}\n'
        eth_text += f'.globl {name}\n{name}:\n bti c\n b {name}.original\n'
(ETH_OUT / 'eth-bindings.S').write_text(eth_text)
(ETH_OUT / 'eth-addresses.S').write_text(eth_addresses)
for stem in ('eth-bindings', 'eth-addresses'):
    run(['xcrun', 'clang', '-target', TRIPLE, '-isysroot', sdk, '-c', ETH_OUT / (stem + '.S'), '-o', ETH_OUT / (stem + '.o')])
eth_late = ETH_OUT / 'ShengEthernet.late.o'
run([llvm / 'llvm-objcopy', '--remove-section=__DATA,__mod_init_func', '--globalize-symbol=__GLOBAL__sub_I_ShengEthernet.cpp',
     ETH_OUT / 'ShengEthernet.o', eth_late])
print(f'Ethernet: {len(eth_used)} original bindings, {eth_vt} ({len(eth_slots)}), {interface_vt} ({len(interface_slots)})')

# 3c. SM8475 (yudi) Adreno 730 GPU power/GMU/Metal probe + GPU memory pool
GPU_OUT = OUT / 'yudi-gpu'
GPU_OUT.mkdir(parents=True, exist_ok=True)
compile_cpp(KITS / 'GpuMemoryPool.cpp', GPU_OUT / 'GpuMemoryPool.o', ())
gpu_inc = tuple(x for d in ('drivers/Adreno740', 'kits/ArmSmmu4K', 'kits/AdrenoFirmware', 'kits/AdrenoPM4', 'kits/Sm8550Platform')
                for x in ('-I', str(ROOT / d)))
compile_cpp(KITS / 'GpuPowerProbe.cpp', GPU_OUT / 'GpuPowerProbe.o', gpu_inc)
print('GPU: compiled GpuMemoryPool.o + GpuPowerProbe.o (SM8475 Adreno 730v3)')

# 3d. SM8475 (yudi) HID + Novatek NT36532 SPI Touchscreen + PMK8350/PM8350 Buttons
DEVICE = Path(os.environ.get('UNIXNU_DEVICE') or (ROOT / 'kits/sheng').resolve().parent)
HID_OUT = OUT / 'yudi-hid'
HID_OUT.mkdir(parents=True, exist_ok=True)
hid_inc = HID_OUT / 'include'
hid_ref = ROOT / 'refer/IOHIDFamily'
require((hid_ref / 'IOHIDFamily/IOHIDDevice.h').is_file(), f'IOHIDFamily refer source missing at {hid_ref}')
import shutil
for src_dir, rel in ((hid_ref / 'IOHIDFamily', 'IOKit/hid'),
                     (hid_ref / 'IOHIDSystem/IOKit/hidsystem', 'IOKit/hidsystem')):
    dst_dir = hid_inc / rel
    dst_dir.mkdir(parents=True, exist_ok=True)
    for hp in sorted(src_dir.glob('*.h')):
        shutil.copyfile(hp, dst_dir / hp.name)
shutil.copyfile(Path(macsdk) / 'usr/include/TargetConditionals.h', hid_inc / 'TargetConditionals.h')

hid_src_orig = DEVICE / 'drivers/ShengHidInput/NativeHidInput.cpp'
require(hid_src_orig.is_file(), f'Missing {hid_src_orig}')
hid_src = HID_OUT / 'NativeHidInput.cpp'
hid_txt = hid_src_orig.read_text()
# Patch panel dimensions from sheng (3048x2032) to yudi (2880x1800), split Consumer Control Report 2
# into its own top-level Application Collection (0x0C, 0x01) for macOS Volume Up/Down/Power, and keep
# touchEnabled false on the keyboard+consumer device when touch-split=1 so digitizer properties stay on
# the separate Offline touch digitizer instance.
for old, new in [
    ('    0x75,0x08,0x95,0x06,0x81,0x00,\n'
     '    0x85,0x02,0x05,0x0c,0x09,0x40,0x09,0x30,0x09,0xe9,0x09,0xea,0x15,0x00,0x25,0x01,',
     '    0x75,0x08,0x95,0x06,0x81,0x00,0xc0,\n'
     '    0x05,0x0c,0x09,0x01,0xa1,0x01,\n'
     '    0x85,0x02,0x05,0x0c,0x09,0x40,0x09,0x30,0x09,0xe9,0x09,0xea,0x15,0x00,0x25,0x01,'),
    ('48*65536/3048,kEdgeY=48*65536/2032', '48*65536/2880,kEdgeY=48*65536/1800'),
    ('transformCoordinate(xs[i],30480),y=transformCoordinate(ys[i],20320)',
     'transformCoordinate(xs[i],28800),y=transformCoordinate(ys[i],18000)'),
    ('        unsigned touch=0;\n'
     '        touchEnabled=PE_parse_boot_argn("touch-hid",&touch,sizeof(touch)) && touch==1;',
     '        unsigned touch=0,split=1;\n'
     '        PE_parse_boot_argn("touch-split",&split,sizeof(split));\n'
     '        touchEnabled=!touchOnly && split==0 && PE_parse_boot_argn("touch-hid",&touch,sizeof(touch)) && touch==1;'),
    # touch-props=N (diagnostic, default 0): bit0 drops the Built-In property, bit1 DisplayIntegrated, bit2 DigitizerCollectionDispatch.
    # Taps are absolute but drags behave like a transposed trackpad delta; these properties decide how macOS treats the digitizer.
    ('if(touchOnly||touchEnabled){setProperty("Built-In",true);setProperty("DisplayIntegrated",true);setProperty("DigitizerCollectionDispatch",true);}',
     'if(touchOnly||touchEnabled){unsigned tp=0;PE_parse_boot_argn("touch-props",&tp,sizeof(tp));if(!(tp&1u))setProperty("Built-In",true);if(!(tp&2u))setProperty("DisplayIntegrated",true);if(!(tp&4u))setProperty("DigitizerCollectionDispatch",true);}'),
]:
    require(old in hid_txt, f'NativeHidInput.cpp missing: {old}')
    hid_txt = hid_txt.replace(old, new, 1)
hid_src.write_text(hid_txt)

compile_cpp(hid_src, HID_OUT / 'NativeHidInput.o', (
    '-I', str(hid_inc),
    '-idirafter', f'{macsdk}/System/Library/Frameworks/Kernel.framework/Versions/A/Headers',
    '-DNATIVE_HID_SOURCE_API=1',
    '-DXNU_TARGET_OS_OSX=1',
    '-mgeneral-regs-only',
))
# SM8475 (yudi) Nanosic 803 magnetic keyboard + native Apple Multitouch Trackpad (MTCompactV7 FIFO)
KBD_OUT = OUT / 'yudi-keyboard'
KBD_OUT.mkdir(parents=True, exist_ok=True)
wn_h_src = KBD_OUT / 'Wn8030.h'
wn_h_txt = (KITS / 'Wn8030.h').read_text()
# yudi nanosic,803 prefixes I2C write commands with client addr 0x4c (not 0x5c) and reports 2880x1800 raw touchpad coords
for old_wn, new_wn in [
    ('#define WN8030_REG_WRITE 0x5cu', '#define WN8030_REG_WRITE 0x4cu'),
    ('#define WN8030_TOUCHPAD_X_MAX 3047u', '#define WN8030_TOUCHPAD_X_MAX 2880u'),
    ('#define WN8030_TOUCHPAD_Y_MAX 2031u', '#define WN8030_TOUCHPAD_Y_MAX 1800u'),
]:
    require(old_wn in wn_h_txt, f'Wn8030.h missing {old_wn}')
    wn_h_txt = wn_h_txt.replace(old_wn, new_wn, 1)
wn_h_src.write_text(wn_h_txt)
wn_c_src = KBD_OUT / 'Wn8030.c'
wn_c_txt = (KITS / 'Wn8030.c').read_text()
# Preserve single-packet 4..8-finger 0x19 touchpad reports (27..51 bytes), unless the frame packs back-to-back 21-byte 0x19 sub-reports.
old_tp_parse = 'case WN8030_TOUCHPAD_ID: out->length = WN8030_TOUCHPAD_REPORT; return out->kind = Wn8030Touchpad;'
new_tp_parse = ('case WN8030_TOUCHPAD_ID: out->length = (frame[2] >= WN8030_TOUCHPAD_REPORT && frame[2] <= 51u && ((frame[2] - 3u) % 6u) == 0u '
                '&& !(frame[2] >= 2u * WN8030_TOUCHPAD_REPORT && frame[3u + WN8030_TOUCHPAD_REPORT] == WN8030_TOUCHPAD_ID)) '
                '? frame[2] : WN8030_TOUCHPAD_REPORT; return out->kind = Wn8030Touchpad;')
require(old_tp_parse in wn_c_txt, 'Wn8030.c missing WN8030_TOUCHPAD_ID parse anchor')
wn_c_src.write_text(wn_c_txt.replace(old_tp_parse, new_tp_parse, 1))
compile_c(wn_c_src, KBD_OUT / 'Wn8030.o', extra=('-I', str(KBD_OUT), '-I', str(KITS)))
compile_c(KITS / 'YudiTrackpadMtFrame.c', KBD_OUT / 'YudiTrackpadMtFrame.o', extra=('-I', str(KBD_OUT), '-I', str(KITS)))

# Keep compiled filename KeyboardCover.cpp so clang emits __GLOBAL__sub_I_KeyboardCover.cpp expected by KeyboardProbe.cpp.
kbd_cover_src = KBD_OUT / 'KeyboardCover.cpp'
kbd_cover_src.write_text((KITS / 'YudiKeyboardCover.cpp').read_text())
compile_cpp(kbd_cover_src, KBD_OUT / 'KeyboardCover.o', (
    '-I', str(KBD_OUT),
    '-I', str(hid_inc),
    '-I', str(KITS),
    '-idirafter', f'{macsdk}/System/Library/Frameworks/Kernel.framework/Versions/A/Headers',
    '-DXNU_TARGET_OS_OSX=1',
    '-mgeneral-regs-only',
))
hid_abi = json.loads(Path(__file__).resolve().with_name(f'hid-device-{BUILD}.json').read_text())
hid_slots = [(int(t, 16), int(d, 16)) for t, d in hid_abi['slots']]
hid_pure = {i for i, (t, _) in enumerate(hid_slots) if t == PURE_TARGET}
hid_bindings = {n: int(v, 16) + slide for n, v in hid_abi['bindings'].items()}
hid_by_div = {}
for i, (_, d) in enumerate(hid_slots):
    hid_by_div.setdefault(d, []).append(i)
hid_vtables = []
hid_slot_of = {}
for hid_obj in (HID_OUT / 'NativeHidInput.o', KBD_OUT / 'KeyboardCover.o'):
    hid_raw = hid_obj.read_bytes()
    hid_found = object_symbols(hid_raw)
    vtables = [n for n, _, k in hid_found if n.startswith('__ZTV') and k != 1 and '9MetaClassE' not in n]
    for vt_name in vtables:
        for i, entry in enumerate(object_vtable(hid_raw, hid_found, vt_name, len(hid_slots))):
            if entry and '11IOHIDDevice' in entry[0]:
                require(hid_slot_of.setdefault(entry[0], i) == i, f'{entry[0]}: one slot')
    for name in sorted({n for n, _, k in hid_found if k == 1 and '11IOHIDDevice' in n} - set(hid_bindings)):
        if name in hid_slot_of:
            slot = hid_slot_of[name]
        else:
            matches = hid_by_div.get(discriminator(name[1:]), [])
            require(len(matches) == 1, f'{name}: one original IOHIDDevice slot')
            slot = matches[0]
        require(slot not in hid_pure, f'{name}: not abstract')
        hid_bindings[name] = hid_slots[slot][0] + slide
    for vt_name in vtables:
        entries = object_vtable(hid_raw, hid_found, vt_name, len(hid_slots))
        require(all(entries), f'{vt_name}: {len(hid_slots)} IOHIDDevice entries')
        for i, (name, word) in enumerate(entries):
            require(word >> 63 and word >> 48 & 1 and word >> 49 & 3 == 0 and (word >> 32) & 0xffff == hid_slots[i][1],
                    f'{vt_name} slot {i} ({name}) diversity {hid_slots[i][1]:#x}')
            if '11IOHIDDevice' in name:
                require(hid_bindings.get(name) == hid_slots[i][0] + slide, f'{vt_name} slot {i} ({name}) original entry')
    hid_vtables += vtables
HID_DATA = {'__ZN11IOHIDDevice10gMetaClassE', '__ZTV11IOHIDDevice'}
hid_text, hid_addrs = '.text\n.p2align 2\n', ''
for name, va in sorted(hid_bindings.items()):
    if name in HID_DATA:
        hid_addrs += f'.globl {name}\n.set {name}, {va:#x}\n'
    else:
        hid_addrs += f'.globl {name}.original\n.set {name}.original, {va:#x}\n'
        hid_text += f'.globl {name}\n{name}:\n bti c\n b {name}.original\n'
(HID_OUT / 'hid-bindings.S').write_text(hid_text)
(HID_OUT / 'hid-addresses.S').write_text(hid_addrs)
for stem in ('hid-bindings', 'hid-addresses'):
    run(['xcrun', 'clang', '-target', TRIPLE, '-isysroot', sdk, '-c', HID_OUT / (stem + '.S'), '-o', HID_OUT / (stem + '.o')])
hid_late = HID_OUT / 'NativeHidInput.late.o'
run([llvm / 'llvm-objcopy', '--remove-section=__DATA,__mod_init_func', '--globalize-symbol=__GLOBAL__sub_I_NativeHidInput.cpp',
     HID_OUT / 'NativeHidInput.o', hid_late])
kbd_late = KBD_OUT / 'KeyboardCover.late.o'
run([llvm / 'llvm-objcopy', '--remove-section=__DATA,__mod_init_func', '--globalize-symbol=__GLOBAL__sub_I_KeyboardCover.cpp',
     KBD_OUT / 'KeyboardCover.o', kbd_late])

# Patch KeyboardProbe.cpp for SM8475 (yudi): QUP1 SE5 (i2c@a94000, SPI 358), GCC 0x62008, TLMM pins 46/42/83/48/49/50/10/23, internal-flash nanosic,803
kbp_src = KBD_OUT / 'KeyboardProbe.cpp'
kbp_txt = (KITS / 'KeyboardProbe.cpp').read_text()
kbp_txt = apply_replacements(kbp_txt, KBP_REPLS, 'KeyboardProbe.cpp')
kbp_src.write_text(kbp_txt)
compile_cpp(kbp_src, KBD_OUT / 'KeyboardProbe.o', (
    '-I', str(KBD_OUT), '-I', str(KITS), '-DXNU_TARGET_OS_OSX=1', '-mgeneral-regs-only',
    '-Wno-unused-function', '-Wno-unused-variable', '-Wno-unused-const-variable'
))
print('Keyboard: compiled SM8475 yudi Nanosic 803 magnetic keyboard + trackpad (QUP1 SE5 @ 0xa94000, SPI 358)')

compile_cpp(KITS / 'HidInputProbe.cpp', HID_OUT / 'HidInputProbe.o', ('-DXNU_TARGET_OS_OSX=1', '-mgeneral-regs-only'))
compile_cpp(KITS / 'YudiTouchProbe.cpp', HID_OUT / 'YudiTouchProbe.o', ('-mgeneral-regs-only',))
btn_src = HID_OUT / 'ButtonProbe.cpp'
btn_txt = apply_replacements((KITS / 'ButtonProbe.cpp').read_text(), BTN_REPLS, 'ButtonProbe.cpp')
btn_src.write_text(btn_txt)
compile_cpp(btn_src, HID_OUT / 'ButtonProbe.o', ('-I', str(KITS), '-DXNU_TARGET_OS_OSX=1', '-mgeneral-regs-only'))

# SM8475 (yudi) Platform Deep Sleep (lid GPIO 10 + power key SPMI PDC pin 1 / SPI 481).
# capep.dts pinctrl@f000000: 210 GPIOs, summary SPI 208 (0xd0), qcom,gpios-reserved = 28..31 AND 36..39.
SLEEP_OUT = OUT / 'yudi-sleep'
SLEEP_OUT.mkdir(parents=True, exist_ok=True)
sleep_h = (KITS / 'ShengSleep.h').read_text()
require('#define SHENG_SLEEP_LID_GPIO 171u' in sleep_h, 'ShengSleep.h missing SHENG_SLEEP_LID_GPIO 171u')
require('!(gpio >= SHENG_SLEEP_RESERVED_FIRST && gpio < SHENG_SLEEP_RESERVED_FIRST + SHENG_SLEEP_RESERVED_COUNT);' in sleep_h,
        'ShengSleep.h missing sheng_sleep_pin_usable reserved check')
sleep_h = sleep_h.replace('#define SHENG_SLEEP_LID_GPIO 171u', '#define SHENG_SLEEP_LID_GPIO 10u', 1)
sleep_h = sleep_h.replace(
    '!(gpio >= SHENG_SLEEP_RESERVED_FIRST && gpio < SHENG_SLEEP_RESERVED_FIRST + SHENG_SLEEP_RESERVED_COUNT);',
    '!(gpio >= 28u && gpio < 32u) && !(gpio >= SHENG_SLEEP_RESERVED_FIRST && gpio < SHENG_SLEEP_RESERVED_FIRST + SHENG_SLEEP_RESERVED_COUNT);',
    1,
)
(SLEEP_OUT / 'ShengSleep.h').write_text(sleep_h)
compile_cpp(KITS / 'ShengSleep.cpp', SLEEP_OUT / 'ShengSleep.o',
            ('-I', str(SLEEP_OUT), '-I', str(KITS), '-DXNU_TARGET_OS_OSX=1', '-mgeneral-regs-only'))
print('Sleep: compiled SM8475 ShengSleep.o (lid GPIO 10, reserved GPIOs 28..31 & 36..39 skipped)')

touch_fw_path = DEVICE / 'firmware/novatek/novatek_nt36532_m80_fw_csot.bin'
if os.environ.get('YUDI_PLACEHOLDER_FW') == '1' and not touch_fw_path.is_file():
    touch_fw_bytes = b'YUDI_OSS_PLACEHOLDER_NVT_245760!' + b'\x00' * (245760 - 32)
    print('Using 245760-byte open-source placeholder for native_touch_firmware (inject locally before prelink)')
else:
    require(touch_fw_path.is_file(), f'Missing yudi Novatek touch firmware at {touch_fw_path}')
    touch_fw_bytes = touch_fw_path.read_bytes()
    require(hashlib.sha256(touch_fw_bytes).hexdigest() == 'ae80f4f83041fb763293acc4cde7f656fcbacc5b566c3fe64f362dd8c8d7aae4',
            'novatek_nt36532_m80_fw_csot.bin sha256 mismatch')
(HID_OUT / 'NvtFirmware.c').write_text(
    '/* Xiaomi yudi OEM Novatek NT36532 firmware */\n#include <stdint.h>\n'
    f'const uint32_t native_touch_firmware_size = {len(touch_fw_bytes)};\n'
    f'__attribute__((section("__DATA,__firmware"))) const uint8_t native_touch_firmware[{len(touch_fw_bytes)}] = {{'
    + ','.join(str(b) for b in touch_fw_bytes) + '};\n'
)
compile_c(HID_OUT / 'NvtFirmware.c', HID_OUT / 'NvtFirmware.o')
print(f'HID+Touch+Buttons: {len(hid_bindings)} IOHIDDevice bindings, NT36532 fw={len(touch_fw_bytes)} B')

# 3e. SM8475 (yudi) Dual KTZ8866 Backlight (QUP0 SE1 @ 0x984000 + QUP0 SE5 @ 0x994000) + GeniI2c
BL_OUT = OUT / 'yudi-backlight'
BL_OUT.mkdir(parents=True, exist_ok=True)
compile_c(KITS / 'GeniI2c.c', BL_OUT / 'GeniI2c.o')
compile_cpp(KITS / 'BacklightProbe.cpp', BL_OUT / 'BacklightProbe.o', ('-I', str(KITS), '-mgeneral-regs-only'))
compile_cpp(KITS / 'YudiPanelEsd.cpp', BL_OUT / 'YudiPanelEsd.o', ('-I', str(KITS), '-mgeneral-regs-only'))

bl_src = BL_OUT / 'AppleARMBacklight.cpp'
bl_txt = (KITS / 'AppleARMBacklight.cpp').read_text()
bl_txt = apply_replacements(bl_txt, BL_REPLS, 'AppleARMBacklight.cpp')
bl_src.write_text(bl_txt)

compile_cpp(bl_src, BL_OUT / 'AppleARMBacklight.o', ('-I', str(KITS), '-DXNU_TARGET_OS_OSX=1', '-mgeneral-regs-only', '-Wno-unused-function'))
bl_late = BL_OUT / 'AppleARMBacklight.late.o'
run([llvm / 'llvm-objcopy', '--remove-section=__DATA,__mod_init_func', '--globalize-symbol=__GLOBAL__sub_I_AppleARMBacklight.cpp',
     BL_OUT / 'AppleARMBacklight.o', bl_late])
print('Backlight: compiled SM8475 yudi dual KTZ8866 (SE1 0x984000 + SE5 0x994000, poll-only + Port 0 diag)')

# 3f. SM8475 (yudi) USB-C Device (AppleUSBXDCI) + Host (AppleUSBXHCI) via QcomDwc3 + NXP eusb2_repeater@4f
USB_SRC = DEVICE / 'drivers/QcomDwc3'
require((USB_SRC / 'QcomDwc3.cpp').is_file(), f'Missing {USB_SRC / "QcomDwc3.cpp"}')
USB_OUT = OUT / 'yudi-usb'
USB_OUT.mkdir(parents=True, exist_ok=True)
compile_c(KITS / 'QcomRpmh.c', USB_OUT / 'QcomRpmh.o')

usb_abi = json.loads(Path(__file__).resolve().with_name(f'usb-xdci-{BUILD}.json').read_text())
usb_slots = [(int(t, 16), int(d, 16)) for t, d in usb_abi['slots']]
usb_methods = {int(k): v for k, v in usb_abi['methods'].items()}
usb_pure = {i for i, (t, _) in enumerate(usb_slots) if t == PURE_TARGET}
usb_names = ({int(k): v for k, v in usb_abi['macros'].items()} if 'macros' in usb_abi else
             {179: 'XDCI_KEEP_CONFIGURATIONS', 227: 'XDCI_DESIRED_POWER', 267: 'XDCI_TRANSPORT_ACTIVE', 268: 'XDCI_POWER_ON',
              269: 'XDCI_POWER_OFF', 270: 'XDCI_PARAMETERS', 275: 'XDCI_CONTROLLER_RESET', 277: 'XDCI_PERIODIC_USAGE',
              278: 'XDCI_PERIODIC_SET'})
usb_header = '// Generated from reviewed AppleUSBXDCI fixture\n#pragma once\n#include <IOKit/IOService.h>\n'
for slot, macro in usb_names.items():
    usb_header += f'#define {macro} {usb_methods[slot]["name"]}\n'
usb_header += f'''class AppleUSBXDCI : public IOService {{
 OSDeclareAbstractStructors(AppleUSBXDCI)
 unsigned char originalPrivate[{usb_abi['instance_size']}-sizeof(IOService)];
public:
 void free() override;
 bool init(OSDictionary *properties=nullptr) override;
 IOReturn setProperties(OSObject *) override;
 bool start(IOService *) override;
 void stop(IOService *) override;
 bool terminate(IOOptionBits options=0) override;
 IOWorkLoop *getWorkLoop() const override;
 IOReturn callPlatformFunction(const OSSymbol *,bool,void *,void *,void *,void *) override;
 IOReturn setPowerState(unsigned long,IOService *) override;
 unsigned long maxCapabilityForDomainState(IOPMPowerFlags) override;
 unsigned long initialPowerStateForDomainState(IOPMPowerFlags) override;
 IOReturn powerStateWillChangeTo(IOPMPowerFlags,unsigned long,IOService *) override;
 IOReturn powerStateDidChangeTo(IOPMPowerFlags,unsigned long,IOService *) override;
'''
for i in range(usb_abi.get('base_slots', 168), len(usb_slots)):
    m = usb_methods[i]
    suffix = '=0' if i in usb_pure else ''
    usb_header += f' virtual {m["returns"]} {m["name"]}({m["parameters"]}){suffix};\n'
usb_header += f'}};\nstatic_assert(sizeof(AppleUSBXDCI)=={usb_abi["instance_size"]},"Original controller instance size");\n'
(USB_OUT / 'OriginalUsbXdciABI.h').write_text(usb_header)

xhci_abi = json.loads(Path(__file__).resolve().with_name(f'usb-xhci-{BUILD}.json').read_text())
xhci_slots = [(int(t, 16), int(d, 16)) for t, d in xhci_abi['slots']]
xhci_methods = {int(k): v for k, v in xhci_abi['methods'].items()}
xhci_names = ({int(k): v for k, v in xhci_abi['macros'].items()} if 'macros' in xhci_abi else
              {188: 'XHCI_DESIRED_POWER', 315: 'XHCI_READ64', 317: 'XHCI_WRITE64'})
xhci_header = '// Generated from reviewed AppleUSBXHCI fixture\n#pragma once\n#include <IOKit/IOService.h>\n'
for slot, macro in xhci_names.items():
    xhci_header += f'#define {macro} {xhci_methods[slot]["name"]}\n'
xhci_header += f'''class AppleUSBXHCI : public IOService {{
 OSDeclareAbstractStructors(AppleUSBXHCI)
 unsigned char originalPrivate[{xhci_abi['instance_size']}-sizeof(IOService)];
public:
 void free() override;
 bool init(OSDictionary *properties=nullptr) override;
 IOReturn setProperties(OSObject *) override;
 bool didTerminate(IOService *,IOOptionBits,bool *) override;
 void systemWillShutdown(IOOptionBits) override;
 void registerService(IOOptionBits options=0) override;
 bool start(IOService *) override;
 void stop(IOService *) override;
 bool open(IOService *,IOOptionBits options=0,void *arg=nullptr) override;
 void close(IOService *,IOOptionBits options=0) override;
 bool handleOpen(IOService *,IOOptionBits,void *) override;
 void handleClose(IOService *,IOOptionBits) override;
 bool handleIsOpen(const IOService *) const override;
 bool terminate(IOOptionBits options=0) override;
 bool matchPropertyTable(OSDictionary *,SInt32 *) override;
 bool attach(IOService *) override;
 IOWorkLoop *getWorkLoop() const override;
 IOReturn message(UInt32,IOService *,void *arg=nullptr) override;
 void PMstop() override;
 IOReturn setPowerState(unsigned long,IOService *) override;
 unsigned long maxCapabilityForDomainState(IOPMPowerFlags) override;
 unsigned long initialPowerStateForDomainState(IOPMPowerFlags) override;
 IOReturn powerStateWillChangeTo(IOPMPowerFlags,unsigned long,IOService *) override;
 IOReturn powerStateDidChangeTo(IOPMPowerFlags,unsigned long,IOService *) override;
'''
for i in range(xhci_abi.get('base_slots', 168), len(xhci_slots)):
    m = xhci_methods[i]
    xhci_header += f' virtual {m["returns"]} {m["name"]}({m["parameters"]});\n'
xhci_header += f'}};\nstatic_assert(sizeof(AppleUSBXHCI)=={xhci_abi["instance_size"]},"Original controller instance size");\n'
(USB_OUT / 'OriginalUsbXhciABI.h').write_text(xhci_header)

# Patch QcomDwc3.cpp for SM8475 (yudi): cmd-db 0x80860000, SID 0x00, TCS 4, SM8475 rails/GCC/NXP repeater@4f/eUSB2 PHY/safe SMMU bank
dwc_src = USB_OUT / 'QcomDwc3.cpp'
dwc_txt = (USB_SRC / 'QcomDwc3.cpp').read_text()
dwc_txt = apply_replacements(dwc_txt, DWC_REPLS, 'QcomDwc3.cpp')
dwc_src.write_text(dwc_txt)

usb_flags = ('-I', str(USB_OUT), '-I', str(USB_SRC), '-I', str(KITS), '-Wno-unused-function', '-Wno-unused-const-variable')
compile_cpp(dwc_src, USB_OUT / 'QcomDwc3.o', usb_flags)
compile_cpp(KITS / 'YudiUsbCdc.cpp', USB_OUT / 'YudiUsbCdc.o', ('-I', str(KITS), '-mgeneral-regs-only'))
usb_probe_src = USB_OUT / 'UsbProbe.cpp'
usb_probe_txt = (KITS / 'UsbProbe.cpp').read_text()
usb_probe_txt = usb_probe_txt.replace(
    'extern "C" void qcom_dwc3_host_load(int);',
    'extern "C" void qcom_dwc3_host_load(int);\n'
    'extern "C" void yudi_usb_cdc_run(void);\n'
    'extern "C" int boot_reset_probe(char *, unsigned);\n'
    'extern "C" int boot_reset_mark_bootloader(char *, unsigned);',
    1
)
usb_probe_txt = usb_probe_txt.replace(
    '    IOSleep(3000);\n',
    '    unsigned usbDelay = 3000;\n'
    '    PE_parse_boot_argn("usb-delay", &usbDelay, sizeof usbDelay);\n'
    '    if (usbDelay > 60000) usbDelay = 60000;\n'
    '    unsigned markFb = 0;\n'
    '    if (PE_parse_boot_argn("boot-fastboot", &markFb, sizeof markFb) && markFb) {\n'
    '        char pbuf[200] = {}, mbuf[80] = {};\n'
    '        int prc = boot_reset_probe(pbuf, sizeof pbuf);\n'
    '        int mrc = (prc == 0) ? boot_reset_mark_bootloader(mbuf, sizeof mbuf) : -1;\n'
    '        IOLog("[YUDI-FASTBOOT] probe=%d (%s) mark=%d (%s)\\n", prc, pbuf, mrc, mbuf);\n'
    '    }\n'
    '    IOSleep(usbDelay);\n'
    '    unsigned yudiCdc = 0;\n'
    '    if (PE_parse_boot_argn("yudi-cdc", &yudiCdc, sizeof yudiCdc) && yudiCdc) {\n'
    '        yudi_usb_cdc_run();\n'
    '        thread_terminate(current_thread());\n'
    '    }\n',
    1
)
usb_probe_txt = usb_probe_txt.replace(
    '    unsigned enabled = 0;\n    if (!PE_parse_boot_argn("usb", &enabled, sizeof enabled) || !enabled) return;',
    '    unsigned enabled = 0, yudiCdc = 0;\n    PE_parse_boot_argn("usb", &enabled, sizeof enabled);\n    PE_parse_boot_argn("yudi-cdc", &yudiCdc, sizeof yudiCdc);\n    if (!enabled && !yudiCdc) return;',
    1
)
usb_probe_old = '                qcom_dwc3_publish();\n'
usb_probe_new = (
    '                qcom_dwc3_publish();\n'
    '                IOLog("[YUDI-USB] stats st=%d id=0x%x gdsc=0x%x smmu=0x%x kext=0x%x start=%u pwr=%u dsts=0x%x dcfg=0x%x gctl=0x%x host=0x%x\\n",\n'
    '                      (int)native_usb_stats[0], native_usb_stats[1], native_usb_stats[5], native_usb_stats[7],\n'
    '                      native_usb_stats[21], native_usb_stats[19], native_usb_stats[20], native_usb_stats[15],\n'
    '                      native_usb_stats[16], native_usb_stats[17], native_usb_stats[46]);\n'
)
require(usb_probe_old in usb_probe_txt, 'UsbProbe.cpp missing qcom_dwc3_publish')
usb_probe_txt = usb_probe_txt.replace(usb_probe_old, usb_probe_new, 1)
usb_probe_txt = usb_probe_txt.replace(
    'if (loaded != kOSReturnSuccess && loaded != kOSKextReturnStartStopError) {native_usb_stats[0] = (uint32_t)-9; thread_terminate(current_thread());}',
    'IOLog("[YUDI-USB] AppleUSBXDCI load=0x%x\\n", (unsigned)loaded);\n'
    '        if (loaded != kOSReturnSuccess && loaded != kOSKextReturnStartStopError) {native_usb_stats[0] = (uint32_t)-9; thread_terminate(current_thread());}',
    1
)
usb_probe_src.write_text(usb_probe_txt)
compile_cpp(usb_probe_src, USB_OUT / 'UsbProbe.o', usb_flags)

usb_raw = (USB_OUT / 'QcomDwc3.o').read_bytes()
usb_found = object_symbols(usb_raw)
usb_bindings = {n: int(v, 16) + slide for n, v in usb_abi['bindings'].items()}
usb_vt = '__ZTV12QcomDwc3Xdci'
usb_entries = object_vtable(usb_raw, usb_found, usb_vt, len(usb_slots))
require(all(usb_entries), f'{usb_vt}: {len(usb_slots)} AppleUSBXDCI entries')
for i, (name, word) in enumerate(usb_entries):
    require(word >> 63 and word >> 48 & 1 and word >> 49 & 3 == 0 and (word >> 32) & 0xffff == usb_slots[i][1],
            f'{usb_vt} slot {i} ({name}) diversity {usb_slots[i][1]:#x}')
    if '12AppleUSBXDCI' in name:
        require(i not in usb_pure, f'{usb_vt} slot {i} abstract')
        require(usb_bindings.setdefault(name, usb_slots[i][0] + slide) == usb_slots[i][0] + slide, f'{name} address')
    elif not name.startswith(('__ZN12QcomDwc3Xdci', '__ZNK12QcomDwc3Xdci')):
        require(i < usb_abi.get('base_slots', 168), f'{usb_vt} slot {i} inherited')
usb_slot_by_div = {d: i for i, (_, d) in enumerate(usb_slots)}
for name in sorted({n for n, _, k in usb_found if k == 1 and '12AppleUSBXDCI' in n} - set(usb_bindings)):
    slot = usb_slot_by_div.get(discriminator(name[1:]))
    require(slot is not None and slot not in usb_pure, f'{name}: concrete AppleUSBXDCI slot')
    usb_bindings[name] = usb_slots[slot][0] + slide

xhci_bindings = {n: int(v, 16) + slide for n, v in xhci_abi['bindings'].items()}
xhci_vt = '__ZTV12QcomDwc3Xhci'
xhci_entries = object_vtable(usb_raw, usb_found, xhci_vt, len(xhci_slots))
require(all(xhci_entries), f'{xhci_vt}: {len(xhci_slots)} AppleUSBXHCI entries')
for i, (name, word) in enumerate(xhci_entries):
    require(word >> 63 and word >> 48 & 1 and word >> 49 & 3 == 0 and (word >> 32) & 0xffff == xhci_slots[i][1],
            f'{xhci_vt} slot {i} ({name}) diversity {xhci_slots[i][1]:#x}')
    if '12AppleUSBXHCI' in name:
        require(xhci_bindings.setdefault(name, xhci_slots[i][0] + slide) == xhci_slots[i][0] + slide, f'{name} address')
    elif not name.startswith(('__ZN12QcomDwc3Xhci', '__ZNK12QcomDwc3Xhci')):
        require(i < xhci_abi.get('base_slots', 168), f'{xhci_vt} slot {i} inherited')
XHCI_BASE = xhci_abi.get('base_slots', 168)
kernel_text = range(*(int(x, 16) for x in xhci_abi['kernel_text']))
xhci_io = {i for i, (t, _) in enumerate(xhci_slots[:XHCI_BASE]) if t not in kernel_text and i not in (0, 1, 7)}
for i in sorted(xhci_io):
    require('12AppleUSBXHCI' in xhci_entries[i][0] or 'QcomDwc3Xhci' in xhci_entries[i][0], f'{xhci_vt} slot {i} override')
xhci_slot_by_div = {d: i for i, (_, d) in enumerate(xhci_slots)}
for name in sorted({n for n, _, k in usb_found if k == 1 and '12AppleUSBXHCI' in n} - set(xhci_bindings)):
    slot = xhci_slot_by_div.get(discriminator(name[1:]))
    require(slot is not None, f'{name}: concrete AppleUSBXHCI slot')
    xhci_bindings[name] = xhci_slots[slot][0] + slide
usb_bindings.update(xhci_bindings)
USB_DATA = {'__ZN12AppleUSBXDCI10gMetaClassE', '__ZTV12AppleUSBXDCI', '__ZN12AppleUSBXHCI10gMetaClassE', '__ZTV12AppleUSBXHCI'}
usb_text, usb_addrs = '.text\n.p2align 2\n', ''
for name, va in sorted(usb_bindings.items()):
    if name in USB_DATA:
        usb_addrs += f'.globl {name}\n.set {name}, {va:#x}\n'
    else:
        usb_addrs += f'.globl {name}.original\n.set {name}.original, {va:#x}\n'
        usb_text += f'.globl {name}\n{name}:\n bti c\n b {name}.original\n'
(USB_OUT / 'usb-bindings.S').write_text(usb_text)
(USB_OUT / 'usb-addresses.S').write_text(usb_addrs)
for stem in ('usb-bindings', 'usb-addresses'):
    run(['xcrun', 'clang', '-target', TRIPLE, '-isysroot', sdk, '-c', USB_OUT / (stem + '.S'), '-o', USB_OUT / (stem + '.o')])
usb_late = USB_OUT / 'QcomDwc3.late.o'
run([llvm / 'llvm-objcopy', '--remove-section=__DATA,__mod_init_func', '--globalize-symbol=__GLOBAL__sub_I_QcomDwc3.cpp',
     USB_OUT / 'QcomDwc3.o', usb_late])
print(f'USB: {len(usb_bindings)} original bindings, {usb_vt} and {xhci_vt} verified')

# 3g. SM8475 (yudi) 3-Cluster EPSS CPU Frequency Governor + L3 DCVS (4xA510 + 3xA710 + 1xX2)
CF_OUT = OUT / 'yudi-cpufreq'
CF_OUT.mkdir(parents=True, exist_ok=True)
cf_src = CF_OUT / 'CpuFreqProbe.cpp'
cf_txt = (KITS / 'CpuFreqProbe.cpp').read_text()
cf_txt = apply_replacements(cf_txt, CF_REPLS, 'CpuFreqProbe.cpp')
cf_src.write_text(cf_txt)

# SM8475 (yudi) real TSENS v2 thermal sensor driver (2 controllers: 0x0c263000/0x0c222000 + 0x0c265000/0x0c223000)
th_hdr = CF_OUT / 'ThermalProbe.h'
th_htxt = (KITS / 'ThermalProbe.h').read_text()
th_htxt = apply_replacements(th_htxt, TH_HREPLS, 'ThermalProbe.h')
th_hdr.write_text(th_htxt)

th_src = CF_OUT / 'ThermalProbe.cpp'
th_txt = (KITS / 'ThermalProbe.cpp').read_text()
th_txt = apply_replacements(th_txt, TH_REPLS, 'ThermalProbe.cpp')
th_src.write_text(th_txt)

compile_cpp(cf_src, CF_OUT / 'CpuFreqProbe.o', ('-I', str(CF_OUT), '-I', str(KITS), '-mgeneral-regs-only', '-Wno-unused-function'))
compile_cpp(th_src, CF_OUT / 'ThermalProbe.o', ('-I', str(CF_OUT), '-I', str(KITS), '-mgeneral-regs-only', '-Wno-unused-function'))

# SM8475 (yudi) DPU 8.0 read-only timing & pipe inspector (DisplayTimingProbe.cpp, dpu=1/2)
# SM8475 MDP range is 0xae01000+0x83000 and has 8 SSPP pipes (4 VIG + 4 DMA; no DMA4/DMA5 at 0x2c000/0x2e000).
dpu_src = CF_OUT / 'DisplayTimingProbe.cpp'
dpu_txt = (KITS / 'DisplayTimingProbe.cpp').read_text()
require('IOSleep(150000);' in dpu_txt, 'DisplayTimingProbe.cpp missing IOSleep(150000)')
require('kMdpBytes = 0x8f000;' in dpu_txt, 'DisplayTimingProbe.cpp missing kMdpBytes')
require('for (unsigned p = 0; p < 10; ++p) {' in dpu_txt, 'DisplayTimingProbe.cpp missing 10-pipe loop')
dpu_txt = dpu_txt.replace('IOSleep(150000);', 'IOSleep(15000);', 1)
dpu_txt = dpu_txt.replace('kMdpBytes = 0x8f000;', 'kMdpBytes = 0x83000;', 1)
dpu_txt = dpu_txt.replace('for (unsigned p = 0; p < 10; ++p) {', 'for (unsigned p = 0; p < 8; ++p) {', 1)
dpu_src.write_text(dpu_txt)
compile_cpp(dpu_src, CF_OUT / 'DisplayTimingProbe.o', ('-I', str(KITS), '-mgeneral-regs-only', '-Wno-unused-function'))
compile_cpp(KITS / 'YudiDpuVblank.cpp', CF_OUT / 'YudiDpuVblank.o', ('-I', str(KITS), '-mgeneral-regs-only', '-Wno-unused-function'))
print('CpuFreq+Thermal+DPU: compiled SM8475 3-cluster EPSS governor + L3 DCVS + 2xTSENS v2 + DPU 8.0 inspector')

# SM8475 (yudi) ADSP (PAS 1, no PAS 36 DTB) + GLINK + PMIC Battery (IOPMPowerSource)
# Dual-source verified against stock yudi capep.dts & PongAdsp.cpp:
#   SMEM=0x80900000+0x200000, TCSR mutex=0x1f40000+3*0x1000, IPCC=0x0ed18000 (SPI 229),
#   AOSS QMP=0xc300000, Apps RSC DRV2=0x17a20000 (TCS+0xd00, SPI 5), cmd-db=0x80860000+0x20000,
#   adsp_region=0x9fd00000+0x3100000 (PAS 1), SMP2P in=443 out=429, GLINK=478/479/480.
# Firmware is read live from the device's own UFS modem_a/modem_b FAT partition ("modem:adsp") via AdspFirmware.c.
ADSP_OUT = OUT / 'adsp-battery'
ADSP_OUT.mkdir(parents=True, exist_ok=True)
smmu_byp = (KITS / 'SmmuBypass.h').read_text()
(ADSP_OUT / 'SmmuBypass.h').write_text(apply_replacements(smmu_byp, SMMU_BYPASS_H_REPLS, 'SmmuBypass.h'))
adsp_src = ADSP_OUT / 'AdspProbe.cpp'
adsp_txt = (KITS / 'AdspProbe.cpp').read_text()
adsp_txt = apply_replacements(adsp_txt, ADSP_REPLS, 'AdspProbe.cpp')
adsp_src.write_text(adsp_txt)

# Patch QcomQmp.h / QcomQmp.c for mainline Linux qcom_aoss.c QMP_MSG_LEN = 64 (0x40, fixing 0x64=100B hex/dec typo) + readback before kick
qmp_h = (KITS / 'QcomQmp.h').read_text()
require('#define QCOM_QMP_MESSAGE 0x64u' in qmp_h, 'QcomQmp.h missing QCOM_QMP_MESSAGE 0x64u')
(ADSP_OUT / 'QcomQmp.h').write_text(qmp_h.replace('#define QCOM_QMP_MESSAGE 0x64u', '#define QCOM_QMP_MESSAGE 0x40u', 1))
qmp_c = (KITS / 'QcomQmp.c').read_text()
require('r[q->box / 4] = QCOM_QMP_MESSAGE;\n    kick(q);' in qmp_c, 'QcomQmp.c missing kick anchor')
(ADSP_OUT / 'QcomQmp.c').write_text(qmp_c.replace(
    'r[q->box / 4] = QCOM_QMP_MESSAGE;\n    kick(q);',
    'r[q->box / 4] = QCOM_QMP_MESSAGE;\n    barrier();\n    (void)r[q->box / 4];\n    kick(q);', 1))

# Patch AdspFirmware.c with read-only yudi_modem_probe() to inspect QCA6490/WCN6855 firmware paths in modem_a FAT
fw_c = (KITS / 'AdspFirmware.c').read_text()
fw_c += '''
int yudi_modem_probe(char *out, size_t cap)
{
    if (!out || !cap) return -22;
    out[0] = 0;
    int rc = mountPartition();
    if (rc) { snprintf(out, cap, "mount fail rc=%d", rc); return rc; }
    static const char *const kPaths[] = {
        "image/qca6490/amss20.bin", "image/qca6490/amss.bin", "image/qca6490/m3.bin",
        "image/qca6490/regdb.bin", "image/qca6490/bdwlan.elf", "image/qca6490/board-2.bin",
        "image/amss20.bin", "image/amss.bin", "image/m3.bin", "image/regdb.bin",
        "image/bdwlan.elf", "image/wlanmdsp.mbn", "image/adsp.mdt", "image/cdsp.mdt"
    };
    size_t pos = 0;
    int found = 0;
    for (unsigned i = 0; i < sizeof(kPaths) / sizeof(kPaths[0]); ++i) {
        FatFile f;
        if (fat_open(gVolume, kPaths[i], &f) == FatOk) {
            ++found;
            if (pos + 1 < cap) {
                int w = snprintf(out + pos, cap - pos, "%s%s=%u", pos ? " " : "", kPaths[i] + 6, f.size);
                if (w > 0) pos += (size_t)w < cap - pos ? (size_t)w : cap - pos - 1;
            }
        }
    }
    if (!found) snprintf(out, cap, "none of 13 known paths found");
    return found > 0 ? 0 : -2;
}

int yudi_modem_read_file(const char *relpath, uint8_t **data, size_t *size)
{
    if (!relpath || !data || !size) return -22;
    *data = NULL;
    *size = 0;
    int rc = mountPartition();
    if (rc) return -rc;
    FatFile f;
    rc = fat_open(gVolume, relpath, &f);
    if (rc != FatOk) return -2;
    if (f.directory || !f.size || f.size > 16u * 1024u * 1024u) return -22;
    uint8_t *buf = IOMallocData(f.size);
    if (!buf) return -12;
    if (fat_read(gVolume, &f, 0, buf, f.size) != FatOk) {
        IOFreeData(buf, f.size);
        return -5;
    }
    *data = buf;
    *size = f.size;
    return 0;
}
'''
(ADSP_OUT / 'AdspFirmware.c').write_text(fw_c)

compile_cpp(adsp_src, ADSP_OUT / 'AdspProbe.o', ('-I', str(ADSP_OUT), '-I', str(KITS), '-DXNU_TARGET_OS_OSX=1', '-mgeneral-regs-only', '-Wno-unused-function'))
compile_cpp(KITS / 'YudiHwProbe.cpp', ADSP_OUT / 'YudiHwProbe.o', ('-I', str(ADSP_OUT), '-I', str(KITS), '-DXNU_TARGET_OS_OSX=1', '-mgeneral-regs-only', '-Wno-unused-function'))
compile_cpp(KITS / 'YudiCdspService.cpp', ADSP_OUT / 'YudiCdspService.o', ('-I', str(ADSP_OUT), '-I', str(KITS), '-DXNU_TARGET_OS_OSX=1', '-mgeneral-regs-only', '-Wno-unused-function'))
cdsp_svc_late = ADSP_OUT / 'YudiCdspService.late.o'
run([llvm / 'llvm-objcopy', '--remove-section=__DATA,__mod_init_func', '--globalize-symbol=__GLOBAL__sub_I_YudiCdspService.cpp',
     ADSP_OUT / 'YudiCdspService.o', cdsp_svc_late])
print('NPU: compiled SM8475 Hexagon v69 CDSP NPU (PAS 18 + Stage-1 SMMU zero-copy tensors + YudiCdspNpuUserClient)')

# Track 1: SM8475 read-only battery driver (YudiBattmgr + YudiBatteryProbe + YudiBattery.late.o)
BATT_OUT = OUT / 'yudi-battery'
BATT_OUT.mkdir(parents=True, exist_ok=True)
compile_c(KITS / 'YudiBattmgr.c', BATT_OUT / 'YudiBattmgr.o', extra=('-I', str(KITS)))
compile_cpp(KITS / 'YudiBatteryProbe.cpp', BATT_OUT / 'YudiBatteryProbe.o', ('-I', str(KITS), '-DXNU_TARGET_OS_OSX=1', '-mgeneral-regs-only', '-Wno-unused-function'))
compile_cpp(KITS / 'YudiBattery.cpp', BATT_OUT / 'YudiBattery.o', ('-I', str(KITS), '-DXNU_TARGET_OS_OSX=1', '-mgeneral-regs-only', '-Wno-unused-function'))
batt_late = BATT_OUT / 'YudiBattery.late.o'
run([llvm / 'llvm-objcopy', '--remove-section=__DATA,__mod_init_func', '--globalize-symbol=__GLOBAL__sub_I_YudiBattery.cpp',
     BATT_OUT / 'YudiBattery.o', batt_late])

# Track 3: SM8475 8x CS35L43 + 4x DMIC audio stack (YudiAudioProbe + ShengAudioService.late.o)
AUDIO_OUT = OUT / 'yudi-audio'
AUDIO_OUT.mkdir(parents=True, exist_ok=True)
compile_c(KITS / 'YudiCs35l43.c', AUDIO_OUT / 'YudiCs35l43.o', extra=('-I', str(KITS)))
compile_c(KITS / 'YudiAudioReach.c', AUDIO_OUT / 'YudiAudioReach.o', extra=('-I', str(KITS)))
compile_c(KITS / 'ShengGpr.c', AUDIO_OUT / 'ShengGpr.o', extra=('-I', str(KITS)))
compile_cpp(KITS / 'YudiAudioProbe.cpp', AUDIO_OUT / 'YudiAudioProbe.o', ('-I', str(KITS), '-DXNU_TARGET_OS_OSX=1', '-mgeneral-regs-only', '-Wno-unused-function'))
compile_cpp(KITS / 'ShengAudioService.cpp', AUDIO_OUT / 'ShengAudioService.o', ('-I', str(KITS), '-DXNU_TARGET_OS_OSX=1', '-mgeneral-regs-only', '-Wno-unused-function'))
audio_late = AUDIO_OUT / 'ShengAudioService.late.o'
run([llvm / 'llvm-objcopy', '--remove-section=__DATA,__mod_init_func', '--globalize-symbol=__GLOBAL__sub_I_ShengAudioService.cpp',
     AUDIO_OUT / 'ShengAudioService.o', audio_late])

# Track 2: SM8475 QCA6490 Wi-Fi platform (reads firmware live from UFS modem_a; optional ath11k + WifiNet)
WIFI_OUT = OUT / 'yudi-wifi'
WIFI_OUT.mkdir(parents=True, exist_ok=True)
wifi_objs = []
ath11k_obj_env = os.environ.get('YUDI_ATH11K_OBJ', '').strip()
ath12k_inc_env = os.environ.get('YUDI_ATH12K_INC', '').strip()
wifi_flags = ['-I', str(KITS), '-I', str(ROOT / 'kits/ArmSmmu4K'), '-DXNU_TARGET_OS_OSX=1', '-mgeneral-regs-only', '-Wno-unused-function']
if ath11k_obj_env and Path(ath11k_obj_env).is_file() and ath12k_inc_env and (Path(ath12k_inc_env) / 'nw_abi.h').is_file():
    wifi_flags += ['-DYUDI_WIFI_ATH11K_LINKED=1', '-I', ath12k_inc_env]
    compile_cpp(KITS / 'WifiNet.cpp', WIFI_OUT / 'WifiNet.o',
                ('-I', str(KITS), '-I', ath12k_inc_env, '-DXNU_TARGET_OS_OSX=1', '-mgeneral-regs-only', '-Wno-unused-function'))
    wifinet_late = WIFI_OUT / 'WifiNet.late.o'
    run([llvm / 'llvm-objcopy', '--remove-section=__DATA,__mod_init_func', '--globalize-symbol=__GLOBAL__sub_I_WifiNet.cpp',
         WIFI_OUT / 'WifiNet.o', wifinet_late])
    wifi_objs.extend([wifinet_late, Path(ath11k_obj_env)])
    print(f'Wi-Fi: linking full QCA6490 ath11k ({ath11k_obj_env}) + Darwin27 WifiNet.late.o')
else:
    print('Wi-Fi: compiling YudiWifiPlatform (modem_a live loader + PCIe0/SMMU; set YUDI_ATH11K_OBJ + YUDI_ATH12K_INC for full ath11k)')
compile_cpp(KITS / 'YudiWifiPlatform.cpp', WIFI_OUT / 'YudiWifiPlatform.o', tuple(wifi_flags))
wifi_objs.insert(0, WIFI_OUT / 'YudiWifiPlatform.o')

adsp_c_objs = []
for stem in ('QcomMdt', 'FatVolume', 'QcomQrtr', 'ShengQrtr', 'QcomSmem', 'QcomSmp2p', 'QcomGlink'):
    obj_c = ADSP_OUT / f'{stem}.o'
    compile_c(KITS / f'{stem}.c', obj_c)
    adsp_c_objs.append(obj_c)
compile_c(ADSP_OUT / 'QcomQmp.c', ADSP_OUT / 'QcomQmp.o', extra=('-I', str(ADSP_OUT), '-I', str(KITS)))
adsp_c_objs.append(ADSP_OUT / 'QcomQmp.o')
compile_c(ADSP_OUT / 'AdspFirmware.c', ADSP_OUT / 'AdspFirmware.o', 'bsd/DEVELOPMENT/kern_exec.o.json', extra=('-I', str(KITS)))
adsp_c_objs.append(ADSP_OUT / 'AdspFirmware.o')

# Track 4 (opt-in bluetooth=1): SM8475 WCN6855 Bluetooth on QUP2 SE5 (hsuart0@0x894000, SPI 587/INTID 619, SID 0x483)
bt_objs = build_bluetooth(
    out_root=OUT,
    kits=KITS,
    qbt_dir=QBT_DIR,
    py_exe=sys.executable,
    run_fn=run,
    require_fn=require,
    compile_c_fn=compile_c,
    compile_cpp_fn=compile_cpp,
)

# Track 5: SM8475 Titan 680 CAMSS (Front Sony IMX596 + Rear Samsung S5KJN1) + pure-kernel Virtual UVC 1.1
cam_objs = build_camera(
    out_root=OUT,
    root_dir=ROOT,
    device_dir=DEVICE,
    kits_dir=KITS,
    cam_src_dir=CAM_DIR,
    abi_sha256=abi['kernelcache_sha256'],
    triple=TRIPLE,
    sdk=sdk,
    llvm_dir=llvm,
    slide=slide,
    py_exe=sys.executable,
    run_fn=run,
    require_fn=require,
    compile_cpp_fn=compile_cpp,
    object_symbols_fn=object_symbols,
    object_vtable_fn=object_vtable,
    discriminator_fn=discriminator,
)

print('Six-track build: ADSP+CDSP NPU (PAS 1 + PAS 18) + Battery + Audio (8xCS35L43+4xDMIC) + Wi-Fi + BT + Camera (IMX596+S5KJN1 UVC 1.1)')

# 4. Archive everything into libNativeLegacyDisplay.late.a
archive = OUT / 'libNativeLegacyDisplay.late.a'
archive.unlink(missing_ok=True)
run(['xcrun', 'ar', 'rcs', archive,
     late, OUT / 'original-bindings.o', OUT / 'original-addresses.o',
     OUT / 'LegacyDisplayProbe.o', OUT / 'LegacyDisplaySupport27.o', gop_late,
     OUT / 'KeyStoreProbe.o', keyevents_late,
     aes_late, AES_OUT / 'aes-bindings.o', AES_OUT / 'aes-addresses.o', AES_OUT / 'SoftwareAesProbe.o', AES_OUT / 'FairPlayIdentity.o',
     eth_late, ETH_OUT / 'eth-bindings.o', ETH_OUT / 'eth-addresses.o',
     GPU_OUT / 'GpuMemoryPool.o', GPU_OUT / 'GpuPowerProbe.o',
     hid_late, kbd_late, HID_OUT / 'hid-bindings.o', HID_OUT / 'hid-addresses.o',
     HID_OUT / 'HidInputProbe.o', HID_OUT / 'YudiTouchProbe.o', HID_OUT / 'ButtonProbe.o', SLEEP_OUT / 'ShengSleep.o', HID_OUT / 'NvtFirmware.o',
     KBD_OUT / 'Wn8030.o', KBD_OUT / 'YudiTrackpadMtFrame.o', KBD_OUT / 'KeyboardProbe.o',
     BL_OUT / 'GeniI2c.o', BL_OUT / 'BacklightProbe.o', BL_OUT / 'YudiPanelEsd.o', bl_late,
     USB_OUT / 'QcomRpmh.o', usb_late, USB_OUT / 'usb-bindings.o', USB_OUT / 'usb-addresses.o', USB_OUT / 'YudiUsbCdc.o', USB_OUT / 'UsbProbe.o',
     CF_OUT / 'CpuFreqProbe.o', CF_OUT / 'ThermalProbe.o', CF_OUT / 'DisplayTimingProbe.o', CF_OUT / 'YudiDpuVblank.o',
     ADSP_OUT / 'AdspProbe.o', ADSP_OUT / 'YudiHwProbe.o', cdsp_svc_late, *adsp_c_objs,
     BATT_OUT / 'YudiBattmgr.o', BATT_OUT / 'YudiBatteryProbe.o', batt_late,
     AUDIO_OUT / 'YudiCs35l43.o', AUDIO_OUT / 'YudiAudioReach.o', AUDIO_OUT / 'ShengGpr.o', AUDIO_OUT / 'YudiAudioProbe.o', audio_late,
     *wifi_objs, *bt_objs, *cam_objs])

sources = [
    ROOT / 'drivers/GopFramebuffer/NativeLegacyDisplay.cpp',
    ROOT / 'drivers/GopFramebuffer/NativeGOPPresenter.cpp',
    KITS / 'LegacyDisplayProbe.cpp',
    KITS / 'KeyStoreProbe.cpp',
    ROOT / 'drivers/AppleKeyStoreState/NativeKeyStoreEvents.cpp',
    ROOT / 'drivers/SoftwareAES/NativeAES.cpp',
    KITS / 'SoftwareAesProbe.cpp',
    ROOT / 'scripts' / ABI_PATH.name,
    ROOT / 'scripts' / f'software-aes-{BUILD}.json',
]
(OUT / 'build-report.json').write_text(json.dumps(dict(
    source_sha256={str(p.relative_to(ROOT)): sha(p) for p in sources if p.is_file()},
    generated_abi_sha256=sha(OUT / 'OriginalLegacyFramebufferABI.h'),
    kernelcache_sha256=abi['kernelcache_sha256'],
    compiled_object_sha256=sha(obj),
    archive_sha256=sha(archive),
    bindings={n: hex(v) for n, v in bindings.items()},
    virtual_entries=len(slots),
    owned_entries=owned,
    inherited_native_entries=native,
    original_bindings='fixed-collection-addresses',
    original_instructions_modified=False,
), indent=2) + '\n')

print(f'Built yudi LegacyDisplay+KeyStore+SoftwareAES archive: {archive} ({len(owned)} owned, {len(native)} native, {len(bindings)} bindings)')
