"""Host unit tests for Wave 3 optimizations (LaunchdJobLists, AKS PR #10, ADT no-camera-housing, telemetry, TXQ 512)."""
from __future__ import annotations

import shutil
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class Wave3OptimizationsTest(unittest.TestCase):
    def test_launchd_job_lists_c_compile_and_behavior(self) -> None:
        cc = shutil.which("clang") or shutil.which("cc")
        if not cc:
            self.skipTest("no C compiler available")
        harness = f"""
#include <assert.h>
#include <stdio.h>
#include <string.h>
#include "{ROOT / 'package/LaunchdJobLists.h'}"

int main(void) {{
    char buf[4096];
    const char *orig =
        "<?xml version=\\"1.0\\"?><plist><dict>"
        "<key>RemovableServices</key><dict>"
        "<key>com.apple.Finder</key><true/>"
        "</dict>"
        "<key>Other</key><dict/>"
        "</dict></plist>";
    strcpy(buf, orig);
    int n = launchd_job_list_add(buf, sizeof(buf), "<key>RemovableServices</key>",
                                 "com.apple.mediaanalysisd,com.apple.Finder,com.apple.Siri.agent");
    assert(n == 2);
    assert(strstr(buf, "<key>com.apple.mediaanalysisd</key><true/>") != NULL);
    assert(strstr(buf, "<key>com.apple.Siri.agent</key><true/>") != NULL);

    // Preserve user-enabled <false/> entry in disabled.501.plist
    strcpy(buf, "<plist><dict><key>com.apple.Siri.agent</key><false/></dict></plist>");
    n = launchd_job_list_add(buf, sizeof(buf), NULL, "com.apple.Siri.agent,com.apple.corespotlightd");
    assert(n == 1);
    assert(strstr(buf, "<key>com.apple.Siri.agent</key><false/>") != NULL);
    assert(strstr(buf, "<key>com.apple.corespotlightd</key><true/>") != NULL);

    // Empty <dict/> expansion
    strcpy(buf, "<plist><dict><key>RemovableServices</key><dict/></dict></plist>");
    n = launchd_job_list_add(buf, sizeof(buf), "<key>RemovableServices</key>", "com.apple.tipsd");
    assert(n == 1);
    assert(strstr(buf, "<dict><key>com.apple.tipsd</key><true/></dict>") != NULL);

    // Capacity guard
    char small[40];
    strcpy(small, "<dict></dict>");
    assert(launchd_job_list_add(small, sizeof(small), NULL, "com.apple.very.long.label.name") == -2);

    // Self-heal upgrade: flip both compact and pretty-printed <true/> entries back to <false/>
    strcpy(buf,
        "<plist><dict>"
        "<key>com.apple.campo</key><true/>"
        "<key>com.apple.CampoRemoteService</key>\\n\\t<true/>"
        "<key>com.apple.corespotlightd</key><false/>"
        "<key>com.apple.Siri.agent</key><true/>"
        "</dict></plist>");
    n = launchd_job_list_enable(buf, sizeof(buf),
                                "com.apple.corespotlightd,com.apple.campo,com.apple.CampoRemoteService");
    assert(n == 2);
    assert(strstr(buf, "<key>com.apple.campo</key><false/>") != NULL);
    assert(strstr(buf, "<key>com.apple.CampoRemoteService</key>\\n\\t<false/>") != NULL);
    assert(strstr(buf, "<key>com.apple.corespotlightd</key><false/>") != NULL);
    assert(strstr(buf, "<key>com.apple.Siri.agent</key><true/>") != NULL);

    printf("LAUNCHD_JOB_LISTS_OK\\n");
    return 0;
}}
"""
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "test_ljl.c"
            exe = Path(td) / "test_ljl"
            src.write_text(harness, encoding="utf-8")
            subprocess.run([cc, "-Wall", "-Wextra", "-Werror", str(src), "-o", str(exe)], check=True)
            out = subprocess.run([str(exe)], check=True, capture_output=True, text=True)
            self.assertIn("LAUNCHD_JOB_LISTS_OK", out.stdout)

    def test_watchdog_policy_keeps_apple_id_and_widgets_enabled(self) -> None:
        txt = (ROOT / "package/BootWatchdogPolicy.c").read_text(encoding="utf-8")
        self.assertIn("macos_disabled_agents", txt)
        self.assertIn("launchd_lists_prepare", txt)
        self.assertIn("sheng_launchd_open_view", txt)
        # Critical daily-use services must NEVER appear in macos_disabled_jobs / macos_disabled_agents
        start = txt.index("macos_disabled_jobs")
        end = txt.index("enum { POLICY_BUF_CAP", start)
        disabled_block = "\n".join(
            ln for ln in txt[start:end].splitlines() if not ln.lstrip().startswith("//")
        )
        for required in (
            "chronod",
            "Weather",
            "com.apple.akd",
            "com.apple.cdpd",
            "com.apple.accountsd",
            "com.apple.apsd",
            "com.apple.secd",
            "com.apple.cloudd",
            "appstoreagent",
            "multitouchd",
        ):
            self.assertNotIn(required, disabled_block, f"{required} must stay enabled!")

    def test_adt_no_camera_housing_patch(self) -> None:
        import sys
        sys.path.insert(0, str(ROOT / "scripts"))
        import patch_yudi_adt as p

        prod = p.AdtNode(
            properties=[
                ("name", 0, b"product\x00"),
                ("artwork-device-subtype", 0, struct.pack("<I", 1986)),
                ("partially-occluded-display", 0, struct.pack("<I", 1)),
                ("has-round-cornered-mac-display", 0, struct.pack("<I", 1)),
                ("sub-product-type", 0, b"Mac17,11\x00"),
            ]
        )
        root = p.AdtNode(
            properties=[("name", 0, b"device-tree\x00"), ("model", 0, b"Mac17,11\x00")],
            children=[prod],
        )
        raw = p.serialize_adt(root)
        with tempfile.TemporaryDirectory() as td:
            inp = Path(td) / "in.adt"
            out = Path(td) / "out.adt"
            inp.write_bytes(raw)
            subprocess.run(
                [sys.executable, str(ROOT / "scripts/patch_yudi_adt.py"), "--verify-roundtrip", "--no-camera-housing", str(inp), "-o", str(out)],
                check=True,
            )
            parsed = p.parse_adt(out.read_bytes())
            pnode = parsed.find("/product")
            assert pnode is not None
            props = {k: v for k, _, v in pnode.properties}
            self.assertEqual(struct.unpack("<I", props["artwork-device-subtype"])[0], 0)
            self.assertNotIn("partially-occluded-display", props)
            self.assertNotIn("has-round-cornered-mac-display", props)
            self.assertEqual(props["sub-product-type"], b"Mac17,11\x00")

    def test_wave3_patches_and_telemetry_present(self) -> None:
        stage_txt = (ROOT / "scripts/stage_yudi_device.py").read_text(encoding="utf-8")
        self.assertIn("yudi_telemetry", stage_txt)
        self.assertIn("unixnu_launchd_lists", stage_txt)
        self.assertIn("LaunchdJobLists.h", stage_txt)

        ath_txt = (ROOT / "scripts/build-yudi-ath11k.py").read_text(encoding="utf-8")
        self.assertIn("YUDI_TX_RING_CAP 2048u", ath_txt)

        aks_patch = ROOT / "patches/applekeystore/01-pr10-macos27-keybag-passcode-classes.patch"
        self.assertTrue(aks_patch.is_file())
        self.assertIn("AfterFirstUnlock (3, 7, 10)", aks_patch.read_text(encoding="utf-8"))

        vfs_patch = ROOT / "patches/xnu-12377/sheng-launchd-removable-view.patch"
        self.assertTrue(vfs_patch.is_file())
        self.assertIn("sheng_launchd_open_view", vfs_patch.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
