# 自包含构建与 CI 分层架构（`zhiyu` / Lenovo TB378FC）

目标：**源码不依赖任何外部仓库（`refs/onepluspad-2pro-macos`、`erhai-prebuilt`、`upstream-v0.16.0`、`linux-zhiyu`），CI 在统一的 Linux 环境中产全部开源构件，用户本地仅用官方苹果包 + 联想 9008 解包目录 + QEMU/KVM 组装 KC 与启动镜像。**

---

## 1. CI 与用户本地职责划分

### CI（GitHub Actions `ubuntu-latest` / 容器，需私有 cache 提供 KDK 与 SDK）
全部开源、不含苹果二进制与厂商固件：
1. `kernel.macho`（`PickaxeHit/xnu-zhiyu`，沿用 `zhiyu-xnu-kernel-builder` 现有流程）
2. 全部 kext 对象包（`.o` + `objects.json` + `<name>.json`）
   - 自写/板级驱动：`ZhiyuDisplay`、`ZhiyuDpu`、`ZhiyuBacklight`、`ZhiyuTouch`、`ZhiyuAudio`、`ZhiyuAudioOutput`、`ZhiyuAdsp`、`ZhiyuPower`、`ZhiyuButtons`、`NativeUfs`、`Sm8750Gpu`、`Sm8750Video`、`Sm8750Wifi`、`Sm8750Bluetooth`、`Sm8750Sensors`、`Sm8750Thermal`
   - 需从预编译迁入源码编译的剩余 kext：`ARMPlatformStandIn`、`SoftwareAES`、`Sm8750XhciHost`、`QbtTty.o`
3. 用户态软件（`arm64e` + `rcodesign` ad-hoc 签名）
   - `TurnipMetal.bundle`（`TurnipMetal` + `libAdrenoCompiler.dylib`，参见 `tools/build-turnip-metal.py`，实测 24 核 1m41s）
   - `Sm8750VideoService`、`erhai-thermald`（计划改名 `zhiyu-thermald`）、`sm8750-usb-shell`、`erhai-osk`、Wi-Fi supplicant 服务
4. 宿主静态工具与启动器
   - `shim/`（`zhiyu-xnu-shim`）、静态 `mkapfs`、`apfsck`、`macho-inventory`、`apfs-*.ko` + guest kernel
   - 脚本与板级配置：`boards/zhiyu/`、`tools/assemble-local.py`、`tools/extract-zuxos-fw.py`、`tools/build-rootfs.py`、`tools/build-zhiyu.py`、`tools/make-zhiyu-adt.py`、`tools/pack-boot.py`

> **关键点**：`kernel.macho`、kext `.o` 与用户态 Mach-O **不需要** Docker 才能编——CI 里直接用同一个装有 `llvm-21` + `cctools-port` + `apple-libtapi` + `rcodesign` 的 Linux 镜像（或 Actions `container:`）一次全部产出即可。

### 用户本地（x86_64 Linux + QEMU/KVM，无需 macOS / Xcode / KDK / SDK / Docker）
| 输入 | 来源 | 作用 |
| --- | --- | --- |
| CI Release 包 | GitHub Release | `kernel.macho`、kext、用户态、`shim`、静态 `host-tools`、脚本 |
| 联想 ZUXOS 9008 解包目录 `image/` | 官方 9008 刷机包 | `NON-HLOS.bin`（FAT16）+ `super_7.img`（ext4 `vendor`）提取全部固件 |
| Apple macOS 27.3 (`26C62`) | Apple CDN（按 `apple.lock.toml` 拉取） | 建 APFS `disk.img`、提取 `kernelcache.release.mac17j`、`apple.trustcache` |

本地执行（已实现入口 [assemble-local.py](file:///nosnap/zhiyu-xnu-projects/tools/assemble-local.py)）：
```bash
# 仅检查环境与输入
python3 tools/assemble-local.py --check --images-dir /path/to/TB378_ZUXOS_2.0.10.252_Tool/image

# 首次完整构建（含 64 GiB 稀疏 APFS 系统盘）
python3 tools/assemble-local.py --images-dir /path/to/TB378_ZUXOS_2.0.10.252_Tool/image

# 日常更新内核/驱动/用户态（复用 disk.img 与 root-inventory.json，约 30s）
python3 tools/assemble-local.py --skip-fw --skip-disk --kernel /path/to/kernel.macho
```

---

## 2. ZUXOS 9008 固件提取映射（已实机验证）

由 [extract-zuxos-fw.py](file:///nosnap/zhiyu-xnu-projects/tools/extract-zuxos-fw.py) 无 root、无 loop 挂载直接提取：

| 输出路径 | 9008 源位置 | 读取方式 | 校验结果 |
| --- | --- | --- | --- |
| `WCN7860/amss20.bin` | `NON-HLOS.bin:image/peach/amss20.bin` | 内置纯 Python FAT16/32 | **BIT-EXACT** |
| `WCN7860/phy_ucode20.elf` | `NON-HLOS.bin:image/peach/phy_ucode20.elf` | 内置纯 Python FAT16/32 | **BIT-EXACT** |
| `WCN7860/aux_ucode20.elf` | `NON-HLOS.bin:image/peach/aux_ucode20.elf` | 内置纯 Python FAT16/32 | **BIT-EXACT** |
| `WCN7860/regdb.bin` | `NON-HLOS.bin:image/peach/regdb.bin` | 内置纯 Python FAT16/32 | **BIT-EXACT** |
| `WCN7860/qdss_trace_config_v2.cfg` | `NON-HLOS.bin:image/peach/qdss_trace_config_v2.cfg` | 内置纯 Python FAT16/32 | **BIT-EXACT** |
| `WCN7860/bdwlan.elf` | `NON-HLOS.bin:image/peach/bdwlan.elf`（支持 `--bdwlan` 覆盖） | 内置纯 Python FAT16/32 | **BIT-EXACT** (`125420 B`, `6f4eb8ac8f9a`，已实机验证扫描 49 个网络 + 5 GHz 连通 0% 丢包) |
| `Adreno830/gen80000_{gmu,sqe,aqe,zap}` | `super_7.img:/firmware/*` | `debugfs`（sparse 自动 `simg2img`） | **BIT-EXACT** (4/4) |
| `Sm8750Video/vpu35_4v.mbn` | `super_7.img:/firmware/vpu35_4v.mbn` | `debugfs` | **BIT-EXACT** |
| `audio/aw882xx_acf.bin` | `super_7.img:/firmware/aw882xx_acf.bin` | `debugfs` | **BIT-EXACT** |
| `novatek/novatek_ts_fw.bin` | `super_7.img:/firmware/novatek_ts_fw.bin` | `debugfs`（已改回原厂文件名） | **BIT-EXACT** |
| `sensors/sm8750-sensors.pack` | `super_7.img:/etc/sensors/{sns_reg_config,config/**}` + SM8750P QRD `soc0` | `debugfs` + 内置 `SSCPACK1` 打包 | **BIT-EXACT** (`f656cc5b8440`，148 文件) |

---

## 3. 去外部仓库依赖迁移清单

按当前 [tools/](file:///nosnap/zhiyu-xnu-projects/tools) 的实际引用整理（仅迁移真正用到的文件，保留原开源 SPDX/Copyright）：

### A. 已摆脱的外部依赖
- `/nosnap/zhiyu-linux-project/linux-zhiyu/.sources/firmware/sensors` → 已由 `extract-zuxos-fw.py` 直接从 `super_7.img` 生成 `SSCPACK1`（`build-zhiyu.py` 优先复用）。
- `novatek/nt36526e-zhiyu.bin` Linux 自定义命名 → 已统一为联想原版 `novatek/novatek_ts_fw.bin`。

### B. 从 `refs/onepluspad-2pro-macos` 内联/迁移（MIT/BSD/GPL 注明来源）
1. **KC 链接与工具**：`tools/build-support/{collection.py,coalesce-weak.py,compact-kc-linkedit.py,normalize-bluetooth-codeless.py,kc/*}`、`kernel/config/desktop-kc-keep.txt`、`pins/{kernel-build,apple}.lock.toml`
2. **ADT 生成器**：`boot/adt/`（`unixnu/{config,devicetree}.py`）
3. **APFS 与 trustcache**：`image/{apfs_vm.py,build_volumes.py,packed_ramdisk.py,seed_settings.py,system_disk.py,trust_gate.py,apple_trust.py,macho_inventory.c}`
4. **启动辅助脚本**：`image/{project-links.sh,erhai-persist.sh,desktop-rc.sh,disabled-jobs,org.erhai.*.plist,bringup/erhai-state.sh}`（同时重命名为 `zhiyu-*`）

### C. 从 `.sources/upstream-v0.16.0` 与 `.sources/erhai-prebuilt` 迁入源码树（CI 编译）
1. 驱动源码：`drivers/{common,soc/{adsp,audio*,bluetooth,display,frametrace,gpu,power,sensors,thermal,ufs,usb/host,video,wifi}}`、`userland/gop-shot`、`userland/metal`（配合 `pins/{mesa,metal-compiler}.lock.toml`）
2. 补齐剩余预编译对象源码：`ARMPlatformStandIn`、`SoftwareAES`、`Sm8750XhciHost`、`QbtTty`、`erhai-thermald`、`sm8750-usb-shell`、`erhai-osk`、Wi-Fi supplicant
3. `pack-boot.py` 去掉对 `/nosnap/zhiyu-linux-project/.../{stock-runtime-fdt.dtb,avb-test-key.pem}` 的硬编码默认值（改用仓库内 `boards/zhiyu/` 生成的 DTB 与按需生成的测试 AVB 密钥）

---

## 4. 无虚拟化 APFS 建盘方案（暂缓，后续研究）
当前必须用 QEMU/KVM 的原因是 `apfsprogs` 只有 `mkapfs`/`apfsck`，没有纯用户态灌文件工具，写入 System/Data/Preboot/VM + xattrs + firmlinks 依赖 `linux-apfs-rw` (`apfs.ko`)。后续可分两步研究：
1. **先只对 `project.img` 去 VM**（几十个普通文件，无 firmlink/cryptex，写个极简 Python/C APFS 写入器即可让日常升级彻底脱离 QEMU/KVM）；
2. **完整 `disk.img` 去 VM**：评估纯用户态 APFS 写工具或 CI 以外的原生 macOS 路径（成本高，优先级低）。
