#!/usr/bin/env python3
"""Build SM8475 (yudi, Adreno 730v3 0x07030002) GMU/SMMU/PM4/Firmware kits and archive into libAdreno740.a."""
import hashlib
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path
from kernel_target import TRIPLE

ROOT = Path(__file__).resolve().parents[1]
c_recipe = json.loads((ROOT / 'build/xnu/ios-obj/DEVELOPMENT_ARM64_BCM2837/bsd/DEVELOPMENT/bsd_init.o.json').read_text().strip().rstrip(','))
cxx_recipe = json.loads((ROOT / 'build/xnu/ios-obj/DEVELOPMENT_ARM64_BCM2837/iokit/DEVELOPMENT/IOPlatformExpert.cpo.json').read_text().strip().rstrip(','))

# 1. Resolve & SHA-256 verify Adreno 730 firmware.
#    - gmu_gen70000.bin and a730_sqe.fw are redistributable via upstream linux-firmware (Qualcomm license),
#      or can be provided locally via YUDI_FIRMWARE_DIR.
#    - a730_zap.mbn is device-signed vendor firmware: extract from your own Xiaomi Pad 6 Max 14 vendor
#      partition into $YUDI_FIRMWARE_DIR/qcom/sm8475/Xiaomi/yudi/a730_zap.mbn (or set YUDI_ZAP_URL in private CI).
FW_PINS = {
    'qcom/gmu_gen70000.bin': {
        'bytes': 57272,
        'sha256': 'b2d3f0e2a98fd6259ab9ffef16df63265542e6cc9a970d53d476e823d432042a',
        'url': 'https://gitlab.com/kernel-firmware/linux-firmware/-/raw/main/qcom/gmu_gen70000.bin',
    },
    'qcom/a730_sqe.fw': {
        'bytes': 75924,
        'sha256': '4f8b288f340ff5b4881bed8dfea90bb4a1b967556ca2df6d07f4ed4e4a28d071',
        'url': 'https://gitlab.com/kernel-firmware/linux-firmware/-/raw/main/qcom/a730_sqe.fw',
    },
    'qcom/sm8475/Xiaomi/yudi/a730_zap.mbn': {
        'bytes': 11608,
        'sha256': '96d42f2177664daed1383a678e7689f12a15e3bbf2e89012c433b93654134e62',
        'url': os.environ.get('YUDI_ZAP_URL', ''),
    },
}

fw_dir = Path(os.environ.get('YUDI_FIRMWARE_DIR', str(ROOT / '.cache/firmware/yudi-gpu')))
for key, pin in FW_PINS.items():
    dest = fw_dir / key
    if not dest.is_file() or hashlib.sha256(dest.read_bytes()).hexdigest() != pin['sha256']:
        if not pin['url']:
            if os.environ.get('YUDI_PLACEHOLDER_FW') == '1' and key.endswith('a730_zap.mbn'):
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(b'YUDI_OSS_PLACEHOLDER_ZAP_011608!' + b'\x00' * (pin['bytes'] - 32))
                print(f'Using {pin["bytes"]}-byte open-source placeholder for {key} (inject locally before prelink)')
                continue
            raise SystemExit(
                f'Missing device-extracted firmware {dest}. Extract {Path(key).name} from your own '
                f'Xiaomi Pad 6 Max 14 vendor partition (expected sha256={pin["sha256"]}) or set YUDI_FIRMWARE_DIR.'
            )
        dest.parent.mkdir(parents=True, exist_ok=True)
        req = urllib.request.Request(pin['url'], headers={'User-Agent': 'curl/8.0'})
        blob = urllib.request.urlopen(req, timeout=60).read()
        if len(blob) != pin['bytes'] or hashlib.sha256(blob).hexdigest() != pin['sha256']:
            raise SystemExit(f'Downloaded firmware {key} mismatch: {len(blob)} bytes, sha256={hashlib.sha256(blob).hexdigest()}')
        dest.write_bytes(blob)
        print(f'Fetched {key} ({len(blob)} bytes, verified)')

# 2. Generate SM8475 (yudi, Adreno 730v3) GMU, Command DB, Votes, and SMMU headers
gmu_out = ROOT / 'build/sheng-gmu'
gmu_out.mkdir(parents=True, exist_ok=True)
smmu_out = ROOT / 'build/sheng-gpu-smmu'
smmu_out.mkdir(parents=True, exist_ok=True)

gmu_sha_hex = FW_PINS['qcom/gmu_gen70000.bin']['sha256']
gmu_sha_c = ','.join('0x' + gmu_sha_hex[i:i + 2] for i in range(0, 64, 2))

# Exact A730 (ADRENO_7XX_GEN1) RSC/PDC setup from mainline Linux drivers/gpu/drm/msm/adreno/a6xx_gmu.c:
# - RSCC_HIDDEN_TCS_CMD0_DATA + 4 = 0x80000000 (A730, vs 0x80000021 on A740)
# - seqmem0_drv0_reg = REG_A6XX_RSCC_SEQ_MEM_0_DRV0 (0x180 -> byte 0x600, vs 0x154 on A740)
# - PDC base = 0x0b290000 (sm8450.dtsi & yudi-capep-0x213.dtb)
rsc_setup = [
    (1, 0x0004 * 4, 1 << 24),       # GPU_RSCC_RSC_STATUS0_DRV0 = BIT(24)
    (1, 0x000b * 4, 1),             # RSCC_PDC_SLAVE_ID_DRV0 = 1
    (1, 0x000e * 4, 0),             # RSCC_HIDDEN_TCS_CMD0_DATA = 0
    (1, 0x000d * 4, 0),             # RSCC_HIDDEN_TCS_CMD0_ADDR = 0
    (1, 0x0010 * 4, 0),             # RSCC_HIDDEN_TCS_CMD0_DATA + 2 = 0
    (1, 0x000f * 4, 0),             # RSCC_HIDDEN_TCS_CMD0_ADDR + 2 = 0
    (1, 0x0012 * 4, 0x80000000),    # RSCC_HIDDEN_TCS_CMD0_DATA + 4 = 0x80000000 (A730)
    (1, 0x0011 * 4, 0),             # RSCC_HIDDEN_TCS_CMD0_ADDR + 4 = 0
    (1, 0x0100 * 4, 0),             # RSCC_OVERRIDE_START_ADDR = 0
    (1, 0x0008 * 4, 0x4520),        # RSCC_PDC_SEQ_START_ADDR = 0x4520
    (1, 0x0009 * 4, 0x4510),        # RSCC_PDC_MATCH_VALUE_LO = 0x4510
    (1, 0x000a * 4, 0x4514),        # RSCC_PDC_MATCH_VALUE_HI = 0x4514
    (1, 0x0180 * 4, 0xeaaae5a0),    # RSCC_SEQ_MEM_0_DRV0 + 0 (A730)
    (1, 0x0181 * 4, 0xe1a1ebab),    # RSCC_SEQ_MEM_0_DRV0 + 1
    (1, 0x0182 * 4, 0xa2e0a581),    # RSCC_SEQ_MEM_0_DRV0 + 2
    (1, 0x0183 * 4, 0xecac82e2),    # RSCC_SEQ_MEM_0_DRV0 + 3
    (1, 0x0184 * 4, 0x0020edad),    # RSCC_SEQ_MEM_0_DRV0 + 4
    (2, 0x1148 * 4, 0),             # PDC_GPU_SEQ_START_ADDR = 0
    (2, 0x1140 * 4, 0x80000001),    # PDC_GPU_ENABLE_PDC = 0x80000001
]

(gmu_out / 'ShengGmuSource.h').write_text(f"""/* Generated for Xiaomi Pad 6 Max 14 (yudi, SM8475 / Adreno 730v3). */
#include <stdint.h>
#include <stddef.h>
#define REG_GMU_CM3_ITCM_START UINT32_C(0x1b400)
#define REG_GMU_CM3_DTCM_START UINT32_C(0x1c400)
#define REG_GMU_CM3_SYSRESET UINT32_C(0x1f800)
#define REG_GMU_CM3_BOOT_CONFIG UINT32_C(0x1f801)
#define REG_GMU_CM3_FW_INIT_RESULT UINT32_C(0x1f81c)
#define REG_GMU_CM3_CFG UINT32_C(0x1f82d)
#define REG_GMU_HFI_QTBL_ADDR UINT32_C(0x1f985)
#define REG_GMU_HFI_QTBL_INFO UINT32_C(0x1f984)
#define REG_GMU_HFI_CTRL_INIT UINT32_C(0x1f986)
#define REG_GMU_HFI_CTRL_STATUS UINT32_C(0x1f980)
#define REG_GMU_HOST2GMU_INTR_SET UINT32_C(0x1f994)
#define REG_GMU_SYS_BUS_CONFIG UINT32_C(0x1f40f)
#define REG_GMU_ICACHE_CONFIG UINT32_C(0x1f400)
#define REG_GMU_DCACHE_CONFIG UINT32_C(0x1f401)
#define REG_GMU_AHB_FENCE_RANGE_0 UINT32_C(0x23b11)
#define REG_GMU_GMU2HOST_INTR_INFO UINT32_C(0x1f992)
#define REG_GMU_AO_HOST_INTERRUPT_STATUS UINT32_C(0x23b05)
#define REG_GPU_GMU_CX_GMU_CX_FALNEXT_INTF UINT32_C(0x1f8f1)
#define REG_GPU_GMU_CX_GMU_CX_FAL_INTF UINT32_C(0x1f8f0)
#define REG_GMU_GENERAL_8 UINT32_C(0x1f9cd)
#define REG_GMU_GENERAL_9 UINT32_C(0x1f9ce)
#define REG_GMU_GENERAL_10 UINT32_C(0x1f9cf)
#define REG_GPU_RSCC_RSC_STATUS0_DRV0 UINT32_C(0x4)
#define REG_RSCC_PDC_SLAVE_ID_DRV0 UINT32_C(0xb)
#define REG_RSCC_HIDDEN_TCS_CMD0_ADDR UINT32_C(0xd)
#define REG_RSCC_HIDDEN_TCS_CMD0_DATA UINT32_C(0xe)
#define REG_RSCC_OVERRIDE_START_ADDR UINT32_C(0x100)
#define REG_RSCC_PDC_SEQ_START_ADDR UINT32_C(0x8)
#define REG_RSCC_PDC_MATCH_VALUE_LO UINT32_C(0x9)
#define REG_RSCC_PDC_MATCH_VALUE_HI UINT32_C(0xa)
#define REG_RSCC_SEQ_BUSY_DRV0 UINT32_C(0x101)
#define REG_RSCC_SEQ_MEM_0_DRV0 UINT32_C(0x180)
#define REG_CX_MISC_TCM_RET_CNTL UINT32_C(0x39)
#define REG_GBIF_QSB_SIDE0 UINT32_C(0x3c03)
#define REG_PDC_GPU_SEQ_START_ADDR UINT32_C(0x1148)
#define REG_PDC_GPU_ENABLE_PDC UINT32_C(0x1140)
#define SHENG_GMU_CHIP_ID UINT32_C(0x07030002)
#define SHENG_GMU_FW_CHIP_ID UINT32_C(0x07030200)
#define SHENG_GMU_CORE_GPU_DELTA 0x6a000u
#define SHENG_GMU_FIRMWARE_BYTES 57272u
#define SHENG_GMU_AO_FATAL_MASK 0x29u
#define SHENG_GMU_CM3_FATAL_MASK 0x800000u
static const uint8_t sheng_gmu_firmware_sha256[32]={{{gmu_sha_c}}};
static const uint64_t sheng_gmu_window_physical[5]={{0x3d6a000,0x3d50000,0xb290000,0x3d00000,0x3d9e000}};
static const size_t sheng_gmu_window_bytes[5]={{0x35000,0x10000,0x10000,0x40000,0x1000}};
typedef struct {{unsigned window;size_t byte_offset;uint32_t value;}} ShengGmuSetupWrite;
#define SHENG_GMU_RSC_SETUP_COUNT 19u
static const ShengGmuSetupWrite sheng_gmu_rsc_setup[19]={{
""" + '\n'.join(f'{{{w},{hex(o)},{hex(v)}}},' for w, o, v in rsc_setup) + '\n};\n')

(gmu_out / 'ShengGmuCommandDbSource.h').write_text(
    '/* SM8475 (yudi-capep-0x213.dtb) aop-cmd-db-region@80860000 */\n'
    '#define SHENG_GMU_COMMAND_DB_BASE UINT64_C(0x80860000)\n'
    '#define SHENG_GMU_COMMAND_DB_BYTES 131072u\n'
)

# SM8475 GPU + GMU OPP tables (matching yudi-capep-0x213.dtb & sm8450.dtsi ARC levels, up to 900 MHz / 16.5 GB/s + ACV perfmode)
gpu_opps = [
    (0, 0, 0, 0, 0),
    (220000000, 0x40, 2216000, 0, 0),
    (317000000, 0x40, 3072000, 0, 0),
    (439000000, 0x60, 4068000, 0, 0),
    (515000000, 0x80, 5412000, 0, 0),
    (580000000, 0x90, 6832000, 0, 0),
    (645000000, 0xc0, 8192000, 0, 0),
    (710000000, 0xe0, 10687500, 0, 0),
    (765000000, 0x100, 14398000, 0, 0),
    (815000000, 0x140, 16500000, 0, 0),
    (862000000, 0x180, 16500000, 0, 0),
    (900000000, 0x1a0, 16500000, 0, 0),
]
gmu_opps = [
    (0, 0, 0, 0, 0),
    (200000000, 0x40, 0, 0, 0),
    (500000000, 0x100, 0, 0, 0),
]
bws = sorted({e[2] for e in gpu_opps})
(gmu_out / 'ShengGmuVotesSource.h').write_text(
    '/* SM8475 (yudi) Adreno 730v3 OPP/BCM table. */\n#include <stdint.h>\n'
    '#define SHENG_GMU_VOTES_CHIP_ID 0x07030002u\n'
    'typedef struct {uint64_t hz;uint32_t level,kbps,acd_present,acd;} ShengGmuOpp;\n'
    f'#define SHENG_GPU_OPPS {len(gpu_opps)}u\n'
    'static const ShengGmuOpp sheng_gpu_opps[]={\n'
    + '\n'.join('{' + ','.join(str(x) for x in e) + '},' for e in gpu_opps) + '\n};\n'
    f'#define SHENG_GMU_OPPS {len(gmu_opps)}u\n'
    'static const ShengGmuOpp sheng_gmu_opps[]={\n'
    + '\n'.join('{' + ','.join(str(x) for x in e) + '},' for e in gmu_opps) + '\n};\n'
    f'#define SHENG_GPU_BANDWIDTHS {len(bws)}u\n'
    'static const uint32_t sheng_gpu_bandwidths[]={' + ','.join(map(str, bws)) + '};\n'
    'static const AdrenoHfiBcm sheng_bcm_policy[3]={\n'
    '{.buswidth=16,.fixed=0,.perfmode=0,.perfmode_kbps=0},\n'
    '{.buswidth=4,.fixed=0,.perfmode=0,.perfmode_kbps=0},\n'
    '{.buswidth=0,.fixed=1,.perfmode=0,.perfmode_kbps=0},\n'
    '};\n'
)

(smmu_out / 'ShengGpuSmmuSource.h').write_text(
    '/* SM8475 (yudi) adreno_smmu@3da0000 */\n#include <stdint.h>\n'
    '#define SHENG_GPU_SMMU_BASE UINT64_C(0x3da0000)\n'
    '#define SHENG_GPU_SMMU_BYTES 262144u\n'
    '#define SHENG_GPU_SMMU_GPU_STREAMS 2u\n'
    '#define SHENG_GPU_SMMU_GMU_SID 5u\n'
    'static const uint16_t sheng_gpu_smmu_sids[2]={0,1};\n'
)

# 3. Compile kit and Adreno740 driver sources
out = ROOT / 'build/adreno740'
out.mkdir(parents=True, exist_ok=True)
sources = [ROOT / 'kits/Sm8550Platform' / name for name in ('ShengGmu.c', 'ShengGmuCommandDb.c')]
sources += [ROOT / 'kits/sheng/ShengGmuVotes.c']
sources += [ROOT / 'kits/AdrenoFirmware' / name for name in
            ('AdrenoHfi.c', 'AdrenoHfiStartup.c', 'AdrenoHfiVotes.c', 'AdrenoFirmware.c')]
sources += sorted(p for p in (ROOT / 'kits/ArmSmmu4K').glob('ArmSmmu4K*.c'))
sources += [ROOT / 'kits/AdrenoPM4/AdrenoPM4.c']

trace_hash = hashlib.sha256()
for path in sorted((ROOT / 'drivers/Adreno740').glob('Native*')):
    if path.is_file():
        trace_hash.update(path.name.encode())
        trace_hash.update(path.read_bytes())
trace_id = trace_hash.hexdigest()[:16]
(out / 'gpu-trace-build.json').write_text(json.dumps({
    'source_sha256': trace_hash.hexdigest(), 'trace_source_id': trace_id, 'target': TRIPLE,
}, indent=2) + '\n')

sources += sorted(p for p in (ROOT / 'drivers/Adreno740').glob('NativeAdreno*.cpp')
                  if p.name not in ('NativeAdrenoClient.cpp', 'NativeAdrenoService.cpp', 'NativeAdrenoAccelerator.cpp'))

objects = []
for source in sources:
    recipe = c_recipe if source.suffix == '.c' else cxx_recipe
    obj = out / (source.stem + ('.kit.o' if source.suffix == '.c' else '.o'))
    command, i = [], 0
    while i < len(recipe['arguments']):
        value = recipe['arguments'][i]
        if value == recipe['file']:
            command.append(str(source))
        elif value == '-o':
            command += ['-o', str(obj)]
            i += 1
        elif value in ('-MF', '-MJ'):
            i += 1
        elif value == '-Xclang' and recipe['arguments'][i + 1].startswith('-W'):
            i += 1
        elif not value.startswith('-W') and value not in ('-MD', '-MP'):
            command.append(value)
        i += 1
    command += [
        '-I', str(ROOT / 'kits/sheng'), '-I', str(ROOT / 'kits/Sm8550Platform'),
        '-I', str(ROOT / 'kits/AdrenoFirmware'), '-I', str(gmu_out), '-I', str(smmu_out),
        '-I', str(ROOT / 'kits/AdrenoPM4'), '-I', str(ROOT / 'kits/ArmSmmu4K'),
        '-I', str(ROOT / '.cache/xnu-work/osfmk'), '-DNATIVE_GPU_BUILD_ID=0x' + trace_id + 'ULL',
        '-I', str(ROOT / 'drivers/Adreno740'), '-I', str(ROOT / 'build/adreno740/include'),
        '-Wall', '-Wextra', '-Werror', '-Wno-unused-parameter', '-Wno-incompatible-sysroot',
        '-Wno-c99-designator', '-Wno-reorder-init-list', '-Wno-deprecated-enum-enum-conversion',
        '-Wno-unnecessary-virtual-specifier',
    ]
    result = subprocess.run(command, cwd=recipe['directory'], capture_output=True, text=True)
    if result.returncode:
        sys.exit(str(source) + ':\n' + result.stderr[-2500:])
    objects.append(obj)

# 4. Embed A730 GMU, SQE, and Xiaomi yudi OEM-signed ZAP firmware as strong definitions
assembly = ['.section __DATA_CONST,__const']
for label, key in [('_native_adreno_firmware_image', 'qcom/gmu_gen70000.bin'),
                   ('_native_adreno_sqe_firmware_image', 'qcom/a730_sqe.fw'),
                   ('_native_adreno_zap_image', 'qcom/sm8475/Xiaomi/yudi/a730_zap.mbn')]:
    path = fw_dir / key
    assembly += [
        '.p2align 12', '.globl ' + label, label + ':', '.incbin ' + json.dumps(str(path)), label + '_end:',
        '.p2align 3', '.globl ' + label + '_size', label + '_size:', '.quad ' + label + '_end-' + label,
    ]
(out / 'firmware.S').write_text('\n'.join(assembly) + '\n')
subprocess.run(['xcrun', 'clang', '-target', TRIPLE, '-Wno-incompatible-sysroot', '-c', out / 'firmware.S',
                '-o', out / 'firmware.o'], check=True)
objects.append(out / 'firmware.o')

archive = out / 'libAdreno740.a'
subprocess.run(['xcrun', 'ar', 'rcs', archive, *objects], check=True)
defined = subprocess.run(['xcrun', 'nm', '-g', archive], capture_output=True, text=True).stdout
missing = [s for s in ('_ShengGmuColdStart', '_ShengGmuBuildStartup',
                       '_ShengGmuCommandDbInputs', '_AdrenoFirmwarePlanGmu',
                       '_ArmSmmu4KAttachStreams', '_ArmSmmu4KBindMmio', '_AdrenoPM4Type7',
                       '_NativeAdrenoGmuContextBringup')
           if (' T ' + s) not in defined and (' S ' + s) not in defined]
if missing:
    sys.exit('Required kit definitions absent: ' + ', '.join(missing))
print(f'PASS: {len(objects)} yudi Adreno 730 kit objects archived into {archive}')
