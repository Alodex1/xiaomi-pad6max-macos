"""Board-level (yudi / SM8475) physical Volume & Power button patches for ButtonProbe.cpp.

1. 30 ms deadline poll fallback inside buttonsThread guarantees instant Power / Volume Up / Volume Down
   response on SM8475 (PMK8350 PON + PM8350 GPIO6) even when apss-shared-spi-cfg masks PDC pin 1 / SPI 481.
2. Lock-screen Power button display-off toggle: on macOS, loginwindow ignores short HID Consumer Power
   presses when the session is ALREADY at the Lock Screen (yudi_aks_screen_locked == 1). Detecting a clean
   short Power button press-and-release (< 2.0 s) while awake at the Lock Screen triggers
   IOPMrootDomain::receivePowerNotification(kIOPMSleepNow) so the tablet screen turns off immediately.
"""

BTN_REPLS = [
    (
        '#if defined(XNU_TARGET_OS_OSX) && XNU_TARGET_OS_OSX\n'
        '#include <IOKit/IOService.h>\n'
        '#include <IOKit/pwr_mgt/RootDomain.h>\n'
        '#endif',
        '#if defined(XNU_TARGET_OS_OSX) && XNU_TARGET_OS_OSX\n'
        '#include <IOKit/IOService.h>\n'
        '#include <IOKit/pwr_mgt/IOPM.h>\n'
        '#include <IOKit/pwr_mgt/RootDomain.h>\n'
        'extern "C" {\n'
        'extern volatile uint32_t yudi_aks_screen_locked __attribute__((weak_import));\n'
        'extern volatile int32_t native_backlight_stats[16] __attribute__((weak_import));\n'
        'extern volatile uint32_t sheng_system_sleeping __attribute__((weak_import));\n'
        '}\n'
        '#endif',
    ),
    (
        '#if defined(XNU_TARGET_OS_OSX) && XNU_TARGET_OS_OSX\n'
        '    // macOS loginwindow ignores a power button press shorter than its 350 ms debounce; hold a brief tap to 420 ms so a short press sleeps.\n'
        '    uint64_t powerHoldUntil = 0, powerHoldDelta = 0;\n'
        '    nanoseconds_to_absolutetime(420ull * NSEC_PER_MSEC, &powerHoldDelta);\n'
        '#endif',
        '#if defined(XNU_TARGET_OS_OSX) && XNU_TARGET_OS_OSX\n'
        '    // macOS loginwindow ignores a power button press shorter than its 350 ms debounce; hold a brief tap to 420 ms so a short press sleeps.\n'
        '    uint64_t powerHoldUntil = 0, powerHoldDelta = 0, lockSleepMaxDelta = 0, wakeGuardDelta = 0;\n'
        '    uint64_t powerDownAbs = 0, lastWakeAbs = 0;\n'
        '    bool prevPhysicalPower = false, powerDownWhileLocked = false;\n'
        '    nanoseconds_to_absolutetime(420ull * NSEC_PER_MSEC, &powerHoldDelta);\n'
        '    nanoseconds_to_absolutetime(2000ull * NSEC_PER_MSEC, &lockSleepMaxDelta);\n'
        '    nanoseconds_to_absolutetime(800ull * NSEC_PER_MSEC, &wakeGuardDelta);\n'
        '#endif',
    ),
    (
        '#if defined(XNU_TARGET_OS_OSX) && XNU_TARGET_OS_OSX\n'
        '        const bool physicalPower = (mask & kReportPower) != 0;\n'
        '        if (__atomic_exchange_n(&gWakeUserActive, 0, __ATOMIC_ACQ_REL)) {\n'
        '            if (IOPMrootDomain *root = IOService::getPMRootDomain()) root->requestUserActive(root, "sheng power key");\n'
        '        }\n'
        '#endif',
        '#if defined(XNU_TARGET_OS_OSX) && XNU_TARGET_OS_OSX\n'
        '        const bool physicalPower = (mask & kReportPower) != 0;\n'
        '        if (__atomic_exchange_n(&gWakeUserActive, 0, __ATOMIC_ACQ_REL)) {\n'
        '            lastWakeAbs = mach_absolute_time();\n'
        '            powerDownWhileLocked = false;\n'
        '            if (IOPMrootDomain *root = IOService::getPMRootDomain()) root->requestUserActive(root, "sheng power key");\n'
        '        }\n'
        '#endif',
    ),
    (
        '#if defined(XNU_TARGET_OS_OSX) && XNU_TARGET_OS_OSX\n'
        '        const uint64_t nowAbs = mach_absolute_time();\n'
        '        if (!swallow) {\n'
        '            if ((mask & kReportPower) && !(last & kReportPower)) {\n'
        '                powerHoldUntil = nowAbs + powerHoldDelta;\n'
        '            } else if (!(mask & kReportPower) && (last & kReportPower) && powerHoldUntil && nowAbs < powerHoldUntil) {\n'
        '                mask |= kReportPower;\n'
        '            } else if (!(mask & kReportPower) || nowAbs >= powerHoldUntil) {\n'
        '                if (!(mask & kReportPower)) powerHoldUntil = 0;\n'
        '            }\n'
        '        }\n'
        '#endif',
        '#if defined(XNU_TARGET_OS_OSX) && XNU_TARGET_OS_OSX\n'
        '        const uint64_t nowAbs = mach_absolute_time();\n'
        '        bool triggerLockScreenSleep = false;\n'
        '        if (swallow) {\n'
        '            powerDownWhileLocked = false;\n'
        '        } else {\n'
        '            if (physicalPower && !prevPhysicalPower) {\n'
        '                const bool screenLit = !&native_backlight_stats || native_backlight_stats[2] >= 100;\n'
        '                const bool notSleeping = !&sheng_system_sleeping || __atomic_load_n(&sheng_system_sleeping, __ATOMIC_ACQUIRE) == 0u;\n'
        '                const bool isLocked = &yudi_aks_screen_locked && __atomic_load_n(&yudi_aks_screen_locked, __ATOMIC_ACQUIRE) != 0u;\n'
        '                const bool pastWakeGuard = (lastWakeAbs == 0) || (nowAbs > lastWakeAbs && (nowAbs - lastWakeAbs) > wakeGuardDelta);\n'
        '                powerDownWhileLocked = screenLit && notSleeping && isLocked && pastWakeGuard;\n'
        '                powerDownAbs = nowAbs;\n'
        '            } else if (!physicalPower && prevPhysicalPower && powerDownWhileLocked) {\n'
        '                powerDownWhileLocked = false;\n'
        '                if (nowAbs >= powerDownAbs && (nowAbs - powerDownAbs) < lockSleepMaxDelta) {\n'
        '                    triggerLockScreenSleep = true;\n'
        '                    powerHoldUntil = 0;\n'
        '                    mask &= ~kReportPower;\n'
        '                }\n'
        '            }\n'
        '            if (!triggerLockScreenSleep && !powerDownWhileLocked) {\n'
        '                if ((mask & kReportPower) && !(last & kReportPower)) {\n'
        '                    powerHoldUntil = nowAbs + powerHoldDelta;\n'
        '                } else if (!(mask & kReportPower) && (last & kReportPower) && powerHoldUntil && nowAbs < powerHoldUntil) {\n'
        '                    mask |= kReportPower;\n'
        '                } else if (!(mask & kReportPower) || nowAbs >= powerHoldUntil) {\n'
        '                    if (!(mask & kReportPower)) powerHoldUntil = 0;\n'
        '                }\n'
        '            } else if (powerDownWhileLocked) {\n'
        '                mask &= ~kReportPower;\n'
        '            }\n'
        '        }\n'
        '        prevPhysicalPower = physicalPower;\n'
        '        if (triggerLockScreenSleep) {\n'
        '            if (IOPMrootDomain *root = IOService::getPMRootDomain()) {\n'
        '                root->receivePowerNotification(kIOPMSleepNow);\n'
        '            }\n'
        '        }\n'
        '#endif',
    ),
    (
        '        } else {\n'
        '            assert_wait((event_t)&gEvents, THREAD_UNINT);\n'
        '        }',
        '        } else {\n'
        '            uint64_t pollDelta = 0;\n'
        '            nanoseconds_to_absolutetime(30ull * NSEC_PER_MSEC, &pollDelta);\n'
        '            assert_wait_deadline((event_t)&gEvents, THREAD_UNINT, mach_absolute_time() + pollDelta);\n'
        '        }',
    ),
]
