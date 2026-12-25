"""Unit tests for ADT parser/patcher and boot image safety guards."""
from __future__ import annotations

import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import patch_yudi_adt as adt  # noqa: E402


class TestAdtPatcher(unittest.TestCase):
    def _sample_adt(self) -> bytes:
        product = adt.AdtNode(
            properties=[
                ("name", 0, b"product\x00"),
                ("product-name", 0, b"MacBook Pro\x00"),
                ("partially-occluded-display", 0, struct.pack("<I", 1)),
                ("has-round-cornered-mac-display", 0, struct.pack("<I", 1)),
            ]
        )
        root = adt.AdtNode(
            properties=[("name", 0, b"device-tree\x00"), ("model", 0, b"Mac17,11\x00")],
            children=[product],
        )
        return adt.serialize_adt(root)

    def test_roundtrip_identity(self) -> None:
        raw = self._sample_adt()
        parsed = adt.parse_adt(raw)
        self.assertEqual(adt.serialize_adt(parsed), raw)

    def test_remove_notch_deletes_properties_cleanly(self) -> None:
        raw = self._sample_adt()
        root = adt.parse_adt(raw)
        prod = root.find("/product")
        self.assertIsNotNone(prod)
        for prop in adt.NOTCH_PROPERTIES:
            self.assertTrue(prod.delete_property(prop))
        rebuilt = adt.serialize_adt(root)
        # Each deleted 4-byte property removes 32 (name) + 4 (len) + 4 (val) = 40 bytes
        self.assertEqual(len(rebuilt), len(raw) - 80)
        reparsed = adt.parse_adt(rebuilt)
        prop_names = [k for k, _, _ in reparsed.find("/product").properties]
        self.assertNotIn("partially-occluded-display", prop_names)
        self.assertNotIn("has-round-cornered-mac-display", prop_names)
        self.assertIn("product-name", prop_names)

    def test_soc_name_and_fairplay_defaults(self) -> None:
        raw = self._sample_adt()
        with tempfile.TemporaryDirectory() as td:
            inp = Path(td) / "in.adt"
            out = Path(td) / "out.adt"
            inp.write_bytes(raw)
            res = subprocess.run(
                [
                    sys.executable, str(ROOT / "scripts/patch_yudi_adt.py"),
                    "--verify-roundtrip", "--soc-name", "Snapdragon 8+ Gen 1",
                    "--fairplay-defaults", str(inp), "-o", str(out),
                ],
                capture_output=True, text=True, check=True,
            )
            self.assertIn("Snapdragon 8+ Gen 1", res.stdout)
            parsed = adt.parse_adt(out.read_bytes())
            prod = dict((k, v) for k, _, v in parsed.find("/product").properties)
            self.assertEqual(prod["product-soc-name"], b"Snapdragon 8+ Gen 1\x00")
            defs = dict((k, v) for k, _, v in parsed.find("/defaults").properties)
            self.assertEqual(defs["insecure_hpr"], struct.pack("<I", 1))
            self.assertEqual(defs["fp-identity-scrambler-version"], struct.pack("<I", 2))

    def test_macos27_text_fixups_adt(self) -> None:
        raw = self._sample_adt()
        with tempfile.TemporaryDirectory() as td:
            inp = Path(td) / "in.adt"
            out = Path(td) / "out.adt"
            inp.write_bytes(raw)
            subprocess.run(
                [
                    sys.executable, str(ROOT / "scripts/patch_yudi_adt.py"),
                    "--verify-roundtrip", "--no-camera-housing", "--macos27-text-fixups",
                    str(inp), "-o", str(out),
                ],
                capture_output=True, text=True, check=True,
            )
            parsed = adt.parse_adt(out.read_bytes())
            chosen = dict((k, v) for k, _, v in parsed.find("/chosen").properties)
            entries = [x for x in chosen["text-fixups"].split(b"\x00") if x]
            self.assertEqual(len(entries), 8)
            joined = b"\n".join(entries).decode()
            self.assertIn("appstoreagent,6d3388", joined)
            self.assertIn("MenuBarAgent,cf9698", joined)
            self.assertIn("MenuBarAgent,583d94", joined)


class TestBootImageGuards(unittest.TestCase):
    def _run_packer(self, kernel_bytes: bytes, kernel_args: str) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            dummy = d / "dummy.bin"
            dummy.write_bytes(b"X" * 16)
            kernel = d / "kernel.macho"
            kernel.write_bytes(kernel_bytes)
            cmd = [
                sys.executable,
                str(ROOT / "scripts/build_yudi_boot_image.py"),
                "--bootshim", str(dummy),
                "--uefi-fd", str(dummy),
                "--stock-dtb", str(dummy),
                "--kernel-macho", str(kernel),
                "--adt", str(dummy),
                "--root-policies", str(dummy),
                "--trustcache", str(dummy),
                "--mkbootimg", str(dummy),
                "--out-dir", str(d / "out"),
                "--kernel-args", kernel_args,
            ]
            return subprocess.run(cmd, capture_output=True, text=True)

    def test_rejects_overlong_kernel_args(self) -> None:
        args = "use_contiguous_hint=0 " + ("a" * 1020)
        res = self._run_packer(b"\x00" * 64, args)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("BOOT_LINE_LENGTH", res.stderr)

    def test_rejects_missing_ir3_noaliastex_with_metal(self) -> None:
        args = "use_contiguous_hint=0 gpu-metal=1 ci-mps=0"
        res = self._run_packer(b"\x00" * 64, args)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("ir3-debug=noaliastex", res.stderr)

    def test_rejects_unpatched_msr_0xd51be228(self) -> None:
        args = "use_contiguous_hint=0 gpu-metal=1 ir3-debug=noaliastex ci-mps=0"
        res = self._run_packer(b"\x00\x00\x00\x00\x28\xe2\x1b\xd5\x00\x00\x00\x00", args)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("MSR 0xd51be228", res.stderr)


class TestYudiPatchModules(unittest.TestCase):
    def test_patch_tables_valid_and_unique(self) -> None:
        from yudi_patches import apply_replacements
        from yudi_patches.adsp import ADSP_REPLS
        from yudi_patches.backlight import BL_REPLS
        from yudi_patches.buttons import BTN_REPLS
        from yudi_patches.camera import CAM_DARWIN_CPP_REPLS, CAM_HW_H_REPLS, CAM_VFE_C_REPLS
        from yudi_patches.cpufreq_thermal import CF_REPLS, TH_HREPLS, TH_REPLS
        from yudi_patches.keyboard import KBP_REPLS
        from yudi_patches.usb_dwc3 import DWC_REPLS

        for name, table in (
            ("keyboard", KBP_REPLS),
            ("backlight", BL_REPLS),
            ("buttons", BTN_REPLS),
            ("camera_hw_h", CAM_HW_H_REPLS),
            ("camera_vfe_c", CAM_VFE_C_REPLS),
            ("camera_darwin", CAM_DARWIN_CPP_REPLS),
            ("usb_dwc3", DWC_REPLS),
            ("cpufreq", CF_REPLS),
            ("thermal_h", TH_HREPLS),
            ("thermal", TH_REPLS),
            ("adsp", ADSP_REPLS),
        ):
            self.assertGreater(len(table), 0, f"{name} patch table empty")
            targets = [old for old, _ in table]
            self.assertEqual(len(targets), len(set(targets)), f"{name} has duplicate patch targets")

        # Regression guard: backlight-no-sleep shifts __TEXT.__cstring and broke boot in Stage-4.16b
        bl_joined = "\n".join(new for _, new in BL_REPLS)
        self.assertNotIn("backlight-no-sleep", bl_joined)
        self.assertEqual(apply_replacements("abc", [("b", "B")], "smoke"), "aBc")

    def test_stage5_kernel_safety_regressions(self) -> None:
        import re
        # 1. 4K yudi must never set kernel_stack_pages=2 (8 KiB stack overflow -> early boot hang)
        bwp = (ROOT / "package/BootWatchdogPolicy.c").read_text()
        self.assertNotIn("kernel_stack_pages=2", bwp)
        # 1b. disable-jobs and vmm-hide must fit inside BootWatchdogPolicy / hvg_sysctl fixed buffers
        m_dj = re.search(r"disable-jobs=([^\s\"]+)", bwp)
        m_vh = re.search(r"vmm-hide=([^\s\"]+)", bwp)
        self.assertIsNotNone(m_dj)
        self.assertIsNotNone(m_vh)
        self.assertLess(len(m_dj.group(1)), 500)
        self.assertLess(len(m_vh.group(1)), 1020)
        hvg_patch = (ROOT / "scripts/patch_unixnu_sm8475.py").read_text()
        self.assertIn("static char vmm_hide[1024]", hvg_patch)
        self.assertIn("patch_vmm_hide_1024_and_plus_space", hvg_patch)
        # 2. ath11k nw_sta.c must guard NULL link_info_changed/vif_cfg_changed AND clamp nw_wifi_bss_get IE copy
        ath = (ROOT / "scripts/build-yudi-ath11k.py").read_text()
        self.assertIn("yudi_link_info_changed", ath)
        self.assertIn("yudi_vif_cfg_changed", ath)
        self.assertIn("sizeof(o->ie)", ath)
        # 3. Panel ESD recovery must trigger touch FW reload and skip ESD while display is asleep
        esd = (ROOT / "package/YudiPanelEsd.cpp").read_text()
        touch = (ROOT / "package/YudiTouchProbe.cpp").read_text()
        self.assertIn("yudi_touch_request_reload", esd)
        self.assertIn("yudi_touch_check_alive", esd)
        self.assertIn("curBl == 0", esd)
        self.assertIn("yudi_touch_request_reload", touch)
        self.assertIn("yudi_touch_check_alive", touch)


if __name__ == "__main__":
    unittest.main()
