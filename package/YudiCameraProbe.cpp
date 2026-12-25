/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * YudiCameraProbe.cpp - Board entry point for Xiaomi Pad 6 Max 14 (yudi, SM8475)
 * Titan 680 CAMSS cameras (Front Sony IMX596 + Rear Samsung S5KJN1 + Depth SC202CS).
 *
 * On macOS 27.3, enabled by default (pass cam=0 to disable) and started asynchronously
 * after USB host family initialization so boot is never blocked. Strongly references
 * sheng_uvc_start() so ShengVirtualUvc.late.o is pulled from libNativeLegacyDisplay.late.a.
 */
#include <IOKit/IOLib.h>
#include <kern/thread.h>
#include <pexpert/pexpert.h>
#include "QcomCameraDarwin.h"

#if defined(XNU_TARGET_OS_OSX) && XNU_TARGET_OS_OSX
extern "C" void sheng_uvc_start(void);

static void cameraWorker(void *, wait_result_t)
{
    /* Wait for QcomDwc3 / IOUSBHostFamily initial load to settle before attaching virtual UVC. */
    IOSleep(4500);
    if (qcom_camera_probe() == 0) {
        sheng_uvc_start();
    }
    thread_terminate(current_thread());
}
#endif

extern "C" void sheng_camera_probe(void)
{
#if defined(XNU_TARGET_OS_OSX) && XNU_TARGET_OS_OSX
    unsigned enabled = 1;
    PE_parse_boot_argn("cam", &enabled, sizeof(enabled));
    if (!enabled) return;
    thread_t thread = nullptr;
    if (kernel_thread_start(cameraWorker, nullptr, &thread) == KERN_SUCCESS) {
        thread_deallocate(thread);
    }
#else
    unsigned enabled = 0;
    PE_parse_boot_argn("cam", &enabled, sizeof(enabled));
    if (!enabled) return;
    (void)qcom_camera_probe();
#endif
}
