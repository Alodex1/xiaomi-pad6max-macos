<p align="center">
  <a href="https://github.com/UniXNU/UniXNU"><img alt="Upstream UniXNU" src="https://img.shields.io/badge/upstream-UniXNU-111111?logo=github&logoColor=white"></a>
  <a href="#硬件支持进度"><img alt="Device" src="https://img.shields.io/badge/device-Xiaomi%20Pad%206%20Max%2014%20(yudi)-FF6900"></a>
  <a href="#硬件支持进度"><img alt="SoC" src="https://img.shields.io/badge/SoC-Snapdragon%208+%20Gen%201%20(SM8475)-3253DC"></a>
  <a href="#硬件支持进度"><img alt="OS" src="https://img.shields.io/badge/OS-macOS%2027.3%20(26C5035r)-0A84FF"></a>
  <a href="#赞赏支持"><img alt="Sponsor" src="https://img.shields.io/badge/sponsor-WeChat-07C160?logo=wechat&logoColor=white"></a>
</p>

# xiaomi-pad6max-macos (`v0.0.7`)

**Xiaomi Pad 6 Max 14（`yudi` / Qualcomm SM8475 / Snapdragon 8+ Gen 1 / 12 GiB LPDDR5）裸机运行 macOS 27.3（`26C5035r`，XNU `12377.121.6`）的开源硬件移植工程。**

> **工程说明：** 本仓库仅托管纯开源板级驱动、SM8475 硬件补丁模块（`scripts/yudi_patches/`）、构建打包脚本、测试套件与架构文档。所有实机验证过的状态与开发中项目均严格区分，不托管任何 Apple 系统文件或厂商闭源固件。

<p align="center">
  <img src="docs/assets/yudi_stage450_desktop.jpg" alt="Xiaomi Pad 6 Max 14 running bare-metal macOS 27.3 (Stage-4.50)" width="780">
</p>

**最新实机里程碑（`v0.0.7` / `Stage-5.6`）：**
- **WCN6855 完整原生蓝牙实机点亮（`bluetooth=1`）**：SM8475 `hsuart0@0x894000`（QUP2 SE5, `INTID 619`, `SID 0x483`, 动态 EL1 SMMU `bank=22`）+ 3.2 Mbps HCI 通信，`system_profiler SPBluetoothDataType` 原生识别 **`State: On`、`Address: 7E:F6:BA:D9:5A:78`、`Firmware Version: v24193 c0`**，支持 HFP / AVRCP / A2DP / HID / LEA / GATT。
- **SM8475 SLPI 传感器协处理器 + 实时环境光 & 重力感应实机跑通（`slpi=1`）**：自研 `YudiSlpi.h` + `YudiSlpiFastrpc.h`（低 4G DXE 堆 + SMMU `bank=74`, 2,231 次 `apps_std` FastRPC `rv=0x0`）+ Linux `af_qrtr.c` 精确 `RESUME_TX` 流控修复，**`130 ms` 拉起 SLPI**，实机持续输出 **ams TCS3701 环境光（lux）** 与 **Bosch BMI3x0 三轴加速度计（`n=5,859+` 连续流式、横屏原生坐标系 `0°/90°/180°/270°`）**，通过 `ArmDTPlatform` IORegistry 联动 **`YudiStats v3.4`** 实现真实硬件自动旋转与自动亮度。
- **41 秒极速进桌面 + `NativeMetal V3`（`7b8620c`）+ 全局 120 Hz 零拷贝直出**：`system_profiler` 原生识别 `Snapdragon 8+ Gen 1`、`Adreno 730 (4 Cores, Metal: Supported)`；`dpu st=3 fr=120/1001016us per=8307us (120Hz)`；`PerfPowerServices` 后台 CPU 从 `97.2%` 降至 `0.1%`，`YudiStats v3.4` 空闲 CPU `0.0%–0.4%`。
- **Wi-Fi 吞吐暴涨 64×（`127.8 Mbps` RX / `104.0 Mbps` TX，0 DMA 失败）**：彻底根治 QCA6490 占位 MAC 错配导致 DHCP 失败的根因、新增 **802.11n/ac 64-MPDU `ADDBA`/`DELBA` 聚合**、**256 槽 O(1) DMA 热缓冲池**、46 帧 RX 合批，32K 锁定 DMA 池实测 `dma-alloc 50,485 failed 0`。
- **全子系统开机自动就绪 + SM8475 深度休眠（`ShengSleep`）**：开机全自动拉起 Hexagon ADSP（`140 ms`）、PMIC GLINK 电池、**8× `CS35L43` 扬声器 + 4× DMIC + CoreAudio** 与 `ShengSleep`（`GPIO 10` 合盖 + `INTID 513` 电源键，`sleep st=2 rc=0`）。
- **自托管 M1 Pro 增量 CI（`1m 50s – 3m 09s` 编完 XNU）+ 38 项自动化测试**：三道防变砖门禁与失败自动回滚流水线（`deploy_yudi_kernel.py`）。

---

## 硬件支持进度

已上机实测通过的功能与开发/适配中的功能严格分开标注。

| 子系统 | 状态 | 实测数据与技术说明 |
| --- | :---: | --- |
| **启动与内存（12 GiB SKU）** | 实机验证 | 10 GiB 高位单跨度窗口（自动挖空 `HYP Reserved`），`hw.memsize = 10,125,049,856`（**`9.43 GiB`** 可用内存），内存压缩 `0 B`；`yudi-auto=1` 自动拉起 ADSP / 音频 / 电池 |
| **GPU（Adreno 730v3 + Metal）** | 实机验证 | Turnip Metal 统一内存（`WorkingSet 2048 MB`）；实机 `2880×1800` 离屏 Metal 渲染 **`1568.2 FPS`（`0.64 ms/帧`）**，Compute FP32 **`235.0 GFLOPS`**，`GPU F0` 零故障 |
| **显示管线（DPU 8.0.5 + 双 DSI DSC 1.1）** | 实机验证 | `2880×1800` **真 120 Hz** 100% 零拷贝硬件直出（`direct fl`, `cp=0`）；`MM0` Display BCM 投票根治高频黑屏；`DSC_ENC_0` 实测校准 PPS 彻底消除恢复紫条纹；切换分辨率不再黑屏 |
| **8 扬声器 + 4 麦克风（ADSP + CS35L43）** | 实机验证 | Hexagon ADSP **`143 ms`** 就绪（UFS `modem:` 加载 26 段），8× `CS35L43` SmartPA + 4× DMIC + `ShengAudio.driver` CoreAudio 插件，Safari / B站 / 抖音播放流畅有声 |
| **电池与充电（PMIC GLINK）** | 实机验证 | 真实百分比、电压、电流、温度、循环次数与 USB-C 充电状态上报，系统菜单栏原生电量/充电图标正常 |
| **实体按键（电源锁屏 / 音量键）** | 实机验证 | `Stage-4.53` `ButtonProbe`（`buttons=1`）严格校验 `KPDPWR` 状态位彻底消除误触发，实机验证**短按电源键一键锁屏（含动态锁屏壁纸）+ 双 KTZ8866 安全关背光、再按秒亮唤醒**，音量+/音量- 正常零卡死 |
| **硬件背光（双 KTZ8866）** | 实机验证 | 原生 `AppleARMBacklight` / `corebrightnessd` / 系统亮度滑块；最低亮度防熄灭保护（`24/2047`）与合盖熄屏，双芯片 I2C 0 错误 |
| **Wi-Fi（QCA6490 / WCN6855）** | 实机验证 | `ath11k` 5 GHz 开机自动连接 + 64-MPDU `ADDBA` + 256 槽 O(1) DMA 池；实测 HTTP RX **`127.8 Mbps`（`15.24 MiB/s`）**、SSH TX **`104.0 Mbps`（`12.40 MiB/s`）**、`dma-alloc failed 0`、`stalls=0` |
| **平台休眠（`ShengSleep`）** | 实机验证 | SM8475 霍尔合盖 `GPIO 10`（`INTID 240`）+ 电源键 SPMI（`INTID 513`），安全跳过 `28..31` & `36..39` 保留引脚；实机 `sleep st=2 rc=0`，息屏唤醒后触控与 120 Hz 零拷贝 100% 正常 |
| **存储（UFS 3.1 + APFS）** | 实机验证 | Native UFS APFS 持久化；绕过缓存（`F_NOCACHE`）实测顺序读 **`615.7 MB/s`**、顺序写 **`471.8 MB/s`**、4K 随机读 **`10,965 IOPS`（`0.09 ms/IO`）** |
| **CPU / 内存（SM8475 + LPDDR5）** | 实机验证 | 8 核全在线（1×X2 + 3×A710 + 4×A510），多核加速比 `3.44×`；LPDDR5 实测读取 **`17.17 GB/s`**、写入 **`9.89 GB/s`**、拷贝 **`11.35 GB/s`（R+W `22.70 GB/s`）**；3 簇 EPSS 调频 + L3 + DDR Tier-2 + `MM0` Display BCM |
| **触摸屏（Novatek NT36532）** | 实机验证 | QUP0 SE4 SPI4 `28800×18000` 1:1 精准映射；`Stage-4.51` 已实现 **`panel recover` 后自动重下 TDDI 触控固件**（实机 `[YUDI-TOUCH] recover rc=0`, `st=4/4`） |
| **磁吸键盘 & 触控板（Nanosic 803）** | 实机验证 / 优化中 | 键盘 0 丢键、30 s 背光休眠、磁吸合盖休眠已实测；Apple 原生 `Magic Trackpad 2` 多指握手已过（`mt start` 交互调优中） |
| **视频硬解（VideoToolbox / Iris2）** | 实机验证 / 优化中 | SM8475 `vpu20_4v` + Pixel SMMU SID **`0x2187`** 实机 `StReady (ready=1)`；纯软解 4K H.264 实测 `26.7 FPS`，硬解管线全自动拉起与 4K 压测对比优化中 |
| **蓝牙（WCN6855）** | 实机验证 | SM8475 `hsuart0@0x894000`（QUP2 SE5, `INTID 619`, `SID 0x483`, 动态 EL1 SMMU `bank=22`）+ 3.2 Mbps HCI；`system_profiler` 原生识别 **`State: On`、`7E:F6:BA:D9:5A:78`、`v24193 c0`** |
| **SLPI 传感器（光感 ALS + 重力）** | 实机验证 | Hexagon SLPI（PAS 12, `130 ms` `READY`）+ FastRPC `apps_std`（2,231 次调用 `rv=0x0`）+ Linux 精确 `RESUME_TX`；实机连续输出 **ams TCS3701 环境光（lux）** 与 **BMI3x0 三轴加速度计**，联动 `YudiStats v3.4` 实现硬件自动旋转与自动亮度 |

---

## 仓库结构

- `package/`：板级内核驱动源码
  - `YudiTouchProbe.cpp`：SM8475 QUP0 SE4 SPI4 + Novatek NT36532 触控驱动
  - `YudiUsbCdc.cpp`：DWC3 轮询双口 USB2 CDC-ACM（Port 0 控制台/遥测 + Port 1 `sshd` 桥接）
  - `YudiPanelEsd.cpp` / `YudiDsiPacket.h` / `YudiPanelM80Init.h` / `YudiPanelM80Pps.h`：双 DSI 面板 ESD 监测、硬件校准 DSC 1.1 PPS 与无紫条纹自愈引擎
  - `YudiAudioProbe.cpp` / `YudiAudioReach.c` / `YudiCs35l43.c` / `YudiBattery.cpp` / `YudiBattmgr.c`：Hexagon ADSP、8× `CS35L43` 扬声器、4× DMIC 与 PMIC GLINK 电池驱动
  - `YudiTrackpadMT.h`：原生 Apple Magic Trackpad 2 多点触控报告协议实现
- `scripts/`：构建与安全守护脚本
  - `scripts/yudi_patches/`：按子系统拆分的 SM8475 / `yudi` 模块化补丁（`keyboard.py`、`backlight.py`、`usb_dwc3.py`、`cpufreq_thermal.py`、`adsp.py`、`buttons.py`、`video_venus.py`）
  - `build-yudi-legacy-display-27.py`、`build-yudi-adreno730-kits.py`、`build_yudi_boot_image.py`（内置 3 道防错守护）、`patch_yudi_adt.py`（无损 ADT 补丁工具）
- `patches/`：`yudi-a730-errata.patch`（Mesa Turnip Adreno 730v3 勘误补丁）
- `tools/`：宿主机调试、性能优化与原生轻量菜单栏系统监控（`YudiStats.m`、`yudi_port0.py`、`yudi_ssh.sh`、`yudi_vnc_bridge.py`、`yudi_perf_tune.sh` 等）
- `configs/` / `firmware/` / `probe/` / `tests/`：板级配置、UEFI 交接脚本、只读探针与 27 项自动化测试套件
- `docs/`：[原生体验路线图](docs/NATIVE_EXPERIENCE_GAP_AND_ROADMAP.md)、[重建与恢复手册](docs/REBUILD_AND_RESTORE.md)、[启动可靠性记录](docs/BOOT_RELIABILITY_LOG.md)、[系统架构说明](docs/ARCHITECTURE.md)

---

## 快速自检（Python 3.9+，零第三方依赖）

```sh
python3 -m unittest discover -s tests -t . -v
python3 yudi_cli.py preflight configs/board-macos-26C5035r.toml configs/yudi_macos_26C5035r_defconfig
python3 yudi_cli.py audit
```

---

## 合规与安全声明

- **Pure Source / Zero Proprietary Blobs**：本仓库严格排除 Apple macOS 系统文件（IPSW / DMG / `.aea` / trustcache / kernelcache）、小米/高通/联咏/Nanosic 闭源固件、编译生成的启动镜像（`*.img`）、本机根卷策略、`unique_chip_id`、SSH 私钥与任何个人路径/局域网凭据。
- **Bring Your Own Files**：所有构建脚本均要求用户自行提供合法获取的本地文件，并仅做 SHA-256 校验。
- **Security Intact（安全红线）**：绝不弱化或禁用 Code Signing / AMFI / SIP / APFS Seal（禁止 `cs_enforcement_disable`、`amfi_get_out_of_my_way`、`CONFIG_XNU_NATIVE_AES`）。详见 [NOTICE](NOTICE)。

---

## 致谢

本项目深度受益于以下开源项目与社区探索：

- [UniXNU](https://github.com/UniXNU/UniXNU) 及 [UniXNU-sheng](https://github.com/UniXNU/UniXNU-sheng) 核心团队
- [unixnu-huanmeng](https://github.com/zus12873/unixnu-huanmeng) 在 macOS 27.3 工程化、显示/触控与多子系统上的持续推进
- [onepluspad-2pro-macos](https://github.com/yzddmr6/onepluspad-2pro-macos) 在模块化架构与原生多点触控板上的开源实践
- [macOS-DroidVM](https://github.com/Droid-VM/macOS-DroidVM) 与 [CrossDarwin](https://github.com/CrossDarwin) 社区

---

## 赞赏支持

如果本项目对你的 ARM64 / Qualcomm 移植探索有所帮助，欢迎扫码请我喝杯咖啡。

<p align="left">
  <img src="docs/assets/wechat_sponsor.jpg" alt="微信赞赏码" width="260">
</p>

## 许可证

本仓原创脚本、工具、配置与文档采用 [MIT 许可证](LICENSE)；内核驱动与 UEFI 衍生代码采用 `BSD-2-Clause-Patent`，完整第三方归属见 [NOTICE](NOTICE)。
