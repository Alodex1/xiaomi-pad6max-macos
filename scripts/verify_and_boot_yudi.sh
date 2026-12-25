#!/usr/bin/env bash
# Ironclad Pre-Boot Safety Gatekeeper for Xiaomi Pad 6 Max 14 (yudi)
# Guarantees zero unrecoverable DarwinBoot hangs during autonomous testing:
#   1. Verifies all 6 FAT32 payload files exist with safe minimum sizes (incl. scratch-data.img & NativeMetal V2 gpuaddon)
#   2. Verifies 4K kernel.macho has NO lethal kernel_stack_pages=2 and 0 unpatched MSR 0xd51be228
#   3. Verifies unixnu.toml kernel_args <= 990 bytes and includes yudi-cdc=1
#   4. Cleanly transitions macOS -> fastboot via Port 0 and RAM-boots (NEVER flashes boot partition)
set -euo pipefail

IMG_DIR="${1:?Usage: verify_and_boot_yudi.sh <stage_dir_under_flashable-26C5035r> [--no-boot]}"
NO_BOOT="${2:-}"
SCRATCH="/Users/apple/.gemini/antigravity/scratch"
FB="$SCRATCH/tools/pt35/platform-tools/fastboot"
LIMA="$SCRATCH/tools/lima/bin/limactl"

if [[ ! -d "$IMG_DIR" ]]; then
  echo "ABORT: directory not found: $IMG_DIR" >&2
  exit 1
fi

BOOT_IMG="$IMG_DIR/boot-yudi-macos-26C5035r.img"
PAYLOAD_IMG="$IMG_DIR/payload.img"
KERNEL_MACHO="$IMG_DIR/kernel.macho"
BOOT_JSON="$IMG_DIR/boot-yudi-macos-26C5035r.json"

for f in "$BOOT_IMG" "$PAYLOAD_IMG" "$KERNEL_MACHO" "$BOOT_JSON"; do
  [[ -f "$f" ]] || { echo "ABORT: missing required file: $f" >&2; exit 1; }
done

echo "=== [GATE 1] Kernel Mach-O & UEFI FD binary safety audit ==="
python3 - "$KERNEL_MACHO" "$BOOT_JSON" "$BOOT_IMG" << 'PY'
import hashlib, json, struct, sys, zlib
from pathlib import Path

kp = Path(sys.argv[1])
jp = Path(sys.argv[2])
bp = Path(sys.argv[3])
data = kp.read_bytes()
assert len(data) > 100_000_000, f"kernel.macho too small: {len(data)}"
assert b"kernel_stack_pages=2" not in data, "LETHAL: kernel_stack_pages=2 found in 4K kernel.macho!"
assert b"__NATIVE_DATA\x00" not in data, "LETHAL: native __DATA spilled into __NATIVE_DATA segment (large static BSS overflows prelinked __DATA)!"
msr_cnt = data.count(b"\x28\xe2\x1b\xd5")
assert msr_cnt == 0, f"UNPATCHED MSR 0xd51be228 count={msr_cnt}!"
assert b"owner-staged-apps=1" in data, "Missing PE_builtin_boot_args!"

# Verify boot.img carries a real DarwinBoot UEFI FD, NEVER the Dec-13 probe-v2 SILICIUM_UEFI.fd!
boot = bp.read_bytes()
assert boot[:8] == b"ANDROID!", "boot.img missing ANDROID! header"
ksize = struct.unpack_from("<I", boot, 8)[0]
kdata = boot[4096 : 4096 + ksize]
gz_off = kdata.find(b"\x1f\x8b\x08")
assert gz_off >= 0, "boot.img kernel missing gzipped UEFI payload"
raw_uefi = zlib.decompressobj(16 + zlib.MAX_WBITS)
uefi_bytes = raw_uefi.decompress(kdata[gz_off:])
dtb_bytes = raw_uefi.unused_data
uefi_sha = hashlib.sha256(uefi_bytes).hexdigest()
dtb_sha = hashlib.sha256(dtb_bytes).hexdigest()
PROBE_V2_FD_SHAS = {
    "1fc9150d603d0ba566f9f94b6df7e3a5be1c127d7012c7148f77e2065359a32f",
}
assert hashlib.sha256(uefi_bytes[272:]).hexdigest() not in PROBE_V2_FD_SHAS, "LETHAL: probe-v2 SILICIUM_UEFI.fd packed instead of DarwinBoot UEFI FD!"
assert b"PROBE COMPLETE" not in uefi_bytes, "LETHAL: probe-v2 string inside UEFI FD!"
assert len(dtb_bytes) >= 400_000 and dtb_bytes[:4] == b"\xd0\x0d\xfe\xed", f"LETHAL: stub/invalid DTB appended ({len(dtb_bytes)} B); must use stock yudi-capep-0x213.dtb!"

meta = json.loads(jp.read_text())
args = meta.get("kernel_args", "")
assert 100 < len(args) <= 990, f"Unsafe kernel_args length: {len(args)} (must be <= 990)"
for req in ("yudi-cdc=1", "yudi-cdc-smmu=1", "panel-esd=1", "ir3-debug=noaliastex"):
    assert req in args, f"Missing required safety boot-arg: {req}"
print(f"GATE 1 PASS: kernel={len(data)//1048576} MiB, MSR=0, ZERO __NATIVE_DATA, uefi={uefi_sha[:12]}, dtb={len(dtb_bytes)}B({dtb_sha[:12]}), args={len(args)}B")
PY

echo "=== [GATE 2] FAT32 payload.img 6-file integrity audit ==="
PAYLOAD_VM="/workspace/yudi${PAYLOAD_IMG#$SCRATCH}"
MDIR_OUT=$(LIMA_HOME="$SCRATCH/lima-home" "$LIMA" shell yudi-linux -- mdir -i "$PAYLOAD_VM" ::/EFI/UniXNU/Payloads)
echo "$MDIR_OUT"
python3 - "$MDIR_OUT" << 'PY'
import re, sys
txt = sys.argv[1]
required = {
    "kernel.macho": 100_000_000,
    "kernel.macho.adt": 10_000,
    "kernel.macho.vroot": 1_000,
    "kernel.macho.trustcache": 100_000,
    "scratch-data.img": 10_000_000,
    "kernel.macho.gpuaddon": 2_000_000,
}
found = {}
for line in txt.splitlines():
    m = re.search(r"(\d[\d\s]*\d)\s+\d{4}-\d{2}-\d{2}\s+\d{1,2}:\d{2}\s+(\S+)\s*$", line)
    if m:
        sz = int(m.group(1).replace(" ", ""))
        found[m.group(2)] = sz
for name, min_sz in required.items():
    assert name in found, f"ABORT: payload.img MISSING {name}!"
    assert found[name] >= min_sz, f"ABORT: payload.img {name} too small ({found[name]} < {min_sz})!"
print("GATE 2 PASS: all 6 payload files verified!")
PY

if [[ "$NO_BOOT" == "--no-boot" ]]; then
  echo "DRY-RUN PASS (--no-boot)"
  exit 0
fi

echo "=== [GATE 3] Safe RAM-boot transition (Port 0 / ADB -> Fastboot) ==="
ADB="$SCRATCH/tools/pt35/platform-tools/adb"
if ! "$FB" devices | grep -q fastboot; then
  if "$ADB" devices 2>/dev/null | grep -qE $'\t(recovery|device)$'; then
    echo "Detected ADB/Recovery device; sending 'adb reboot bootloader'..."
    "$ADB" reboot bootloader || true
  else
    python3 - << 'PY'
import os, termios, time, glob
ports = sorted(glob.glob("/dev/cu.usbmodem*"))
if not ports:
    raise SystemExit("ABORT: neither fastboot, adb, nor /dev/cu.usbmodem* found!")
fd = os.open(ports[0], os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
attrs = termios.tcgetattr(fd)
attrs[3] &= ~(termios.ICANON | termios.ECHO)
termios.tcsetattr(fd, termios.TCSANOW, attrs)
os.write(fd, b"\r\nreboot fastboot now\r\n")
time.sleep(0.5)
os.close(fd)
print("Sent 'reboot fastboot now' to", ports[0])
PY
  fi
  for i in $(seq 1 25); do
    if "$FB" devices | grep -q fastboot; then
      echo "Fastboot ready at ${i}s"
      break
    fi
    sleep 1
  done
fi

"$FB" devices | grep -q fastboot || { echo "ABORT: fastboot did not appear" >&2; exit 1; }
"$FB" boot "$BOOT_IMG"
echo "GATE 3 PASS: RAM-booted $BOOT_IMG"
