"""SoC-level (SM8475) EPSS CpuFreq & TSENS v2 thermal patches."""

CF_REPLS = [
    ('constexpr unsigned kDomainCpus[3] = {3, 4, 1};',
     'constexpr unsigned kDomainCpus[3] = {4, 3, 1};'),
    ('constexpr unsigned kRscSharedTcs = 2u; // Shared with AudioProbe/VideoProbe via AppsSmmuLock',
     'constexpr unsigned kRscSharedTcs = 4u; // SM8475 ACTIVE TCS 4 (TCS 2 is WAKE on CapeP)'),
    ('constexpr uint64_t kCmdDbBase = 0x81c60000ULL, kCmdDbSize = 0x20000ULL;',
     'constexpr uint64_t kCmdDbBase = 0x80860000ULL, kCmdDbSize = 0x20000ULL;'),
    ('constexpr unsigned kDomainFirstCpu[3] = {0, 3, 7};',
     'constexpr unsigned kDomainFirstCpu[3] = {0, 4, 7};'),
    ('constexpr int kCpuDomain[] = {0, 0, 0, 1, 1, 1, 1, 2};',
     'constexpr int kCpuDomain[] = {0, 0, 0, 0, 1, 1, 1, 2};'),
    ('bool gMemBcmEnabled = true;',
     'bool gMemBcmEnabled = false;\nbool gMemBcmPin = false;'),
    ('    gMemBcmEnabled = (memBcmEn != 0);',
     '    gMemBcmEnabled = (memBcmEn != 0);\n    gMemBcmPin = (memBcmEn >= 2u);'),
    ('            if (framing || boost || busy[2] >= 500 || busy[1] >= 500 || sumBusy >= 3000) wantTier = 2;',
     '            if (gMemBcmPin || framing || boost || busy[2] >= 500 || busy[1] >= 500 || sumBusy >= 3000) wantTier = 2;'),
    ('unsigned gGoldShedMode = 1u;',
     'unsigned gGoldShedMode = 0u;'),
    ('        for (unsigned c = 3; c <= 6; ++c) if (cpuBusy[c] >= 750u) ++d1HotCores;',
     '        for (unsigned c = 4; c <= 6; ++c) if (cpuBusy[c] >= 750u) ++d1HotCores;'),
    ('            if (!w.va || !(rd32(w.va, kRegEnable) & 1)) {',
     '            if (!w.va || !((rd32(w.va, kRegEnable) & 1) || (rd32(w.va, kRegDomainState) & 0xff))) {'),
    ('                ready[d] = true;\n            }',
     '                ready[d] = true;\n'
     '                IOLog("[YUDI-CPUFREQ] d%u ready en=%u pre=%uMHz min=%uMHz max=%uMHz boost=%uMHz\\n",\n'
     '                      d, rd32(w.va, kRegEnable) & 1, w.preKHz / 1000, l.khz[0] / 1000, l.khz[l.count - 1] / 1000,\n'
     '                      l.hasBoost ? l.boostKHz / 1000 : 0);\n            }'),
    ('        if (gL3.va && gMode >= 3 && gL3.voted < 0 && (rd32(gL3.va, kRegEnable) & 1)) voteL3();',
     '        if (gL3.va && gMode >= 3 && gL3.voted < 0 && ((rd32(gL3.va, kRegEnable) & 1) || rd32(gL3.va, kRegFreqLut) != 0)) voteL3();'),
    ('    const char *const cpus[] = {"0-2", "3-6", "7"}, *const cores[] = {"A510/E", "A715+A710/M", "X3/P"};',
     '    const char *const cpus[] = {"0-3", "4-6", "7"}, *const cores[] = {"A510/E", "A710/M", "X2/P"};'),
    ('        if (w.va && wanted && w.voted < 0 && (rd32(w.va, kRegEnable) & 1)) voteDomain(d);',
     '        if (w.va && wanted && w.voted < 0 && ((rd32(w.va, kRegEnable) & 1) || (rd32(w.va, kRegDomainState) & 0xff))) voteDomain(d);'),
    ('    if (gL3.va && gMode >= 3 && gL3.voted < 0 && (rd32(gL3.va, kRegEnable) & 1)) voteL3();',
     '    if (gL3.va && gMode >= 3 && gL3.voted < 0 && ((rd32(gL3.va, kRegEnable) & 1) || rd32(gL3.va, kRegFreqLut) != 0)) voteL3();'),
    ('            snapshotDomain(d, gDomain[d].va && (rd32(gDomain[d].va, kRegEnable) & 1), false, 0);',
     '            snapshotDomain(d, gDomain[d].va && ((rd32(gDomain[d].va, kRegEnable) & 1) || (rd32(gDomain[d].va, kRegDomainState) & 0xff)), false, 0);'),
    ('    // Drop the levels under the floor, keeping at least the highest.\n'
     '    unsigned first = 0;\n'
     '    while (first + 1 < l.count && l.khz[first] < gFloorKHz) ++first;',
     '    // Drop the levels under the floor (E-floor for d0, P-floor for d1/d2), keeping at least the highest.\n'
     '    const uint32_t domFloor = (d == 0) ? gEFloorKHz : gFloorKHz;\n'
     '    unsigned first = 0;\n'
     '    while (first + 1 < l.count && l.khz[first] < domFloor) ++first;'),
    ('    unsigned boostEn = 0, boostMaxC = 95, boostResumeC = 0, memBcmEn = 1, thermalLegacy = 0, eShedEn = 1, goldShedEn = 1, d2ShedTurbo = 0;',
     '    unsigned boostEn = 0, boostMaxC = 95, boostResumeC = 0, memBcmEn = 0, thermalLegacy = 0, eShedEn = 1, goldShedEn = 0, d2ShedTurbo = 0;'),
    ('    if (cachedSnap) {\n'
     '        if (!cachedValid) {\n'
     '            gBoostThermalLatched[d] = true;\n'
     '            return false;\n'
     '        }\n'
     '        snap = *cachedSnap;\n'
     '    }',
     '    if (gBoostEnabled > 1u && (!cachedSnap || !cachedValid)) {\n'
     '        // cpufreq-boost=2: LMh hardware-feedback-guarded turbo fallback when thermal probe is inactive.\n'
     '        if (stateKHz && votedKHz && (uint64_t)stateKHz * 100ull < (uint64_t)votedKHz * 88ull) return false;\n'
     '        return true;\n'
     '    }\n'
     '    if (cachedSnap) {\n'
     '        if (!cachedValid) {\n'
     '            gBoostThermalLatched[d] = true;\n'
     '            return false;\n'
     '        }\n'
     '        snap = *cachedSnap;\n'
     '    }'),
    ('bool gBoostEnabled;',
     'unsigned gBoostEnabled;'),
    ('    gBoostEnabled = (boostEn != 0);',
     '    // SM8475 yudi: ignore PE_builtin_boot_args cpufreq-boost=1 (SM8475 3.19 GHz is already non-turbo); only enable turbo if cpufreq-boost=2.\n'
     '    gBoostEnabled = (boostEn >= 2u) ? boostEn : 0u;'),
    # Stage 90 CPU instant launch turbo: lower hispeed jump 75% -> 25% and extend HID/touch boost
    # to d0 (A510 E-cluster) too so app-launch XPC/LaunchServices/WindowServer bursts hit full
    # 2.02 / 2.75 / 3.19 GHz in a single 8-16 ms window (thermal ceilings still apply after boost).
    ('            if (busy[d] < 750) {',
     '            if (busy[d] < 250) {'),
    ('            } else if (gEFloorKHz && l.khz[nonTurboMax] >= 1500000) {\n'
     '                // Keep CPU0-2 (A510/E, which services default GIC SPIs) above 307 MHz to avoid 125 ms spinlock timeouts.\n'
     '                while (want + 1 < l.count && l.khz[want] < gEFloorKHz) ++want;\n'
     '            }',
     '            } else {\n'
     '                if (boost) want = nonTurboMax;\n'
     '                else if (gEFloorKHz && l.khz[nonTurboMax] >= 1500000) {\n'
     '                    // Keep CPU0-3 (A510/E, which services default GIC SPIs) above floor to avoid spinlock timeouts.\n'
     '                    while (want + 1 < l.count && l.khz[want] < gEFloorKHz) ++want;\n'
     '                }\n'
     '            }'),
    # Stage 94/95 root-cause fix for NT36532E DSC FIFO underrun flash & App Store blackout:
    # Vote BOTH SM8475 MM0 (MNOC_HF Display High-Frequency NoC BCM) and MM1 (MNOC_SF Multimedia NoC BCM)
    # to max 0x3fff (16383) alongside SH0 and MC0 (4 active-TCS commands <= QcomRpmh 4-cmd/TCS hardware limit),
    # and DO NOT assert ACV=8 (BIT(3) GPU_PERFMODE, which prioritized GFX over DPU VIG0/VIG1 in LLCC/MC0!).
    ('    BcmInfo mc0, sh0, acv;\n'
     '    bool ready;\n'
     '    bool inFlight;\n'
     '    unsigned inFlightCmds;\n'
     '    uint32_t pendingTier, pendingMc0, pendingSh0, pendingAcv;\n'
     '    uint32_t tier, mc0Vote, sh0Vote, acvVote, sends;',
     '    BcmInfo mc0, sh0, mm0, mm1, acv;\n'
     '    bool ready;\n'
     '    bool inFlight;\n'
     '    unsigned inFlightCmds;\n'
     '    uint32_t pendingTier, pendingMc0, pendingSh0, pendingMm0, pendingMm1, pendingAcv;\n'
     '    uint32_t tier, mc0Vote, sh0Vote, mm0Vote, mm1Vote, acvVote, sends;'),
    ('struct MemBcmSnapshot {\n'
     '    uint32_t enabled, ready, tier, mc0Vote, sh0Vote, acvVote, mc0Unit, sh0Unit, sends;\n'
     '};',
     'struct MemBcmSnapshot {\n'
     '    uint32_t enabled, ready, tier, mc0Vote, sh0Vote, mm0Vote, mm1Vote, acvVote, mc0Unit, sh0Unit, sends;\n'
     '};'),
    ('    s.mc0Vote = gMemBcm.mc0Vote;\n'
     '    s.sh0Vote = gMemBcm.sh0Vote;\n'
     '    s.acvVote = gMemBcm.acvVote;',
     '    s.mc0Vote = gMemBcm.mc0Vote;\n'
     '    s.sh0Vote = gMemBcm.sh0Vote;\n'
     '    s.mm0Vote = gMemBcm.mm0Vote;\n'
     '    s.mm1Vote = gMemBcm.mm1Vote;\n'
     '    s.acvVote = gMemBcm.acvVote;'),
    ('    const bool okMc0 = findCmdDbBcm(dbVa, kCmdDbSize, "MC0", gMemBcm.mc0);\n'
     '    const bool okSh0 = findCmdDbBcm(dbVa, kCmdDbSize, "SH0", gMemBcm.sh0);\n'
     '    (void)findCmdDbBcm(dbVa, kCmdDbSize, "ACV", gMemBcm.acv);\n'
     '    dbMap->release();\n'
     '    if (!okMc0 && !okSh0) return;\n'
     '    IODeviceMemory *rscMem = IODeviceMemory::withRange(kRscBase, kRscSize);\n'
     '    gMemBcm.rscMap = rscMem ? rscMem->map(kIOMapAnywhere | kIOMapInhibitCache) : nullptr;\n'
     '    if (rscMem) rscMem->release();\n'
     '    if (!gMemBcm.rscMap) return;\n'
     '    gMemBcm.rscVa = static_cast<uintptr_t>(gMemBcm.rscMap->getVirtualAddress());\n'
     '    gMemBcm.layout = qcom_rsc_layout(rd32(gMemBcm.rscVa, 0));\n'
     '    gMemBcm.ready = true;',
     '    const bool okMc0 = findCmdDbBcm(dbVa, kCmdDbSize, "MC0", gMemBcm.mc0);\n'
     '    const bool okSh0 = findCmdDbBcm(dbVa, kCmdDbSize, "SH0", gMemBcm.sh0);\n'
     '    const bool okMm0 = findCmdDbBcm(dbVa, kCmdDbSize, "MM0", gMemBcm.mm0);\n'
     '    const bool okMm1 = findCmdDbBcm(dbVa, kCmdDbSize, "MM1", gMemBcm.mm1);\n'
     '    (void)findCmdDbBcm(dbVa, kCmdDbSize, "ACV", gMemBcm.acv);\n'
     '    dbMap->release();\n'
     '    if (!okMc0 && !okSh0 && !okMm0 && !okMm1) return;\n'
     '    IODeviceMemory *rscMem = IODeviceMemory::withRange(kRscBase, kRscSize);\n'
     '    gMemBcm.rscMap = rscMem ? rscMem->map(kIOMapAnywhere | kIOMapInhibitCache) : nullptr;\n'
     '    if (rscMem) rscMem->release();\n'
     '    if (!gMemBcm.rscMap) return;\n'
     '    gMemBcm.rscVa = static_cast<uintptr_t>(gMemBcm.rscMap->getVirtualAddress());\n'
     '    gMemBcm.layout = qcom_rsc_layout(rd32(gMemBcm.rscVa, 0));\n'
     '    gMemBcm.ready = true;\n'
     '    IOLog("[YUDI-BCM] ready mc0=0x%x(vcd=%u) sh0=0x%x(vcd=%u) mm0=0x%x(vcd=%u) mm1=0x%x(vcd=%u) acv=0x%x(vcd=%u)\\n",\n'
     '          gMemBcm.mc0.address, gMemBcm.mc0.vcd, gMemBcm.sh0.address, gMemBcm.sh0.vcd,\n'
     '          gMemBcm.mm0.address, gMemBcm.mm0.vcd, gMemBcm.mm1.address, gMemBcm.mm1.vcd,\n'
     '          gMemBcm.acv.address, gMemBcm.acv.vcd);'),
    ('    gMemBcm.tier = gMemBcm.pendingTier;\n'
     '    gMemBcm.mc0Vote = gMemBcm.pendingMc0;\n'
     '    gMemBcm.sh0Vote = gMemBcm.pendingSh0;\n'
     '    gMemBcm.acvVote = gMemBcm.pendingAcv;',
     '    gMemBcm.tier = gMemBcm.pendingTier;\n'
     '    gMemBcm.mc0Vote = gMemBcm.pendingMc0;\n'
     '    gMemBcm.sh0Vote = gMemBcm.pendingSh0;\n'
     '    gMemBcm.mm0Vote = gMemBcm.pendingMm0;\n'
     '    gMemBcm.mm1Vote = gMemBcm.pendingMm1;\n'
     '    gMemBcm.acvVote = gMemBcm.pendingAcv;'),
    ('    uint32_t addrs[3] = {}, vals[3] = {}, voteX[3] = {}, voteY[3] = {};\n'
     '    uint8_t vcds[3] = {};\n'
     '    bool fixed[3] = {};\n'
     '    unsigned count = 0;\n'
     '    uint32_t mc0Vote = 0, sh0Vote = 0, acvVote = 0;\n'
     '    if (gMemBcm.sh0.found) {\n'
     '        sh0Vote = computeBcmVote(kBps, gMemBcm.sh0);\n'
     '        addrs[count] = gMemBcm.sh0.address;\n'
     '        vcds[count] = gMemBcm.sh0.vcd;\n'
     '        voteX[count] = sh0Vote;\n'
     '        voteY[count] = sh0Vote;\n'
     '        ++count;\n'
     '    }\n'
     '    if (gMemBcm.mc0.found) {\n'
     '        mc0Vote = computeBcmVote(kBps, gMemBcm.mc0);\n'
     '        addrs[count] = gMemBcm.mc0.address;\n'
     '        vcds[count] = gMemBcm.mc0.vcd;\n'
     '        voteX[count] = mc0Vote;\n'
     '        voteY[count] = mc0Vote;\n'
     '        ++count;\n'
     '    }\n'
     '    if (gMemBcm.acv.found) {\n'
     '        acvVote = kBps >= kSm8550AcvPerfmodeKBps ? kSm8550AcvPerfmode : 0u;\n'
     '        addrs[count] = gMemBcm.acv.address;\n'
     '        vcds[count] = gMemBcm.acv.vcd;\n'
     '        voteY[count] = acvVote;\n'
     '        fixed[count] = true;\n'
     '        ++count;\n'
     '    }',
     '    uint32_t addrs[4] = {}, vals[4] = {}, voteX[4] = {}, voteY[4] = {};\n'
     '    uint8_t vcds[4] = {};\n'
     '    bool fixed[4] = {};\n'
     '    unsigned count = 0;\n'
     '    uint32_t mc0Vote = 0, sh0Vote = 0, mm0Vote = 0, mm1Vote = 0, acvVote = 0;\n'
     '    (void)kSm8550AcvPerfmode; (void)kSm8550AcvPerfmodeKBps;\n'
     '    if (gMemBcm.sh0.found) {\n'
     '        sh0Vote = computeBcmVote(kBps, gMemBcm.sh0);\n'
     '        addrs[count] = gMemBcm.sh0.address;\n'
     '        vcds[count] = gMemBcm.sh0.vcd;\n'
     '        voteX[count] = sh0Vote;\n'
     '        voteY[count] = sh0Vote;\n'
     '        ++count;\n'
     '    }\n'
     '    if (gMemBcm.mc0.found) {\n'
     '        mc0Vote = computeBcmVote(kBps, gMemBcm.mc0);\n'
     '        addrs[count] = gMemBcm.mc0.address;\n'
     '        vcds[count] = gMemBcm.mc0.vcd;\n'
     '        voteX[count] = mc0Vote;\n'
     '        voteY[count] = mc0Vote;\n'
     '        ++count;\n'
     '    }\n'
     '    if (gMemBcm.mm0.found) {\n'
     '        mm0Vote = kBps ? 0x3fffu : 0u;\n'
     '        addrs[count] = gMemBcm.mm0.address;\n'
     '        vcds[count] = gMemBcm.mm0.vcd;\n'
     '        voteX[count] = mm0Vote;\n'
     '        voteY[count] = mm0Vote;\n'
     '        ++count;\n'
     '    }\n'
     '    if (gMemBcm.mm1.found && count < 4u) {\n'
     '        mm1Vote = kBps ? 0x3fffu : 0u;\n'
     '        addrs[count] = gMemBcm.mm1.address;\n'
     '        vcds[count] = gMemBcm.mm1.vcd;\n'
     '        voteX[count] = mm1Vote;\n'
     '        voteY[count] = mm1Vote;\n'
     '        ++count;\n'
     '    }'),
    ('    QcomRpmhWrite writes[16];\n'
     '    const unsigned n = qcom_rpmh_active_request(&gMemBcm.layout, kRscSharedTcs, addrs, vals, count, writes, 16);\n'
     '    if (!n) return false;\n'
     '    for (unsigned i = 0; i < n; ++i) wr32(gMemBcm.rscVa, kRscTcsOffset + writes[i].offset, writes[i].value);\n'
     '    gMemBcm.inFlight = true;\n'
     '    gMemBcm.inFlightCmds = count;\n'
     '    gMemBcm.pendingTier = tier;\n'
     '    gMemBcm.pendingMc0 = mc0Vote;\n'
     '    gMemBcm.pendingSh0 = sh0Vote;\n'
     '    gMemBcm.pendingAcv = acvVote;',
     '    QcomRpmhWrite writes[24];\n'
     '    const unsigned n = qcom_rpmh_active_request(&gMemBcm.layout, kRscSharedTcs, addrs, vals, count, writes, 24);\n'
     '    if (!n) return false;\n'
     '    for (unsigned i = 0; i < n; ++i) wr32(gMemBcm.rscVa, kRscTcsOffset + writes[i].offset, writes[i].value);\n'
     '    gMemBcm.inFlight = true;\n'
     '    gMemBcm.inFlightCmds = count;\n'
     '    gMemBcm.pendingTier = tier;\n'
     '    gMemBcm.pendingMc0 = mc0Vote;\n'
     '    gMemBcm.pendingSh0 = sh0Vote;\n'
     '    gMemBcm.pendingMm0 = mm0Vote;\n'
     '    gMemBcm.pendingMm1 = mm1Vote;\n'
     '    gMemBcm.pendingAcv = acvVote;'),
    ('    if (n < capacity) n += (size_t)snprintf(out + n, capacity - n,\n'
     '        "mem_bcm enabled=%u ready=%u tier=%u mc0_vote=%u sh0_vote=%u acv_vote=%u mc0_unit=%u sh0_unit=%u sends=%u\\n",\n'
     '        s.memBcm.enabled, s.memBcm.ready, s.memBcm.tier, s.memBcm.mc0Vote, s.memBcm.sh0Vote, s.memBcm.acvVote,\n'
     '        s.memBcm.mc0Unit, s.memBcm.sh0Unit, s.memBcm.sends);',
     '    if (n < capacity) n += (size_t)snprintf(out + n, capacity - n,\n'
     '        "mem_bcm enabled=%u ready=%u tier=%u mc0_vote=%u sh0_vote=%u mm0_vote=%u mm1_vote=%u acv_vote=%u mc0_unit=%u sh0_unit=%u sends=%u\\n",\n'
     '        s.memBcm.enabled, s.memBcm.ready, s.memBcm.tier, s.memBcm.mc0Vote, s.memBcm.sh0Vote, s.memBcm.mm0Vote, s.memBcm.mm1Vote, s.memBcm.acvVote,\n'
     '        s.memBcm.mc0Unit, s.memBcm.sh0Unit, s.memBcm.sends);'),
]

TH_HREPLS = [
    ('static const uint64_t thermal_tm_base[THERMAL_CONTROLLERS] = {0x0c271000, 0x0c272000, 0x0c273000};\n'
     'static const uint64_t thermal_srot_base[THERMAL_CONTROLLERS] = {0x0c222000, 0x0c223000, 0x0c224000};',
     'static const uint64_t thermal_tm_base[THERMAL_CONTROLLERS] = {0x0c263000, 0x0c265000, 0};\n'
     'static const uint64_t thermal_srot_base[THERMAL_CONTROLLERS] = {0x0c222000, 0x0c223000, 0};'),
    ('static const char *const thermal_group_name[THERMAL_GROUPS] = {"cpu0-2", "cpu3-6", "cpu7", "cpuss", "gpu", "modem", "other", "unnamed"};',
     'static const char *const thermal_group_name[THERMAL_GROUPS] = {"cpu0-3", "cpu4-6", "cpu7", "cpuss", "gpu", "modem", "other", "unnamed"};'),
    ('    /* aoss0, cpuss0..3, cpu3 top/bottom, cpu4, cpu5, cpu6, cpu7 top/middle/bottom */\n'
     '    {TG(OTHER), TG(CPUSS), TG(CPUSS), TG(CPUSS), TG(CPUSS), TG(CPU_D1), TG(CPU_D1), TG(CPU_D1), TG(CPU_D1), TG(CPU_D1), TG(CPU_D1),\n'
     '     TG(CPU_D1), TG(CPU_D1), TG(CPU_D2), TG(CPU_D2), TG(CPU_D2)},\n'
     '    /* aoss1, cpu0..2, four without a zone, video, mem, modem0..3, camera0..1 */\n'
     '    {TG(OTHER), TG(CPU_D0), TG(CPU_D0), TG(CPU_D0), TG(UNNAMED), TG(UNNAMED), TG(UNNAMED), TG(UNNAMED), TG(OTHER), TG(OTHER), TG(MODEM),\n'
     '     TG(MODEM), TG(MODEM), TG(MODEM), TG(OTHER), TG(OTHER)},\n'
     '    /* aoss2, gpuss-0..7, seven without a zone */\n'
     '    {TG(OTHER), TG(GPU), TG(GPU), TG(GPU), TG(GPU), TG(GPU), TG(GPU), TG(GPU), TG(GPU), TG(UNNAMED), TG(UNNAMED), TG(UNNAMED),\n'
     '     TG(UNNAMED), TG(UNNAMED), TG(UNNAMED), TG(UNNAMED)},',
     '    /* SM8475 tsens0 (0x0c263000): aoss0, cpuss0..3, cpu4..6 (6 sensors), cpu7 (3 sensors), gpuss-0..1 */\n'
     '    {TG(OTHER), TG(CPUSS), TG(CPUSS), TG(CPUSS), TG(CPUSS), TG(CPU_D1), TG(CPU_D1), TG(CPU_D1), TG(CPU_D1), TG(CPU_D1), TG(CPU_D1),\n'
     '     TG(CPU_D2), TG(CPU_D2), TG(CPU_D2), TG(GPU), TG(GPU)},\n'
     '    /* SM8475 tsens1 (0x0c265000): aoss1, cpu0..3, other(5..8), ddr(9), other(10..15) */\n'
     '    {TG(OTHER), TG(CPU_D0), TG(CPU_D0), TG(CPU_D0), TG(CPU_D0), TG(OTHER), TG(OTHER), TG(OTHER), TG(OTHER), TG(OTHER), TG(OTHER),\n'
     '     TG(OTHER), TG(OTHER), TG(OTHER), TG(OTHER), TG(OTHER)},\n'
     '    /* SM8475 has 2 TSENS controllers; slot 2 unused */\n'
     '    {TG(UNNAMED), TG(UNNAMED), TG(UNNAMED), TG(UNNAMED), TG(UNNAMED), TG(UNNAMED), TG(UNNAMED), TG(UNNAMED), TG(UNNAMED), TG(UNNAMED),\n'
     '     TG(UNNAMED), TG(UNNAMED), TG(UNNAMED), TG(UNNAMED), TG(UNNAMED), TG(UNNAMED)},'),
]

TH_REPLS = [
    ('constexpr unsigned kDomainFirstCpu[3] = {0, 3, 7}, kDomainCpus[3] = {3, 4, 1};',
     'constexpr unsigned kDomainFirstCpu[3] = {0, 4, 7}, kDomainCpus[3] = {4, 3, 1};'),
    ('    for (unsigned c = 0; c < THERMAL_CONTROLLERS; ++c) {\n'
     '        uint32_t upper = 0, critical = 0;',
     '    for (unsigned c = 0; c < THERMAL_CONTROLLERS; ++c) {\n'
     '        if (!gTm[c].va) { native_thermal_over[c] = 0; for (unsigned s = 0; s < THERMAL_SENSORS; ++s) mc[c][s] = THERMAL_NONE; continue; }\n'
     '        uint32_t upper = 0, critical = 0;'),
    ('    for (unsigned c = 0; c < THERMAL_CONTROLLERS; ++c) {\n'
     '        if (!mapWindow(gTm[c], thermal_tm_base[c])) {native_thermal_info[0] = 0x10 + c; return;}',
     '    for (unsigned c = 0; c < THERMAL_CONTROLLERS; ++c) {\n'
     '        if (!thermal_tm_base[c] || !thermal_srot_base[c]) { gCtrl[c] = 0; for (unsigned s = 0; s < THERMAL_SENSORS; ++s) native_thermal_mc[c][s] = THERMAL_NONE; continue; }\n'
     '        if (!mapWindow(gTm[c], thermal_tm_base[c])) {native_thermal_info[0] = 0x10 + c; return;}'),
]

