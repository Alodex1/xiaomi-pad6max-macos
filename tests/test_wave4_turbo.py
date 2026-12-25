"""Host unit tests for Wave 4 (stage88-16k-turbo) cross-stack performance optimizations."""
from __future__ import annotations

import re
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import patch_yudi_adt  # noqa: E402
import stage_yudi_device as syd  # noqa: E402
from yudi_patches.cpufreq_thermal import CF_REPLS  # noqa: E402


def _extract_c_string(src: str, name: str) -> str:
    m = re.search(rf"static const char {name}\[\][^=]*=\s*((?:\"[^\"]*\"\s*)+);", src)
    if not m:
        raise AssertionError(f"C string {name} not found")
    return "".join(re.findall(r'"([^"]*)"', m.group(1)))


class TestWave4Turbo(unittest.TestCase):
    def test_gpu_opp8_safe_ceiling_and_thermal_policy(self) -> None:
        old_caps, new_caps = syd.THERMAL_POLICY_REPLS[0]
        self.assertIn("{8u, 7u, 6u, 4u}", old_caps)
        self.assertIn("{8u, 7u, 6u, 4u}", new_caps)
        old_busy, new_busy = syd.THERMAL_POLICY_REPLS[1]
        self.assertIn("* 85ull", old_busy)
        self.assertIn("* 70ull", new_busy)
        old_d0, new_d0 = syd.THERMAL_POLICY_REPLS[2]
        self.assertIn("1344000u", old_d0)
        self.assertIn("if (!d2_severe_clip) return non_turbo_max_khz;", new_d0)
        kits = (ROOT / "scripts" / "build-yudi-adreno730-kits.py").read_text(encoding="utf-8")
        self.assertIn("(500000000, 0x100, 0, 0, 0)", kits)
        self.assertIn("{.buswidth=0,.fixed=1,.perfmode=0,.perfmode_kbps=0}", kits)
        self.assertNotIn("perfmode=8", kits)

    def test_cpufreq_hispeed_jump_25pct_and_d0_boost(self) -> None:
        self.assertIn(
            ("            if (busy[d] < 750) {", "            if (busy[d] < 250) {"),
            CF_REPLS,
        )
        self.assertTrue(any("if (boost) want = nonTurboMax;" in new for _, new in CF_REPLS))
        # Stage 95: MM0 (MNOC_HF) + MM1 (MNOC_SF) max vote 0x3fff (16383), zero ACV=8 GPU hog, count <= 4
        self.assertTrue(any('findCmdDbBcm(dbVa, kCmdDbSize, "MM0", gMemBcm.mm0)' in new for _, new in CF_REPLS))
        self.assertTrue(any('findCmdDbBcm(dbVa, kCmdDbSize, "MM1", gMemBcm.mm1)' in new for _, new in CF_REPLS))
        self.assertTrue(any("mm0Vote = kBps ? 0x3fffu : 0u;" in new for _, new in CF_REPLS))
        self.assertTrue(any("mm1Vote = kBps ? 0x3fffu : 0u;" in new for _, new in CF_REPLS))
        self.assertTrue(any("QcomRpmhWrite writes[24];" in new for _, new in CF_REPLS))
        self.assertTrue(any("mm0_vote=%u mm1_vote=%u" in new for _, new in CF_REPLS))

    def test_wifi_turbo_ring_pool_and_mrrs(self) -> None:
        ath = (ROOT / "scripts" / "build-yudi-ath11k.py").read_text(encoding="utf-8")
        self.assertIn("YUDI_TX_RING_CAP 2048u", ath)
        self.assertIn("static struct yudi_tx_slot *g_tx_ring;", ath)
        self.assertNotIn("static struct yudi_tx_slot g_tx_ring[", ath)
        self.assertIn("yudi_tx_ring_ensure", ath)
        self.assertIn("nw_wifi_take_rx_csum_valid", ath)
        self.assertIn("CHECKSUM_UNNECESSARY", ath)
        self.assertIn("IEEE80211_CHAN_NO_IR | IEEE80211_CHAN_RADAR", ath)
        self.assertIn("C.state == NW_STA_UP && len == 0u", ath)
        self.assertIn("#define RXQ_MAX 2048", ath)
        self.assertIn("for (unsigned budget = 256; budget && (skb = skb_dequeue(&g_rxq)); budget--) {", ath)
        self.assertIn("lx_rt_yudi.c", ath)

        gate = (ROOT / "scripts" / "verify_and_boot_yudi.sh").read_text(encoding="utf-8")
        self.assertIn("__NATIVE_DATA", gate)

        pong = (ROOT / "drivers" / "YudiAth11k" / "PongAth11k.c").read_text(encoding="utf-8")
        self.assertIn("24u * 1024u * 1024u", pong)
        self.assertIn("last_raise_ms", pong)
        self.assertIn(".rx_flush = nw_wifi_rx_flush", pong)

        plat = (ROOT / "package" / "YudiWifiPlatform.cpp").read_text(encoding="utf-8")
        self.assertIn("kDmaCacheMax = 512u;", plat)
        self.assertIn("devctlOff = gWifi.pcieCap + 8u;", plat)
        self.assertIn("burst < 1023u", plat)
        self.assertIn("warm ? 10u : 1000u", plat)
        self.assertIn("gWifi.arena->map(kIOMapAnywhere | kIOMapWriteCombineCache)", plat)

        stage = (ROOT / "scripts" / "stage_yudi_device.py").read_text(encoding="utf-8")
        self.assertIn("mbuf_allocpacket_list(64,", stage)
        self.assertIn("kTxLimit = 512, kTxBatch = 64;", stage)
        self.assertIn("MBUF_CSUM_DID_IP | MBUF_CSUM_IP_GOOD", stage)

    def test_watchdog_policy_wave4_buffers_and_safety(self) -> None:
        src = (ROOT / "package" / "BootWatchdogPolicy.c").read_text(encoding="utf-8")
        self.assertIn("POLICY_BUF_CAP = 16384u", src)
        self.assertIn("AGENT_JOBS_CAP = 8192u", src)
        self.assertIn("LAUNCHD_TEXT_CAP = 65536u", src)
        self.assertIn("kalloc_data(", src)
        self.assertIn("kfree_data(", src)
        self.assertNotIn("static char policy[", src)
        self.assertNotIn("static char agent_jobs[", src)
        self.assertIn("*c=='_'", src)

        # Verify builtin Stage 95 GPU + CPU turbo & Apple ID vmm-hide knobs
        for knob in (
            "gpu-dcvs-span=1",
            "gpu-dcvs-min=3",
            "gpu-dcvs-active-min=6",
            "gpu-dcvs-display-top=0",
            "gpu-dcvs-boost-ms=1500",
            "cpufreq-min=1400",
            "cpufreq-d1-lmh-cap=0",
            "cpufreq-frame-pct=80",
            "cpufreq-boost-ms=1500",
            "AppleIDSettings",
            "appleaccountd",
            "accountsd",
            "cloudd",
            "SystemSettings",
        ):
            self.assertIn(knob, src)

        jobs = [x for x in _extract_c_string(src, "macos_disabled_jobs").split(",") if x]
        agents = [x for x in _extract_c_string(src, "macos_disabled_agents").split(",") if x]

        # Key Wave 4 & 5 bloat targets are disabled
        for must_disable_job in (
            "com.apple.mlhostd",
            "com.apple.prngseedd",
            "com.apple.installandsetup.systemmigrationd",
            "com.apple.spindump",
            "com.apple.remotemanagementd",
        ):
            self.assertIn(must_disable_job, jobs)
        for must_disable_agent in (
            "com.apple.visualintelligenced",
            "com.apple.telephonyutilities.callservicesd",
            "com.apple.geod",
            "com.apple.StorageManagement.Service",
            "com.apple.spindump_agent",
            "com.apple.ReportCrash",
        ):
            self.assertIn(must_disable_agent, agents)

        # Every label passes labels_valid() and buffers have ample headroom
        for lbl in jobs + agents:
            self.assertRegex(lbl, r"^[A-Za-z0-9._-]+$")
        self.assertLess(sum(len(f"<key>{l}</key><true/>") for l in jobs) + 300, 16384)
        self.assertLess(sum(len(f"<key>{l}</key><true/>") for l in agents) + 300, 16384)
        self.assertLess(len(",".join(agents)), 8192)

        # Protected daily-use services MUST NEVER be disabled (includes Launchpad/Spotlight & Virtual Keyboard!)
        protected = {
            "com.apple.akd",
            "com.apple.cdpd",
            "com.apple.accountsd",
            "com.apple.apsd",
            "com.apple.secd",
            "com.apple.cloudd",
            "com.apple.identityservicesd",
            "com.apple.chronod",
            "com.apple.weatherd",
            "com.apple.WeatherWidget",
            "com.apple.mobileassetd",
            "com.apple.appstoreagent",
            "com.apple.amsaccountsd",
            "com.apple.storeaccountd",
            "com.apple.storeassetd",
            "com.apple.airportd",
            "com.apple.bluetoothd",
            "com.apple.photolibraryd",
            "com.apple.cloudphotod",
            "com.apple.CloudPhotosConfiguration",
            "com.apple.softwareupdated",
            "com.apple.metadata.mds",
            "com.apple.metadata.mds.index",
            "com.apple.metadata.mds.scan",
            "com.apple.corespotlightd",
            "com.apple.campo",
            "com.apple.CampoRemoteService",
            "com.apple.duetexpertd",
            "com.apple.intelligenceplatformd",
            "com.apple.BiomeAgent",
            "com.apple.spotlightknowledged",
            "com.apple.spotlightknowledged.updater",
            "com.apple.spotlightknowledged.importer",
            "com.apple.hybridsearchd",
            "com.apple.AssistiveControl",
            "com.apple.AccessibilityUIServer",
            "com.apple.accessibility.AXVisualSupportAgent",
            "com.apple.AccessibilityVisualsAgent",
            "com.apple.accessibility.axassetsd",
        }
        disabled_all = set(jobs) | set(agents)
        self.assertEqual(protected & disabled_all, set())
        enabled_agents = set(x for x in _extract_c_string(src, "macos_enabled_agents").split(",") if x)
        for must_enable in (
            "com.apple.corespotlightd",
            "com.apple.campo",
            "com.apple.CampoRemoteService",
            "com.apple.duetexpertd",
            "com.apple.intelligenceplatformd",
            "com.apple.BiomeAgent",
            "com.apple.spotlightknowledged",
            "com.apple.spotlightknowledged.updater",
            "com.apple.spotlightknowledged.importer",
            "com.apple.AssistiveControl",
            "com.apple.AccessibilityUIServer",
            "com.apple.ContainerMigrationService",
            "com.apple.AssetCache.agent",
        ):
            self.assertIn(must_enable, enabled_agents)
        self.assertIn("/private/var/db/.unixnu-spotlight-enable", src)
        self.assertIn("launchd_job_list_enable(launchd_text,launchd_cap,macos_enabled_agents)", src)

    def test_stage90_backlight_esd_and_trackpad_fixes(self) -> None:
        bl = (ROOT / "scripts" / "yudi_patches" / "backlight.py").read_text(encoding="utf-8")
        self.assertIn("pureI2cCfg1 = (uint8_t)(gBootRegs[idx][0] & ~0x01u)", bl)
        self.assertIn("backlight-pwm", bl)

        esd = (ROOT / "package" / "YudiPanelEsd.cpp").read_text(encoding="utf-8")
        self.assertIn("if (gPanel.enabled >= 2u && yudi_backlight_pwm_read", esd)
        self.assertIn("IOSleep(25);", esd)
        self.assertIn("kIntrCfgRisingLatchNoIrq", esd)
        self.assertIn("armEsdRisingLatch", esd)
        self.assertIn("dualChipFault || singleChipSustained", esd)
        self.assertIn("if (__atomic_load_n(&gPanel.recovering, __ATOMIC_ACQUIRE) != 0u)", esd)
        self.assertIn("pulses=%u", esd)
        self.assertIn("curBl < 100", esd)
        self.assertIn("kIntStatW1c", esd)
        self.assertIn("kDsiLaneCtrl  = 0x00acu;", esd)
        self.assertIn("mdp_st=%x", esd)
        self.assertNotIn("kYudiNt36532DscEn", esd)
        self.assertNotIn("kYudiNt36532DscReg91", esd)
        pps_h = (ROOT / "package" / "YudiPanelM80Pps.h").read_text(encoding="utf-8")
        self.assertIn("0x07u, 0x08u, 0x05u, 0xa0u", pps_h)  # 1800 x 1440 per-chip CSOT dual-cascade pic_width
        self.assertNotIn("kYudiNt36532DscReg91", pps_h)
        init_h = (ROOT / "package" / "YudiPanelM80Init.h").read_text(encoding="utf-8")
        self.assertIn("kYudiM80OnCmds[1050]", init_h)
        self.assertIn("0xd1, 0x28", init_h)
        nld_bld = (ROOT / "scripts" / "build-yudi-legacy-display-27.py").read_text(encoding="utf-8")
        self.assertIn("0x03ffffffu", nld_bld)
        self.assertIn("0x0000e000u", nld_bld)
        self.assertIn("0x77777777u", nld_bld)
        self.assertIn("0x02366677u", nld_bld)
        # Guard: dsiRestoreVideoMode() must NEVER pulse kDsiReset after 0x29 DISPLAY_ON,
        # and doProbe() must NEVER call dsiEnterCmdMode() while DPU video scanout is active.
        restore_fn = esd[esd.index("void dsiRestoreVideoMode()"):esd.index("int doProbe()")]
        self.assertNotIn("kDsiReset", restore_fn)
        probe_fn = esd[esd.index("int doProbe()"):esd.index("int doRecover()")]
        self.assertNotIn("dsiEnterCmdMode", probe_fn)

        kb = (ROOT / "scripts" / "yudi_patches" / "keyboard.py").read_text(encoding="utf-8")
        self.assertIn("unsigned khz = 400, backlight = 0;", kb)
        self.assertIn("IODelay(40)", kb)
        self.assertIn("IOSleep(active ? 1 : 5)", kb)
        self.assertIn("native_keyboard_tp_multi", kb)
        self.assertIn("pinHigh && highDrain < 4u", kb)

        fp_cpp = (ROOT / "package" / "FairPlayIdentity.cpp").read_text(encoding="utf-8")
        self.assertIn("mac-address-wifi0", fp_cpp)
        self.assertIn("sheng_fp_wifi_mac_from_chip_id", fp_cpp)

        wifi_cpp = (ROOT / "package" / "YudiWifiPlatform.cpp").read_text(encoding="utf-8")
        self.assertIn("mac-address-wifi0", wifi_cpp)
        self.assertIn("sheng_fp_wifi_mac(", wifi_cpp)
        self.assertNotIn("0x6a, 0x14, 0xc6, 0x18, 0xf8, 0xbd", wifi_cpp)

        mt_h = (ROOT / "package" / "YudiTrackpadMtFrame.h").read_text(encoding="utf-8")
        self.assertIn("#define YUDI_MT_STAGE_TIMEOUT_MS 25u", mt_h)

        stage = (ROOT / "scripts" / "stage_yudi_device.py").read_text(encoding="utf-8")
        self.assertIn("native_vmm_hide_hits", stage)

    def test_adt_maxvnodes_roundtrip(self) -> None:
        root = patch_yudi_adt.AdtNode(
            properties=[("name", 0, b"device-tree\x00")],
            children=[
                patch_yudi_adt.AdtNode(properties=[("name", 0, b"defaults\x00"), ("kern.maxvnodes", 0, struct.pack("<I", 32768))]),
            ],
        )
        raw = patch_yudi_adt.serialize_adt(root)
        with tempfile.TemporaryDirectory() as td:
            inp = Path(td) / "in.adt"
            out = Path(td) / "out.adt"
            inp.write_bytes(raw)
            subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "patch_yudi_adt.py"), str(inp), "-o", str(out), "--maxvnodes", "65536", "--verify-roundtrip"],
                check=True,
                capture_output=True,
            )
            patched = patch_yudi_adt.parse_adt(out.read_bytes())
            defaults = patched.find("/defaults")
            self.assertIsNotNone(defaults)
            props = dict((k, v) for k, _, v in defaults.properties)
            self.assertEqual(struct.unpack("<I", props["kern.maxvnodes"])[0], 65536)


if __name__ == "__main__":
    unittest.main()
