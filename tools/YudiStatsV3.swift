import SwiftUI
import AppKit
import CoreWLAN
import Darwin
import IOKit
import IOKit.ps

// MARK: - Fixed-Width Stacked Menu Bar Snapshot (zero horizontal jitter)

struct MenuBarSnapshot: Equatable {
    let cpu: Int
    let ram: Int
    let ssd: Int
    let upText: String
    let downText: String
}

// MARK: - Live Telemetry Model (v3.7: Fixed-Width Stacked MenuBar + SLPI ALS/Gravity + ultra-low idle CPU)

final class SystemStatsModel: ObservableObject {
    var cpuPercent: Double = 0
    var cpuUser: Double = 0
    var cpuSys: Double = 0
    var cpuTempC: Double = 0
    var cpuFreqRangeText: String = "--"
    var cpuClusterText: String = "--"
    var gpuTempC: Double = 0
    var gpuFreqMHz: Int = 0
    var gpuBusyPct: Int = 0
    var socTempC: Double = 0
    var cpuHistory: [Double] = Array(repeating: 0, count: 40)
    var loadAvg: String = "0.00 / 0.00 / 0.00"

    var memPercent: Double = 0
    var memUsedGB: Double = 0
    var memTotalGB: Double = 12.0
    var memAppGB: Double = 0
    var memWiredGB: Double = 0
    var memCompressedGB: Double = 0
    var memSwapGB: Double = 0

    var netDownKB: Double = 0
    var netUpKB: Double = 0
    var netTotalInGB: Double = 0
    var netTotalOutMB: Double = 0
    var netHistory: [Double] = Array(repeating: 0, count: 40)
    var netIP: String = "--"
    var netWifiInfo: String = "en0"
    var netPacketsIn: UInt64 = 0
    var netPacketsOut: UInt64 = 0
    var netErrors: UInt64 = 0

    var battPercent: Int = 100
    var battExternal: Bool = false
    var battCharging: Bool = false
    var battWatts: Double = 0
    var battCellWatts: Double = 0
    var battVolts: Double = 0
    var battAmps: Double = 0
    var battTempC: Double = 0
    var battCycles: Int = 0
    var battHealth: Int = 100
    var adapterVolts: Double = 0
    var adapterAmps: Double = 0
    var adapterMaxWatts: Double = 0
    var adapterLiveWatts: Double = 0

    var diskUsedGB: Double = 0
    var diskTotalGB: Double = 0
    var diskPercent: Int = 0
    var uptimeText: String = "--"
    var kernelRelease: String = "25.5.0"
    var cpuBrand: String = "Snapdragon 8+ Gen 1 · 8 核"
    var gpuModel: String = "Adreno 730 · NativeMetal"
    var displayInfo: String = "2880×1800 · 120 Hz"

    // SLPI physical sensors (ams TCS3701 ALS + BMI3x0 3-axis Accelerometer via ArmDTPlatform IORegistry)
    var slpiStage: Int = 0
    var alsMlux: Int = 0
    var alsSamples: Int = 0
    var accelOrientation: Int = -1
    var accelSamples: Int = 0
    var alsDisplayText: String = "待机"
    var accelDisplayText: String = "待机"

    var autoRotate: Bool = false
    var autoBrightness: Bool = false
    var displayAngle: Int = 0
    var keepAwake: Bool = false
    var mouseNaturalScroll: Bool = true
    var trackpadNaturalScroll: Bool = true
    var showDetails: Bool = true

    var isPopoverVisible: Bool = false {
        didSet {
            if isPopoverVisible != oldValue {
                rescheduleTimer()
                if isPopoverVisible {
                    refresh(forceFull: true)
                }
            }
        }
    }

    private var prevUser: UInt64 = 0
    private var prevSys: UInt64 = 0
    private var prevIdle: UInt64 = 0
    private var prevNice: UInt64 = 0
    private var hasPrevCPU = false

    private var prevInBytes: UInt64 = 0
    private var prevOutBytes: UInt64 = 0
    private var prevNetTime: CFAbsoluteTime = 0
    private var hasPrevNet = false
    private var lastDiskTime: CFAbsoluteTime = 0
    private var lastBattTime: CFAbsoluteTime = 0
    private var lastWifiTime: CFAbsoluteTime = 0
    private var lastMenuBarSnapshot: MenuBarSnapshot?

    // Auto-rotation debounce + cooldown + auto-brightness smoothing state
    private var pendingOri: Int = -1
    private var pendingOriTicks: Int = 0
    private var lastRotateTime: CFAbsoluteTime = 0
    private var smoothedBrightness: Double = -1
    private var lastAutoBrightness: Double = -1
    private var lastAutoBrightWriteTime: CFAbsoluteTime = 0
    private var autoBrightPauseUntil: CFAbsoluteTime = 0

    private var caffeinateProc: Process?
    private var timer: Timer?
    private var sensorTimer: Timer?
    var onStatusBarUpdate: ((MenuBarSnapshot) -> Void)?

    private let rotateFlagPath = (NSHomeDirectory() as NSString).appendingPathComponent(".yudi_auto_rotate")
    private let brightFlagPath = (NSHomeDirectory() as NSString).appendingPathComponent(".yudi_auto_brightness")

    init() {
        var uts = utsname()
        if uname(&uts) == 0 {
            let rel = withUnsafePointer(to: &uts.release) {
                $0.withMemoryRebound(to: CChar.self, capacity: Int(_SYS_NAMELEN)) {
                    String(cString: $0)
                }
            }
            self.kernelRelease = rel
        }
        var brandBuf = [CChar](repeating: 0, count: 128)
        var brandSz = brandBuf.count
        if sysctlbyname("machdep.cpu.brand_string", &brandBuf, &brandSz, nil, 0) == 0 {
            let b = String(cString: brandBuf).trimmingCharacters(in: .whitespacesAndNewlines)
            if !b.isEmpty && b != "ARM processor" {
                self.cpuBrand = "\(b) · 8 核"
            }
        }
        self.memTotalGB = Double(ProcessInfo.processInfo.physicalMemory) / 1_073_741_824.0
        self.gpuModel = Self.detectGpuModel()
        self.autoRotate = FileManager.default.fileExists(atPath: rotateFlagPath)
        self.autoBrightness = FileManager.default.fileExists(atPath: brightFlagPath)
        let scrollDef = UserDefaults.standard.persistentDomain(forName: UserDefaults.globalDomain)?["com.apple.swipescrolldirection"] as? Bool ?? true
        self.mouseNaturalScroll = scrollDef
        self.trackpadNaturalScroll = scrollDef

        refresh(forceFull: true)
        rescheduleTimer()
        rescheduleSensorTimer()
    }

    deinit {
        timer?.invalidate()
        sensorTimer?.invalidate()
        caffeinateProc?.terminate()
    }

    private func rescheduleSensorTimer() {
        sensorTimer?.invalidate()
        sensorTimer = nil
        guard autoRotate || autoBrightness else { return }
        let t = Timer(timeInterval: 0.25, repeats: true) { [weak self] _ in
            self?.sensorTick()
        }
        t.tolerance = 0.05
        RunLoop.main.add(t, forMode: .common)
        sensorTimer = t
    }

    private static var dsLoaded = false
    private typealias DSGetBrightnessFn = @convention(c) (UInt32, UnsafeMutablePointer<Float>) -> Int32
    private typealias DSSetBrightnessFn = @convention(c) (UInt32, Float) -> Int32
    private static var dsGetFn: DSGetBrightnessFn?
    private static var dsSetFn: DSSetBrightnessFn?

    private static func loadDisplayServices() {
        guard !dsLoaded else { return }
        dsLoaded = true
        if let h = dlopen("/System/Library/PrivateFrameworks/DisplayServices.framework/DisplayServices", RTLD_LAZY) {
            if let p = dlsym(h, "DisplayServicesGetBrightness") {
                dsGetFn = unsafeBitCast(p, to: DSGetBrightnessFn.self)
            }
            if let p = dlsym(h, "DisplayServicesSetBrightness") {
                dsSetFn = unsafeBitCast(p, to: DSSetBrightnessFn.self)
            }
        }
    }

    private func readDisplayBrightness() -> Double? {
        Self.loadDisplayServices()
        guard let fn = Self.dsGetFn else { return nil }
        var v: Float = 0
        return fn(CGMainDisplayID(), &v) == 0 ? Double(v) : nil
    }

    private func writeDisplayBrightness(_ value: Double) {
        Self.loadDisplayServices()
        guard let fn = Self.dsSetFn else { return }
        // Never allow ALS to dim below 0.25 (KTZ8866 ~650 DBV, comfortably visible in a pitch-dark room)
        let clamped = max(0.25, min(1.0, value))
        _ = fn(CGMainDisplayID(), Float(clamped))
    }

    // Weber-Fechner perceptual curve in log10(lux + 1) space, calibrated to yudi's behind-glass
    // ams TCS3701 readings (1-5 lux dim indoor, 20-80 lux normal indoor, 200+ lux bright window).
    private static func targetBrightness(forLux lux: Double) -> Double {
        let anchors: [(Double, Double)] = [
            (0.0,    0.28),   // pitch dark room / sensor covered (always comfortably readable, never black)
            (2.0,    0.42),   // dim bedroom / low indoor ambient
            (10.0,   0.55),   // normal indoor
            (40.0,   0.68),   // well-lit room
            (150.0,  0.80),   // bright office / desk lamp
            (500.0,  0.90),   // near window
            (2000.0, 1.00)    // bright daylight / outdoor
        ]
        if lux <= anchors[0].0 { return anchors[0].1 }
        let l = log10(lux + 1.0)
        for i in 1..<anchors.count {
            if lux <= anchors[i].0 {
                let x0 = log10(anchors[i - 1].0 + 1.0)
                let x1 = log10(anchors[i].0 + 1.0)
                let t = (l - x0) / max(1e-6, x1 - x0)
                return anchors[i - 1].1 + (anchors[i].1 - anchors[i - 1].1) * t
            }
        }
        return 1.0
    }

    private func sampleSlpiSensors() {
        let svc = IOServiceGetMatchingService(kIOMainPortDefault, IOServiceMatching("ArmDTPlatform"))
        guard svc != 0 else { return }
        defer { IOObjectRelease(svc) }
        func readInt(_ key: String) -> Int? {
            IORegistryEntryCreateCFProperty(svc, key as CFString, kCFAllocatorDefault, 0)?.takeRetainedValue() as? Int
        }
        if let st = readInt("YudiSlpiStage") { slpiStage = st }
        if let mlux = readInt("YudiAlsMlux") { alsMlux = max(0, mlux) }
        if let n = readInt("YudiAlsSamples") { alsSamples = n }
        if let deg = readInt("YudiOrientationDeg") { accelOrientation = deg }
        if let n = readInt("YudiAccelSamples") { accelSamples = n }

        if slpiStage >= 12 && alsSamples > 0 {
            alsDisplayText = String(format: "%.1f lux · TCS3701", Double(alsMlux) / 1000.0)
        } else {
            alsDisplayText = slpiStage > 0 ? "启动中 (\(slpiStage))" : "未启用"
        }
        if slpiStage >= 12 && accelSamples > 0 {
            accelDisplayText = accelOrientation >= 0 ? "\(accelOrientation)° · BMI3x0" : "平放 · BMI3x0"
        } else {
            accelDisplayText = slpiStage > 0 ? "启动中 (\(slpiStage))" : "未启用"
        }
    }

    private func sensorTick() {
        sampleSlpiSensors()
        // 1. Hardware Auto-Rotation (BMI3x0 via SLPI, 2-tick ~0.5s snappy debounce + 1.5s cooldown)
        if autoRotate && slpiStage >= 12 && accelSamples > 0 {
            let now = CFAbsoluteTimeGetCurrent()
            let deg = accelOrientation
            if deg == 0 || deg == 90 || deg == 180 || deg == 270 {
                if deg == pendingOri {
                    pendingOriTicks += 1
                } else {
                    pendingOri = deg
                    pendingOriTicks = 1
                }
                if pendingOriTicks >= 2 && deg != displayAngle && (now - lastRotateTime) >= 1.5 {
                    lastRotateTime = now
                    applyDisplayAngle(deg)
                }
            }
        }
        // 2. Hardware Auto-Brightness (ams TCS3701 via SLPI, behind-glass log-lux + deadband + safe floor >= 0.25)
        if autoBrightness && slpiStage >= 12 && alsSamples > 0 {
            let now = CFAbsoluteTimeGetCurrent()
            if let curB = readDisplayBrightness(), curB > 0.02 {
                if lastAutoBrightness >= 0 && abs(curB - lastAutoBrightness) > 0.07 {
                    autoBrightPauseUntil = now + 180.0
                    smoothedBrightness = curB
                    lastAutoBrightness = curB
                } else if now >= autoBrightPauseUntil && (now - lastAutoBrightWriteTime) >= 1.2 {
                    let raw = Self.targetBrightness(forLux: Double(alsMlux) / 1000.0)
                    if smoothedBrightness < 0 {
                        smoothedBrightness = curB
                    }
                    let diff = raw - smoothedBrightness
                    // Asymmetric smoothing + rate cap (<= 0.04 brightening, <= 0.025 dimming) + 0.035 deadband to prevent I2C churn
                    let alpha = diff > 0 ? 0.30 : 0.16
                    let step = max(-0.025, min(0.040, diff * alpha))
                    smoothedBrightness = max(0.25, min(1.0, smoothedBrightness + step))
                    if abs(smoothedBrightness - curB) >= 0.035 {
                        writeDisplayBrightness(smoothedBrightness)
                        lastAutoBrightness = smoothedBrightness
                        lastAutoBrightWriteTime = now
                    }
                }
            }
        }
    }

    private func rescheduleTimer() {
        timer?.invalidate()
        // 3.0s low-power polling when popover is closed, 1.5s live refresh when open
        let interval: TimeInterval = isPopoverVisible ? 1.5 : 3.0
        let t = Timer(timeInterval: interval, repeats: true) { [weak self] _ in
            self?.refresh(forceFull: false)
        }
        t.tolerance = isPopoverVisible ? 0.2 : 0.6
        RunLoop.main.add(t, forMode: .common)
        timer = t
    }

    private static var mpLoaded = false

    private func loadMonitorPanel() {
        if !Self.mpLoaded {
            _ = dlopen("/System/Library/PrivateFrameworks/MonitorPanel.framework/MonitorPanel", RTLD_LAZY)
            Self.mpLoaded = true
        }
    }

    private func readDisplayAngle() -> Int {
        loadMonitorPanel()
        guard let mgrCls = NSClassFromString("MPDisplayMgr") as? NSObject.Type else { return 0 }
        let mgr = mgrCls.init()
        let displaysSel = NSSelectorFromString("displays")
        guard mgr.responds(to: displaysSel),
              let arr = mgr.perform(displaysSel)?.takeUnretainedValue() as? [NSObject] else { return 0 }
        let canSel = NSSelectorFromString("canChangeOrientation")
        let oriSel = NSSelectorFromString("orientation")
        for d in arr {
            if d.responds(to: canSel),
               let can = d.value(forKey: "canChangeOrientation") as? Bool, can,
               d.responds(to: oriSel),
               let ori = d.value(forKey: "orientation") as? Int {
                return ori
            }
        }
        return 0
    }

    private func applyDisplayAngle(_ angle: Int) {
        loadMonitorPanel()
        guard let mgrCls = NSClassFromString("MPDisplayMgr") as? NSObject.Type else { return }
        let mgr = mgrCls.init()
        let displaysSel = NSSelectorFromString("displays")
        guard mgr.responds(to: displaysSel),
              let arr = mgr.perform(displaysSel)?.takeUnretainedValue() as? [NSObject] else { return }
        let setOriSel = NSSelectorFromString("setOrientation:")
        typealias SetOriIMP = @convention(c) (AnyObject, Selector, Int32) -> Void
        for d in arr {
            if let can = d.value(forKey: "canChangeOrientation") as? Bool, can,
               d.responds(to: setOriSel),
               let method = class_getInstanceMethod(type(of: d), setOriSel) {
                let imp = unsafeBitCast(method_getImplementation(method), to: SetOriIMP.self)
                imp(d, setOriSel, Int32(angle))
                self.displayAngle = angle
                notifyUI()
                break
            }
        }
    }

    func setDisplayAngle(_ angle: Int) {
        // Manual lock from context menu disables automatic sensor rotation
        autoRotate = false
        try? FileManager.default.removeItem(atPath: rotateFlagPath)
        rescheduleSensorTimer()
        applyDisplayAngle(angle)
    }

    func toggleAutoRotate() {
        sampleSlpiSensors()
        if slpiStage >= 12 && accelSamples > 0 {
            autoRotate.toggle()
            if autoRotate {
                FileManager.default.createFile(atPath: rotateFlagPath, contents: Data("auto\n".utf8))
                pendingOri = -1
                pendingOriTicks = 0
                if accelOrientation == 0 || accelOrientation == 90 || accelOrientation == 180 || accelOrientation == 270 {
                    if accelOrientation != displayAngle { applyDisplayAngle(accelOrientation) }
                }
            } else {
                try? FileManager.default.removeItem(atPath: rotateFlagPath)
            }
            rescheduleSensorTimer()
            notifyUI()
        } else {
            let cur = readDisplayAngle()
            let next = (cur == 0 || cur == 180) ? 90 : 0
            applyDisplayAngle(next)
        }
    }

    func toggleAutoBrightness() {
        autoBrightness.toggle()
        if autoBrightness {
            FileManager.default.createFile(atPath: brightFlagPath, contents: Data("1\n".utf8))
            smoothedBrightness = -1
            lastAutoBrightness = -1
            autoBrightPauseUntil = 0
            sensorTick()
        } else {
            try? FileManager.default.removeItem(atPath: brightFlagPath)
        }
        rescheduleSensorTimer()
        notifyUI()
    }

    func toggleKeepAwake() {
        keepAwake.toggle()
        if keepAwake {
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/usr/bin/caffeinate")
            p.arguments = ["-d", "-i"]
            try? p.run()
            caffeinateProc = p
        } else {
            caffeinateProc?.terminate()
            caffeinateProc = nil
        }
        notifyUI()
    }

    func toggleMouseScroll() {
        mouseNaturalScroll.toggle()
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/usr/bin/defaults")
        p.arguments = ["write", "-g", "com.apple.swipescrolldirection", "-bool", mouseNaturalScroll ? "true" : "false"]
        try? p.run()
        notifyUI()
    }

    func toggleTrackpadScroll() {
        trackpadNaturalScroll.toggle()
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/usr/bin/defaults")
        p.arguments = ["write", "com.apple.AppleMultitouchTrackpad", "TrackpadMomentumScroll", "-bool", trackpadNaturalScroll ? "true" : "false"]
        try? p.run()
        notifyUI()
    }

    func toggleDetails() {
        showDetails.toggle()
        notifyUI()
    }

    private func notifyUI() {
        if isPopoverVisible {
            objectWillChange.send()
        }
    }

    func refresh(forceFull: Bool = false) {
        let now = CFAbsoluteTimeGetCurrent()
        sampleCPU(recordHistory: isPopoverVisible || forceFull)
        sampleMemory()
        sampleNetwork(now: now, recordHistory: isPopoverVisible || forceFull)

        if forceFull || (now - lastDiskTime) >= 30.0 {
            sampleDisk()
            lastDiskTime = now
        }
        if isPopoverVisible || forceFull {
            sampleUptime()
            sampleHardwareTelemetry()
            if forceFull || (now - lastWifiTime) >= 6.0 {
                sampleWifiInfo()
                lastWifiTime = now
            }
            sampleDisplayInfo()
            sampleSlpiSensors()
            if forceFull || (now - lastBattTime) >= 3.0 {
                sampleBattery()
                lastBattTime = now
            }
            displayAngle = readDisplayAngle()
        }

        let fmtSpeed: (Double) -> String = { kb in
            if kb >= 1024.0 * 100.0 { return String(format: "%.0f M", kb / 1024.0) }
            if kb >= 1024.0 { return String(format: "%.1f M", kb / 1024.0) }
            if kb >= 100.0 { return String(format: "%.0f K", kb) }
            return String(format: "%.1f K", kb)
        }
        let snap = MenuBarSnapshot(
            cpu: Int(cpuPercent.rounded()),
            ram: Int(memPercent.rounded()),
            ssd: diskPercent,
            upText: fmtSpeed(netUpKB),
            downText: fmtSpeed(netDownKB)
        )
        if snap != lastMenuBarSnapshot {
            lastMenuBarSnapshot = snap
            onStatusBarUpdate?(snap)
        }

        // Single batched SwiftUI update ONLY when the popover is actually visible!
        if isPopoverVisible {
            objectWillChange.send()
        }
    }

    private func sampleCPU(recordHistory: Bool) {
        var count = mach_msg_type_number_t(MemoryLayout<host_cpu_load_info_data_t>.size / MemoryLayout<integer_t>.size)
        var info = host_cpu_load_info()
        let kr = withUnsafeMutablePointer(to: &info) {
            $0.withMemoryRebound(to: integer_t.self, capacity: Int(count)) {
                host_statistics(mach_host_self(), HOST_CPU_LOAD_INFO, $0, &count)
            }
        }
        if kr == KERN_SUCCESS {
            let u = UInt64(info.cpu_ticks.0)
            let s = UInt64(info.cpu_ticks.1)
            let i = UInt64(info.cpu_ticks.2)
            let n = UInt64(info.cpu_ticks.3)
            if hasPrevCPU {
                let du = u &- prevUser
                let ds = s &- prevSys
                let di = i &- prevIdle
                let dn = n &- prevNice
                let tot = du + ds + di + dn
                if tot > 0 {
                    cpuUser = Double(du + dn) * 100.0 / Double(tot)
                    cpuSys = Double(ds) * 100.0 / Double(tot)
                    cpuPercent = min(100.0, cpuUser + cpuSys)
                    if recordHistory {
                        cpuHistory.removeFirst()
                        cpuHistory.append(cpuPercent)
                    }
                }
            }
            prevUser = u; prevSys = s; prevIdle = i; prevNice = n
            hasPrevCPU = true
        }
        if recordHistory {
            var loads = [Double](repeating: 0, count: 3)
            if getloadavg(&loads, 3) == 3 {
                loadAvg = String(format: "%.2f / %.2f / %.2f", loads[0], loads[1], loads[2])
            }
        }
    }

    private func sampleMemory() {
        var stats = vm_statistics64()
        // XNU 12377 HOST_VM_INFO64_COUNT is 62 integer_t's (Xcode 27 SDK struct grew to 104).
        var count = mach_msg_type_number_t(min(62, MemoryLayout<vm_statistics64_data_t>.size / MemoryLayout<integer_t>.size))
        let kr = withUnsafeMutablePointer(to: &stats) {
            $0.withMemoryRebound(to: integer_t.self, capacity: Int(count)) {
                host_statistics64(mach_host_self(), HOST_VM_INFO64, $0, &count)
            }
        }
        if kr == KERN_SUCCESS {
            let pageSize = Double(vm_kernel_page_size)
            let active = Double(stats.active_count) * pageSize
            let wired = Double(stats.wire_count) * pageSize
            let comp = Double(stats.compressor_page_count) * pageSize
            let internalPages = Double(stats.internal_page_count) * pageSize
            let purgeable = Double(stats.purgeable_count) * pageSize
            let app = max(0, internalPages - purgeable)
            let used = active + wired + comp
            memAppGB = app / 1_073_741_824.0
            memWiredGB = wired / 1_073_741_824.0
            memCompressedGB = comp / 1_073_741_824.0
            memUsedGB = used / 1_073_741_824.0
            memPercent = min(100.0, (memUsedGB / max(1.0, memTotalGB)) * 100.0)
        }
        if isPopoverVisible {
            var swap = xsw_usage()
            var sz = MemoryLayout<xsw_usage>.size
            if sysctlbyname("vm.swapusage", &swap, &sz, nil, 0) == 0 {
                memSwapGB = Double(swap.xsu_used) / 1_073_741_824.0
            }
        }
    }

    private func sampleNetwork(now: CFAbsoluteTime, recordHistory: Bool) {
        var ifaddr: UnsafeMutablePointer<ifaddrs>?
        guard getifaddrs(&ifaddr) == 0, let first = ifaddr else { return }
        defer { freeifaddrs(ifaddr) }

        var inB: UInt64 = 0, outB: UInt64 = 0
        var inP: UInt64 = 0, outP: UInt64 = 0, errs: UInt64 = 0
        var ipStr = "--"

        var ptr: UnsafeMutablePointer<ifaddrs>? = first
        while let cur = ptr {
            if let namePtr = cur.pointee.ifa_name, strcmp(namePtr, "en0") == 0, let addr = cur.pointee.ifa_addr {
                let fam = addr.pointee.sa_family
                if fam == UInt8(AF_LINK), let data = cur.pointee.ifa_data {
                    let ifd = data.assumingMemoryBound(to: if_data.self).pointee
                    inB = UInt64(ifd.ifi_ibytes)
                    outB = UInt64(ifd.ifi_obytes)
                    inP = UInt64(ifd.ifi_ipackets)
                    outP = UInt64(ifd.ifi_opackets)
                    errs = UInt64(ifd.ifi_ierrors) + UInt64(ifd.ifi_oerrors)
                } else if recordHistory && fam == UInt8(AF_INET) {
                    var host = [CChar](repeating: 0, count: Int(NI_MAXHOST))
                    if getnameinfo(addr, socklen_t(addr.pointee.sa_len), &host, socklen_t(host.count), nil, 0, NI_NUMERICHOST) == 0 {
                        ipStr = String(cString: host)
                    }
                }
            }
            ptr = cur.pointee.ifa_next
        }

        if recordHistory {
            netIP = ipStr
            netTotalInGB = Double(inB) / 1_073_741_824.0
            netTotalOutMB = Double(outB) / 1_048_576.0
            netPacketsIn = inP
            netPacketsOut = outP
            netErrors = errs
        }

        if hasPrevNet {
            let dt = max(0.5, now - prevNetTime)
            let din = inB >= prevInBytes ? Double(inB - prevInBytes) : 0
            let dout = outB >= prevOutBytes ? Double(outB - prevOutBytes) : 0
            netDownKB = din / dt / 1024.0
            netUpKB = dout / dt / 1024.0
            if recordHistory {
                netHistory.removeFirst()
                netHistory.append(netDownKB + netUpKB)
            }
        }
        prevInBytes = inB
        prevOutBytes = outB
        prevNetTime = now
        hasPrevNet = true
    }

    private func sampleDisk() {
        var st = statfs()
        if statfs("/", &st) == 0 {
            let total = Double(st.f_blocks) * Double(st.f_bsize)
            let free = Double(st.f_bavail) * Double(st.f_bsize)
            let used = max(0, total - free)
            diskTotalGB = total / 1_000_000_000.0
            diskUsedGB = used / 1_000_000_000.0
            diskPercent = total > 0 ? Int((used * 100.0 / total).rounded()) : 0
        }
    }

    private func sampleHardwareTelemetry() {
        var sz: Int = 0
        guard sysctlbyname("kern.yudi_telemetry", nil, &sz, nil, 0) == 0, sz > 1, sz <= 4096 else {
            return
        }
        var buf = [CChar](repeating: 0, count: sz + 1)
        guard sysctlbyname("kern.yudi_telemetry", &buf, &sz, nil, 0) == 0 else {
            return
        }
        let text = String(cString: buf)
        var d0Khz = 0, d1Khz = 0, d2Khz = 0
        for rawLine in text.split(separator: "\n") {
            let line = String(rawLine)
            func intField(_ prefix: String) -> Int? {
                guard let r = line.range(of: prefix) else { return nil }
                let tail = line[r.upperBound...]
                let token = tail.prefix { $0 == "-" || ($0 >= "0" && $0 <= "9") }
                return Int(token)
            }
            if line.hasPrefix("thermal ") {
                let t0 = intField("d0=") ?? 0
                let t1 = intField("d1=") ?? 0
                let t2 = intField("d2=") ?? 0
                let tc = intField("cpuss=") ?? 0
                let tg = intField("gpu=") ?? 0
                let to = intField("other=") ?? 0
                let peakCpuMc = max(t0, max(t1, max(t2, tc)))
                if peakCpuMc > 1000 && peakCpuMc < 130000 {
                    cpuTempC = Double(peakCpuMc) / 1000.0
                }
                if tg > 1000 && tg < 130000 {
                    gpuTempC = Double(tg) / 1000.0
                }
                if to > 1000 && to < 130000 {
                    socTempC = Double(to) / 1000.0
                }
            } else if line.hasPrefix("gpu ") {
                if let m = intField("mhz="), m >= 0 { gpuFreqMHz = m }
                if let b = intField("busy="), b >= 0 { gpuBusyPct = min(100, b) }
            } else if line.hasPrefix("d0 ") {
                d0Khz = intField("state_khz=") ?? intField("vote_khz=") ?? 0
            } else if line.hasPrefix("d1 ") {
                d1Khz = intField("state_khz=") ?? intField("vote_khz=") ?? 0
            } else if line.hasPrefix("d2 ") {
                d2Khz = intField("state_khz=") ?? intField("vote_khz=") ?? 0
            }
        }
        let freqs = [d0Khz, d1Khz, d2Khz].filter { $0 > 0 }
        if let lo = freqs.min(), let hi = freqs.max() {
            cpuFreqRangeText = String(format: "%.2f – %.2f GHz", Double(lo) / 1_000_000.0, Double(hi) / 1_000_000.0)
        }
        if d0Khz > 0 && d1Khz > 0 && d2Khz > 0 {
            cpuClusterText = String(format: "E %.2f · M %.2f · X2 %.2f G", Double(d0Khz) / 1e6, Double(d1Khz) / 1e6, Double(d2Khz) / 1e6)
        }
    }

    private func sampleUptime() {
        var bt = timeval()
        var sz = MemoryLayout<timeval>.size
        if sysctlbyname("kern.boottime", &bt, &sz, nil, 0) == 0 {
            let secs = max(0, Int(Date().timeIntervalSince1970) - bt.tv_sec)
            let h = secs / 3600
            let m = (secs % 3600) / 60
            uptimeText = h > 0 ? "\(h) 小时 \(m) 分钟" : "\(m) 分钟"
        }
    }

    private func sampleBattery() {
        guard let snap = IOPSCopyPowerSourcesInfo()?.takeRetainedValue(),
              let list = IOPSCopyPowerSourcesList(snap)?.takeRetainedValue() as? [CFTypeRef],
              let first = list.first,
              let desc = IOPSGetPowerSourceDescription(snap, first)?.takeUnretainedValue() as? [String: Any] else {
            return
        }
        battPercent = desc[kIOPSCurrentCapacityKey as String] as? Int ?? 100
        let state = desc[kIOPSPowerSourceStateKey as String] as? String ?? ""
        battExternal = (state == kIOPSACPowerValue as String)
        battCharging = desc[kIOPSIsChargingKey as String] as? Bool ?? false

        let yudiSvc = IOServiceGetMatchingService(kIOMainPortDefault, IOServiceMatching("YudiBattery"))
        let service = yudiSvc != 0 ? yudiSvc : IOServiceGetMatchingService(kIOMainPortDefault, IOServiceMatching("AppleSmartBattery"))
        if service != 0 {
            defer { IOObjectRelease(service) }
            func readSigned64(_ key: String) -> Int64? {
                guard let raw = IORegistryEntryCreateCFProperty(service, key as CFString, kCFAllocatorDefault, 0)?.takeRetainedValue(),
                      let num = raw as? NSNumber else { return nil }
                return Int64(bitPattern: num.uint64Value)
            }
            if let v = readSigned64("Voltage"), v > 0 {
                battVolts = Double(v) / 1000.0
            }
            if let a = readSigned64("InstantAmperage") ?? readSigned64("Amperage") {
                battAmps = Double(a) / 1000.0
            }
            if let t = readSigned64("Temperature"), t > 0 {
                battTempC = Double(t) / 100.0
            }
            if let c = readSigned64("CycleCount"), c >= 0 {
                battCycles = Int(c)
            }
            let nomCap = readSigned64("NominalChargeCapacity") ?? readSigned64("AppleRawMaxCapacity") ?? 0
            let designCap = readSigned64("DesignCapacity") ?? 0
            if nomCap > 0 && designCap > 0 {
                battHealth = min(100, max(1, Int((Double(nomCap) * 100.0 / Double(designCap)).rounded())))
            }
            battCellWatts = battVolts * battAmps

            adapterVolts = 0
            adapterAmps = 0
            adapterMaxWatts = 0
            adapterLiveWatts = 0
            if let ad = IORegistryEntryCreateCFProperty(service, "AdapterDetails" as CFString, kCFAllocatorDefault, 0)?.takeRetainedValue() as? [String: Any] {
                if let mv = (ad["AdapterVoltage"] as? NSNumber)?.int64Value, mv > 0 {
                    adapterVolts = Double(mv) / 1000.0
                }
                if let ma = (ad["Current"] as? NSNumber)?.int64Value, ma > 0 {
                    adapterAmps = Double(ma) / 1000.0
                }
                if let w = (ad["Watts"] as? NSNumber)?.int64Value, w > 0 {
                    // SM8475 QTI battmgr publishes PowerMax in mW (e.g. 9890 mW = 9.9 W); AppleSmartBattery uses W
                    adapterMaxWatts = w > 250 ? (Double(w) / 1000.0) : Double(w)
                }
                adapterLiveWatts = adapterVolts * adapterAmps
            }
            if battExternal {
                battWatts = adapterLiveWatts > 0.1 ? adapterLiveWatts : (adapterMaxWatts > 0.1 ? adapterMaxWatts : abs(battCellWatts))
            } else {
                battWatts = abs(battCellWatts)
            }
        }
    }

    private static func detectGpuModel() -> String {
        let matching = IOServiceMatching("IOAccelerator")
        var iter: io_iterator_t = 0
        guard IOServiceGetMatchingServices(kIOMainPortDefault, matching, &iter) == KERN_SUCCESS else {
            return "Adreno 730 · NativeMetal"
        }
        defer { IOObjectRelease(iter) }
        var svc = IOIteratorNext(iter)
        while svc != 0 {
            defer { IOObjectRelease(svc); svc = IOIteratorNext(iter) }
            if let prop = IORegistryEntryCreateCFProperty(svc, "model" as CFString, kCFAllocatorDefault, 0)?.takeRetainedValue() {
                if let s = prop as? String, !s.isEmpty {
                    return "\(s) · NativeMetal"
                } else if let d = prop as? Data, let s = String(data: d, encoding: .utf8)?.trimmingCharacters(in: CharacterSet(charactersIn: "\0 \n")), !s.isEmpty {
                    return "\(s) · NativeMetal"
                }
            }
        }
        return "Adreno 730 · NativeMetal"
    }

    private func sampleWifiInfo() {
        guard let iface = CWWiFiClient.shared().interface() else {
            netWifiInfo = "en0 · \(netIP)"
            return
        }
        let rssi = iface.rssiValue()
        let ch = iface.wlanChannel()
        var parts: [String] = []
        if let c = ch {
            let band = c.channelBand == .band5GHz ? "5GHz" : (c.channelBand == .band2GHz ? "2.4GHz" : "6GHz")
            parts.append("\(band) Ch\(c.channelNumber)")
        }
        if rssi != 0 {
            parts.append("\(rssi) dBm")
        }
        netWifiInfo = parts.isEmpty ? "en0 · \(netIP)" : parts.joined(separator: " · ")
    }

    private func sampleDisplayInfo() {
        let did = CGMainDisplayID()
        if let mode = CGDisplayCopyDisplayMode(did) {
            let w = mode.pixelWidth
            let h = mode.pixelHeight
            let hz = mode.refreshRate > 1 ? Int(mode.refreshRate.rounded()) : 120
            displayInfo = "\(w)×\(h) · \(hz) Hz"
        }
    }
}

// MARK: - Sparkline View

struct SparklineView: View {
    let values: [Double]
    let maxVal: Double
    let color: Color

    var body: some View {
        GeometryReader { geo in
            let w = geo.size.width
            let h = geo.size.height
            let cap = max(maxVal, values.max() ?? 1, 1)
            Path { path in
                for (i, v) in values.enumerated() {
                    let x = w * CGFloat(i) / CGFloat(max(1, values.count - 1))
                    let y = h - (h * CGFloat(min(v, cap) / cap))
                    if i == 0 { path.move(to: CGPoint(x: x, y: y)) }
                    else { path.addLine(to: CGPoint(x: x, y: y)) }
                }
            }
            .stroke(color, style: StrokeStyle(lineWidth: 1.5, lineCap: .round, lineJoin: .round))
        }
    }
}

// MARK: - Dashboard Popover UI

struct DashboardView: View {
    @ObservedObject var model: SystemStatsModel

    var body: some View {
        VStack(spacing: 10) {
            // Header
            HStack(spacing: 10) {
                ZStack {
                    RoundedRectangle(cornerRadius: 8)
                        .fill(Color.blue.opacity(0.18))
                        .frame(width: 30, height: 30)
                    Image(systemName: "ipad.landscape")
                        .font(.system(size: 15, weight: .semibold))
                        .foregroundColor(.blue)
                }
                VStack(alignment: .leading, spacing: 1) {
                    HStack(spacing: 6) {
                        Text("Xiaomi Pad 6 Max 14")
                            .font(.system(size: 13, weight: .semibold))
                        Text("v3.11")
                            .font(.system(size: 10, weight: .medium))
                            .padding(.horizontal, 5).padding(.vertical, 1)
                            .background(Color.primary.opacity(0.08))
                            .cornerRadius(4)
                    }
                    Text("macOS 27.3 · SM8475 yudi")
                        .font(.system(size: 10.5))
                        .foregroundColor(.secondary)
                }
                Spacer()
                Button(action: { NSApp.terminate(nil) }) {
                    Image(systemName: "power")
                        .font(.system(size: 12, weight: .medium))
                        .foregroundColor(.secondary)
                        .frame(width: 24, height: 24)
                        .background(Color.primary.opacity(0.06))
                        .clipShape(Circle())
                }
                .buttonStyle(.plain)
                .help("退出 YudiStats")
            }
            .padding(.horizontal, 4)

            // Row 1: CPU + RAM
            HStack(spacing: 8) {
                // CPU Card
                VStack(alignment: .leading, spacing: 5) {
                    HStack {
                        Label("处理器", systemImage: "cpu")
                            .font(.system(size: 11, weight: .medium))
                            .foregroundColor(.secondary)
                        Spacer()
                        if model.cpuTempC > 1.0 {
                            Text(String(format: "%.1f°C", model.cpuTempC))
                                .font(.system(size: 10.5, weight: .semibold, design: .rounded))
                                .foregroundColor(model.cpuTempC >= 75 ? .red : (model.cpuTempC >= 58 ? .orange : .green))
                                .padding(.horizontal, 5).padding(.vertical, 1)
                                .background((model.cpuTempC >= 75 ? Color.red : (model.cpuTempC >= 58 ? Color.orange : Color.green)).opacity(0.14))
                                .cornerRadius(4)
                        }
                        Text("\(Int(model.cpuPercent.rounded()))%")
                            .font(.system(size: 15, weight: .bold, design: .rounded))
                    }
                    SparklineView(values: model.cpuHistory, maxVal: 100, color: .blue)
                        .frame(height: 22)
                    if model.cpuFreqRangeText != "--" || model.cpuTempC > 1.0 {
                        Text(model.cpuTempC > 1.0 ? "\(model.cpuFreqRangeText) · \(String(format: "%.1f°C", model.cpuTempC))" : model.cpuFreqRangeText)
                            .font(.system(size: 9.5, weight: .medium, design: .monospaced))
                            .foregroundColor(.secondary)
                            .lineLimit(1)
                    }
                    Divider().opacity(0.4)
                    statRow("负载", model.loadAvg)
                    statRow("占比", String(format: "用户 %.0f%% · 系统 %.0f%%", model.cpuUser, model.cpuSys))
                    if model.cpuClusterText != "--" {
                        statRow("核心", model.cpuClusterText)
                    } else {
                        statRow("芯片", model.cpuBrand)
                    }
                }
                .padding(10)
                .background(Color.primary.opacity(0.045))
                .cornerRadius(12)

                // RAM Card
                VStack(alignment: .leading, spacing: 5) {
                    HStack {
                        Label("内存", systemImage: "memorychip")
                            .font(.system(size: 11, weight: .medium))
                            .foregroundColor(.secondary)
                        Spacer()
                        Text("\(Int(model.memPercent.rounded()))%")
                            .font(.system(size: 15, weight: .bold, design: .rounded))
                    }
                    ProgressView(value: model.memPercent, total: 100)
                        .tint(model.memPercent > 85 ? .orange : .green)
                    HStack {
                        Text(String(format: "%.1f / %.1f GB", model.memUsedGB, model.memTotalGB))
                            .font(.system(size: 10))
                            .foregroundColor(.secondary)
                        Spacer()
                        Text(model.memPercent > 85 ? "● 偏高" : "● 正常")
                            .font(.system(size: 10, weight: .medium))
                            .foregroundColor(model.memPercent > 85 ? .orange : .green)
                    }
                    Divider().opacity(0.4)
                    statRow("应用内存", String(format: "%.1f GB", model.memAppGB))
                    statRow("联动内存", String(format: "%.1f GB", model.memWiredGB))
                    statRow("压缩 / 交换", String(format: "%.1fG / %.1fG", model.memCompressedGB, model.memSwapGB))
                }
                .padding(10)
                .background(Color.primary.opacity(0.045))
                .cornerRadius(12)
            }

            // Row 2: Wi-Fi Card
            VStack(alignment: .leading, spacing: 5) {
                HStack {
                    Label("Wi-Fi", systemImage: "wifi")
                        .font(.system(size: 11.5, weight: .semibold))
                        .foregroundColor(.blue)
                    Spacer()
                    Text(String(format: "累计 ↓ %.2f GB · ↑ %.0f MB", model.netTotalInGB, model.netTotalOutMB))
                        .font(.system(size: 10))
                        .foregroundColor(.secondary)
                }
                HStack(alignment: .center) {
                    Text(String(format: "↓ %.0f KB/s", model.netDownKB))
                        .font(.system(size: 13, weight: .bold, design: .rounded))
                    Text(String(format: "↑ %.0f KB/s", model.netUpKB))
                        .font(.system(size: 13, weight: .bold, design: .rounded))
                        .padding(.leading, 8)
                    Spacer()
                    SparklineView(values: model.netHistory, maxVal: 500, color: .cyan)
                        .frame(width: 90, height: 18)
                }
                Divider().opacity(0.4)
                statRow("无线", model.netWifiInfo)
                statRow("接口", "en0 · \(model.netIP)")
                statRow("报文", "收 \(model.netPacketsIn) · 发 \(model.netPacketsOut) · 错 \(model.netErrors)")
            }
            .padding(10)
            .background(Color.primary.opacity(0.045))
            .cornerRadius(12)

            // Row 3: Battery / Power Card
            VStack(alignment: .leading, spacing: 5) {
                HStack {
                    Label(model.battExternal ? "外部供电 · \(model.battPercent)%" : "电池供电 · \(model.battPercent)%",
                          systemImage: model.battExternal ? "bolt.fill" : "battery.75")
                        .font(.system(size: 11.5, weight: .semibold))
                        .foregroundColor(.green)
                    Spacer()
                    if model.battTempC > 1.0 {
                        Text(String(format: "🌡 %.1f°C", model.battTempC))
                            .font(.system(size: 10.5, weight: .semibold, design: .rounded))
                            .foregroundColor(model.battTempC >= 42 ? .red : (model.battTempC >= 36 ? .orange : .blue))
                            .padding(.horizontal, 6).padding(.vertical, 2)
                            .background((model.battTempC >= 42 ? Color.red : (model.battTempC >= 36 ? Color.orange : Color.blue)).opacity(0.14))
                            .cornerRadius(6)
                    }
                    Text(model.battExternal ? String(format: "⚡ 供电 %.1f W", model.battWatts) : String(format: "⚡ %.1f W", model.battWatts))
                        .font(.system(size: 10.5, weight: .semibold, design: .rounded))
                        .padding(.horizontal, 7).padding(.vertical, 2)
                        .background(Color.green.opacity(0.16))
                        .cornerRadius(6)
                }
                ProgressView(value: Double(model.battPercent), total: 100)
                    .tint(.green)
                Divider().opacity(0.4)
                if model.battExternal && model.adapterVolts > 0.1 {
                    statRow("外部输入", String(format: "%.2f V · %.2f A (上限 %.1fW)", model.adapterVolts, model.adapterAmps, max(model.adapterMaxWatts, model.adapterLiveWatts)))
                }
                statRow("电芯电压 / 电流", String(format: "%.2f V · %+.2f A (%+.1fW)", model.battVolts, model.battAmps, model.battCellWatts))
                statRow("电池温度 / 机身", model.socTempC > 1.0
                        ? String(format: "电池 %.1f°C · 机身 %.1f°C", model.battTempC, model.socTempC)
                        : String(format: "电池 %.1f°C", model.battTempC))
                statRow("电池健康", String(format: "健康 %d%% · 循环 %d 次", model.battHealth, model.battCycles))
            }
            .padding(10)
            .background(Color.primary.opacity(0.045))
            .cornerRadius(12)

            // Row 4: Hardware & System (collapsible)
            if model.showDetails {
                VStack(alignment: .leading, spacing: 5) {
                    Label("硬件与系统", systemImage: "desktopcomputer")
                        .font(.system(size: 11.5, weight: .semibold))
                        .foregroundColor(.blue)
                    statRow("处理器", model.cpuTempC > 1.0 ? String(format: "%@ · %.1f°C", model.cpuBrand, model.cpuTempC) : model.cpuBrand)
                    statRow("GPU", model.gpuTempC > 1.0
                            ? (model.gpuFreqMHz > 0
                               ? String(format: "Adreno 730 · %d MHz · %.1f°C (%d%%)", model.gpuFreqMHz, model.gpuTempC, model.gpuBusyPct)
                               : String(format: "Adreno 730 · %.1f°C · NativeMetal", model.gpuTempC))
                            : model.gpuModel)
                    statRow("屏幕", "\(model.displayInfo) (\(model.displayAngle)°)")
                    if model.slpiStage >= 12 {
                        statRow("环境光", model.alsDisplayText)
                        statRow("重力", model.accelDisplayText)
                    }
                    statRow("存储", String(format: "%.1f / %.0f GB (%d%%)", model.diskUsedGB, model.diskTotalGB, model.diskPercent))
                    statRow("运行", model.uptimeText)
                    statRow("系统", "XNU \(model.kernelRelease) · 26C5035r")
                }
                .padding(10)
                .background(Color.primary.opacity(0.045))
                .cornerRadius(12)
            }

            Button(action: { model.toggleDetails() }) {
                HStack(spacing: 4) {
                    Image(systemName: model.showDetails ? "chevron.up" : "chevron.down")
                    Text(model.showDetails ? "收起详细参数" : "展开详细参数")
                }
                .font(.system(size: 10.5, weight: .medium))
                .foregroundColor(.secondary)
            }
            .buttonStyle(.plain)

            // Row 5: Control Center style circular toggles (no reboot buttons)
            HStack(spacing: 8) {
                quickToggle(icon: "rectangle.portrait.rotate",
                            title: model.autoRotate ? "自动旋转" : (model.displayAngle == 0 ? "自动旋转" : "锁定 \(model.displayAngle)°"),
                            active: model.autoRotate,
                            action: model.toggleAutoRotate)
                    .contextMenu {
                        Button(model.autoRotate ? "关闭自动旋转" : "开启自动旋转") { model.toggleAutoRotate() }
                        Divider()
                        Button("锁定横屏 0°") { model.setDisplayAngle(0) }
                        Button("锁定竖屏 90°") { model.setDisplayAngle(90) }
                        Button("锁定倒置 180°") { model.setDisplayAngle(180) }
                        Button("锁定竖屏 270°") { model.setDisplayAngle(270) }
                    }
                quickToggle(icon: "sun.max.fill", title: "自动亮度", active: model.autoBrightness, action: model.toggleAutoBrightness)
                quickToggle(icon: "cup.and.saucer.fill", title: "保持唤醒", active: model.keepAwake, action: model.toggleKeepAwake)
                quickToggle(icon: "computermouse", title: "鼠标反向", active: !model.mouseNaturalScroll, action: model.toggleMouseScroll)
                quickToggle(icon: "hand.point.up.left", title: "触控板", active: !model.trackpadNaturalScroll, action: model.toggleTrackpadScroll)
            }
            .padding(.vertical, 4)
        }
        .padding(12)
        .frame(width: 344)
    }

    private func statRow(_ k: String, _ v: String) -> some View {
        HStack {
            Text(k).font(.system(size: 10.5)).foregroundColor(.secondary)
            Spacer()
            Text(v).font(.system(size: 10.5, weight: .medium, design: .monospaced))
        }
    }

    private func quickToggle(icon: String, title: String, active: Bool, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            VStack(spacing: 5) {
                ZStack {
                    Circle()
                        .fill(active ? Color.blue : Color.primary.opacity(0.08))
                        .frame(width: 38, height: 38)
                    Image(systemName: icon)
                        .font(.system(size: 15, weight: .medium))
                        .foregroundColor(active ? .white : .primary)
                }
                Text(title)
                    .font(.system(size: 10))
                    .foregroundColor(.secondary)
            }
            .frame(maxWidth: .infinity)
        }
        .buttonStyle(.plain)
    }
}

// MARK: - App Delegate (Fixed-Width Stacked Menu Bar + Stable NSPopover)

final class AppDelegate: NSObject, NSApplicationDelegate, NSPopoverDelegate {
    private static let kItemWidth: CGFloat = 178
    private static let kImageSize = NSSize(width: 174, height: 22)

    private var statusItem: NSStatusItem!
    private var popover: NSPopover!
    private let model = SystemStatsModel()

    private static let labelAttrs: [NSAttributedString.Key: Any] = [
        .font: NSFont.systemFont(ofSize: 7.0, weight: .semibold),
        .foregroundColor: NSColor.black.withAlphaComponent(0.68)
    ]
    private static let valueAttrs: [NSAttributedString.Key: Any] = [
        .font: NSFont.monospacedDigitSystemFont(ofSize: 10.0, weight: .semibold),
        .foregroundColor: NSColor.black
    ]
    private static let netAttrs: [NSAttributedString.Key: Any] = [
        .font: NSFont.monospacedDigitSystemFont(ofSize: 8.5, weight: .medium),
        .foregroundColor: NSColor.black
    ]

    private static func renderMenuBarImage(_ s: MenuBarSnapshot) -> NSImage {
        let size = kImageSize
        let img = NSImage(size: size, flipped: false) { _ in
            let drawCol: (CGFloat, CGFloat, String, String) -> Void = { x, w, lbl, val in
                let lSz = (lbl as NSString).size(withAttributes: labelAttrs)
                let vSz = (val as NSString).size(withAttributes: valueAttrs)
                (lbl as NSString).draw(at: NSPoint(x: x + floor((w - lSz.width) * 0.5), y: 12.0), withAttributes: labelAttrs)
                (val as NSString).draw(at: NSPoint(x: x + floor((w - vSz.width) * 0.5), y: 0.5), withAttributes: valueAttrs)
            }
            let drawSep: (CGFloat) -> Void = { x in
                NSColor.black.withAlphaComponent(0.28).setFill()
                NSRect(x: x, y: 3.5, width: 0.75, height: 15.0).fill()
            }

            drawCol(1, 34, "CPU", "\(s.cpu)%")
            drawSep(36.5)
            drawCol(39, 34, "RAM", "\(s.ram)%")
            drawSep(74.5)
            drawCol(77, 34, "SSD", "\(s.ssd)%")
            drawSep(112.5)

            // Fixed-width right-aligned 2-line stacked network speed (↑ / ↓)
            let netRight: CGFloat = 172.0
            let upStr = "↑ \(s.upText)" as NSString
            let dnStr = "↓ \(s.downText)" as NSString
            let upSz = upStr.size(withAttributes: netAttrs)
            let dnSz = dnStr.size(withAttributes: netAttrs)
            upStr.draw(at: NSPoint(x: netRight - upSz.width, y: 11.0), withAttributes: netAttrs)
            dnStr.draw(at: NSPoint(x: netRight - dnSz.width, y: 1.0), withAttributes: netAttrs)
            return true
        }
        img.isTemplate = true
        return img
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)
        // Strict fixed width: numeric updates never resize the status item or shift the popover!
        statusItem = NSStatusBar.system.statusItem(withLength: Self.kItemWidth)
        if let btn = statusItem.button {
            btn.title = ""
            btn.imagePosition = .imageOnly
            btn.imageScaling = .scaleNone
            btn.image = Self.renderMenuBarImage(MenuBarSnapshot(cpu: 0, ram: 0, ssd: 0, upText: "0.0 K", downText: "0.0 K"))
            btn.action = #selector(togglePopover(_:))
            btn.target = self
        }

        popover = NSPopover()
        popover.behavior = .transient
        popover.animates = false
        popover.delegate = self
        popover.contentViewController = NSHostingController(rootView: DashboardView(model: model))

        model.onStatusBarUpdate = { [weak self] snap in
            DispatchQueue.main.async {
                self?.statusItem.button?.image = Self.renderMenuBarImage(snap)
            }
        }
        model.refresh(forceFull: true)
    }

    func popoverWillShow(_ notification: Notification) {
        model.isPopoverVisible = true
    }

    func popoverDidClose(_ notification: Notification) {
        model.isPopoverVisible = false
    }

    @objc private func togglePopover(_ sender: Any?) {
        guard let btn = statusItem.button else { return }
        if popover.isShown {
            popover.performClose(sender)
        } else {
            popover.show(relativeTo: btn.bounds, of: btn, preferredEdge: .minY)
            popover.contentViewController?.view.window?.makeKey()
        }
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.run()
