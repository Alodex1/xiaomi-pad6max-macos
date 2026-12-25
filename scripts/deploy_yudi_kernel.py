#!/usr/bin/env python3
"""Unified, auto-rollback local prelink -> FAT32 pack -> Gatekeeper -> RAM-boot -> SSH verify pipeline for yudi.

Eliminates manual multi-step copy-paste errors and guarantees the tablet is NEVER left stuck
in fastboot during autonomous testing (auto-rolls back to last-known-good stage on failure).
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import select
import shutil
import subprocess
import sys
import termios
import threading
import time
from pathlib import Path

SCRATCH = Path("/Users/apple/.gemini/antigravity/scratch")
REPO_DIR = SCRATCH / "yudi-port-lab"
CI_DIR = SCRATCH / "yudi-port-lab-ci"
UNIXNU_DIR = SCRATCH / "upstream/UniXNU"
GH_BIN = SCRATCH / "tools/gh/bin/gh"
FB_BIN = SCRATCH / "tools/pt35/platform-tools/fastboot"
LIMA_BIN = SCRATCH / "tools/lima/bin/limactl"
PY312 = Path("/Users/apple/python312/bin/python3.12")
SSH_KEY = Path.home() / ".ssh/yudi_ed25519"
TABLET_IP = "192.168.2.162"
GH_REPO = "a414339491-source/xiaomi-pad6max-macos"

DEFAULT_FALLBACK_DIR = SCRATCH / "assets/flashable-26C5035r/stage96-16k-fix"

DEFAULT_KERNEL_ARGS = (
    "kt_fixed_zones=120 use_contiguous_hint=0 "
    "native-source-storage=1 native-ufs-root=1 "
    "offline-mobile-graphics-load=1 offline-mobile-graphics-client=1 "
    "offline-legacy-register=1 offline-legacy-gop=1 offline-legacy-unit-scale=2 "
    "offline-legacy-pm=1 offline-legacy-validate=1 offline-legacy-transfer=1 offline-legacy-phase=4 "
    "aks=1 aks-data-identity=2 aks-keybag=1 offline-hid-input=1 offline-hid-home=1 "
    "touch=4 touch-hid=1 touch-poll=1 keyboard=1 keyboard-rails=1 keyboard-hall=1 "
    "backlight=1 panel-esd=1 wifi=1 wifi-smmu=1 dpu=2 dpu-scanout=2 "
    "cpufreq=4 cpufreq-mem-bcm=2 cpufreq-e-min=1200 vsync=120 vsync-fixed=1 "
    "gpu-dcvs=1 gpu-import-rw-coherent=1 ir3-debug=noaliastex "
    "yudi-cdc=1 yudi-cdc-smmu=1 "
    "timebase-hz=24000000 smp=1 armcpu-spi-ipi=1 armcpu-self-ipi=1 "
    "data-persist=2 apfs-boot-shim=1 ethernet=1 no-lc=1 "
    "gpu-power=9 gpu-ttbr=1 gpu-metal=1 fb-gpu=1 fb-bgra=1 fb-half=2 gpu-addon=1 "
    "ci-mps=0 ca-triple-buffer=1 buttons=1 platform-sleep=1 bluetooth=1 slpi=1 cdsp=1 cam=1"
)


def run(cmd: list[str], *, env: dict[str, str] | None = None, check: bool = True) -> subprocess.CompletedProcess:
    print("+", " ".join(str(c) for c in cmd), flush=True)
    return subprocess.run(cmd, env=env, check=check)


def download_from_ci(run_id: str, dest_dir: Path) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    # 1. Check rolling GitHub Release 'ci-artifacts' for self-hosted tarball first
    proc = subprocess.run(
        [str(GH_BIN), "api", f"repos/{GH_REPO}/releases/tags/ci-artifacts", "--jq", ".assets[].name"],
        capture_output=True, text=True
    )
    if proc.returncode == 0:
        for name in proc.stdout.splitlines():
            if f"yudi-xnu-{run_id}-" in name and name.endswith(".tar.zst"):
                print(f"Found self-hosted Release artifact: {name}")
                run([str(GH_BIN), "release", "download", "ci-artifacts", "--repo", GH_REPO, "-p", name, "-D", str(dest_dir), "--clobber"])
                tarball = dest_dir / name
                zstd_bin = shutil.which("zstd") or ("/opt/homebrew/bin/zstd" if Path("/opt/homebrew/bin/zstd").is_file() else None)
                if zstd_bin:
                    run(["sh", "-c", f"'{zstd_bin}' -dc '{tarball}' | tar -xf - -C '{dest_dir}'"])
                else:
                    # Fallback: use macOS libarchive tar (supports zstd natively) or Lima VM zstd
                    p = subprocess.run(["tar", "-xf", str(tarball), "-C", str(dest_dir)], capture_output=True)
                    if p.returncode != 0:
                        rel_tb = tarball.resolve().relative_to(SCRATCH.resolve())
                        rel_dd = dest_dir.resolve().relative_to(SCRATCH.resolve())
                        env = dict(os.environ, LIMA_HOME=str(SCRATCH / "lima-home"))
                        run([str(LIMA_BIN), "shell", "yudi-linux", "--", "sh", "-c", f"zstd -dc '/workspace/yudi/{rel_tb}' | tar -xf - -C '/workspace/yudi/{rel_dd}'"], env=env)
                unpre = dest_dir / "mach.development.bcm2837.unstripped.noctf"
                assert unpre.is_file(), f"Missing {unpre} after extracting {tarball}"
                return unpre

    # 2. Fallback: GitHub Actions workflow artifact from macos-26 run
    print(f"Downloading workflow artifact yudi-xnu-12377-oss-unprelinked from run {run_id}...")
    run([
        str(GH_BIN), "run", "download", run_id,
        "--repo", GH_REPO,
        "-n", "yudi-xnu-12377-oss-unprelinked",
        "-D", str(dest_dir),
    ])
    unpre = dest_dir / "mach.development.bcm2837.unstripped.noctf"
    assert unpre.is_file(), f"Missing {unpre} after gh run download"
    return unpre


def prelink_kernel(unprelinked: Path, out_macho: Path, page_size: int = 4096) -> None:
    if out_macho.exists():
        out_macho.unlink()
    py = str(PY312 if PY312.is_file() else sys.executable)
    run([
        py,
        str(REPO_DIR / "scripts/local_prelink_yudi.py"),
        "--unprelinked", str(unprelinked),
        "--unixnu-dir", str(UNIXNU_DIR),
        "--kernelcache", str(SCRATCH / "assets/ipsw-26C5035r/kernelcache.decompressed"),
        "--nvt-fw", str(CI_DIR / "private-firmware/novatek_nt36532_m80_fw_csot.bin"),
        "--zap-fw", str(CI_DIR / "private-firmware/qcom/sm8475/Xiaomi/yudi/a730_zap.mbn"),
        "--page-size", str(page_size),
        "--output", str(out_macho),
    ])


def pack_boot_image(
    stage_dir: Path,
    kernel_macho: Path,
    adt_host: Path,
    kernel_args: str,
    page_size: int = 4096,
    gpu_addon_override: Path | None = None,
    trustcache_override: Path | None = None,
    uefi_fd_override: Path | None = None,
) -> None:
    def vm_path(p: Path) -> str:
        rel = p.resolve().relative_to(SCRATCH.resolve())
        return f"/workspace/yudi/{rel}"

    gpu_addon = gpu_addon_override or (
        SCRATCH / "assets/flashable-26C5035r/nativemetal-addon-v7-p16384/desktop-addon-bt-lean.bin"
        if page_size == 16384
        else SCRATCH / "assets/flashable-26C5035r/nativemetal-addon-v4-p4096/desktop-addon-bt-lean.bin"
    )
    trustcache = trustcache_override or (
        SCRATCH / "assets/flashable-26C5035r/trustcache-nativemetal-v7-bt-audio16k-npu-p16384.bin"
        if page_size == 16384
        else SCRATCH / "assets/flashable-26C5035r/trustcache-nativemetal-v4-bt-audio-p4096.bin"
    )
    uefi_fd = uefi_fd_override or (
        SCRATCH / "assets/SILICIUM_UEFI_yudi_darwinboot_10g_16k.fd"
        if page_size == 16384
        else SCRATCH / "assets/SILICIUM_UEFI_yudi_darwinboot_10g_high.fd"
    )
    env = dict(os.environ, LIMA_HOME=str(SCRATCH / "lima-home"))

    cmd = [
        str(LIMA_BIN), "shell", "yudi-linux", "--",
        "python3", vm_path(CI_DIR / "scripts/build_yudi_boot_image.py"),
        "--bootshim", vm_path(SCRATCH / "assets/uefi-out/BootShim.bin"),
        "--uefi-fd", vm_path(uefi_fd),
        "--stock-dtb", vm_path(SCRATCH / "assets/yudi-stock/yudi-capep-0x213.dtb"),
        "--kernel-macho", vm_path(kernel_macho),
        "--adt", vm_path(adt_host),
        "--root-policies", vm_path(SCRATCH / "assets/vroot-26C5035r/root-policies.bin"),
        "--trustcache", vm_path(trustcache),
        "--data-ramdisk", vm_path(SCRATCH / "assets/flashable-26C5035r/data-seed/scratch-data.img"),
        "--gpu-addon", vm_path(gpu_addon),
        "--mkbootimg", vm_path(SCRATCH / "uefi-yudi/Resources/Scripts/mkbootimg.py"),
        "--out-dir", vm_path(stage_dir),
        "--size-mib", "192",
        "--kernel-args", kernel_args,
    ]
    run(cmd, env=env)


def capture_port0_bg(log_path: Path, stop_evt: threading.Event) -> threading.Thread:
    def worker() -> None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("wb") as out:
            fd = -1
            while not stop_evt.is_set():
                if fd < 0:
                    ports = sorted(glob.glob("/dev/cu.usbmodem*"))
                    if ports:
                        try:
                            fd = os.open(ports[0], os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
                            attrs = termios.tcgetattr(fd)
                            attrs[3] &= ~(termios.ECHO | termios.ICANON)
                            termios.tcsetattr(fd, termios.TCSANOW, attrs)
                            out.write(f"\n=== ATTACHED {ports[0]} @ {time.strftime('%H:%M:%S')} ===\n".encode())
                            out.flush()
                        except OSError:
                            fd = -1
                            time.sleep(0.3)
                            continue
                    else:
                        time.sleep(0.3)
                        continue
                try:
                    r, _, _ = select.select([fd], [], [], 0.25)
                    if r:
                        chunk = os.read(fd, 8192)
                        if chunk:
                            out.write(chunk)
                            out.flush()
                        else:
                            os.close(fd)
                            fd = -1
                except OSError:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                    fd = -1
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    return t


def fastboot_connected() -> bool:
    p = subprocess.run([str(FB_BIN), "devices"], capture_output=True, text=True)
    return "fastboot" in p.stdout


def ssh_run(remote_cmd: str, timeout: int = 8) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            "ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={timeout}",
            "-o", "StrictHostKeyChecking=no", "-i", str(SSH_KEY),
            f"yudi@{TABLET_IP}", remote_cmd,
        ],
        capture_output=True, text=True, timeout=timeout + 5
    )


def wait_and_verify(stage_name: str, timeout_s: int, fallback_dir: Path, log_path: Path) -> bool:
    stop_evt = threading.Event()
    t = capture_port0_bg(log_path, stop_evt)
    start = time.time()
    ssh_ok = False
    bounced_fastboot = False

    print(f"Waiting up to {timeout_s}s for {stage_name} to reach SSH ({TABLET_IP})...", flush=True)
    try:
        while time.time() - start < timeout_s:
            elapsed = int(time.time() - start)
            if elapsed >= 20 and fastboot_connected():
                print(f"!!! DETECTED FASTBOOT BOUNCE at {elapsed}s — capturing log and rolling back!", flush=True)
                bounced_fastboot = True
                break
            if elapsed >= 25:
                try:
                    p = ssh_run("echo YUDI_SSH_OK && uname -v && uptime", timeout=4)
                    if p.returncode == 0 and "YUDI_SSH_OK" in p.stdout:
                        print(f"=== SSH REACHED at {elapsed}s ===\n{p.stdout.strip()}", flush=True)
                        ssh_ok = True
                        break
                except Exception:
                    pass
            time.sleep(3)
    finally:
        stop_evt.set()
        t.join(timeout=2)

    if not ssh_ok:
        print(f"FAIL: {stage_name} did not reach SSH (bounced={bounced_fastboot}). Port 0 log saved at {log_path}")
        if log_path.is_file():
            tail = log_path.read_text(errors="replace").splitlines()[-40:]
            print("=== PORT 0 LOG TAIL ===\n" + "\n".join(tail))
        if fallback_dir and (fallback_dir / "boot-yudi-macos-26C5035r.img").is_file():
            print(f"=== AUTO-ROLLBACK TO {fallback_dir.name} ===", flush=True)
            if fastboot_connected():
                run([str(FB_BIN), "boot", str(fallback_dir / "boot-yudi-macos-26C5035r.img")], check=False)
            else:
                run([str(REPO_DIR / "scripts/verify_and_boot_yudi.sh"), str(fallback_dir)], check=False)
        return False

    # Live acceptance telemetry
    probe = ssh_run(
        "echo '--- UNAME ---'; uname -a; "
        "echo '--- BRAND ---'; sysctl -n machdep.cpu.brand_string; "
        "echo '--- EN0 ---'; ifconfig en0 | grep -E 'inet |status:'; "
        "echo '--- AKS/METAL/SGX ---'; ioreg -r -c IOService -d 4 | grep -E 'AppleKeyStore|NativeAdrenoMetal|sgx|YudiBattery|ShengWifi' | head -n 15; "
        "echo '--- CS_STATS ---'; sysctl vm.cs_native4k_stats; "
        "echo '--- TOP_CPU ---'; ps -Ao pid,pcpu,rss,comm -r | head -n 8",
        timeout=45,
    )
    print(probe.stdout)
    return True


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--stage", required=True, help="Output stage folder name under assets/flashable-26C5035r/")
    ap.add_argument("--run-id", help="GitHub Actions run ID (self-hosted release OR macos-26 artifact)")
    ap.add_argument("--unprelinked", type=Path, help="Local path to mach.development.bcm2837.unstripped.noctf")
    ap.add_argument("--adt", type=Path, default=SCRATCH / "assets/flashable-26C5035r/kernel-desktop-10g-pure-id-soc-bt-noisland-vnodes64k.adt")
    ap.add_argument("--kernel-args", default=DEFAULT_KERNEL_ARGS)
    ap.add_argument("--page-size", type=int, default=4096, choices=(4096, 16384))
    ap.add_argument("--gpu-addon", type=Path, default=None, help="Optional override path for desktop-addon.bin")
    ap.add_argument("--trustcache", type=Path, default=None, help="Optional override path for trustcache bundle")
    ap.add_argument("--uefi-fd", type=Path, default=None, help="Optional override path for SILICIUM_UEFI.fd")
    ap.add_argument("--no-boot", action="store_true", help="Build, pack, and gatekeep only (do not reboot tablet)")
    ap.add_argument("--reuse-prelinked", action="store_true", help="Reuse existing stage_dir/kernel.macho instead of re-running XnuPrelink")
    ap.add_argument("--timeout", type=int, default=115, help="Seconds to wait for SSH before auto-rollback")
    ap.add_argument("--fallback-dir", type=Path, default=DEFAULT_FALLBACK_DIR)
    args = ap.parse_args()

    stage_dir = SCRATCH / "assets/flashable-26C5035r" / args.stage
    stage_dir.mkdir(parents=True, exist_ok=True)
    kernel_macho = stage_dir / "kernel.macho"

    if args.reuse_prelinked and kernel_macho.is_file():
        print(f"Reusing existing prelinked {kernel_macho}")
    else:
        if args.unprelinked:
            unpre = args.unprelinked
        elif args.run_id:
            unpre = download_from_ci(args.run_id, stage_dir / "ci-download")
        else:
            raise SystemExit("Must pass --run-id or --unprelinked")
        prelink_kernel(unpre, kernel_macho, page_size=args.page_size)
    pack_boot_image(
        stage_dir,
        kernel_macho,
        args.adt,
        args.kernel_args,
        page_size=args.page_size,
        gpu_addon_override=args.gpu_addon,
        trustcache_override=args.trustcache,
        uefi_fd_override=args.uefi_fd,
    )

    gate_cmd = [str(REPO_DIR / "scripts/verify_and_boot_yudi.sh"), str(stage_dir)]
    if args.no_boot:
        gate_cmd.append("--no-boot")
    run(gate_cmd)

    if args.no_boot:
        print(f"SUCCESS (--no-boot): {stage_dir}")
        return 0

    log_path = Path(f"/tmp/yudi_boot_{args.stage}.log")
    ok = wait_and_verify(args.stage, args.timeout, args.fallback_dir, log_path)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
