# zhiyu-macos

简体中文 | [English](README-en.md)

面向 **联想小新 Pad Pro GT 13**（`Lenovo TB378FC`，代号 `zhiyu`，高通 `SM8750P` / Adreno 830v1）的自包含原生 **macOS 27.3（`26C62` / `mac17j`）** 移植项目，包含驱动、裸机引导程序（`shim/`）、本地组装与刷机脚本，以及统一的 GitHub Actions CI/Release 构建流程。

> **不包含任何专有二进制文件**：本仓库仅包含开源代码、构建脚本与板级配置，不提交也不分发任何 Apple macOS 二进制、KDK/SDK 或联想固件。

## 仓库结构

- `boards/zhiyu/` — TB378FC 硬件配置（`board.toml`、`zhiyu.dts`、`gop.toml`、`vendor-firmware.toml`）
- `drivers/` — `zhiyu` 专属驱动与宿主机单元测试（背光、触控、显示/面板、音频、键盘、持久化 MAC、BWMON）
- `shim/` — AArch64 裸机引导垫片（`ZHYB` bundle 加载、LZ4 解压、SMEM 身份推导、ADT 修补）
- `tools/` — 本地组装、固件提取、kext/KC 构建、`TurnipMetal.bundle` 构建、系统盘封装/刷写与内核 CI 脚本
  - `tools/extract-zuxos-fw.py` — 纯 Python + `debugfs` 提取原厂 ZUXOS 9008 `image/`（`NON-HLOS.bin` + `super_7.img`）
  - `tools/assemble-local.py` — 一键本地预检与启动镜像组装
  - `tools/build-zhiyu.py` — 编译 kext、链接 `zhiyu-kc.bin`、打包 `zhiyu-v2.img`（免刷测试）与 `zhiyu-boot-v4.img`（独立 `boot_<macos_slot>`）
  - `tools/build-rootfs.py` — 构建 macOS 27.3 APFS 系统盘（`disk.img`）、`project.img` 与 `final.trustcache`（包含 SecureToken 修复）
  - `tools/pack-macos-store.py` — 将裸 `disk.img` 封装为两阶段 `SHNGDATA` + `SHNGEXT1` 稀疏镜像（`macos-store.simg`、`macos-store-header.simg`），校验头部/CRC/seed，并经由正常系统槽位的用户态 `fastbootd` 安全刷写
  - `tools/build-turnip-metal.py` — 构建优化版 `TurnipMetal.bundle`
  - `tools/build-kernel-ci.py` — 开源 XNU 内核构建器（供 CI 使用）
- `boot/`、`image/`、`kernel/config/`、`pins/`、`third_party/sm8750/` — 自包含内联的开源 SM8750 依赖（见 [docs/PROVENANCE.md](docs/PROVENANCE.md)）
- `patches/platform/` — 平台内核补丁（`armcpu-spi-counts.patch`、`armdt-options.patch`)
- `docs/` — [PORTING-LOG.md](docs/PORTING-LOG.md)、[LOCAL-BUILD-ARCHITECTURE.md](docs/LOCAL-BUILD-ARCHITECTURE.md)、[kernel-ci.md](docs/kernel-ci.md)、[PROVENANCE.md](docs/PROVENANCE.md)

## 环境与系统要求

### 宿主机（零编译本地组装）
- **操作系统：** Linux `x86_64`，建议开启 KVM（`/dev/kvm`）以加速 APFS 镜像组装。
- **磁盘空间：** 建议至少 **120 GB 可用空间**（64 GiB 裸 `disk.img`、约 21 GiB 稀疏 `macos-store.simg`，以及缓存的固件和 Release 构件）。
- **依赖软件：** `python3`、`debugfs`（`e2fsprogs`）、`liblzfse1`、`dpkg`、`qemu-system-x86_64`、`busybox-static`、`fastboot`（Android platform-tools），以及用于查看串口日志的工具（`pyserial`、`minicom` 或 `screen`）。
  - 可选：`img2simg`（使用 `tools/pack-macos-store.py` 时无需它，脚本会直接写出 Android 稀疏镜像）。
  - 使用 CI Release 压缩包时，**无需本地编译器、Xcode、SDK、KDK、XNU 源码树或 Docker**。
- **USB 串口权限：** `/dev/ttyACM*` 在 Arch Linux 上通常属于 `root:uucp`（`0660`），在 Debian/Ubuntu 上通常属于 `root:dialout`；请将当前用户加入对应用户组，或使用 `sudo` 读取。

### 目标设备
- **硬件：** 联想小新 Pad Pro GT 13（`TB378FC`，`SM8750P`，12 GB 内存 / 256 GB UFS）。
- **Bootloader：** 已解锁（可正常进入 `fastboot`）。
- **自备输入（切勿提交至仓库）：**
  - 原厂 ZUXOS 9008 `image/` 目录（含 `NON-HLOS.bin`、`super_7.img` 等）。
  - 从 GitHub Releases 下载的 `zhiyu-macos-<tag>.tar.zst`。

## 分区与 A/B 槽位要求

刷写前，请先进入 bootloader `fastboot` 运行 `fastboot getvar current-slot`，确认你**当前正常运行的系统（Android / 现有系统）在哪个槽位**，下文记作 `<working_slot>`，另一槽位记作 `<macos_slot>`（例如：若 `<working_slot>` 为 `b`，则 `<macos_slot>` 为 `a`；若 `<working_slot>` 为 `a`，则 `<macos_slot>` 为 `b`）。

| 分区 | 作用 | 大小要求 | 说明 |
| --- | --- | --- | --- |
| `macos` | 自包含 `SHNGDATA` + `SHNGEXT1` 系统盘覆盖存储 | **≥ 64.002 GiB**（至少 `16,777,729` 个 4 KiB 块） | 计算公式：`1` 个头部块 + `ceil(pages / 32768)` 个位图块 + `pages` 个数据块。以 64 GiB 磁盘（`16,777,216` 页）为例：`1 + 512 + 16,777,216 = 16,777,729` 块。已验证在 **~100.01 GiB**（`0x19007FB000` / `26,216,443` 块）上正常工作。 |
| `boot_<macos_slot>` | 独立 macOS 启动镜像（`zhiyu-boot-v4.img`） | 96 MiB（AVB 签名 boot-v4） | macOS 启动槽位（切勿覆盖 `<working_slot>` 的 boot 分区）。 |
| `<working_slot>`（正常系统槽位） | **保持完整**，用于进入用户态 `fastbootd` 刷写 | 原厂 / 现有正常系统 | **请务必通过 `<working_slot>` 的 `fastbootd`（`is-userspace: yes`）刷写大体积 `macos` 稀疏镜像**，因为联想原厂 ABL 在写入大文件时会失败或崩溃。 |

> **重要提示：** **不要**将裸 `out/rootfs/disk.img`（或直接用 `img2simg disk.img` 转出的稀疏镜像）刷入 `macos` 分区。在 `data-persist=2` 模式下，`NativeRamBlock` 要求块 0 包含合法的 `SHNGDATA` v1 头部和 `SHNGEXT1` 扩展（`flags=5`：`SELF_CONTAINED | SYSTEM`）。直接刷入裸镜像会导致块 0 全零，触发 `header 1` / 易失内存盘回退，系统无法挂载根文件系统，图形界面也不会启动。

## 完整操作流程

### 1. 预检与零编译本地组装

下载并解压 CI Release 包（`zhiyu-macos-<tag>.tar.zst`），其中已包含 `kernel.macho`、全部 22 个已编译 kext、`zhiyu-xnu-shim.bin`、最小用户态、`TurnipMetal.bundle` 以及 APFS 宿主机工具（`mkapfs`、`apfsck`、`macho-inventory`、`apfs.ko`）。

```bash
# 1. 预检
python3 tools/assemble-local.py --check --fetch-apple \
  --images-dir /path/to/TB378_ZUXOS_2.0.10.252_Tool/image

# 2. 首次完整零编译组装（如需绕过 HTTP 代理直连 Apple CDN，请加上 --no-proxy）
python3 tools/assemble-local.py --fetch-apple --no-proxy \
  --user myuser --password '<your-password>' \
  --images-dir /path/to/TB378_ZUXOS_2.0.10.252_Tool/image

# 3. 增量更新（复用已有 disk.img 与固件）
python3 tools/assemble-local.py --skip-fw --skip-disk
```

产物位于：
- `out/zhiyu-v2.img` — 免刷测试镜像（`fastboot boot`）
- `out/zhiyu-boot-v4.img` — 独立 AVB 签名 `boot_<macos_slot>` 启动镜像
- `out/rootfs/disk.img` — 64 GiB 裸 GPT/APFS 系统盘

### 2. 将 `disk.img` 封装为 `SHNGDATA` + `SHNGEXT1` 稀疏镜像

按平板 `macos` 分区的实际大小生成两阶段稀疏镜像：

```bash
# 方式 A：自动从已连接的 fastboot/fastbootd 设备读取 partition-size:macos
python3 tools/pack-macos-store.py --query-fastboot

# 方式 B：显式传入精确分区字节数（如已验证的 TB378FC 尺寸 0x19007FB000）
python3 tools/pack-macos-store.py --partition-bytes 0x19007FB000
```

脚本会生成并自动校验以下文件：
- `out/rootfs/macos-store.simg`（约 21 GiB）— 全零块 0、存在位图，以及所有非零 4 KiB 数据页。
- `out/rootfs/macos-store-header.simg`（约 4 KiB）— 包含 `SHNGDATA` v1 + `SHNGEXT1`（`flags=5`）、空 seed 哈希、`present` 计数的块 0，其余区域标记为 `DONT_CARE`。

### 3. 通过 `<working_slot>` 的 `fastbootd` 刷写

```bash
# 1. 先确认正常系统所在槽位（将输出记为 <working_slot>，另一槽位记为 <macos_slot>）
fastboot getvar current-slot

# 2. 若当前不在 <working_slot>，先切换过去再重启进入用户态 fastbootd
fastboot set_active <working_slot>
fastboot reboot fastboot

# 3. 确认处于 fastbootd 模式且仍在 <working_slot>
fastboot getvar is-userspace    # 必须输出: yes
fastboot getvar current-slot    # 必须输出: <working_slot>

# 4. 依次刷写 boot_<macos_slot>、macos 数据镜像与头部镜像（仅在数据刷写返回 0 后提交头部），
#    完成后切回 <macos_slot> 并重启（脚本会拒绝覆盖当前活动的 <working_slot>）
python3 tools/pack-macos-store.py --verify-only --flash \
  --working-slot <working_slot> \
  --macos-slot <macos_slot> \
  --flash-boot out/zhiyu-boot-v4.img \
  --reboot-macos
```

`macos-store.simg`（约 85 个稀疏分块）通过 USB 刷写通常需要约 10–11 分钟；`macos-store-header.simg` 在 1 秒内完成。

### 4. `/dev/ttyACM0` 串口调试

切回 `<macos_slot>` 重启后，平板约在 10–20 秒内重新枚举为 USB 设备 `1209:0001`（`Lenovo-Zhiyu`，`zhiyu macOS debug`），并暴露：
- `/dev/ttyACM0` — XNU 内核调试控制台（保留自 `zhiyu-shim` 起的启动日志）。
- `/dev/ttyACM1` — 用户态管道（使用 `sm8750-usb-shell=1` 启动参数时启用）。
- `/dev/ttyACM2` — 辅助 CDC ACM 接口。

```bash
# 检查 USB 枚举并抓取内核启动日志（若未加入 uucp/dialout 组请使用 sudo）
lsusb | grep 1209:0001
sudo cat /dev/ttyACM0 | tee /tmp/zhiyu-boot.log
```

**正常启动的关键日志标记：**
- `NativeRamBlock: self-contained store (made with seed <tag>, <N> pages written by the installer; this seed <tag>)`
- `NativeRamBlock: Data store state 2 (...), header 0, ..., flags 5, generation 1, present <N>`
- `Got boot device = .../Macintosh HD@1`
- `NativeGopDisplay: first frame (swap 1); boot console released from the screen`
- `Sm8750Dpu: flip 1: 3504x2190 ... latched in ... (1 vsync interrupts)`
- `ZHIYU-STATE ... WindowServer=1 loginwindow=1 ...`

如果日志出现 `NativeRamBlock: the macos partition holds no system disk (header 1)` 或 `Data is volatile this boot (state 4, data-persist=2)`，说明刷入的是未经过 `tools/pack-macos-store.py` 封装的裸 `disk.img`（或头部镜像未能成功提交）。

## CI 工作流

- [`.github/workflows/release.yml`](.github/workflows/release.yml) — 统一的零本地编译 CI 与发布流水线：
  - 仅提取一次 `MacOSX.sdk`（`macos-15-intel`）与 `iPhoneOS.sdk`（`build-kernel.yml`）至私有 Actions 缓存；其余重度构建全部运行于 `ubuntu-latest`（零 Docker）。
  - 构建 `zhiyu-xnu-shim.bin`、APFS 宿主机工具 + `apfs-6.14.0-29-generic.ko`、`kernel.macho`（`PickaxeHit/xnu-zhiyu`）、最小用户态、`TurnipMetal.bundle` 以及全部 22 个 kext（使用可移植相对路径）。
  - 将所有开源构件打包为单一 `zhiyu-macos-<tag>.tar.zst` + `sha256sums.txt`（不包含任何 Apple 二进制文件）。
- [`.github/workflows/build-kernel.yml`](.github/workflows/build-kernel.yml) — 可复用的 XNU 内核构建工作流（Secrets 配置见 [docs/kernel-ci.md](docs/kernel-ci.md)）。
