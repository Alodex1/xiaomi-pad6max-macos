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
from yudi_patches.cpufreq_thermal import CF_REPLS, TH_HREPLS, TH_REPLS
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
    nld_txt = nld_txt.replace('IODeviceMemory::withRange(0xae01000,0x8f000);', 'IODeviceMemory::withRange(0xae01000,0x83000);', 1)
require('IODeviceMemory::withRange(0xae01000,0x83000);' in nld_txt, 'NativeLegacyDisplay.cpp missing yudi MDP range 0x83000')

ROT_HELPER = '''static bool copyRotatedBgra(volatile void *dst,uint64_t dstLength,uint64_t dstStride,const void *src,uint64_t srcLength,uint64_t srcStride,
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
probe_src.write_text(probe_txt)
compile_cpp(probe_src, OUT / 'LegacyDisplayProbe.o')

support = OUT / 'LegacyDisplaySupport27.cpp'
support.write_text('''// SPDX-License-Identifier: BSD-2-Clause-Patent
#include <IOKit/IOMemoryDescriptor.h>
#include <libkern/c++/OSDictionary.h>
#include <libkern/c++/OSNumber.h>
extern "C" IOMemoryDescriptor *native_legacy_surface_descriptor(OSObject *);
extern "C" OSObject *native_legacy_surface_create(OSObject *,void *,OSDictionary *);
extern "C" IOReturn native_legacy_surface_allocate(OSObject *);
extern "C" uint64_t native_legacy_surface_width(OSObject *),native_legacy_surface_height(OSObject *);
extern "C" uint64_t native_legacy_surface_stride(OSObject *);
extern "C" uint32_t native_legacy_surface_format(OSObject *),native_legacy_surface_planes(OSObject *);
extern "C" OSObject *native_legacy_default_surface_create(OSObject *root,uint32_t width,uint32_t height) {
    if(!root || !width || !height || width>16384 || height>16384)return nullptr;
    const uint64_t stride=(uint64_t(width)*4+127)&~uint64_t(127);
    const uint64_t bytes=(stride*height+4095)&~uint64_t(4095);
    OSDictionary *properties=OSDictionary::withCapacity(6);
    if(!properties)return nullptr;
    const char *keys[]={"IOSurfaceWidth","IOSurfaceHeight","IOSurfaceBytesPerRow",
                        "IOSurfaceBytesPerElement","IOSurfacePixelFormat","IOSurfaceAllocSize"};
    const uint64_t values[]={width,height,stride,4,0x42475241,bytes};
    bool valid=true;
    for(unsigned i=0;i<6 && valid;++i) {
        OSNumber *number=OSNumber::withNumber(values[i],64);
        valid=number && properties->setObject(keys[i],number);
        if(number)number->release();
    }
    OSObject *surface=valid?native_legacy_surface_create(root,nullptr,properties):nullptr;
    properties->release();
    if(!surface){printf("yudi-fb: default surface factory failed\\n");return nullptr;}
    IOReturn status=native_legacy_surface_allocate(surface);
    IOMemoryDescriptor *memory=native_legacy_surface_descriptor(surface);
    valid=status==kIOReturnSuccess && memory && memory->getLength()>=bytes &&
          native_legacy_surface_width(surface)==width && native_legacy_surface_height(surface)==height &&
          native_legacy_surface_stride(surface)==stride && native_legacy_surface_format(surface)==0x42475241 &&
          native_legacy_surface_planes(surface)==0;
    printf("yudi-fb: default surface %p status 0x%x valid %u %ux%u stride %llu bytes %llu\\n",
           surface,status,valid,width,height,stride,bytes);
    if(!valid){surface->release();return nullptr;}
    return surface;
}
extern "C" uint64_t native_legacy_surface_allocation(OSObject *surface) {
    IOMemoryDescriptor *memory=native_legacy_surface_descriptor(surface);return memory?memory->getLength():0;
}
extern "C" {char boot_progress_ext[8][48];}
extern "C" int boot_progress_prepare_scanout(void) {return 1;}
extern "C" void boot_progress_cancel_scanout(void) {}
extern "C" void boot_progress_stage(const char *) {}
extern "C" int boot_progress_pulse_anchor(uintptr_t,uint64_t,unsigned,unsigned,unsigned) {return 0;}
/* Compatibility shims for UniXNU main (strong definitions so LC_DYLD_CHAINED_FIXUPS has 0 imports) */
extern "C" void *arm64_platform_idle_enter_hook = nullptr;
extern "C" void *arm64_platform_idle_resume_hook = nullptr;
extern "C" volatile uint32_t native_external_display_active = 0;
extern "C" volatile uint32_t sheng_system_sleeping = 0;
extern "C" bool native_dpu_ubwc_ready(void) { return false; }
extern "C" void native_dpu_set_scanout_slot(unsigned, uint64_t) {}
extern "C" bool native_dpu_retain_ubwc_companion(uint64_t, IOMemoryDescriptor **out_comp, uint32_t *, uint32_t *, uint32_t *, uint32_t *) { if (out_comp) *out_comp = nullptr; return false; }
extern "C" bool native_dpu_ubwc_companion_matches(uint64_t, const IOMemoryDescriptor *comp_desc, bool cur_active) { return !cur_active && !comp_desc; }
extern "C" void sheng_display_standby_notify(bool) {}
extern "C" bool sheng_display_standby_wait_awake(void) { return true; }
extern "C" int sheng_dpu_vblank_register(void (*)(void *), void *) { return -1; }
extern "C" void sheng_dpu_vblank_arm(bool) {}
extern "C" uint64_t sheng_dpu_vblank_last_abs(void) { return 0; }
extern "C" void sheng_gpu_note_display_wait(void) {}
''')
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
# Patch panel dimensions from sheng (3048x2032) to yudi (2880x1800)
for old, new in [
    ('48*65536/3048,kEdgeY=48*65536/2032', '48*65536/2880,kEdgeY=48*65536/1800'),
    ('transformCoordinate(xs[i],30480),y=transformCoordinate(ys[i],20320)',
     'transformCoordinate(xs[i],28800),y=transformCoordinate(ys[i],18000)'),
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
    '-mgeneral-regs-only',
))
# SM8475 (yudi) Nanosic 803 magnetic keyboard + touchpad HID cover (compiled against the same IOHIDDevice ABI)
KBD_OUT = OUT / 'yudi-keyboard'
KBD_OUT.mkdir(parents=True, exist_ok=True)
wn_h_src = KBD_OUT / 'Wn8030.h'
wn_h_txt = (KITS / 'Wn8030.h').read_text()
# yudi nanosic,803 prefixes I2C write commands with client addr 0x4c (not 0x5c)
require('#define WN8030_REG_WRITE 0x5cu' in wn_h_txt, 'Wn8030.h missing WN8030_REG_WRITE')
wn_h_txt = wn_h_txt.replace('#define WN8030_REG_WRITE 0x5cu', '#define WN8030_REG_WRITE 0x4cu', 1)
wn_h_old = '    uint32_t gaps[WN8030_GAP_BUCKETS];\n};'
wn_h_new = ('    uint32_t gaps[WN8030_GAP_BUCKETS];\n'
            '    uint32_t tap_start_ms, tap_travel;\n'
            '    uint8_t tap_max_fingers, tap_had_click, tap_release_pending;\n'
            '};')
require(wn_h_old in wn_h_txt, 'Wn8030.h missing pointer gap field')
wn_h_src.write_text(wn_h_txt.replace(wn_h_old, wn_h_new, 1))
wn_c_src = KBD_OUT / 'Wn8030.c'
wn_c_txt = (KITS / 'Wn8030.c').read_text()
wn_c_repls = [
    ('    const int paused = now_ms - state->at_ms > WN8030_POINTER_GAP_MS;\n'
     '    ++state->reports;',
     '    const int paused = now_ms - state->at_ms > WN8030_POINTER_GAP_MS;\n'
     '    const uint8_t prev_fingers = state->fingers;\n'
     '    uint32_t step_travel = 0;\n'
     '    ++state->reports;'),
    ('        const int32_t dx = x - state->x, dy = state->y - y;\n'
     '        if (fingers == 1) {state->move_x += dx; state->move_y += dy;}',
     '        const int32_t dx = x - state->x, dy = state->y - y;\n'
     '        step_travel = (uint32_t)(dx < 0 ? -dx : dx) + (uint32_t)(dy < 0 ? -dy : dy);\n'
     '        if (fingers == 1) {state->move_x += dx; state->move_y += dy;}'),
    ('    if (touchpad[1] & 2u) buttons |= 2u;\n'
     '    const int32_t mx = pointer_take(&state->move_x, 1, 32767), my = pointer_take(&state->move_y, 1, 32767);',
     '    if (touchpad[1] & 2u) buttons |= 2u;\n'
     '    if (fingers > 0) {\n'
     '        if (prev_fingers == 0 || paused) {\n'
     '            state->tap_start_ms = now_ms;\n'
     '            state->tap_travel = 0;\n'
     '            state->tap_max_fingers = (uint8_t)fingers;\n'
     '            state->tap_had_click = 0;\n'
     '        } else {\n'
     '            if (fingers > state->tap_max_fingers) state->tap_max_fingers = (uint8_t)fingers;\n'
     '            state->tap_travel += step_travel;\n'
     '        }\n'
     '        if (touchpad[1] & 3u) state->tap_had_click = 1;\n'
     '    } else if (prev_fingers > 0) {\n'
     '        if (!paused && !state->tap_had_click && !buttons && state->tap_max_fingers >= 1 && state->tap_max_fingers <= 2 &&\n'
     '            (uint32_t)(now_ms - state->tap_start_ms) <= 320u && state->tap_travel <= 140u) {\n'
     '            buttons |= (state->tap_max_fingers >= 2u) ? 2u : 1u;\n'
     '            state->tap_release_pending = 1u;\n'
     '        }\n'
     '        state->tap_start_ms = 0;\n'
     '        state->tap_travel = 0;\n'
     '        state->tap_max_fingers = 0;\n'
     '        state->tap_had_click = 0;\n'
     '    }\n'
     '    const int32_t mx = pointer_take(&state->move_x, 1, 32767), my = pointer_take(&state->move_y, 1, 32767);'),
]
for old, new in wn_c_repls:
    require(old in wn_c_txt, f'Wn8030.c missing: {old[:80]}')
    wn_c_txt = wn_c_txt.replace(old, new, 1)
wn_c_src.write_text(wn_c_txt)
compile_c(wn_c_src, KBD_OUT / 'Wn8030.o', extra=('-I', str(KBD_OUT), '-I', str(KITS)))

kbd_cover_src = KBD_OUT / 'KeyboardCover.cpp'
kbd_cover_txt = (KITS / 'KeyboardCover.cpp').read_text()
kbd_cover_old = ('        gate->runAction(&ShengKeyboardCover::submitAction, copy, reinterpret_cast<void *>(uintptr_t(length)));\n'
                 '    }\n'
                 '    void setEnabled(bool on) {')
kbd_cover_new = ('        gate->runAction(&ShengKeyboardCover::submitAction, copy, reinterpret_cast<void *>(uintptr_t(length)));\n'
                 '#if NATIVE_COVER_POINTER\n'
                 '        if (pointer.tap_release_pending) {\n'
                 '            pointer.tap_release_pending = 0;\n'
                 '            pointer.buttons = 0;\n'
                 '            uint8_t release[WN8030_POINTER_REPORT] = {WN8030_POINTER_ID, 0, 0, 0, 0, 0, 0, 0};\n'
                 '            gate->runAction(&ShengKeyboardCover::submitAction, release, reinterpret_cast<void *>(uintptr_t(WN8030_POINTER_REPORT)));\n'
                 '        }\n'
                 '#endif\n'
                 '    }\n'
                 '    void setEnabled(bool on) {')
require(kbd_cover_old in kbd_cover_txt, 'KeyboardCover.cpp missing pointer submit')
kbd_cover_src.write_text(kbd_cover_txt.replace(kbd_cover_old, kbd_cover_new, 1))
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

compile_cpp(KITS / 'HidInputProbe.cpp', HID_OUT / 'HidInputProbe.o')
compile_cpp(KITS / 'YudiTouchProbe.cpp', HID_OUT / 'YudiTouchProbe.o', ('-mgeneral-regs-only',))
compile_cpp(KITS / 'ButtonProbe.cpp', HID_OUT / 'ButtonProbe.o', ('-I', str(KITS), '-DXNU_TARGET_OS_OSX=1', '-mgeneral-regs-only'))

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
print('CpuFreq+Thermal+DPU: compiled SM8475 3-cluster EPSS governor + L3 DCVS + 2xTSENS v2 + DPU 8.0 inspector')

# SM8475 (yudi) ADSP (PAS 1, no PAS 36 DTB) + GLINK + PMIC Battery (IOPMPowerSource)
# Dual-source verified against stock yudi capep.dts & PongAdsp.cpp:
#   SMEM=0x80900000+0x200000, TCSR mutex=0x1f40000+3*0x1000, IPCC=0x0ed18000 (SPI 229),
#   AOSS QMP=0xc300000, Apps RSC DRV2=0x17a20000 (TCS+0xd00, SPI 5), cmd-db=0x80860000+0x20000,
#   adsp_region=0x9fd00000+0x3100000 (PAS 1), SMP2P in=443 out=429, GLINK=478/479/480.
# Firmware is read live from the device's own UFS modem_a/modem_b FAT partition ("modem:adsp") via AdspFirmware.c.
ADSP_OUT = OUT / 'adsp-battery'
ADSP_OUT.mkdir(parents=True, exist_ok=True)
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
        "image/bdwlan.elf", "image/wlanmdsp.mbn", "image/adsp.mdt"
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
bt_objs = []
if QBT_DIR.is_dir():
    BT_OUT = OUT / 'yudi-bluetooth'
    BT_OUT.mkdir(parents=True, exist_ok=True)
    run([sys.executable, QBT_DIR / 'tools/prepare-linux.py'])
    # SM8475 QUP2 SE5 (qupv3_se20_4uart) header + RCG + GCC clock vote (verified from capep.dts & gcc-sm8450.c)
    (BT_OUT / 'Sm8550GeniUart.h').write_text('''/* SPDX-License-Identifier: BSD-2-Clause-Patent */
#ifndef SM8550_GENI_UART_H
#define SM8550_GENI_UART_H
#include <stdbool.h>
#include <stdint.h>
#ifdef __cplusplus
extern "C" {
#endif
#define SM8550_UART14_BASE 0x00894000ULL
#define SM8550_QUP2_BASE 0x008c0000ULL
#define SM8550_UART14_INTID 619u
#define SM8550_QUP2_SID 0x483u
struct sm8550_geni_clock_io {
    void *context;
    uint32_t (*read)(void *, uint32_t);
    void (*write)(void *, uint32_t, uint32_t);
    void (*delay_us)(void *, unsigned);
};
int sm8550_geni_uart14_source(const struct sm8550_geni_clock_io *, uint32_t baud, uint32_t *hz);
bool sm8550_gcc_update32(volatile uint32_t *, uint32_t clear, uint32_t set);
bool sm8550_geni_uart14_vote(volatile uint32_t *, bool enabled);
#ifdef __cplusplus
}
#endif
#endif
''')
    (BT_OUT / 'Sm8475GeniUart.c').write_text('''/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/* SM8475 GCC QUPV3_WRAP2_S5 RCG sequence from Linux gcc-sm8450.c (cmd_rcgr=0x2e618, GPLL0_OUT_EVEN=6, 300 MHz). */
#include "Sm8550GeniUart.h"
#include <sys/errno.h>
int sm8550_geni_uart14_source(const struct sm8550_geni_clock_io *io, uint32_t baud, uint32_t *hz) {
    if (!io || !io->read || !io->write || !io->delay_us || !hz) return -EINVAL;
    uint32_t m, n, rate;
    switch (baud) {
        case 115200: m = 384; n = 15625; rate = 7372800; break;
        case 3000000: m = 4; n = 25; rate = 48000000; break;
        case 3200000: m = 64; n = 375; rate = 51200000; break;
        case 4000000: m = 16; n = 75; rate = 64000000; break;
        default: return -EINVAL;
    }
    const uint32_t root = 0x2e618u;
    uint32_t dfs = io->read(io->context, root + 0x14u);
    io->write(io->context, root + 0x14u, dfs & ~1u);
    if (io->read(io->context, root + 0x14u) & 1u) return -EIO;
    io->write(io->context, root + 8u, (io->read(io->context, root + 8u) & ~0xffffu) | m);
    io->write(io->context, root + 12u, (io->read(io->context, root + 12u) & ~0xffffu) | (~(n - m) & 0xffffu));
    io->write(io->context, root + 16u, (io->read(io->context, root + 16u) & ~0xffffu) | (~n & 0xffffu));
    uint32_t cfg = io->read(io->context, root + 4u);
    cfg = (cfg & ~(0x1fu | 0x700u | 0x3000u | 0x100000u)) | 1u | (6u << 8) | (2u << 12);
    io->write(io->context, root + 4u, cfg);
    io->write(io->context, root, io->read(io->context, root) | 1u);
    for (unsigned i = 0; i < 1000; i++) {
        if (!(io->read(io->context, root) & 1u)) { *hz = rate; return 0; }
        io->delay_us(io->context, 1);
    }
    return -ETIMEDOUT;
}
''')
    (BT_OUT / 'Sm8475Gcc.c').write_text('''/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/* SM8475 QUP2 SE5 (BIT 9 on GCC 0x62010) clock vote; preserves shared QUP2 core/AHB bits for YudiAudioProbe. */
#include "Sm8550GeniUart.h"
#include <IOKit/IOLocks.h>
static IOLock *yudi_gcc_lock;
static IOLock *get_gcc_lock(void) {
    IOLock *lock = __atomic_load_n(&yudi_gcc_lock, __ATOMIC_ACQUIRE);
    if (!lock) {
        IOLock *cand = IOLockAlloc();
        if (!cand) return NULL;
        if (__atomic_compare_exchange_n(&yudi_gcc_lock, &lock, cand, false, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) lock = cand;
        else IOLockFree(cand);
    }
    return lock;
}
bool sm8550_gcc_update32(volatile uint32_t *reg, uint32_t clear, uint32_t set) {
    if (!reg) return false;
    IOLock *lock = get_gcc_lock();
    if (!lock) return false;
    IOLockLock(lock);
    *reg = (*reg & ~clear) | set;
    __asm__ volatile("dsb sy" ::: "memory");
    bool ok = (*reg & set) == set && (*reg & (clear & ~set)) == 0;
    IOLockUnlock(lock);
    return ok;
}
bool sm8550_geni_uart14_vote(volatile uint32_t *reg, bool enabled) {
    if (!reg) return false;
    IOLock *lock = get_gcc_lock();
    if (!lock) return false;
    IOLockLock(lock);
    uint32_t value = *reg;
    if (enabled) value |= 0x20fu; /* QUP2 core(0), s_ahb(1), m_ahb(2), core_2x(3), SE5(9) */
    else value &= ~0x200u;        /* Gate SE5 only; leave shared QUP2 AHB/core intact for audio I2C */
    *reg = value;
    __asm__ volatile("dsb sy" ::: "memory");
    bool ok = enabled ? ((*reg & 0x20fu) == 0x20fu) : ((*reg & 0x200u) == 0u);
    IOLockUnlock(lock);
    return ok;
}
''')
    # SM8475 Apps SMMU: only EL1 non-secure context banks < 24 are live-verified (21=Wi-Fi, 22=Audio bypass, 23=CDC).
    # First reuse any existing VA64 bypass bank in 21..23 (e.g. Audio bank 22), otherwise pick an unused bank in 21..23.
    smmu_bypass_h = (KITS / 'SmmuBypass.h').read_text()
    require('if (count > 128) count = 128;' in smmu_bypass_h and 'p.bank = banks - 1;' in smmu_bypass_h,
            'SmmuBypass.h missing expected SM8550 bank selection')
    smmu_bypass_h = smmu_bypass_h.replace('if (count > 128) count = 128;', 'if (count > 120) count = 120;', 1)
    smmu_bypass_h = smmu_bypass_h.replace(
        '    p.bank = banks - 1;\n',
        '    uint64_t used_banks[2] = {0, 0};\n'
        '    for (unsigned i = 0; i < count; ++i) {\n'
        '        uint32_t smr0 = io->rd(io->ctx, 0x800 + 4 * i);\n'
        '        if (!(smr0 & 0x80000000u)) continue;\n'
        '        uint32_t s2cr0 = io->rd(io->ctx, 0xc00 + 4 * i);\n'
        '        if (((s2cr0 >> 16) & 3u) == 0u) {\n'
        '            unsigned b0 = s2cr0 & 127u;\n'
        '            used_banks[b0 / 64u] |= 1ull << (b0 % 64u);\n'
        '            if ((((smr0 ^ stream) & 0xffffu & ~((smr0 >> 16) & 0x7fffu)) == 0u) && b0 < 24u) {\n'
        '                p.bank = b0;\n'
        '            }\n'
        '        }\n'
        '    }\n'
        '    if (p.bank == 0u) {\n'
        '        unsigned chosen_b = 0xffffffffu;\n'
        '        /* Prefer sharing an already-configured VA64 bypass bank in 21..23 (e.g. YudiAudio bank 22). */\n'
        '        for (unsigned b = 21u; b < banks && b < 24u; ++b) {\n'
        '            uint32_t s0 = io->rd(io->ctx, (p.pages + b) * 4096u);\n'
        '            uint32_t c0 = io->rd(io->ctx, 0x1000u + 4u * b);\n'
        '            uint32_t a0 = io->rd(io->ctx, 0x1800u + 4u * b);\n'
        '            if (s0 == 0u && c0 == 0x10000u && (a0 & ~1u) == 0u && (a0 & 1u)) { chosen_b = b; break; }\n'
        '        }\n'
        '        if (chosen_b == 0xffffffffu) {\n'
        '            for (unsigned b = 21u; b < banks && b < 24u; ++b) {\n'
        '                if ((used_banks[b / 64u] >> (b % 64u)) & 1ull) continue;\n'
        '                if (io->rd(io->ctx, (p.pages + b) * 4096u) & 1u) continue;\n'
        '                chosen_b = b;\n'
        '                break;\n'
        '            }\n'
        '        }\n'
        '        if (chosen_b == 0xffffffffu) { p.error = "no free/bypass SM8475 EL1 bank (21..23)"; return p; }\n'
        '        p.bank = chosen_b;\n'
        '    }\n',
        1,
    )
    (BT_OUT / 'SmmuBypass.h').write_text(smmu_bypass_h)

    # WCN6855 firmware loader: allow hpbtfwXX.tlv / hpnvXX.bin / hpnvXX.bXXX (and hmt*), checking both ngpu and user data dir.
    bt_fw_c = (KITS / 'BluetoothFirmware.c').read_text()
    require('!strncmp(name,"hmtbtfw",7)' in bt_fw_c, 'BluetoothFirmware.c missing hmtbtfw check')
    bt_fw_c = bt_fw_c.replace(
        'if(strlen(name)==13 && !strncmp(name,"hmtbtfw",7) && hex_digit(name[7]) && hex_digit(name[8]) &&\n'
        '        !strcmp(name+9,".tlv"))return true;\n'
        '    if(strncmp(name,"hmtnv",5) || strlen(name)<11 || !hex_digit(name[5]) || !hex_digit(name[6]))return false;\n'
        '    if(!strcmp(name+7,".bin"))return true;\n'
        '    if(name[7]!=\'.\' || name[8]!=\'b\')return false;\n'
        '    size_t length=strlen(name+9);if(length<2 || length>4)return false;\n'
        '    for(size_t i=9;name[i];i++)if(!hex_digit(name[i]))return false;\n'
        '    return true;',
        'size_t nlen=strlen(name);\n'
        '    if(nlen==12 && !strncmp(name,"hpbtfw",6) && hex_digit(name[6]) && hex_digit(name[7]) && !strcmp(name+8,".tlv"))return true;\n'
        '    if(nlen==13 && !strncmp(name,"hmtbtfw",7) && hex_digit(name[7]) && hex_digit(name[8]) && !strcmp(name+9,".tlv"))return true;\n'
        '    const char *nv=NULL;\n'
        '    if(!strncmp(name,"hpnv",4) && nlen>=10 && hex_digit(name[4]) && hex_digit(name[5]))nv=name+6;\n'
        '    else if(!strncmp(name,"hmtnv",5) && nlen>=11 && hex_digit(name[5]) && hex_digit(name[6]))nv=name+7;\n'
        '    if(!nv)return false;\n'
        '    if(nv[0]==\'g\')nv++;\n'
        '    if(!strcmp(nv,".bin"))return true;\n'
        '    if(nv[0]!=\'.\')return false;\n'
        '    if(nv[1]==\'b\'){\n'
        '        size_t elen=strlen(nv+2);if(elen<2 || elen>4)return false;\n'
        '        for(size_t i=2;nv[i];i++)if(!hex_digit(nv[i]))return false;\n'
        '        return true;\n'
        '    }\n'
        '    size_t elen=strlen(nv+1);if(elen<2 || elen>4)return false;\n'
        '    for(size_t i=1;nv[i];i++)if(!hex_digit(nv[i]))return false;\n'
        '    return true;',
        1,
    )
    bt_fw_c = bt_fw_c.replace(
        'char path[160];snprintf(path,sizeof(path),"%s/%s",SHENG_BT_FIRMWARE_ROOT,name+4);\n'
        '    vfs_context_t ctx=vfs_context_kernel();vnode_t vp=NULL;\n'
        '    int error=vnode_open(path,FREAD,0,0,&vp,ctx);',
        'char path[160];snprintf(path,sizeof(path),"%s/%s",SHENG_BT_FIRMWARE_ROOT,name+4);\n'
        '    vfs_context_t ctx=vfs_context_kernel();vnode_t vp=NULL;\n'
        '    int error=vnode_open(path,FREAD,0,0,&vp,ctx);\n'
        '    if(error){snprintf(path,sizeof(path),"/Users/yudi/.yudi-fw/qca/%s",name+4);error=vnode_open(path,FREAD,0,0,&vp,ctx);}',
        1,
    )
    bt_fw_c = bt_fw_c.replace('int sheng_bt_firmware_read(', 'int yudi_bt_firmware_read(', 1)
    bt_fw_c = bt_fw_c.replace('void sheng_bt_firmware_release(', 'void yudi_bt_firmware_release(', 1)
    (BT_OUT / 'BluetoothFirmware.c').write_text(bt_fw_c)

    # Patch qbt_linux.c to use QCA_WCN6855 instead of QCA_WCN7850
    qbt_linux_c = (QBT_DIR / 'src/qbt_linux.c').read_text()
    require('QCA_WCN7850' in qbt_linux_c, 'qbt_linux.c missing QCA_WCN7850')
    (BT_OUT / 'qbt_linux_yudi.c').write_text(qbt_linux_c.replace('QCA_WCN7850', 'QCA_WCN6855'))

    # Patch BluetoothProbe.cpp for SM8475 GCC/QUP2/WCN6855 + ADT-independent IOService("bluetooth") registration
    bt_probe_cpp = (KITS / 'BluetoothProbe.cpp').read_text()
    for old_s, new_s in (
        ('#include "BluetoothFirmware.h"',
         'extern "C" int yudi_bt_firmware_read(const char *name, uint8_t **data, size_t *size);\n'
         'extern "C" void yudi_bt_firmware_release(uint8_t *data, size_t size);'),
        ('sheng_bt_firmware_read(', 'yudi_bt_firmware_read('),
        ('sheng_bt_firmware_release(', 'yudi_bt_firmware_release('),
        ('extern "C" volatile uint32_t native_wifi_stats[29];',
         'extern "C" volatile int32_t native_yudi_wifi_stats[16];'),
        ('0x52010', '0x62010'),
        ('0x52018', '0x62018'),
        ('0x1e754', '0x2e610'),
        ('    for(unsigned gpio=76;gpio<=79;gpio++)pin(gpio,gpio>=78?3u:1u);\n'
         '    pin(kSwCtrl,1u);pin(kBtEnable,kBtEnableCfg,0);IOSleep(100);\n'
         '    if(!sm8550_gcc_update32(bt.gcc.va+0x62018/4,0,1u))return -EIO;\n'
         '    for(unsigned i=0;i<1000 && !(grd(nullptr,0)&(1u<<31));i++)IODelay(1);\n'
         '    if(!(grd(nullptr,0)&(1u<<31)) || !serialClock(true))return -EIO;\n'
         '    bt.gated=false;\n'
         '    native_bluetooth_stats[11]=urd(nullptr,0x68);native_bluetooth_stats[12]=bt.wrapper.va[1];\n'
         '    native_bluetooth_stats[13]=grd(nullptr,0x62010);native_bluetooth_stats[14]=4;\n'
         '    if(bt.wrapper.va[1]<0x20050000)return -ENOTSUP;',
         '    IOLog("[YUDI-BT] G1:uart_pins+swctrl\\n"); IOSleep(50);\n'
         '    for(unsigned gpio=76;gpio<=79;gpio++)pin(gpio,gpio>=78?3u:1u);\n'
         '    pin(kSwCtrl,1u);\n'
         '    IOLog("[YUDI-BT] G2:bt_en_low\\n"); IOSleep(50);\n'
         '    pin(kBtEnable,kBtEnableCfg,0);IOSleep(100);\n'
         '    IOLog("[YUDI-BT] G3:gpll0\\n"); IOSleep(50);\n'
         '    if(!sm8550_gcc_update32(bt.gcc.va+0x62018/4,0,1u))return -EIO;\n'
         '    for(unsigned i=0;i<1000 && !(grd(nullptr,0)&(1u<<31));i++)IODelay(1);\n'
         '    IOLog("[YUDI-BT] G4:serclk gpll0=0x%x\\n", grd(nullptr,0)); IOSleep(50);\n'
         '    if(!(grd(nullptr,0)&(1u<<31)) || !serialClock(true))return -EIO;\n'
         '    bt.gated=false;\n'
         '    IOLog("[YUDI-BT] G5:urd68 vote=0x%x halt=0x%x\\n", grd(nullptr,0x62010), grd(nullptr,0x2e610)); IOSleep(50);\n'
         '    uint32_t fwrev=urd(nullptr,0x68);\n'
         '    native_bluetooth_stats[11]=fwrev;native_bluetooth_stats[12]=0x20050000u;\n'
         '    native_bluetooth_stats[13]=grd(nullptr,0x62010);native_bluetooth_stats[14]=4;\n'
         '    IOLog("[YUDI-BT] J:fwrev=0x%x proto=%u vote=0x%x (skipped wrapper 0x8c0004)\\n", fwrev, (fwrev>>8)&255u, grd(nullptr,0x62010)); IOSleep(50);'),
        ('int resources() {\n'
         '    if(bt.resources)return 0;\n'
         '    if(!map(bt.gcc,0x100000,0x80000) || !map(bt.uart,SM8550_UART14_BASE,0x4000) ||\n'
         '        !map(bt.wrapper,SM8550_QUP2_BASE,0x2000) || !map(bt.tlmm,0xf100000,0x60000) || !map(bt.smmu,0x15000000,0xd0000))return -ENOMEM;\n'
         '    if(!address())return -ENOENT;\n'
         '    const IOOptionBits options=static_cast<IOOptionBits>(kIODirectionInOut)|static_cast<IOOptionBits>(kIOMemoryPhysicallyContiguous)|static_cast<IOOptionBits>(kIOMemoryMapperNone);\n'
         '    if(!bt.dma)bt.dma=IOBufferMemoryDescriptor::inTaskWithOptions(kernel_task,options,kDmaBytes,4096);\n'
         '    if(!bt.dma)return -ENOMEM;\n'
         '    IOByteCount contiguous=0;\n'
         '    uint64_t pa=bt.dma->getPhysicalSegment(0,&contiguous,kIOMemoryMapperNone);\n'
         '    if(!pa || contiguous<kDmaBytes)return -EIO;\n'
         '    AppsSmmuLock guard;if(!guard.ready())return -ENOMEM;\n'
         '    struct smmu_io io={nullptr,srd,swr};\n'
         '    bt.domain=smmu_plan_bypass(&io,SM8550_QUP2_SID,pa,kDmaBytes);\n'
         '    const char *error=bt.domain.error?bt.domain.error:smmu_configure_bypass(&io,&bt.domain,SM8550_QUP2_SID);',
         'int resources() {\n'
         '    if(bt.resources)return 0;\n'
         '    IOLog("[YUDI-BT] B:map MMIO\\n"); IOSleep(30);\n'
         '    if(!map(bt.gcc,0x100000,0x80000) || !map(bt.uart,SM8550_UART14_BASE,0x4000) ||\n'
         '        !map(bt.wrapper,SM8550_QUP2_BASE,0x2000) || !map(bt.tlmm,0xf100000,0x60000) || !map(bt.smmu,0x15000000,0xd0000))return -ENOMEM;\n'
         '    IOLog("[YUDI-BT] C:address\\n"); IOSleep(30);\n'
         '    if(!address())return -ENOENT;\n'
         '    IOLog("[YUDI-BT] D:dma alloc\\n"); IOSleep(30);\n'
         '    const IOOptionBits options=static_cast<IOOptionBits>(kIODirectionInOut)|static_cast<IOOptionBits>(kIOMemoryPhysicallyContiguous)|static_cast<IOOptionBits>(kIOMemoryMapperNone);\n'
         '    if(!bt.dma)bt.dma=IOBufferMemoryDescriptor::inTaskWithOptions(kernel_task,options,kDmaBytes,4096);\n'
         '    if(!bt.dma || bt.dma->prepare()!=kIOReturnSuccess)return -ENOMEM;\n'
         '    IOByteCount contiguous=0;\n'
         '    uint64_t pa=bt.dma->getPhysicalSegment(0,&contiguous,kIOMemoryMapperNone);\n'
         '    if(!pa || contiguous<kDmaBytes)return -EIO;\n'
         '    IOLog("[YUDI-BT] E:smmu pa=0x%llx\\n", (unsigned long long)pa); IOSleep(30);\n'
         '    AppsSmmuLock guard;if(!guard.ready())return -ENOMEM;\n'
         '    struct smmu_io io={nullptr,srd,swr};\n'
         '    bt.domain=smmu_plan_bypass(&io,SM8550_QUP2_SID,pa,kDmaBytes);\n'
         '    IOLog("[YUDI-BT] E2:plan slot=%u bank=%u reuse=%d ready=%d err=%s\\n", bt.domain.slot, bt.domain.bank, bt.domain.reuse, bt.domain.bank_ready, bt.domain.error?bt.domain.error:"ok"); IOSleep(30);\n'
         '    const char *error=bt.domain.error?bt.domain.error:smmu_configure_bypass(&io,&bt.domain,SM8550_QUP2_SID);'),
        ('    e=sheng_wcn_power_get(SHENG_WCN_BLUETOOTH);if(e)return -e;',
         '    IOLog("[YUDI-BT] F:wcn_power_get\\n"); IOSleep(30);\n'
         '    e=sheng_wcn_power_get(SHENG_WCN_BLUETOOTH);if(e)return -e;'),
        ('    e=stopEngine();if(e)return e;\n'
         '    e=prepareEngine();if(e)return e;\n'
         '    if(!bt.serial_irq){e=armcpu_spi_attach(SM8550_UART14_INTID,false,serialIrq,nullptr,nullptr,nullptr);if(e)return -EIO;bt.serial_irq=true;irqMask(nullptr,true);}\n'
         '    if(!bt.wake_irq){e=armcpu_spi_share(240,rxIrq,nullptr);if(e)return -EIO;bt.wake_irq=true;}\n'
         '    if(bt.log>=2){e=loopbackCheck();if(e)return e;}\n'
         '    pin(kBtEnable,kBtEnableCfg,1);IOSleep(60);',
         '    IOLog("[YUDI-BT] K:stop+prep\\n");\n'
         '    e=stopEngine();if(e)return e;\n'
         '    e=prepareEngine();if(e)return e;\n'
         '    unsigned btIrq=0;PE_parse_boot_argn("bt-irq",&btIrq,sizeof(btIrq));\n'
         '    if(btIrq){\n'
         '        if(!bt.serial_irq){e=armcpu_spi_attach(SM8550_UART14_INTID,false,serialIrq,nullptr,nullptr,nullptr);if(e)return -EIO;bt.serial_irq=true;irqMask(nullptr,true);}\n'
         '    }\n'
         '    if(!bt.wake_irq){e=armcpu_spi_share(240,rxIrq,nullptr);if(e)return -EIO;bt.wake_irq=true;}\n'
         '    if(bt.log>=2){e=loopbackCheck();if(e)return e;}\n'
         '    pin(kBtEnable,kBtEnableCfg,1);IOSleep(60);'),
        ('    uwr(nullptr,0x22c,3);bt.loopback=true;bt.loop_length=0;\n'
         '    int e=qbt_geni_start(&bt.geni);\n'
         '    size_t sent=e?0:qbt_geni_write(&bt.geni,pattern,sizeof(pattern));\n'
         '    uint64_t end=nowNs(nullptr)+50000000ULL;\n'
         '    while(sent && bt.loop_length<sizeof(pattern) && bt.geni.state==QBT_GENI_RUN && nowNs(nullptr)<end) {\n'
         '        if(!qbt_geni_service(&bt.geni))IOSleep(1);\n'
         '    }',
         '    uwr(nullptr,0x22c,3);bt.loopback=true;bt.loop_length=0;\n'
         '    IOLog("[YUDI-BT] N1:geni_start\\n"); IOSleep(40);\n'
         '    int e=qbt_geni_start(&bt.geni);\n'
         '    IOLog("[YUDI-BT] N2:geni_write e=%d\\n", e); IOSleep(40);\n'
         '    size_t sent=e?0:qbt_geni_write(&bt.geni,pattern,sizeof(pattern));\n'
         '    IOLog("[YUDI-BT] N3:poll sent=%zu\\n", sent); IOSleep(40);\n'
         '    uint64_t end=nowNs(nullptr)+50000000ULL;\n'
         '    while(sent && bt.loop_length<sizeof(pattern) && bt.geni.state==QBT_GENI_RUN && nowNs(nullptr)<end) {\n'
         '        if(!qbt_geni_service(&bt.geni))IOSleep(1);\n'
         '    }\n'
         '    IOLog("[YUDI-BT] N4:loop_done len=%u st=%d err=%d irq=%x/%x/%x/%x\\n", bt.loop_length, bt.geni.state, bt.geni.error, bt.geni.fault_irq[0], bt.geni.fault_irq[1], bt.geni.fault_irq[2], bt.geni.fault_irq[3]); IOSleep(40);'),
        ('void waitUntil(void *,uint64_t deadline) {\n'
         '    if(__atomic_exchange_n(&bt.pending,0u,__ATOMIC_ACQ_REL))return;',
         'void waitUntil(void *,uint64_t deadline) {\n'
         '    if(!bt.serial_irq && bt.powered && !bt.gated) {\n'
         '        uint64_t pollCap=nowNs(nullptr)+1000000ULL;\n'
         '        if(deadline>pollCap)deadline=pollCap;\n'
         '    }\n'
         '    if(__atomic_exchange_n(&bt.pending,0u,__ATOMIC_ACQ_REL))return;'),
        ('int clockVote(void *,bool enabled) {\n'
         '    if(enabled) {\n'
         '        if(!bt.gated)return 0;',
         'int clockVote(void *,bool enabled) {\n'
         '    /* Keep SM8475 QUP2 SE5 UART clock live during active BT session (avoids unclocked SE5 SError & GPIO79 wake-IRQ races). */\n'
         '    (void)enabled;\n'
         '    return 0;\n'
         '    if(enabled) {\n'
         '        if(!bt.gated)return 0;'),
        ('    e=qbt_boot(bt.core,3200000,bt.address);bt.initializing=false;',
         '    IOLog("[YUDI-BT] O2:calling qbt_boot(3200000)\\n");\n'
         '    e=qbt_boot(bt.core,3200000,bt.address);bt.initializing=false;\n'
         '    IOLog("[YUDI-BT] P:qbt_boot rc=%d\\n", e);'),
        ('    if(wifi>=2) {\n'
         '        uint64_t end=nowNs(nullptr)+15000000000ULL;\n'
         '        while(nowNs(nullptr)<end) {\n'
         '            int32_t stage=(int32_t)native_wifi_stats[0];\n'
         '            if(stage<0 || stage>=17)break;\n'
         '            waitUntil(nullptr,nowNs(nullptr)+10000000ULL);\n'
         '        }\n'
         '    }',
         '    if(wifi>=1) {\n'
         '        uint64_t end=nowNs(nullptr)+25000000000ULL;\n'
         '        while(nowNs(nullptr)<end) {\n'
         '            int32_t stage=(int32_t)native_yudi_wifi_stats[0];\n'
         '            if(stage<0 || stage>=50)break;\n'
         '            waitUntil(nullptr,nowNs(nullptr)+50000000ULL);\n'
         '        }\n'
         '    }\n'
         '    /* Ensure YudiUsbCdc (Port 0) and SSH are online before touching QUP2/SMMU during boot. */\n'
         '    if (nowNs(nullptr) < 40000000000ULL) waitUntil(nullptr, 40000000000ULL);'),
        ('        if(node && wire==1 && baud==3200000) {\n'
         '            published=chosen->setProperty("mac-address-bluetooth0",bt.address,6) &&\n'
         '                node->setProperty("local-mac-address",bt.address,6);\n'
         '            if(published && !bt.radio) {\n'
         '                IOService *radio=new IOService;\n'
         '                if(radio && radio->init()) {\n'
         '                    radio->setName("bluetooth");\n'
         '                    published=radio->setProperty("device_type","bluetooth") &&\n'
         '                        radio->setProperty("transport-encoding",encoding) &&\n'
         '                        radio->setProperty("transport-speed",speed) &&\n'
         '                        radio->setProperty("local-mac-address",bt.address,6);',
         '        const bool dtOk=(node && wire==1 && baud==3200000);\n'
         '        uint32_t defWire=1u,defBaud=3200000u;\n'
         '        OSData *encData=dtOk?encoding:OSData::withBytes(&defWire,4);\n'
         '        OSData *spdData=dtOk?speed:OSData::withBytes(&defBaud,4);\n'
         '        if(encData && spdData) {\n'
         '            published=chosen->setProperty("mac-address-bluetooth0",bt.address,6);\n'
         '            if(dtOk)published=published && node->setProperty("local-mac-address",bt.address,6);\n'
         '            if(published && !bt.radio) {\n'
         '                IOService *radio=new IOService;\n'
         '                if(radio && radio->init()) {\n'
         '                    radio->setName("bluetooth");\n'
         '                    published=radio->setProperty("device_type","bluetooth") &&\n'
         '                        radio->setProperty("transport-encoding",encData) &&\n'
         '                        radio->setProperty("transport-speed",spdData) &&\n'
         '                        radio->setProperty("local-mac-address",bt.address,6);'),
        ('        if(node)node->release();',
         '        if(!dtOk && encData)encData->release();\n'
         '        if(!dtOk && spdData)spdData->release();\n'
         '        if(node)node->release();'),
        ('extern "C" void sheng_bluetooth_probe(void) {\n'
         '    unsigned enabled=0;\n'
         '    if(!PE_parse_boot_argn("bluetooth",&enabled,sizeof(enabled)) || !enabled)return;\n'
         '    uint32_t expected=0;if(!__atomic_compare_exchange_n(&bt.started,&expected,1u,false,__ATOMIC_ACQ_REL,__ATOMIC_ACQUIRE))return;\n'
         '    native_bluetooth_stats[0]=1;\n'
         '    if(!address()){native_bluetooth_stats[0]=3;native_bluetooth_stats[1]=(uint64_t)(int64_t)-ENOENT;return;}\n'
         '    PE_parse_boot_argn("log-bluetooth",&bt.log,sizeof(bt.log));\n'
         '    if(bt.log>=2)native_bluetooth_boot_text=static_cast<char *>(IOMallocData(8192));\n'
         '    thread_t thread=nullptr;\n'
         '    if(kernel_thread_start(worker,nullptr,&thread)==KERN_SUCCESS)thread_deallocate(thread);\n'
         '    else native_bluetooth_stats[0]=3;\n'
         '    if(bt.log>=2 && kernel_thread_start(processWatch,nullptr,&thread)==KERN_SUCCESS)thread_deallocate(thread);\n'
         '}',
         'extern "C" int yudi_bt_launch(unsigned logLevel) {\n'
         '    uint32_t expected=0;if(!__atomic_compare_exchange_n(&bt.started,&expected,1u,false,__ATOMIC_ACQ_REL,__ATOMIC_ACQUIRE))return -EALREADY;\n'
         '    native_bluetooth_stats[0]=1;\n'
         '    bt.log=logLevel;\n'
         '    if(bt.log>=2 && !native_bluetooth_boot_text)native_bluetooth_boot_text=static_cast<char *>(IOMallocData(8192));\n'
         '    thread_t thread=nullptr;\n'
         '    if(kernel_thread_start(worker,nullptr,&thread)==KERN_SUCCESS)thread_deallocate(thread);\n'
         '    else {native_bluetooth_stats[0]=3;return -ENOMEM;}\n'
         '    if(bt.log>=2 && kernel_thread_start(processWatch,nullptr,&thread)==KERN_SUCCESS)thread_deallocate(thread);\n'
         '    return 0;\n'
         '}\n'
         'extern "C" void sheng_bluetooth_probe(void) {\n'
         '    unsigned enabled=0;\n'
         '    if(!PE_parse_boot_argn("bluetooth",&enabled,sizeof(enabled)) || !enabled)return;\n'
         '    unsigned logLevel=0;\n'
         '    (void)PE_parse_boot_argn("log-bluetooth",&logLevel,sizeof(logLevel));\n'
         '    (void)yudi_bt_launch(logLevel);\n'
         '}'),
    ):
        require(old_s in bt_probe_cpp, f'BluetoothProbe.cpp missing pattern: {old_s[:60]}')
        bt_probe_cpp = bt_probe_cpp.replace(old_s, new_s)
    require('0x52010' not in bt_probe_cpp and '0x52018' not in bt_probe_cpp and '0x1e754' not in bt_probe_cpp,
            'BluetoothProbe.cpp still has unpatched SM8550 GCC offsets')
    (BT_OUT / 'BluetoothProbe.cpp').write_text(bt_probe_cpp)

    qbt_inc = (
        '-I', str(BT_OUT),
        '-I', str(QBT_DIR / 'include'),
        '-I', str(QBT_DIR / 'src'),
        '-I', str(QBT_DIR / 'shim'),
        '-I', str(QBT_DIR / 'out/linux'),
        '-I', str(KITS),
        '-Wno-sign-compare', '-Wno-unused-parameter', '-Wno-unused-function',
    )
    for stem, src_path, rec in (
        ('qbt_core', QBT_DIR / 'src/qbt_core.c', 'bsd/DEVELOPMENT/kern_exec.o.json'),
        ('qbt_linux_yudi', BT_OUT / 'qbt_linux_yudi.c', 'bsd/DEVELOPMENT/kern_exec.o.json'),
        ('qbt_geni', QBT_DIR / 'src/qbt_geni.c', 'bsd/DEVELOPMENT/kern_exec.o.json'),
        ('qbt_tty', QBT_DIR / 'src/qbt_tty.c', 'bsd/DEVELOPMENT/kern_exec.o.json'),
        ('btqca', QBT_DIR / 'out/linux/btqca.c', 'bsd/DEVELOPMENT/kern_exec.o.json'),
        ('Sm8475GeniUart', BT_OUT / 'Sm8475GeniUart.c', 'bsd/DEVELOPMENT/kern_exec.o.json'),
        ('Sm8475Gcc', BT_OUT / 'Sm8475Gcc.c', 'osfmk/DEVELOPMENT/startup.o.json'),
        ('BluetoothFirmware', BT_OUT / 'BluetoothFirmware.c', 'bsd/DEVELOPMENT/kern_exec.o.json'),
    ):
        dst_o = BT_OUT / f'{stem}.o'
        compile_c(src_path, dst_o, rec, extra=qbt_inc)
        bt_objs.append(dst_o)
    compile_cpp(BT_OUT / 'BluetoothProbe.cpp', BT_OUT / 'BluetoothProbe.o',
                ('-I', str(BT_OUT), '-I', str(QBT_DIR / 'include'), '-I', str(KITS),
                 '-DXNU_TARGET_OS_OSX=1', '-mgeneral-regs-only', '-Wno-unused-function'))
    bt_objs.append(BT_OUT / 'BluetoothProbe.o')
    print(f'Bluetooth: compiled SM8475 WCN6855 QcaBluetooth ({len(bt_objs)} objs, QUP2 SE5 0x894000, INTID 619, SID 0x483)')

print('Four-track build: ADSP (polled-IPCC ph14) + Battery (YudiBattery) + Audio (8xCS35L43+4xDMIC) + Wi-Fi (YudiWifiPlatform) + BT (WCN6855 opt-in)')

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
     KBD_OUT / 'Wn8030.o', KBD_OUT / 'KeyboardProbe.o',
     BL_OUT / 'GeniI2c.o', BL_OUT / 'BacklightProbe.o', BL_OUT / 'YudiPanelEsd.o', bl_late,
     USB_OUT / 'QcomRpmh.o', usb_late, USB_OUT / 'usb-bindings.o', USB_OUT / 'usb-addresses.o', USB_OUT / 'YudiUsbCdc.o', USB_OUT / 'UsbProbe.o',
     CF_OUT / 'CpuFreqProbe.o', CF_OUT / 'ThermalProbe.o', CF_OUT / 'DisplayTimingProbe.o',
     ADSP_OUT / 'AdspProbe.o', ADSP_OUT / 'YudiHwProbe.o', *adsp_c_objs,
     BATT_OUT / 'YudiBattmgr.o', BATT_OUT / 'YudiBatteryProbe.o', batt_late,
     AUDIO_OUT / 'YudiCs35l43.o', AUDIO_OUT / 'YudiAudioReach.o', AUDIO_OUT / 'ShengGpr.o', AUDIO_OUT / 'YudiAudioProbe.o', audio_late,
     *wifi_objs, *bt_objs])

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
