"""Generated C++ support shim for NativeLegacyDisplay on Xiaomi Pad 6 Max 14 (yudi, macOS 27.3)."""
from __future__ import annotations

LEGACY_DISPLAY_SUPPORT_CPP = '''// SPDX-License-Identifier: BSD-2-Clause-Patent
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
/* Compatibility shims for UniXNU main (strong definitions so LC_DYLD_CHAINED_FIXUPS has 0 imports).
 * Note: sheng_system_sleeping is owned by ShengSleep.cpp; sheng_display_standby_* are owned by YudiPanelEsd.cpp;
 * sheng_dpu_vblank_* are owned by YudiDpuVblank.cpp. */
extern "C" void *arm64_platform_idle_enter_hook = nullptr;
extern "C" void *arm64_platform_idle_resume_hook = nullptr;
extern "C" volatile uint32_t native_external_display_active = 0;
extern "C" bool native_dpu_ubwc_ready(void) { return false; }
extern "C" void native_dpu_set_scanout_slot(unsigned, uint64_t) {}
extern "C" bool native_dpu_retain_ubwc_companion(uint64_t, IOMemoryDescriptor **out_comp, uint32_t *, uint32_t *, uint32_t *, uint32_t *) { if (out_comp) *out_comp = nullptr; return false; }
extern "C" bool native_dpu_ubwc_companion_matches(uint64_t, const IOMemoryDescriptor *comp_desc, bool cur_active) { return !cur_active && !comp_desc; }
extern "C" void sheng_gpu_note_display_wait(void) {}
'''
