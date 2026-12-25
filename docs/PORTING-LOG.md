# Lenovo Xiaoxin Pad Pro GT 13（TB378FC / `zhiyu`）原生 macOS 27.3 移植记录

本文档完整记录在 **联想小新 Pad Pro GT 13（Lenovo TB378FC，代号 `zhiyu`，Qualcomm SM8750P，12 GiB RAM，3504×2190 CSOT NT36526E 双 DSI 10bpc DSC 1.2 屏）** 上从零实现 **零 UEFI 原生运行 macOS 27.3（`26C62`）** 的架构决策、各子系统适配细节、踩坑根因、实机验证数据与后续路线。

---

## 1. 硬件规格与核心架构决策

### 1.1 目标硬件概览
- **SoC**：Qualcomm Snapdragon 8 Elite（`SM8750P` / `soc_id = 639`，6P + 2P 8 核，Adreno 830v1 `0x44050001`）
- **内存与存储**：12 GiB LPDDR5X，256 GiB UFS 4.0（LUN0 GPT 前 17 个分区 `proinfo..dataext_b` 为联想保护区，`userdata` 起始 LBA `6365608`）
- **屏幕**：13 寸 CSOT NT36526E，3504×2190，双 DSI 同步，DSC 1.2（10 bpc / 8 bpp，slice `876×30`，`first_line_bpg_offset=13`，`rc_range_0_max_qp=8`），支持 `60 / 90 / 120 / 144 Hz`
- **背光**：双路 AW99706（`i2c@888000` GPIO 8/9 + `i2c@880000` GPIO 0/1）
- **触控与手写笔**：Novatek NT36526E-THP SPI（GPIO 48..51，IRQ 162），10 指电容触控 + 联想 AP501U 120 Hz 主动笔（4096 级压感 + 倾角 + 笔电量）
- **音频**：ADSP AudioReach 4-slot TDM0 + 四路 AW88480 功放（GPIO 52/53 I2C）
- **无线**：Qualcomm WCN7860（Wi-Fi 7 + Bluetooth 5.4）
- **传感器与电源**：ADSP SSC（`stk_stk6b9x` ALS + `lsm6dsv` IMU，安装矩阵 `[[0,1,0],[-1,0,0],[0,0,1]]`）、ADSP `qcom_battmgr` + UCSI、PM8550/PM8550B VADC 温控（`xo=0x14d`, `skin=0x144`, `usb=0x747`, `batt-conn=0x744`）

### 1.2 极简零 UEFI 架构（对齐 `linux-zhiyu`）
参考 `onepluspad-2pro-macos` 与本地 `linux-zhiyu` 移植经验，确立了极简架构：
1. **零 UEFI / 零 EDK2 / 零 `macos-esp` 分区**：
   - 编写约 20 KiB 纯 C + AArch64 汇编裸机垫片 [shim/](file:///nosnap/zhiyu-xnu-projects/shim/)，封装标准 ARM64 Linux `Image` 头，直接打包成 **Android boot v2 镜像**（`out/zhiyu-v2.img`），把 `ZHYB` bundle（`zhiyu-kc.bin` + `zhiyu.adt` + `zhiyu-fw.addon` + `project.img` + `trustcache`）直接塞入 boot v2 RamDisk。
   - 高通 ABL 启动后（EL1、MMU 关闭、`x0` 传入实时 FDT），`shim` 解析 FDT 内存表与帧缓冲地址、重定位并加载 Mach-O `kernelcache`、修补 Apple Device Tree（ADT）、填充 `DARWIN_BOOT_ARGS`，清缓存关 MMU 直跳 XNU。
2. **零刷机安全开发**：
   - 全程使用 `fastboot -s HA2GGR29 boot out/zhiyu-v2.img` 零刷机内存拉起，不刷写 `boot_a/b`、`vendor_boot`、`init_boot` 或任何联想保护分区。
3. **存储分区**：
   - 仅从 `userdata` 尾部划出独立 APFS 分区 `macos`（`entry=19, LBA 35174400..61390842`，约 100 GiB），由 `NativeUfs` + `NativeRamBlock`（`data-persist=2`）直通持久化挂载。
4. **驱动分层命名**：
   - 板级独占驱动统一命名 `Zhiyu*`（`ZhiyuDisplay`、`ZhiyuDpu`、`ZhiyuBacklight`、`ZhiyuTouch`、`ZhiyuButtons`、`ZhiyuAdsp`、`ZhiyuAudio`、`ZhiyuAudioOutput`、`ZhiyuPower`）；
   - SoC 通用驱动保留 `Sm8750*` / `Native*`（`Sm8750Gpu`、`Sm8750Wifi`、`Sm8750Bluetooth`、`Sm8750Sensors`、`Sm8750Thermal`、`NativeUfs`、`Sm8750Dwc3` 等），全部在 Linux 宿主机上用 Clang + macOS SDK 头文件秒级交叉编译，由 [tools/build-zhiyu.py](file:///nosnap/zhiyu-xnu-projects/tools/build-zhiyu.py) 统一构建与链接（单次完整重编仅 ~20–25 秒）。

---

## 2. 移植里程碑与子系统适配记录

### 2.1 引导链路与离线 RootFS（Phase M1 → M2）
- **裸机 Shim（[shim/](file:///nosnap/zhiyu-xnu-projects/shim/)）**：
  - 最初通过 `boot.img` 头部与 RamDisk 定位 `ZHYB` 魔数，解决了早起 `no valid zhyb` 问题（通过 boot v2 RamDisk 传入完整 `ZHYB` 镜像并在 `shim/bundle.c` 中扫描/校验）。
  - 实现早期 GOP 帧缓冲状态条与日志输出（蓝→绿→跳入 XNU，出错红条并延迟重启至 fastboot）。
- **离线 APFS RootFS 构建（[tools/build-rootfs.py](file:///nosnap/zhiyu-xnu-projects/tools/build-rootfs.py)）**：
  - 基于 macOS 27.3（`26C62`）IPSW 离线组装 APFS `System` + `Data` + `Preboot` 容器，预置默认用户 `zhiyu/zhiyu`、自动登录、3504×2190 200% HiDPI 配置（逻辑 `1752×1095`）、键盘助手绕过表与全量 Mach-O TrustCache。
  - 从 `NativeUfs` + `NativeRamBlock` 持久化挂载 UFS `macos` 分区进入原生 macOS 桌面，USB-C `Sm8750Dwc3` 提供串口控制台（`ttyACM0`）、用户态 Shell（`ttyACM1`）、虚拟 HID（`ttyACM2`）与 CDC-NCM 网卡。

### 2.2 显示、背光与高刷（`ZhiyuDisplay` / `ZhiyuDpu` / `ZhiyuBacklight`）
- **面板与 DPU 零拷贝翻页**：
  - 按 `panel-novatek-nt36526.c` 与 `stock-runtime-fdt.dts` 在 [boards/zhiyu/board.toml](file:///nosnap/zhiyu-xnu-projects/boards/zhiyu/board.toml) 登记双 DSI 同步时序与 DSC 1.2 参数。
  - `ZhiyuDpu` 启用 `sm8750-dpu=2 sm8750-dpu-flip=4 sm8750-dpu-pcc=1`，零拷贝硬件翻页 + VSYNC 中断 + 夜览/PCC 校色。
  - 支持 **`60 / 90 / 120 / 144 Hz`** 动态切频（`machdep.zhiyu_dpu_refresh`），双 DSI 锁步切换（`lockstep=1, underrun=0`）。
- **双 AW99706 背光（`ZhiyuBacklight`）**：
  - 同步控制两颗 AW99706 芯片（I2C 通道与 GPIO 8/9、0/1），修复初版亮度调节失效问题，接入系统亮度条与 HDR/显示亮度回调（`41..4095`，约 `2..600 nits`）。

### 2.3 GPU 与硬件加速（`Sm8750Gpu` + Adreno 830v1）
- **固件与设备识别**：
  - 打包联想原厂签名的 `gen80000_zap.mbn`、`gen80000_gmu.bin`、`gen80000_sqe.fw`、`gen80000_aqe.fw` 进内存 `zhiyu-fw.addon`（共 14 个固件，原始 10.32 MiB → zlib 4.61 MiB）。
  - 适配 Adreno 830v1 芯片 ID（`0x44050001`）与联想 ZAP 摘要，成功拉起 GMU/HFI/DCVS（上限 1100 MHz）与 Metal 硬件加速（`NativeAdrenoMetal`）。
- **空闲 Slumber 与 DDR 最低带宽对齐**：
  - `Sm8750Gpu` 默认 `sm8750-gpu-idle-ms` 从 `4000 ms` 源码修补为 **`500 ms`**（同时规避 XNU `BOOT_LINE_LENGTH = 1024` 字节上限），实测 GPU 空闲睡眠占比从 `7.5%` 提升至 **`79.4% – 96.1%`**。
  - 参照 Linux `dpu_12_0_sm8750.h` 与 `stock-runtime-fdt.dts` `qcom,bus-table-ddr`，将空闲 DDR 投票从一加原厂 Level 8（`12,449 MB/s`）逐步压降至 **Level 3（`5,285 MB/s`，降幅 58%）**；实测 3504×2190 全挡位 `60 / 90 / 120 / 144 Hz` 切换均 **零欠载（`underrun=0`）**。

### 2.4 UFS 存储空闲节能对齐（`NativeUfs`）
- 改为从源码编译 `NativeUfs`（开启持久化宏 `NATIVE_UFS_DATA_WRITES=1` 并声明 `org.erhai.driver.ARMPlatformStandIn` 依赖）：
  - Auto-Hibern8 空闲超时从 Linux 默认 `150 ms`（`0xc96`）对齐 Android `ufs-qcom` 的 **`10 ms`（`0xc0a`）**。
  - 补齐 Linux `ufs-qcom.c` 硬件时钟自动门控：`UFS_AH8_CFG (0xFC) |= UFS_HW_CLK_CTRL_EN (0x3C)`（实测 `00001800 -> 0000183c`），UFS 空闲 DDR 投票为 `0`（对齐 Linux `ufs_qcom_bw_table[MODE_MIN]`）。

### 2.5 无线与音频（`Sm8750Wifi` / `Sm8750Bluetooth` / `ZhiyuAdsp` / `ZhiyuAudio`）
- **Wi-Fi 7（WCN7860）**：打包联想 `amss20.bin` / `bdwlan.elf` / `regdb.bin` 等固件，设置国家码 `CN` 并排查连接失败问题后，实机成功连接 5 GHz Wi-Fi（`192.168.31.98` + 公网 IPv6）并支持 SSH。
- **Bluetooth 5.4**：加载 `BTFW.BRAHMA` 固件，正常启用。
- **ADSP & 四扬声器音频**：
  - `ZhiyuAdsp` 适配联想 `adspslpi` 预留内存大小（`0x3a80000`，区别于一加 `0x5080000`），通过 `NativeUfs` 只读加载 `modem_a` 中的 ADSP/SoCCP 固件，拉起 `IPCRTR`、`adsp_apps`、`fastrpcglink-apps-dsp`、`PMIC_RTR_ADSP_APPS` 四条 GLINK 通道。
  - `ZhiyuAudio` + `ZhiyuAudioOutput` 加载提取的四路 AW88480 `aw882xx_acf.bin` 配置，通过 AudioReach 4-slot TDM0 出声；已打通 WCD9395 双声道内置麦克风录音（`CaptureTransportReady = Yes`、`PlaybackTransportReady = Yes`、`system_profiler SPAudioDataType` 显示 `Mic` 与 `Speaker` 均为 Built-in Lenovo 2ch 48000 Hz；注：串口直接测录受 macOS TCC 限制返回全 0，系统设置实测收音与底噪正常，且因未开启 `sm8750-llcc-island=1`，PRM 岛资源保持占位 `HeldForIsland`）。

### 2.6 触控、主动手写笔与按键（`ZhiyuTouch` / `ZhiyuButtons`）
- **10 指触控与主动手写笔（NT36526E + AP501U）**：
  - 适配联想 NT36526E SRAM 分区表与 `0x6d`（109 字节）SPI 报点帧长、联想 11 条初始化/恢复主机命令（`ZhiyuRestoreCmdMask = 0x6ff`）。
  - 实现联想 `rep[65..77]` 大端 16 位主动笔解码（无一加 14 字节笔校验和，`type 1=pen, 2=eraser, 0xf0=MAC, 0xf1=identity`，`rep[77]` 为笔电量），分辨率 `35040×21900`、12-bit 4095 级压感。
  - 修复悬停（hover）疯狂触发 CPU/GPU boost 导致发热的问题：仅在笔尖/橡皮擦接触（`kTip | kEraser`）时触发 `input_boost`，且限频至 `50 ms`。
  - 真机实测连续书写 `27,640` 帧 / `85` 笔，120 Hz 流畅跟手，`penbad=0`、`badcsum=0`、笔电量 `100%`。
- **实体按键（`ZhiyuButtons`）**：适配联想音量加/减与一加互换的硬件接线（PON RESIN = VolDown，PM8550 GPIO6 = VolUp）。

### 2.7 电池快充、传感器与温控（`ZhiyuPower` / `Sm8750Sensors` / `Sm8750Thermal`）
- **ADSP 电池与 46W PD/电荷泵快充（`ZhiyuPower`）**：
  - 改为标准 SM8750 `qcom_battmgr` 只读观测模式（屏蔽所有 OnePlus 私有写入属性与 `ChargeModel` 写操作，由联想 ADSP 自主管理充电）。
  - 彻底修复 USB 热插拔后充电状态卡死的根因（见第 3 节）。
  - 真机实测：
    - **快充**：PD 协商 **`46 W`**（`9.18–9.26 V / 5.0 A`，`ChargeType = 3` 电荷泵直充），净入电池 **`29.75 – 31.42 W`**（`4.091 V × 7.680 A`），加上亮屏前台负载总输入约 **38–40 W**，与 Linux 一致；`pmset -g batt` 正确显示 `AC Power / charging`。
    - **离电**：3.5K 120 Hz 亮屏 + Wi-Fi 7 + 蓝牙 + 120 Hz 手写笔扫描待机功耗 **`3.83 – 3.93 W`**（11,803 mAh 电池满电估算 ~12 小时）。
- **传感器（`Sm8750Sensors`）**：
  - 打包 148 个联想 SSC 传感器配置为 `sm8750-sensors.pack`，配置 `mount_matrix = [[0, 1, 0], [-1, 0, 0], [0, 0, 1]]`，实机 `sm8750-sensors-edge = "top"`，ALS 与加速度计/陀螺仪 0 丢包工作；启用 `sm8750-sensors-accel-batch=200`（实测 75 次中断上报 430 采样，约 5.7× 批处理降中断）。
- **联想温控策略与调度啸叫/发热修复（`Sm8750Thermal`）**：
  - 从源码编译 `Sm8750Thermal`（通过 `ThermalXnuPriv.h` 对齐 XNU 27.3 内部调度/拓扑 ABI），接入全部 4 路联想 VADC 热敏通道（`xo=0x14d`, `skin=0x144`, `usb=0x747`, `batt-conn=0x744`）。
  - 收紧温度墙：`xo` 78/80/90 °C、`cpuPassive` 92/6 °C、`gpuPassive` 88/6 °C，新增机身表面 `skin` 主动降频温区（52/4 °C & 56/4 °C），`Governor.h` input boost 下调至能效甜点频率（`1.99 / 1.96 GHz`）。
  - **调度电感啸叫与空载跳频根因修复（对齐 `linux-zhiyu` 提交 `d26fb96`）**：
    - 定位到空载仍温热且有啸叫的根因：`SchedulerCallbacks.inc` 将 `KERNEL`/`REALTIME`/`NONUI` 线程纳入 `interactiveFloorEligible()`，且 `Governor.h` 的合成保底频率 `kInteractiveFloorKhz = 1689600` 在周期性 `WindowServer` 帧上触发 `OPP0 <-> 1.69/1.79 GHz` 高频方波（即使仅限 UI 线程后仍出现 `cpu0` +1,274 次/15 s、`cpu1` +2,192 次/15 s 跳变）。
    - 在 [tools/build-zhiyu.py](file:///nosnap/zhiyu-xnu-projects/tools/build-zhiyu.py) 修补 `Sm8750Thermal`：`interactiveFloorEligible()` 仅限 `UI`/`ABOVEUI`/`USER_INITIATED`；`kInteractiveFloorKhz = 0`（保留真实 HID 触摸/按键 `inputBoostFloorKhz` 与 PELT/`rqUtil`/`UTIL_EST` `1000 us` 升频）；`kMinUpRateLimitUs` 由 `500` 提至 `1000`；新线程初始 `util`/`fiUtil` 由 `kUtilOne / 2` 降至 `kUtilOne / 8`。主机 `governor-model.cpp` 全项通过（空闲 100% 最低档、突发 0 us 达 OPP15）。
    - **实机对比（15 s 稳态采样，均含充电负载）**：
      - 修复前基线：`cpu0` **+3,127 次/15 s**（~208/s，OPP7 占 53%）、`cpu1` **+482 次/15 s**（~32/s），`cl5` 仅 0.0%–0.4%，`skin` 47–52 °C。
      - Stage A（`zhiyu-v2.img`）：`cpu0` **+160 次/15 s**（**−94.9%**，OPP0 `384 MHz` 占 96.7%，OPP7 0%）、`cpu1` **+2 次/15 s**（**−99.6%**，OPP3 0%），Prime 核 `cl5` 深睡 **16.6%–17.7%**，`CPU 42.6–43.8 °C / GPU 42.3 °C / skin 39.9 °C`、`SystemLoad 3199 mW`。
      - 独立 `boot_a`（`zhiyu-boot-v4.img`）：`cpu0` **+281 次/15 s**（OPP0 占 92.7%，OPP7 0%）、`cpu1` **+6 次/15 s**（OPP0 `1017.6 MHz` 占 **100.0%**），Prime 核 `cl5` 深睡 **13.4%–19.2%**，`CPU 44.2–44.6 °C / GPU 43.8 °C / skin 41.6 °C`、`SystemLoad 3232 mW`。
  - 实机峰值温度由初版 `CPU 106.5 / GPU 100.7 / skin 65 °C` 压降至 `CPU 84.9 / GPU 73 / skin 50.4 °C`，稳态桌面大幅降温。

### 2.8 单分区 `boot_a` 离电脑独立冷启动与通用硬件派生 Apple ID（`shim/`）
- **单分区 Boot v4 + LZ4 压缩**：
  - `shim/` 新增 freestanding LZ4 帧/块解压器（[lz4.h](file:///nosnap/zhiyu-xnu-projects/shim/lz4.h)、[lz4.c](file:///nosnap/zhiyu-xnu-projects/shim/lz4.c)），`out/zhiyu-kc.bin` 由 `108.89 MiB` 压至 `22.06 MiB`；整个 `shim`（`35K`、零 `.got`）+ `ZHYB` 载荷仅 `~70.6 MiB`，可直接塞入单个 **96 MiB `boot_a`** 分区（AVB 签名 `out/zhiyu-boot-v4.img`），无需改动 `vendor_boot_a`、`init_boot_a`、`vbmeta_a` 或 B 槽 Android。
  - `shim` 仅在 `fatal()` 红屏报错时写 `sm8750_set_restart_reason(2U)` 保底回 Fastboot；独立启动（无 `erhai-reset-to=bootloader`）在跳入 XNU 前清零重启原因 `0U`。
  - 实机冷启 `Sm8750Dwc3` 自动完成 USB 冷启动（拉起 `ldob5` 3.1V、`mock_utmi` 时钟、eUSB2 repeater 与 M31 PHY，`soft failures 0`），58 秒直达 macOS 桌面与 `/dev/ttyACM1`。
- **禁用 USB 网卡 + 混合硬件身份（`persist` 原厂 MAC + SMEM 熔丝 Apple ID）**：
  - 从 `boards/zhiyu/board.toml` 移除 `sm8750-usb-net=1`，内置 Wi-Fi（`Sm8750Wifi80211Uc`）稳定接管 **`en0`**（`IOBuiltin = Yes`，无 `en1`）。
  - `shim/` 新增 [hw_identity.h](file:///nosnap/zhiyu-xnu-projects/shim/hw_identity.h)、[hw_identity.c](file:///nosnap/zhiyu-xnu-projects/shim/hw_identity.c)：在 `start.S` **开启 MMU 之前**（严格 Device-nGnRnE，杜绝 XPU 投机预取风险）安全读取 SMEM（`0x81D00000`）全局分区 item `137`（`socinfo`，仅访问 `[0x1000, 0x9E000)` 与 `[0x1FF000, 0x200000)`），取高通出厂熔丝字段 `id` / `raw_id` / `foundry_id` / `serial_num` 经 freestanding SHA-256 确定性派生 `ECID`、10 位序列号、17 位 `MLB` 以及回退用 Wi-Fi `MAC/ROM`，并写入 ADT 根节点、`/chosen` 与 V3 NVRAM（`NVV3` + `4D1EDE05-38C7-4A6A-9CC6-4BCCA8B38C14:MLB/ROM`）。
  - 新增纯 C++17 只读 ext4 解析器 [PersistMac.h](file:///nosnap/zhiyu-xnu-projects/drivers/ufs/PersistMac.h)（主机 ASan/UBSan 6/6 测试 [test_persist_mac.cpp](file:///nosnap/zhiyu-xnu-projects/drivers/ufs/test_persist_mac.cpp) 全过）并接入 `NativeUfs::startRoot()`：按 `linux-zhiyu` `initramfs-src/fs/init` 逻辑只读扫描 LUN0 `persist` 分区（`LBA 81800..89991`）的 `/bd_addr.bin` 与 `/peach_v2/wlan_mac.bin`（支持 `/wlan_mac.bin` 及 `bt+1` 进位回退），同步覆盖 `/chosen/mac-address-wifi0`、`/options`（`IODTNVRAM`）`4D1EDE05-38C7-4A6A-9CC6-4BCCA8B38C14:ROM` 与 `/arm-io/sm8750-bt` `bt-address`（可通过 `zhiyu-persist-mac=0` 关闭，异常时自动回退至 SMEM 熔丝派生 MAC）。
  - 实机在 `v2-ram`（零刷机）与独立 `boot_a`（Boot v4）两次启动下逐位一致：
    - **原厂 `persist` MAC**（与 Android/Linux 共享，适配路由器/校园网 MAC 认证）：Wi-Fi `68:92:68:53:4d:cf`（`en0` = `mac-address-wifi0` = NVRAM `ROM`，`src=file`、`IOBuiltin=Yes`）、蓝牙 `68:92:68:53:4D:CE`（`State: On`）。
    - **SMEM 熔丝派生 Apple ID**（免备份、重装/格式化自动恢复）：`ECID = C563D964E285874E`、`IOPlatformSerialNumber = KMEB3K4E3K`、`IOPlatformUUID = 926D1FE8-B6B4-5F56-9972-C18362EFFFED`、NVRAM `MLB = 0FJWNYFXJJ50RBWCX`（`FairPlayIOKit` 已激活）。

- **动态 DRV-2 主机 DDR 投票 + 温控/调度与 Geekbench 7 性能优化（已刷入 `boot_a`）**：
  - **动态主机 DDR 仲裁器**（[Sm8750DdrArbiter.h](file:///nosnap/zhiyu-xnu-projects/drivers/gpu/Sm8750DdrArbiter.h)，主机 ASan/UBSan [test_ddr_arbiter.cpp](file:///nosnap/zhiyu-xnu-projects/drivers/gpu/tests/test_ddr_arbiter.cpp)）：按 `Display` / `Gpu` / `Ufs` / `Cpu` 四路无锁聚合，空载保持双 DSI 扫描下限 `Lv3 (5,285 MB/s)`，按需动态升至 `Lv11 (18,598 MB/s)` 并提供 `machdep.sm8750_host_ddr` sysctl。
  - **UFS 动态 DDR 投票**（[UfsDdrVote.h](file:///nosnap/zhiyu-xnu-projects/drivers/ufs/UfsDdrVote.h)，[test_ufs_ddr_vote.cpp](file:///nosnap/zhiyu-xnu-projects/drivers/ufs/tests/test_ufs_ddr_vote.cpp)）：在 `NativeUfs` 读写窗口自动请求 `Lv11`（可由 `zhiyu-ufs-ddr-level` 覆盖），空闲 150 ms 后释放回 `Lv3`。
  - **硬件 CPU BWMON v4 带宽监控 + 需求预升频**（[Sm8750CpuBwmon.h](file:///nosnap/zhiyu-xnu-projects/drivers/thermal/Sm8750CpuBwmon.h)，[test_cpu_bwmon.cpp](file:///nosnap/zhiyu-xnu-projects/drivers/thermal/tests/test_cpu_bwmon.cpp)）：在 macOS EL1 直接轮询双簇 BWMON v4（`0x240b3400` / `0x240b7400`，4 ms 窗口、20 ms 轮询、关中断纯轮询模式、`readyMask=0x3`），结合双簇 OPP 预升频与 100 ms 迟滞动态投票。
  - **温控与调度调优**（`tools/build-zhiyu.py`）：`cpuPassive=112/7°C`、`gpuPassive=105/5°C`、`xo=85/88/98°C`、`skin=65/70/75°C (lowerState=2)`；恢复上游 `Governor.h` `kUtilOne / 2` 与 `kMinUpRateLimitUs = 500 us`（保留 `kInteractiveFloorKhz = 0` 维持空载低温无啸叫）；恢复 `sm8750-gpu-idle-ms=4000`。
  - **实测前后对比（冷启 `boot_a` `zhiyu-boot-v4.img`，`fails=0`，DPU 零欠载）**：

    | 指标 | 优化前（静态 `ddr=3` / 旧阈值与调度） | 优化后（动态 `Lv3→Lv11` / 调优阈值与调度） |
    |---|---|---|
    | 空载主机 DDR / 温度 | `Lv3 (5,285 MB/s)` | `Lv3 (5,285 MB/s)`（`cpu=0 ufs=0 gpu=0`；`c0/c1 ~38–43°C`、`skin ~37–40°C`） |
    | UFS 1 GiB 顺序读写（`qd=8`） | 受限于 `ddr=3` | **`3.98 GB/s R` / `3.47 GB/s W`**（`repeat`）、**`3.95 / 3.44 GB/s`**（`random`），2 s 回落 `Lv3` |
    | UFS 4K 随机读（`qd=32`） | 受限于 `ddr=3` | **`130,068 IOPS`（`508.1 MiB/s`）** |
    | STREAM（`64 MB × 100 × 8T`） | 受限于 `ddr=3`（~16/18.7 GB/s） | BWMON v4 峰值 `44.2 (c0) + 42.9 (c1) GB/s` → `Lv11`；`copy_best=129.9`、`scale_best=131.1`、`triad_best=88.7 GB/s`（均值 `42.9 GB/s`），2 s 回落 `Lv3` |
    | `erhai-bench cpu 15 8` | 1T `467.3` / 8T `2537.3`（92°C 压至 1.55 GHz） | 1T **`471.4`** / 8T **`2876.0`（+13.3%）**（零内核压频） |
    | Geekbench 7 CPU（`gui/501 PRI 31`） | `2100 / 4300` | **`2476 / 8063`**（**+17.9% SC / +87.5% MC**；零内核压频，与原厂 `~8800` 的差值来自片上 CPUCP LMh 102–107°C 硬件热墙） |
    | Geekbench 7 GPU Metal（`gui/501 PRI 31`） | `12,167`（原配置 11/11 全过基线；带轮询偶发单子项校验失败时误降为 `5,592–6,050`） | **`13,877`**（息屏 `disp=No`，冷机 11/11 全过、0 watchdog） / **`14,485`**（亮屏 `disp=Yes` 暂停动态壁纸，11/11 全过、0 watchdog，**+14.1%～+19.1%**）；若开着默认 Aerial 动态视频壁纸（`VTDecoderXPCService` 软解占 `320% CPU`），热机降频至 `342 MHz` 时得分 `9,593–10,595` |

- **`xnu-zhiyu@c62d4ea` 精简 + 上游 `v0.16.0`（`99d7077`）TurnipMetal / 开源 `Sm8750Gpu` / UBWC 5.0 / 统一 `Sm8750Bandwidth` 零刷机验证（`out/zhiyu-v2.img`，暂未刷入 `boot_a`）**：
  - **内核精简与升级（`PickaxeHit/xnu-zhiyu@c62d4ea`，GitHub Actions Run `51802852384` `ubuntu-latest` 交叉编译，17m19s，SHA-256 `5c7bc0067a923c5ef523eb761fc1c921f2f8137b1333a7b1b15efd60004a72bd`，17/17 段校验通过）**：
    - 备份旧分支 `backup-pre-prune-c8d6a16`，剔除 6 个无用调试提交（`6cc53fb`、`87b0578`、`0ce9492`、`a7e0087`、`6c099a1`、`b6ff6ef`）与 `erhai` GPIO98 面板复位采样（`b7c65df`）；
    - 合入上游 `v0.16.0` 全部 10 个内核补丁（含共享内核符号 `_sm8750_spmi_words` @ `fffffff00c96d528`、LLCC CPU/GPU slice 管理、VM/pmap/cpuidle 优化），新增 `c62d4ea` 在 `sm8750-cpuidle=2` 下于 `EARLY_BOOT` 无条件激活全部 5 个 LLCC slice。
    - 实机启动日志全部 0 us 激活、0 SError：`ISLAND1`（SCID 12 保留）、`CPUSS`（SCID 1，5120 KiB）、`GPU`（SCID 9，5632 KiB）、`GPUHTW`（SCID 11，512 KiB）、`MMUHWT`（SCID 18，768 KiB）、`WRCACHE`（SCID 31，512 KiB）。
  - **图形与显示栈迁移（[tools/build-zhiyu.py](file:///nosnap/zhiyu-xnu-projects/tools/build-zhiyu.py)、[tools/build-rootfs.py](file:///nosnap/zhiyu-xnu-projects/tools/build-rootfs.py)、[boards/zhiyu/board.toml](file:///nosnap/zhiyu-xnu-projects/boards/zhiyu/board.toml)）**：
    - `project.img` 切换为 `TurnipMetal.bundle`（`TurnipMetal` + `libAdrenoCompiler.dylib`，`scratch-project.img` 由 `43.3 MiB` 精简至 `14.24 MiB`，`final.trustcache = 451,868 B`）；
    - 开源 `Sm8750Gpu`（51 对象，双硬件环、LLCC SCID 9、`Sm8750BandwidthVotes`，补齐 `KERNEL_PRIVATE` `copyObjectForPortNameInTask`/`copyPortNameForObjectInTask` 声明；移除 `v0.14.x` 旧 4 条 GPU boot-args 与自定义 `Sm8750DdrArbiter`）；`ZHIYU_MODULES` 将 `Sm8750Gpu` 移至 `NativeUfs` 之前；
    - `ZhiyuDisplay` 与 `ZhiyuDpu` 切至 `v0.16.0`（支持 `GpuFrame.h`、`SurfacePixels.h`、`DpuUbwc.h` 真 **UBWC 5.0** 与 `scanoutBandwidth`）；
    - `NativeUfs`（移除废弃 `gUfsDdrVoter`/`native_ufs_set_ddr_voter`）与 `Sm8750Thermal` 统一接入 `sm8750_bandwidth()`（`STORAGE`/`CPU0`/`CPU1`）；`out/zhiyu-kc.bin` `108.89 MiB`（97 kexts，全部 vtable 0 问题槽位），`out/zhiyu-v2.img` `42.47 MiB`（命令行 `900 B`），`out/zhiyu-boot-v4.img` `96.00 MiB`。
  - **实机零刷机验证（`fastboot boot out/zhiyu-v2.img`，7.0 s 枚举 ACM0/1/2）**：
    - `AGXAccelerator` 发布 `TurnipMetal` / `TurnipMetalDevice` / `AppleMetalOpenGLRenderer`；`WindowServer`（PID `189`）已加载 `TurnipMetal.bundle`，空闲 CPU 仅 **`0.1%`**、零崩溃报告；
    - `ZhiyuDpu` / `NativeGopDisplay`：`120 Hz`（`119896 mHz`），**`1020/1020` 帧 UBWC 5.0 零拷贝压缩翻转**，`frames-copied=0`，`frames-dpu-scaled=1010`，`underruns=0`，`late-latches=0`；
    - `machdep.sm8750_bandwidth`：`failed 0`（动态 `display 4924 MB/s`、`storage` 峰值 `18597` 后已回落 `0`、`cpu0`/`cpu1` 生效）；`kern.sm8750_video_vt: 2`；Wi-Fi `en0` MAC `68:92:68:53:4d:cf`（`192.168.31.128`）、蓝牙、触控、背光、电池充电（`72%`）、BWMON 均正常；
    - **Geekbench 7.1.2（均在同一 `gui/501` `ProcessType=Interactive` `PRI 31` 口径下复测，无并发轮询）**：
      - CPU（`zhiyu` `PID 1640 PRI 31`，起测 `cpu0 40.3°C / skin 34.6°C`，结束 `cpu0 60.3°C / cpu1 57.3°C / skin 49.0°C`，`thermal-state=0`）：**SC `2506` / MC `8328`**（相比 `boot_a` `2476 / 8063` 提升 **+1.2% SC / +3.3% MC**，创当前最高纪录；此前 `ttyACM1` root shell `PRI 20` 仅测得 `1597 / 5919`）；
      - Metal GPU（`--gpu Metal`，亮屏 `sm8750-display-power = Yes`，起测 `cpu0 54.6°C / gpu 49.9°C / skin 46.8°C`，结束 `cpu0 52.3°C / gpu 50.3°C / skin 47.2°C`）：**`12,348`**（11/11 子项全过；`lost 0 recoveries 0 watchdog 0 faults 0`，`31501` 次提交 < 50 µs、`636` < 200 µs、`1595` < 1000 µs、`2` < 5000 µs、`0` 更慢；`bandwidth raised 4319 / lowered 4788 / failed 0`；`ZhiyuDpu` 累计 `3671/3671` UBWC 压缩翻页、`underruns=0`、`late-latches=0`）。注：较 `boot_a` `NativeAdrenoMetal`（`13,877` 息屏 / `14,485` 亮屏）低约 11%–15%，GPU 大部分活跃时间在 `1100 MHz`（`316.8 s` vs `734 MHz` `26.3 s`），属 `TurnipMetal` 翻译后端差异。

- **真 `s2idle` 深度休眠 + `ZhiyuDpu` depth-3 冷唤醒 + `A830Dcvs` GPU 调优（零刷机 `out/zhiyu-v2.img` 验证，未刷 `boot_a`）**：
  - **配置与修复**：
    - `boards/zhiyu/board.toml`：启用 `sm8750-sleep=1 sm8750-sleep-state=3 sm8750-sleep-poll=250 sm8750-llcc-island-live=1 sm8750-sleep-wake=0x5`，将 `sm8750-rtc-sdam-offset` 暂迁至 `0x68`（避开当前内核 `-DSM8750_SLEEP_SDAM_OFFSET=0x60`，下次 CI 内核重编可迁至 `0x68` 归还 RTC `0x60`）；补全 `[display.panel.power]` 为 TB378FC 实机硬件参数（`vddio="ldob12"`、`vsp_gpio=72`、`vsn_gpio=73`、`reset_gpio=98`、`on_ms=[2, 8, 120]`、`reset_ms=[1, 3, 10]`、`off_ms=[2, 3, 2]`）；
    - `tools/build-zhiyu.py`：`generate_zhiyu_dpu_board_h()` 改为从 `board.toml` 读取上述电源参数与 `kPanelOffHs`；`gen/DpuCold.h` 的 `panelOff()` 支持 HS 模式发送 `0x28`/`0x10`（对齐 `panel-novatek-nt36526.c` 与 `stock-runtime-fdt.dts`）；`Sm8750Gpu` 默认 `sm8750-gpu-suspend=1`、`ws-reserve-mib=1536`，`NativeUfs` 默认 `native-ufs-suspend=1`；`A830Governor.h` / `A830Dcvs.cpp` 收紧满频门槛（`BusyFull=800`、`ResumeKhz=967000`、`>=850‰` 拉至 `bus_max`）。
  - **`s2idle` 15 s 休眠/唤醒实测**：
    - 启动校验三根面板控制引脚全部为 TLMM GPIO 输出高电平：`rst=gpio98(000003c0/00000003)`、`vsp=gpio72(000003c3/00000003)`、`vsn=gpio73(000003c3/00000003)`；
    - 休眠进入：`Sm8750Dpu: cold #1: off to depth 3 in 176 ms (136 stores, DCS 2, DISPCC PLLs pll0); MMCX sleep vote 0 (held level 6)`；`Sm8750Gpu` `222 us` 撤回 CX/MX/DDR 投票；`LLCC ISLAND1 reserved` 允许 `ss3`；
    - 硬件塌陷：`woke after 15.002 s by timer; 3 polls, 0 IPIs, 0 spurious, 1 ipcc; ss3 +4 (denied +0, rejected +0)`，RPMh **`cxsd 13 entries / 11.240 s`**、**`ddr 13 entries / 11.250 s`**、`aosd 0 entries`，`smem apss 4 / 14.981 s`；
    - 冷唤醒：`Sm8750Dpu: cold #1: DSI hosts rebuilt: ... 0/0 configuration words read otherwise than at sleep entry`，`on from depth 3 in 338 ms (2901 stores, DCS 42)`，`sleep scanout: resume running (wrote=0x3 st=0x1/0x1 f=2/2)`，`sm8750-display-scanout=Yes`，`sm8750-dpu-flips` 持续递增（`4789 -> 5554 -> 5555`）、`underruns=0`、`late-latches=0`、`119.935 Hz`；
    - FullWake（`caffeinate -u -d -t 5`）后：`sm8750-display-power=Yes`、`ZhiyuBacklight` `primary=49/secondary=49/applied=Yes`、`ZhiyuTouchHID` `TouchDisplayAsleep=No/TouchIrqArmed=Yes/TouchWakeReloads=2/TouchRecoveryFailed=No`；
    - 其余子系统全数恢复：`Sm8750Gpu`（CX lost 冷重建，`wakes 1, failed 0, longest 9597 us`）、`NativeUfs`（Hibern8 `1420 us`，0 等待）、`Sm8750Wifi`（重连 `192.168.31.128`）、`Sm8750Bluetooth`（`3200000 baud`）、`Sm8750Video`（`lazy collapsed=1`）、`Sm8750Dwc3`（`soft failures 0`）、`Sm8750Thermal`（`display 4924 MB/s`，`failed 0`，`40.3–40.7°C`）。
  - **`A830Dcvs` 调优后 Geekbench 7.1.2 Metal（`gui/501 PRI 31`，无并发轮询）**：
    - **`12,491`**（11/11 子项全过，退出码 `0`，较调优前 `12,348` **+143 分 / +1.16%**，起测 `cpu0 40.3°C / gpu 38.8°C`，结束 `cpu0 53.8°C / gpu 51.9°C`，`cooling-state=0`，`underruns=0`，`compressed-flips=8564/8564`）；
    - `machdep.sm8750_gpu_busy` 增量：`734 MHz` 驻留由 `23.6 s` 骤降至 **`0.975 s`**（-95.9%），`1100 MHz` **`155.07 s`**，`967 MHz` `0.27 s`，`832 MHz` `1.07 s`，证实剩余与 `boot_a` `14,485` 的差距已非频率/带宽问题，而在 `TurnipMetal` `compiler/` 与 `driver/`。

---

## 3. 关键踩坑与根因速查

| 现象 | 根因 | 修复方案 |
|---|---|---|
| 早期启动红屏 `no valid zhyb` | `shim` 未从 boot v2 RamDisk 正确定位 `ZHYB` 容器 | 改用 Android boot v2 携带 RamDisk 并在 `shim/bundle.c` 扫描校验 |
| `pack-boot.py` 报 `command line too long (>= 1024)` | XNU `BOOT_LINE_LENGTH` 硬上限 1024 字节，boot-args 超长 | 新增调优参数（如 GPU 500 ms idle）直接编译进 kext 默认值，不再堆 boot-args |
| 源码编译 `Sm8750Thermal` 缺 `sys/reboot.h` 与调度符号 | 公开 MacOSX SDK 缺少部分 XNU 私有内核头文件 | 从 `.sources/xnu/osfmk/` 提取精确 ABI 生成 `ThermalXnuPriv.h` |
| 拔插 USB 后插电不显示充电、`UCSIError=7` | 屏蔽 OnePlus `ERHAI_READ_PDOS` 时误用 `if (false && verify && ...)`，导致进入 `Sm8750ContractVerify` 后 `attemptedPdos` 永为 `false`，死锁 UCSI 与电池轮询 | 改为 `bool verify = false;` 彻底绕过该状态，并信任 ADSP `BatteryStatus == 1` |
| 首次源码编译 `NativeUfs` 后开机卡住、无法挂载 `macos` | 遗漏 `persistent-kexts` 专用宏 `NATIVE_UFS_DATA_WRITES=1`，导致 `storeMode()` 把 `data-persist=2` 降为 `0` 回退至内存盘 | 在 `build_native_ufs()` 补上 `NATIVE_UFS_DATA_WRITES=1` 与 `ARMPlatformStandIn` 依赖 |
| 手写笔悬停导致高发热、GPU 睡不下去 | `sendPen()` 悬停帧无节流调用 CPU/GPU input boost | 改为仅接触（`kTip \| kEraser`）触发并 50 ms 节流 |
| 补丁修改上游头文件不生效 | 编译器 `-I` 仍包含上游原目录导致头文件遮蔽 | 统一将驱动目录全部头文件拷贝至 `out/kext-build/gen-src/<mod>/`，从 `includes` 排除原目录并清理旧 `.o` |
| 启用 `sm8750-llcc-island=1` 后直接掉回 Fastboot | TB378FC Gunyah 环境下 LLCC v6 岛控制访问异常 | 从 `boards/zhiyu/board.toml` `m3_kernel_args` 移除，保持关闭直至排查 LLCC v6 权限 |
| 空载桌面仍温热且有高频电感啸叫 | `kInteractiveFloorKhz = 1689600` 与非 UI 线程触发周期性 `OPP0 <-> 1.69/1.79 GHz` 方波 | 限制 `interactiveFloorEligible()` 为 UI 类别、置 `kInteractiveFloorKhz = 0`、`kMinUpRateLimitUs = 1000`、新线程初始负载降至 `1/8` |
| Geekbench 7 GPU 偶发 `workload 410/505/602 failed validation` 掉至 `~5,700` | 单子项校验失败记 0 分将几何平均分腰斩；4/4 失败均发生在紧接 CPU 压测 + 每 2–5 s `ioreg`/`sysctl` 轮询期间，息屏本身无问题（`EXP2A` `disp=No` 无轮询 11/11 全过 `13,877`） | 去掉运行期 `ioreg`/`sysctl` 轮询后 4/4 次全过 11/11（冷机 `13,877–14,485`） |
| 亮屏默认 Aerial 动态壁纸下 GPU 热机触发 `watchdog (0x1f4)` 恢复 | `VTDecoderXPCService` 软解视频壁纸占 `~320% CPU` 预热整机至 `skin 61–63°C` / GPU 压至 `342 MHz`，重计算单次 dispatch 超过 `A830RecoveryConfig::watchdogLimitMs = 500 ms` 默认值 | 暂停/关闭动态壁纸后 0 次 watchdog、得分升至 `14,485`；后续可将 `Sm8750Gpu.cpp` 默认 `sm8750-gpu-hang-ms` 由 `500 ms` 放宽至 `2000 ms` |

---

## 4. 当前状态与待办路线

### 已验证可用
- 自编译精简版 `zhiyu` XNU 内核：
  - 当前 `boot_a`：`PickaxeHit/xnu-zhiyu@c8d6a16`（CI Run `51777672141`）
  - 最新零刷机已验证（`out/zhiyu-v2.img`，待确认刷入 `boot_a`）：`PickaxeHit/xnu-zhiyu@c62d4ea`（CI Run `51802852384`，已精简 6 个无用提交 + GPIO98，合入 `v0.16.0` 全部 10 个内核补丁与 5 个 LLCC slice `EARLY_BOOT` 激活）
- `TurnipMetal` + 开源 `Sm8750Gpu` `v0.16.0` + UBWC 5.0 零拷贝显示 + 统一 `Sm8750Bandwidth` + 真 `s2idle`（`out/zhiyu-v2.img` 零刷机已验证，待确认刷入 `boot_a`）：
  - 5 个 LLCC slice 0 SError、`3671/3671`–`8564/8564` UBWC 压缩翻页 0 欠载、`WindowServer` 空闲 `0.1%`；
  - 同口径 `gui/501 PRI 31` Geekbench 7 CPU **`2506 / 8328`**，Metal（`A830Dcvs` 调优后）**`12,491`**（11/11 全过，`734 MHz` 驻留降至 `0.975 s`）；
  - `s2idle` 15 s 实测：`ss3 +4`、`cxsd 13 / 11.240 s`、`ddr 13 / 11.250 s`、`ZhiyuDpu` depth-3 冷关断 `176 ms` / 冷重建 `338 ms`（`0/0` DSI 寄存器差异），FullWake 后背光/触控/GPU/UFS/Wi-Fi/BT/Video/USB 全数正常恢复。
- 单分区 `boot_a` 离电脑独立冷启动（Boot v4 + LZ4 `ZHYB`）、持久化 UFS APFS（`data-persist=2`）
- 混合硬件身份：`persist` 分区只读提取原厂 Wi-Fi/蓝牙 MAC（`en0` = `mac-address-wifi0` = NVRAM `ROM`，`bt-address` = `mac-address-bluetooth0`）+ SMEM `socinfo` 熔丝 SHA-256 派生 `ECID` / `serial` / `UUID` / `MLB`（带 SMEM MAC 回退）
- 3504×2190 原生显示 + `60/90/120/144 Hz` 零欠载切频 + 双 AW99706 背光（最低亮度 `>= 1%` 兜底 `41/4095`，仅息屏/`s2idle` 置 `0`/`0x7e`）+ 夜览
- **背光兜底与 GPU 调优实测（`out/zhiyu-v2.img` 零刷写已验证，未刷写 `boot_a`）**：
  - `ZhiyuBacklight`（`Aw99706Logic.h` / `ZhiyuBacklight.cpp`）：`sysctl -w machdep.zhiyu_backlight=0` -> 回读 `41`（双灯 `0xfe` 开启），`pmset displaysleepnow` -> `0`（双灯 `0x7e` 全灭），唤醒恢复 `44`（主机单测 `PASS: test_aw99706`）。
  - **Phase 1 内核 `Sm8750Gpu`**（`tools/build-zhiyu.py`：`A830Dcvs.cpp` 恒频下 AB 重投票、`GpuScheduler.h` `RingDepth=4` / `DesktopNs=16.67ms`）：同条件 GB7 Metal `busy_us` 由 `141.170 s` 降至 **`139.702 s`**（`-1.04%`，`734 MHz` 仅 `0.302 s`）。
  - **Phase 2 自定义 `TurnipMetal.bundle`**（`tools/build-turnip-metal.py`，`ghcr.io/yzddmr6/erhai-macos-build:72bd104aabefd5bd` 交叉编译，U1 `gpuCoreCount=8`、U2 跳过纯计算末尾多余 `Barrier everything`、U3 只读无别名 `Device` 缓冲标 `ACCESS_NON_WRITEABLE | ACCESS_CAN_REORDER`，`compiler.identity=cae0bdf9...`）：
    - 零 Turnip/WindowServer 崩溃、`0` 恢复、`0` underrun、`11183/11183` UBWC 压缩翻页；
    - 实机 GB7 Metal（因 `browser.geekbench.com` 无法直连未打印上传总分）：冷缓存 `busy_us=143.888 s` / wall `249.46 s`，热缓存 `busy_us=141.425 s` / wall `247.77 s`（`Horizon Detection` `-2.67%`、`Photo Filter` `-2.62%`、`Feature Matching` `-1.22%`、`Path Tracer` `-1.09%`，但 `Face Tracking` `+5.63%` 受 `734 MHz` 驻留 `3.596 s` 影响波动）；
    - 证实上述三项启发式改动未消除与 `NativeAdrenoMetal`（`metal2vulkan`，`126.164 s` / `13,877`）的 ~11% 差距，瓶颈在更深层的 `metal2vulkan` 指令批处理（`batch`/`kept_barriers`）与 AIR->NIR 编译器差异（如 `early_preamble` 仍为 `0/78`、非 `noalias` 只读 `device` 缓冲未触发 U3）；
    - 期间电源键触发真 `s2idle` 并正常唤醒：`suspends 1 (aborted 0)`、`last 377.9 s`、`cxsd 221 / 221.274 s`、`ddr 221 / 221.441 s`、`wakes: power-key 1`。
- Adreno 830v1 Metal 加速 + 4000 ms GPU Slumber + `sm8750-gpu-hang-ms` 默认 `2000 ms` + 动态 DRV-2 主机 DDR 仲裁（空载 `Lv3` `5,285 MB/s`，UFS/CPU BWMON v4 按需升至 `Lv11` `18,598 MB/s`）
- Qualcomm Iris VPU 3.5 硬件视频解码（`Sm8750Video` + `Sm8750VideoService`，`AVC/HEVC Main & Main10/VP9/AV1`，默认 `sm8750-video=6` / `sm8750-video-vt=1`；已刷入 `boot_a`，联想原厂 `vpu35_4v.mbn` 通过 `PAS 9` + `MP_VIDEO_VAR` + `HFI SYS_INIT`，`WallpaperAerials` 3840×2160 10-bit HEVC 零拷贝硬解 `931/931` 帧 0 拷贝 0 泄漏 0 报错，`VTDecoderXPCService` 由 `~320% CPU` 降至接近 `0%`，`WebKit`/`Music`/`avconferenced` 均自动接入）
- UFS 10 ms Auto-Hibern8 + `UFS_HW_CLK_CTRL_EN` + 动态 DDR 投票（1 GiB `qd=8` `3.98 / 3.47 GB/s`、4K `qd=32` `130k IOPS`）
- WCN7860 Wi-Fi 7 + 蓝牙 5.4
- 四扬声器音频（ADSP AudioReach + 四路 AW88480）+ WCD9395 双声道内置麦克风（已刷入 `boot_a`）
- 调度与温控优化（`kInteractiveFloorKhz=0`、`kMinUpRateLimitUs=500`、`kUtilOne/2`、`cpuPassive=112/7°C`、`gpuPassive=105/5°C`、`skin=65/70/75°C`、`sm8750-sensors-accel-batch=200`；Geekbench 7 CPU `2476 / 8063`、Metal GPU `13,877–14,485`）
- 10 指触控 + 120 Hz 主动笔（4096 压感 + 笔电量）+ 实体音量/电源键
- ADSP 电池电量 + 46W PD/电荷泵快充 + ALS/IMU 传感器 + 联想 4 路 VADC 温控
- **Gatekeeper / 隐私与安全 GUI 管理员弹窗鉴权修复（`out/zhiyu-v2.img` 零刷写已验证，未刷写 `boot_a`）**：
  - 根因 1：`tools/build-rootfs.py` 沿用旧版 `seed_settings.py`，给 `zhiyu`（UID 501）写入 `;DisabledTags;SecureToken`，导致 `opendirectoryd` 拒绝 ACM 校验（`ODErrorCredentialsMethodNotSupported`）。已移除该标记并绑定首个 SecureToken（`Secure token is ENABLED for user zhiyu`），同时持久化进 `tools/build-rootfs.py`（新镜像省略该标记 + `erhai-project-links` 启动自动迁移旧 Data 卷）。
  - 根因 2：启用 SecureToken 后，旧预编译 `ARMPlatformStandIn/KeyStoreStandIn.o` 在 `fvVerify` 中拒绝非空 `acm_data`（`0xe00002e2` = `kIOReturnNotPermitted`），且对 `com.apple.keystore.filevault` 设 `requireAdmin=true`（阻断 UID 501 的 `coreautha`）。已在 `tools/build-zhiyu.py` 新增 `build_arm_platform_standin()`，改为从 `v0.16.0` `KeyStoreStandIn.cpp` 编译（放开非 root `coreautha` 权限 + `performCommandV3` 注入 credType 1/10 `BootPolicy + SecureToken` 凭证），保留 `26C62` 兼容的 `AppleAudioClockLibs` 对象。
  - 实机复测：带 `com.apple.quarantine` 的 `FlClash-Test.app` 触发 Gatekeeper `-128` 拦截后，在“系统设置 → 隐私与安全 → 仍要打开”输入 `zhiyu / zhiyu` 正常通过（已清理测试副本）。

### 后续规划
1. **清理显眼 `erhai` 残留**：源码编译 `Sm8750Dwc3`（将 `"erhai macOS debug"` / `"ERHAIDBG"` / `"Erhai USB Keyboard"` 等改为 `zhiyu` / `Lenovo TB378FC`）及清理 `ZhiyuButtons`/`ZhiyuTouch`/`ZhiyuDisplay` 对外名称。
2. **低功耗与外设补完**：
   - 下次 CI 内核重编时将 `-DSM8750_SLEEP_SDAM_OFFSET=0x68` 并把 `board.toml` `sm8750-rtc-sdam-offset` 改回 `0x60`；
   - `TurnipMetal` `compiler/`（wave size/occupancy、NIR 向量化）与 `driver/`（barrier 粒度）进一步优化；
   - 排查 `sm8750-llcc-island=1` 在 TB378FC 上的 Gunyah 权限回归；
   - `ZhiyuDpu → Sm8750Gpu` 动态刷新率 DDR 投票（60 Hz 下压到 DDR Lv2 `2,137 MB/s`）；
   - Type-C 音频、DisplayPort 视频与音频输出、USB 10 Gbps 主机模式、磁吸 Pogo 键盘实机适配。
