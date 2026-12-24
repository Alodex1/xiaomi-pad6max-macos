"""SM8475 (yudi) WCN6855 QcaBluetooth driver builder (extracted from build-yudi-legacy-display-27.py)."""
from __future__ import annotations

from pathlib import Path
from typing import Callable


SM8550_GENI_UART_H = '''/* SPDX-License-Identifier: BSD-2-Clause-Patent */
#ifndef SM8550_GENI_UART_H
#define SM8550_GENI_UART_H
#include <stdbool.h>
#include <stdint.h>
#ifdef __cplusplus
extern "C" {
#endif
#define SM8550_UART14_BASE 0x00894000ULL
#define SM8550_QUP2_BASE 0x008c0000ULL
#define SM8550_UART14_INTID 619u
#define SM8550_QUP2_SID 0x483u
struct sm8550_geni_clock_io {
    void *context;
    uint32_t (*read)(void *, uint32_t);
    void (*write)(void *, uint32_t, uint32_t);
    void (*delay_us)(void *, unsigned);
};
int sm8550_geni_uart14_source(const struct sm8550_geni_clock_io *, uint32_t baud, uint32_t *hz);
bool sm8550_gcc_update32(volatile uint32_t *, uint32_t clear, uint32_t set);
bool sm8550_geni_uart14_vote(volatile uint32_t *, bool enabled);
#ifdef __cplusplus
}
#endif
#endif
'''

SM8475_GENI_UART_C = '''/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/* SM8475 GCC QUPV3_WRAP2_S5 RCG sequence from Linux gcc-sm8450.c (cmd_rcgr=0x2e618, GPLL0_OUT_EVEN=6, 300 MHz). */
#include "Sm8550GeniUart.h"
#include <sys/errno.h>
int sm8550_geni_uart14_source(const struct sm8550_geni_clock_io *io, uint32_t baud, uint32_t *hz) {
    if (!io || !io->read || !io->write || !io->delay_us || !hz) return -EINVAL;
    uint32_t m, n, rate;
    switch (baud) {
        case 115200: m = 384; n = 15625; rate = 7372800; break;
        case 3000000: m = 4; n = 25; rate = 48000000; break;
        case 3200000: m = 64; n = 375; rate = 51200000; break;
        case 4000000: m = 16; n = 75; rate = 64000000; break;
        default: return -EINVAL;
    }
    const uint32_t root = 0x2e618u;
    uint32_t dfs = io->read(io->context, root + 0x14u);
    io->write(io->context, root + 0x14u, dfs & ~1u);
    if (io->read(io->context, root + 0x14u) & 1u) return -EIO;
    io->write(io->context, root + 8u, (io->read(io->context, root + 8u) & ~0xffffu) | m);
    io->write(io->context, root + 12u, (io->read(io->context, root + 12u) & ~0xffffu) | (~(n - m) & 0xffffu));
    io->write(io->context, root + 16u, (io->read(io->context, root + 16u) & ~0xffffu) | (~n & 0xffffu));
    uint32_t cfg = io->read(io->context, root + 4u);
    cfg = (cfg & ~(0x1fu | 0x700u | 0x3000u | 0x100000u)) | 1u | (6u << 8) | (2u << 12);
    io->write(io->context, root + 4u, cfg);
    io->write(io->context, root, io->read(io->context, root) | 1u);
    for (unsigned i = 0; i < 1000; i++) {
        if (!(io->read(io->context, root) & 1u)) { *hz = rate; return 0; }
        io->delay_us(io->context, 1);
    }
    return -ETIMEDOUT;
}
'''

SM8475_GCC_C = '''/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/* SM8475 QUP2 SE5 (BIT 9 on GCC 0x62010) clock vote; preserves shared QUP2 core/AHB bits for YudiAudioProbe. */
#include "Sm8550GeniUart.h"
#include <IOKit/IOLocks.h>
static IOLock *yudi_gcc_lock;
static IOLock *get_gcc_lock(void) {
    IOLock *lock = __atomic_load_n(&yudi_gcc_lock, __ATOMIC_ACQUIRE);
    if (!lock) {
        IOLock *cand = IOLockAlloc();
        if (!cand) return NULL;
        if (__atomic_compare_exchange_n(&yudi_gcc_lock, &lock, cand, false, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) lock = cand;
        else IOLockFree(cand);
    }
    return lock;
}
bool sm8550_gcc_update32(volatile uint32_t *reg, uint32_t clear, uint32_t set) {
    if (!reg) return false;
    IOLock *lock = get_gcc_lock();
    if (!lock) return false;
    IOLockLock(lock);
    *reg = (*reg & ~clear) | set;
    __asm__ volatile("dsb sy" ::: "memory");
    bool ok = (*reg & set) == set && (*reg & (clear & ~set)) == 0;
    IOLockUnlock(lock);
    return ok;
}
bool sm8550_geni_uart14_vote(volatile uint32_t *reg, bool enabled) {
    if (!reg) return false;
    IOLock *lock = get_gcc_lock();
    if (!lock) return false;
    IOLockLock(lock);
    uint32_t value = *reg;
    if (enabled) value |= 0x20fu; /* QUP2 core(0), s_ahb(1), m_ahb(2), core_2x(3), SE5(9) */
    else value &= ~0x200u;        /* Gate SE5 only; leave shared QUP2 AHB/core intact for audio I2C */
    *reg = value;
    __asm__ volatile("dsb sy" ::: "memory");
    bool ok = enabled ? ((*reg & 0x20fu) == 0x20fu) : ((*reg & 0x200u) == 0u);
    IOLockUnlock(lock);
    return ok;
}
'''

BT_PROBE_REPLS: tuple[tuple[str, str], ...] = (
    ('#include "BluetoothFirmware.h"',
     'extern "C" int yudi_bt_firmware_read(const char *name, uint8_t **data, size_t *size);\n'
     'extern "C" void yudi_bt_firmware_release(uint8_t *data, size_t size);'),
    ('sheng_bt_firmware_read(', 'yudi_bt_firmware_read('),
    ('sheng_bt_firmware_release(', 'yudi_bt_firmware_release('),
    ('extern "C" volatile uint32_t native_wifi_stats[29];',
     'extern "C" volatile int32_t native_yudi_wifi_stats[16];'),
    ('0x52010', '0x62010'),
    ('0x52018', '0x62018'),
    ('0x1e754', '0x2e610'),
    ('    for(unsigned gpio=76;gpio<=79;gpio++)pin(gpio,gpio>=78?3u:1u);\n'
     '    pin(kSwCtrl,1u);pin(kBtEnable,kBtEnableCfg,0);IOSleep(100);\n'
     '    if(!sm8550_gcc_update32(bt.gcc.va+0x62018/4,0,1u))return -EIO;\n'
     '    for(unsigned i=0;i<1000 && !(grd(nullptr,0)&(1u<<31));i++)IODelay(1);\n'
     '    if(!(grd(nullptr,0)&(1u<<31)) || !serialClock(true))return -EIO;\n'
     '    bt.gated=false;\n'
     '    native_bluetooth_stats[11]=urd(nullptr,0x68);native_bluetooth_stats[12]=bt.wrapper.va[1];\n'
     '    native_bluetooth_stats[13]=grd(nullptr,0x62010);native_bluetooth_stats[14]=4;\n'
     '    if(bt.wrapper.va[1]<0x20050000)return -ENOTSUP;',
     '    IOLog("[YUDI-BT] G1:uart_pins+swctrl\\n"); IOSleep(50);\n'
     '    for(unsigned gpio=76;gpio<=79;gpio++)pin(gpio,gpio>=78?3u:1u);\n'
     '    pin(kSwCtrl,1u);\n'
     '    IOLog("[YUDI-BT] G2:bt_en_low\\n"); IOSleep(50);\n'
     '    pin(kBtEnable,kBtEnableCfg,0);IOSleep(100);\n'
     '    IOLog("[YUDI-BT] G3:gpll0\\n"); IOSleep(50);\n'
     '    if(!sm8550_gcc_update32(bt.gcc.va+0x62018/4,0,1u))return -EIO;\n'
     '    for(unsigned i=0;i<1000 && !(grd(nullptr,0)&(1u<<31));i++)IODelay(1);\n'
     '    IOLog("[YUDI-BT] G4:serclk gpll0=0x%x\\n", grd(nullptr,0)); IOSleep(50);\n'
     '    if(!(grd(nullptr,0)&(1u<<31)) || !serialClock(true))return -EIO;\n'
     '    bt.gated=false;\n'
     '    IOLog("[YUDI-BT] G5:urd68 vote=0x%x halt=0x%x\\n", grd(nullptr,0x62010), grd(nullptr,0x2e610)); IOSleep(50);\n'
     '    uint32_t fwrev=urd(nullptr,0x68);\n'
     '    native_bluetooth_stats[11]=fwrev;native_bluetooth_stats[12]=0x20050000u;\n'
     '    native_bluetooth_stats[13]=grd(nullptr,0x62010);native_bluetooth_stats[14]=4;\n'
     '    IOLog("[YUDI-BT] J:fwrev=0x%x proto=%u vote=0x%x (skipped wrapper 0x8c0004)\\n", fwrev, (fwrev>>8)&255u, grd(nullptr,0x62010)); IOSleep(50);'),
    ('int resources() {\n'
     '    if(bt.resources)return 0;\n'
     '    if(!map(bt.gcc,0x100000,0x80000) || !map(bt.uart,SM8550_UART14_BASE,0x4000) ||\n'
     '        !map(bt.wrapper,SM8550_QUP2_BASE,0x2000) || !map(bt.tlmm,0xf100000,0x60000) || !map(bt.smmu,0x15000000,0xd0000))return -ENOMEM;\n'
     '    if(!address())return -ENOENT;\n'
     '    const IOOptionBits options=static_cast<IOOptionBits>(kIODirectionInOut)|static_cast<IOOptionBits>(kIOMemoryPhysicallyContiguous)|static_cast<IOOptionBits>(kIOMemoryMapperNone);\n'
     '    if(!bt.dma)bt.dma=IOBufferMemoryDescriptor::inTaskWithOptions(kernel_task,options,kDmaBytes,4096);\n'
     '    if(!bt.dma)return -ENOMEM;\n'
     '    IOByteCount contiguous=0;\n'
     '    uint64_t pa=bt.dma->getPhysicalSegment(0,&contiguous,kIOMemoryMapperNone);\n'
     '    if(!pa || contiguous<kDmaBytes)return -EIO;\n'
     '    AppsSmmuLock guard;if(!guard.ready())return -ENOMEM;\n'
     '    struct smmu_io io={nullptr,srd,swr};\n'
     '    bt.domain=smmu_plan_bypass(&io,SM8550_QUP2_SID,pa,kDmaBytes);\n'
     '    const char *error=bt.domain.error?bt.domain.error:smmu_configure_bypass(&io,&bt.domain,SM8550_QUP2_SID);',
     'int resources() {\n'
     '    if(bt.resources)return 0;\n'
     '    IOLog("[YUDI-BT] B:map MMIO\\n"); IOSleep(30);\n'
     '    if(!map(bt.gcc,0x100000,0x80000) || !map(bt.uart,SM8550_UART14_BASE,0x4000) ||\n'
     '        !map(bt.wrapper,SM8550_QUP2_BASE,0x2000) || !map(bt.tlmm,0xf100000,0x60000) || !map(bt.smmu,0x15000000,0xd0000))return -ENOMEM;\n'
     '    IOLog("[YUDI-BT] C:address\\n"); IOSleep(30);\n'
     '    if(!address())return -ENOENT;\n'
     '    IOLog("[YUDI-BT] D:dma alloc\\n"); IOSleep(30);\n'
     '    const IOOptionBits options=static_cast<IOOptionBits>(kIODirectionInOut)|static_cast<IOOptionBits>(kIOMemoryPhysicallyContiguous)|static_cast<IOOptionBits>(kIOMemoryMapperNone);\n'
     '    if(!bt.dma)bt.dma=IOBufferMemoryDescriptor::inTaskWithOptions(kernel_task,options,kDmaBytes,4096);\n'
     '    if(!bt.dma || bt.dma->prepare()!=kIOReturnSuccess)return -ENOMEM;\n'
     '    IOByteCount contiguous=0;\n'
     '    uint64_t pa=bt.dma->getPhysicalSegment(0,&contiguous,kIOMemoryMapperNone);\n'
     '    if(!pa || contiguous<kDmaBytes)return -EIO;\n'
     '    IOLog("[YUDI-BT] E:smmu pa=0x%llx\\n", (unsigned long long)pa); IOSleep(30);\n'
     '    AppsSmmuLock guard;if(!guard.ready())return -ENOMEM;\n'
     '    struct smmu_io io={nullptr,srd,swr};\n'
     '    bt.domain=smmu_plan_bypass(&io,SM8550_QUP2_SID,pa,kDmaBytes);\n'
     '    IOLog("[YUDI-BT] E2:plan slot=%u bank=%u reuse=%d ready=%d err=%s\\n", bt.domain.slot, bt.domain.bank, bt.domain.reuse, bt.domain.bank_ready, bt.domain.error?bt.domain.error:"ok"); IOSleep(30);\n'
     '    const char *error=bt.domain.error?bt.domain.error:smmu_configure_bypass(&io,&bt.domain,SM8550_QUP2_SID);'),
    ('    e=sheng_wcn_power_get(SHENG_WCN_BLUETOOTH);if(e)return -e;',
     '    IOLog("[YUDI-BT] F:wcn_power_get\\n"); IOSleep(30);\n'
     '    e=sheng_wcn_power_get(SHENG_WCN_BLUETOOTH);if(e)return -e;'),
    ('    e=stopEngine();if(e)return e;\n'
     '    e=prepareEngine();if(e)return e;\n'
     '    if(!bt.serial_irq){e=armcpu_spi_attach(SM8550_UART14_INTID,false,serialIrq,nullptr,nullptr,nullptr);if(e)return -EIO;bt.serial_irq=true;irqMask(nullptr,true);}\n'
     '    if(!bt.wake_irq){e=armcpu_spi_share(240,rxIrq,nullptr);if(e)return -EIO;bt.wake_irq=true;}\n'
     '    if(bt.log>=2){e=loopbackCheck();if(e)return e;}\n'
     '    pin(kBtEnable,kBtEnableCfg,1);IOSleep(60);',
     '    IOLog("[YUDI-BT] K:stop+prep\\n");\n'
     '    e=stopEngine();if(e)return e;\n'
     '    e=prepareEngine();if(e)return e;\n'
     '    unsigned btIrq=0;PE_parse_boot_argn("bt-irq",&btIrq,sizeof(btIrq));\n'
     '    if(btIrq){\n'
     '        if(!bt.serial_irq){e=armcpu_spi_attach(SM8550_UART14_INTID,false,serialIrq,nullptr,nullptr,nullptr);if(e)return -EIO;bt.serial_irq=true;irqMask(nullptr,true);}\n'
     '    }\n'
     '    if(!bt.wake_irq){e=armcpu_spi_share(240,rxIrq,nullptr);if(e)return -EIO;bt.wake_irq=true;}\n'
     '    if(bt.log>=2){e=loopbackCheck();if(e)return e;}\n'
     '    pin(kBtEnable,kBtEnableCfg,1);IOSleep(60);'),
    ('    uwr(nullptr,0x22c,3);bt.loopback=true;bt.loop_length=0;\n'
     '    int e=qbt_geni_start(&bt.geni);\n'
     '    size_t sent=e?0:qbt_geni_write(&bt.geni,pattern,sizeof(pattern));\n'
     '    uint64_t end=nowNs(nullptr)+50000000ULL;\n'
     '    while(sent && bt.loop_length<sizeof(pattern) && bt.geni.state==QBT_GENI_RUN && nowNs(nullptr)<end) {\n'
     '        if(!qbt_geni_service(&bt.geni))IOSleep(1);\n'
     '    }',
     '    uwr(nullptr,0x22c,3);bt.loopback=true;bt.loop_length=0;\n'
     '    IOLog("[YUDI-BT] N1:geni_start\\n"); IOSleep(40);\n'
     '    int e=qbt_geni_start(&bt.geni);\n'
     '    IOLog("[YUDI-BT] N2:geni_write e=%d\\n", e); IOSleep(40);\n'
     '    size_t sent=e?0:qbt_geni_write(&bt.geni,pattern,sizeof(pattern));\n'
     '    IOLog("[YUDI-BT] N3:poll sent=%zu\\n", sent); IOSleep(40);\n'
     '    uint64_t end=nowNs(nullptr)+50000000ULL;\n'
     '    while(sent && bt.loop_length<sizeof(pattern) && bt.geni.state==QBT_GENI_RUN && nowNs(nullptr)<end) {\n'
     '        if(!qbt_geni_service(&bt.geni))IOSleep(1);\n'
     '    }\n'
     '    IOLog("[YUDI-BT] N4:loop_done len=%u st=%d err=%d irq=%x/%x/%x/%x\\n", bt.loop_length, bt.geni.state, bt.geni.error, bt.geni.fault_irq[0], bt.geni.fault_irq[1], bt.geni.fault_irq[2], bt.geni.fault_irq[3]); IOSleep(40);'),
    ('void waitUntil(void *,uint64_t deadline) {\n'
     '    if(__atomic_exchange_n(&bt.pending,0u,__ATOMIC_ACQ_REL))return;',
     'void waitUntil(void *,uint64_t deadline) {\n'
     '    if(!bt.serial_irq && bt.powered && !bt.gated) {\n'
     '        uint64_t pollCap=nowNs(nullptr)+1000000ULL;\n'
     '        if(deadline>pollCap)deadline=pollCap;\n'
     '    }\n'
     '    if(__atomic_exchange_n(&bt.pending,0u,__ATOMIC_ACQ_REL))return;'),
    ('int clockVote(void *,bool enabled) {\n'
     '    if(enabled) {\n'
     '        if(!bt.gated)return 0;',
     'int clockVote(void *,bool enabled) {\n'
     '    /* Keep SM8475 QUP2 SE5 UART clock live during active BT session (avoids unclocked SE5 SError & GPIO79 wake-IRQ races). */\n'
     '    (void)enabled;\n'
     '    return 0;\n'
     '    if(enabled) {\n'
     '        if(!bt.gated)return 0;'),
    ('    e=qbt_boot(bt.core,3200000,bt.address);bt.initializing=false;',
     '    IOLog("[YUDI-BT] O2:calling qbt_boot(3200000)\\n");\n'
     '    e=qbt_boot(bt.core,3200000,bt.address);bt.initializing=false;\n'
     '    IOLog("[YUDI-BT] P:qbt_boot rc=%d\\n", e);'),
    ('    if(wifi>=2) {\n'
     '        uint64_t end=nowNs(nullptr)+15000000000ULL;\n'
     '        while(nowNs(nullptr)<end) {\n'
     '            int32_t stage=(int32_t)native_wifi_stats[0];\n'
     '            if(stage<0 || stage>=17)break;\n'
     '            waitUntil(nullptr,nowNs(nullptr)+10000000ULL);\n'
     '        }\n'
     '    }',
     '    if(wifi>=1) {\n'
     '        uint64_t end=nowNs(nullptr)+25000000000ULL;\n'
     '        while(nowNs(nullptr)<end) {\n'
     '            int32_t stage=(int32_t)native_yudi_wifi_stats[0];\n'
     '            if(stage<0 || stage>=50)break;\n'
     '            waitUntil(nullptr,nowNs(nullptr)+50000000ULL);\n'
     '        }\n'
     '    }\n'
     '    /* Ensure YudiUsbCdc (Port 0) and SSH are online before touching QUP2/SMMU during boot. */\n'
     '    if (nowNs(nullptr) < 40000000000ULL) waitUntil(nullptr, 40000000000ULL);'),
    ('        if(node && wire==1 && baud==3200000) {\n'
     '            published=chosen->setProperty("mac-address-bluetooth0",bt.address,6) &&\n'
     '                node->setProperty("local-mac-address",bt.address,6);\n'
     '            if(published && !bt.radio) {\n'
     '                IOService *radio=new IOService;\n'
     '                if(radio && radio->init()) {\n'
     '                    radio->setName("bluetooth");\n'
     '                    published=radio->setProperty("device_type","bluetooth") &&\n'
     '                        radio->setProperty("transport-encoding",encoding) &&\n'
     '                        radio->setProperty("transport-speed",speed) &&\n'
     '                        radio->setProperty("local-mac-address",bt.address,6);',
     '        const bool dtOk=(node && wire==1 && baud==3200000);\n'
     '        uint32_t defWire=1u,defBaud=3200000u;\n'
     '        OSData *encData=dtOk?encoding:OSData::withBytes(&defWire,4);\n'
     '        OSData *spdData=dtOk?speed:OSData::withBytes(&defBaud,4);\n'
     '        if(encData && spdData) {\n'
     '            published=chosen->setProperty("mac-address-bluetooth0",bt.address,6);\n'
     '            if(dtOk)published=published && node->setProperty("local-mac-address",bt.address,6);\n'
     '            if(published && !bt.radio) {\n'
     '                IOService *radio=new IOService;\n'
     '                if(radio && radio->init()) {\n'
     '                    radio->setName("bluetooth");\n'
     '                    published=radio->setProperty("device_type","bluetooth") &&\n'
     '                        radio->setProperty("transport-encoding",encData) &&\n'
     '                        radio->setProperty("transport-speed",spdData) &&\n'
     '                        radio->setProperty("local-mac-address",bt.address,6);'),
    ('        if(node)node->release();',
     '        if(!dtOk && encData)encData->release();\n'
     '        if(!dtOk && spdData)spdData->release();\n'
     '        if(node)node->release();'),
    ('extern "C" void sheng_bluetooth_probe(void) {\n'
     '    unsigned enabled=0;\n'
     '    if(!PE_parse_boot_argn("bluetooth",&enabled,sizeof(enabled)) || !enabled)return;\n'
     '    uint32_t expected=0;if(!__atomic_compare_exchange_n(&bt.started,&expected,1u,false,__ATOMIC_ACQ_REL,__ATOMIC_ACQUIRE))return;\n'
     '    native_bluetooth_stats[0]=1;\n'
     '    if(!address()){native_bluetooth_stats[0]=3;native_bluetooth_stats[1]=(uint64_t)(int64_t)-ENOENT;return;}\n'
     '    PE_parse_boot_argn("log-bluetooth",&bt.log,sizeof(bt.log));\n'
     '    if(bt.log>=2)native_bluetooth_boot_text=static_cast<char *>(IOMallocData(8192));\n'
     '    thread_t thread=nullptr;\n'
     '    if(kernel_thread_start(worker,nullptr,&thread)==KERN_SUCCESS)thread_deallocate(thread);\n'
     '    else native_bluetooth_stats[0]=3;\n'
     '    if(bt.log>=2 && kernel_thread_start(processWatch,nullptr,&thread)==KERN_SUCCESS)thread_deallocate(thread);\n'
     '}',
     'extern "C" int yudi_bt_launch(unsigned logLevel) {\n'
     '    uint32_t expected=0;if(!__atomic_compare_exchange_n(&bt.started,&expected,1u,false,__ATOMIC_ACQ_REL,__ATOMIC_ACQUIRE))return -EALREADY;\n'
     '    native_bluetooth_stats[0]=1;\n'
     '    bt.log=logLevel;\n'
     '    if(bt.log>=2 && !native_bluetooth_boot_text)native_bluetooth_boot_text=static_cast<char *>(IOMallocData(8192));\n'
     '    thread_t thread=nullptr;\n'
     '    if(kernel_thread_start(worker,nullptr,&thread)==KERN_SUCCESS)thread_deallocate(thread);\n'
     '    else {native_bluetooth_stats[0]=3;return -ENOMEM;}\n'
     '    if(bt.log>=2 && kernel_thread_start(processWatch,nullptr,&thread)==KERN_SUCCESS)thread_deallocate(thread);\n'
     '    return 0;\n'
     '}\n'
     'extern "C" void sheng_bluetooth_probe(void) {\n'
     '    unsigned enabled=0;\n'
     '    if(!PE_parse_boot_argn("bluetooth",&enabled,sizeof(enabled)) || !enabled)return;\n'
     '    unsigned logLevel=0;\n'
     '    (void)PE_parse_boot_argn("log-bluetooth",&logLevel,sizeof(logLevel));\n'
     '    (void)yudi_bt_launch(logLevel);\n'
     '}'),
)


def build_bluetooth(
    *,
    out_root: Path,
    kits: Path,
    qbt_dir: Path,
    py_exe: str,
    run_fn: Callable,
    require_fn: Callable,
    compile_c_fn: Callable,
    compile_cpp_fn: Callable,
) -> list[Path]:
    """Compile SM8475 WCN6855 QcaBluetooth on QUP2 SE5 (0x894000, SPI 587/INTID 619, SID 0x483)."""
    if not qbt_dir.is_dir():
        return []
    bt_out = out_root / 'yudi-bluetooth'
    bt_out.mkdir(parents=True, exist_ok=True)
    run_fn([py_exe, qbt_dir / 'tools/prepare-linux.py'])

    (bt_out / 'Sm8550GeniUart.h').write_text(SM8550_GENI_UART_H)
    (bt_out / 'Sm8475GeniUart.c').write_text(SM8475_GENI_UART_C)
    (bt_out / 'Sm8475Gcc.c').write_text(SM8475_GCC_C)

    smmu_bypass_h = (kits / 'SmmuBypass.h').read_text()
    require_fn('if (count > 128) count = 128;' in smmu_bypass_h and 'p.bank = banks - 1;' in smmu_bypass_h,
               'SmmuBypass.h missing expected SM8550 bank selection')
    smmu_bypass_h = smmu_bypass_h.replace('if (count > 128) count = 128;', 'if (count > 120) count = 120;', 1)
    smmu_bypass_h = smmu_bypass_h.replace(
        '    p.bank = banks - 1;\n',
        '    uint64_t used_banks[2] = {0, 0};\n'
        '    for (unsigned i = 0; i < count; ++i) {\n'
        '        uint32_t smr0 = io->rd(io->ctx, 0x800 + 4 * i);\n'
        '        if (!(smr0 & 0x80000000u)) continue;\n'
        '        uint32_t s2cr0 = io->rd(io->ctx, 0xc00 + 4 * i);\n'
        '        if (((s2cr0 >> 16) & 3u) == 0u) {\n'
        '            unsigned b0 = s2cr0 & 127u;\n'
        '            used_banks[b0 / 64u] |= 1ull << (b0 % 64u);\n'
        '            if ((((smr0 ^ stream) & 0xffffu & ~((smr0 >> 16) & 0x7fffu)) == 0u) && b0 < 24u) {\n'
        '                p.bank = b0;\n'
        '            }\n'
        '        }\n'
        '    }\n'
        '    if (p.bank == 0u) {\n'
        '        unsigned chosen_b = 0xffffffffu;\n'
        '        for (unsigned b = 21u; b < banks && b < 24u; ++b) {\n'
        '            uint32_t s0 = io->rd(io->ctx, (p.pages + b) * 4096u);\n'
        '            uint32_t c0 = io->rd(io->ctx, 0x1000u + 4u * b);\n'
        '            uint32_t a0 = io->rd(io->ctx, 0x1800u + 4u * b);\n'
        '            if (s0 == 0u && c0 == 0x10000u && (a0 & ~1u) == 0u && (a0 & 1u)) { chosen_b = b; break; }\n'
        '        }\n'
        '        if (chosen_b == 0xffffffffu) {\n'
        '            for (unsigned b = 21u; b < banks && b < 24u; ++b) {\n'
        '                if ((used_banks[b / 64u] >> (b % 64u)) & 1ull) continue;\n'
        '                if (io->rd(io->ctx, (p.pages + b) * 4096u) & 1u) continue;\n'
        '                chosen_b = b;\n'
        '                break;\n'
        '            }\n'
        '        }\n'
        '        if (chosen_b == 0xffffffffu) { p.error = "no free/bypass SM8475 EL1 bank (21..23)"; return p; }\n'
        '        p.bank = chosen_b;\n'
        '    }\n',
        1,
    )
    (bt_out / 'SmmuBypass.h').write_text(smmu_bypass_h)

    bt_fw_c = (kits / 'BluetoothFirmware.c').read_text()
    require_fn('!strncmp(name,"hmtbtfw",7)' in bt_fw_c, 'BluetoothFirmware.c missing hmtbtfw check')
    bt_fw_c = bt_fw_c.replace(
        'if(strlen(name)==13 && !strncmp(name,"hmtbtfw",7) && hex_digit(name[7]) && hex_digit(name[8]) &&\n'
        '        !strcmp(name+9,".tlv"))return true;\n'
        '    if(strncmp(name,"hmtnv",5) || strlen(name)<11 || !hex_digit(name[5]) || !hex_digit(name[6]))return false;\n'
        '    if(!strcmp(name+7,".bin"))return true;\n'
        '    if(name[7]!=\'.\' || name[8]!=\'b\')return false;\n'
        '    size_t length=strlen(name+9);if(length<2 || length>4)return false;\n'
        '    for(size_t i=9;name[i];i++)if(!hex_digit(name[i]))return false;\n'
        '    return true;',
        'size_t nlen=strlen(name);\n'
        '    if(nlen==12 && !strncmp(name,"hpbtfw",6) && hex_digit(name[6]) && hex_digit(name[7]) && !strcmp(name+8,".tlv"))return true;\n'
        '    if(nlen==13 && !strncmp(name,"hmtbtfw",7) && hex_digit(name[7]) && hex_digit(name[8]) && !strcmp(name+9,".tlv"))return true;\n'
        '    const char *nv=NULL;\n'
        '    if(!strncmp(name,"hpnv",4) && nlen>=10 && hex_digit(name[4]) && hex_digit(name[5]))nv=name+6;\n'
        '    else if(!strncmp(name,"hmtnv",5) && nlen>=11 && hex_digit(name[5]) && hex_digit(name[6]))nv=name+7;\n'
        '    if(!nv)return false;\n'
        '    if(nv[0]==\'g\')nv++;\n'
        '    if(!strcmp(nv,".bin"))return true;\n'
        '    if(nv[0]!=\'.\')return false;\n'
        '    if(nv[1]==\'b\'){\n'
        '        size_t elen=strlen(nv+2);if(elen<2 || elen>4)return false;\n'
        '        for(size_t i=2;nv[i];i++)if(!hex_digit(nv[i]))return false;\n'
        '        return true;\n'
        '    }\n'
        '    size_t elen=strlen(nv+1);if(elen<2 || elen>4)return false;\n'
        '    for(size_t i=1;nv[i];i++)if(!hex_digit(nv[i]))return false;\n'
        '    return true;',
        1,
    )
    bt_fw_c = bt_fw_c.replace(
        'char path[160];snprintf(path,sizeof(path),"%s/%s",SHENG_BT_FIRMWARE_ROOT,name+4);\n'
        '    vfs_context_t ctx=vfs_context_kernel();vnode_t vp=NULL;\n'
        '    int error=vnode_open(path,FREAD,0,0,&vp,ctx);',
        'char path[160];snprintf(path,sizeof(path),"%s/%s",SHENG_BT_FIRMWARE_ROOT,name+4);\n'
        '    vfs_context_t ctx=vfs_context_kernel();vnode_t vp=NULL;\n'
        '    int error=vnode_open(path,FREAD,0,0,&vp,ctx);\n'
        '    if(error){snprintf(path,sizeof(path),"/Users/yudi/.yudi-fw/qca/%s",name+4);error=vnode_open(path,FREAD,0,0,&vp,ctx);}',
        1,
    )
    bt_fw_c = bt_fw_c.replace('int sheng_bt_firmware_read(', 'int yudi_bt_firmware_read(', 1)
    bt_fw_c = bt_fw_c.replace('void sheng_bt_firmware_release(', 'void yudi_bt_firmware_release(', 1)
    (bt_out / 'BluetoothFirmware.c').write_text(bt_fw_c)

    qbt_linux_c = (qbt_dir / 'src/qbt_linux.c').read_text()
    require_fn('QCA_WCN7850' in qbt_linux_c, 'qbt_linux.c missing QCA_WCN7850')
    (bt_out / 'qbt_linux_yudi.c').write_text(qbt_linux_c.replace('QCA_WCN7850', 'QCA_WCN6855'))

    bt_probe_cpp = (kits / 'BluetoothProbe.cpp').read_text()
    for old_s, new_s in BT_PROBE_REPLS:
        require_fn(old_s in bt_probe_cpp, f'BluetoothProbe.cpp missing pattern: {old_s[:60]}')
        bt_probe_cpp = bt_probe_cpp.replace(old_s, new_s)
    require_fn('0x52010' not in bt_probe_cpp and '0x52018' not in bt_probe_cpp and '0x1e754' not in bt_probe_cpp,
               'BluetoothProbe.cpp still has unpatched SM8550 GCC offsets')
    (bt_out / 'BluetoothProbe.cpp').write_text(bt_probe_cpp)

    qbt_inc = (
        '-I', str(bt_out),
        '-I', str(qbt_dir / 'include'),
        '-I', str(qbt_dir / 'src'),
        '-I', str(qbt_dir / 'shim'),
        '-I', str(qbt_dir / 'out/linux'),
        '-I', str(kits),
        '-Wno-sign-compare', '-Wno-unused-parameter', '-Wno-unused-function',
    )
    bt_objs: list[Path] = []
    for stem, src_path, rec in (
        ('qbt_core', qbt_dir / 'src/qbt_core.c', 'bsd/DEVELOPMENT/kern_exec.o.json'),
        ('qbt_linux_yudi', bt_out / 'qbt_linux_yudi.c', 'bsd/DEVELOPMENT/kern_exec.o.json'),
        ('qbt_geni', qbt_dir / 'src/qbt_geni.c', 'bsd/DEVELOPMENT/kern_exec.o.json'),
        ('qbt_tty', qbt_dir / 'src/qbt_tty.c', 'bsd/DEVELOPMENT/kern_exec.o.json'),
        ('btqca', qbt_dir / 'out/linux/btqca.c', 'bsd/DEVELOPMENT/kern_exec.o.json'),
        ('Sm8475GeniUart', bt_out / 'Sm8475GeniUart.c', 'bsd/DEVELOPMENT/kern_exec.o.json'),
        ('Sm8475Gcc', bt_out / 'Sm8475Gcc.c', 'osfmk/DEVELOPMENT/startup.o.json'),
        ('BluetoothFirmware', bt_out / 'BluetoothFirmware.c', 'bsd/DEVELOPMENT/kern_exec.o.json'),
    ):
        dst_o = bt_out / f'{stem}.o'
        compile_c_fn(src_path, dst_o, rec, extra=qbt_inc)
        bt_objs.append(dst_o)
    compile_cpp_fn(bt_out / 'BluetoothProbe.cpp', bt_out / 'BluetoothProbe.o',
                   ('-I', str(bt_out), '-I', str(qbt_dir / 'include'), '-I', str(kits),
                    '-DXNU_TARGET_OS_OSX=1', '-mgeneral-regs-only', '-Wno-unused-function'))
    bt_objs.append(bt_out / 'BluetoothProbe.o')
    print(f'Bluetooth: compiled SM8475 WCN6855 QcaBluetooth ({len(bt_objs)} objs, QUP2 SE5 0x894000, INTID 619, SID 0x483)')
    return bt_objs
