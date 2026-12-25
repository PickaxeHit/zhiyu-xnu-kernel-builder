# 来源与许可说明（Provenance & Attribution）

`zhiyu-macos` 是针对 **联想小新 Pad Pro GT 13（Lenovo TB378FC，代号 `zhiyu`，Qualcomm SM8750P）** 的自包含原生 macOS 27.3（`26C62`）移植仓库，仅包含开源代码、构建脚本与板级配置，**不包含任何苹果专有二进制、KDK/SDK 或联想原厂固件**。

## 内联开源组件来源

| 路径 | 来源与许可 | 说明 |
| --- | --- | --- |
| `boot/adt/`, `boot/guard/` | `onepluspad-2pro-macos` / `UniXNU`（`BSD-2-Clause-Patent`） | SM8750 通用 Apple Device Tree 生成器与 boot guard 头文件 |
| `kernel/config/desktop-kc-keep.txt` | `onepluspad-2pro-macos`（`BSD-2-Clause-Patent`） | macOS 27.3 桌面 fileset kernel collection 保留列表 |
| `pins/{apple,kernel-build,image-tools,mesa,metal-compiler}.lock.toml` | `onepluspad-2pro-macos`（`BSD-2-Clause-Patent`） | 上游开源组件与苹果官方包哈希锁文件（不含任何二进制） |
| `tools/build-support/` | `onepluspad-2pro-macos`（`BSD-2-Clause-Patent` / `MIT`） | fileset KC 链接、weak coalescing、`avbtool.py`、`metal_*.py` |
| `image/` | `onepluspad-2pro-macos`（`BSD-2-Clause-Patent`） | APFS 卷组装、`trust_gate.py`、`macho_inventory.c`、启动脚本（已重命名 `zhiyu-*` 并内建 SecureToken 修复） |
| `third_party/sm8750/drivers/` | `onepluspad-2pro-macos`（`BSD-2-Clause-Patent`） | 通用 SM8750 驱动源码（保留原 SPDX 与 Copyright 声明） |
| `third_party/sm8750/drivers-v016/` | `onepluspad-2pro-macos` `v0.16.0`（`BSD-2-Clause-Patent`） | `Sm8750Gpu` / `display` / `KeyStoreStandIn` / `Sm8750Dwc3`（已清理 USB 描述符中的 `erhai` 字符串为 `zhiyu`） |
| `third_party/sm8750/userland/` | `onepluspad-2pro-macos` `v0.16.0`（`BSD-2-Clause-Patent`） | `TurnipMetal`（`userland/metal`）、`video-service`、`thermald`、`usb-shell`、`osk`、`wifi-services`、`gop-shot` |
| `patches/platform/` | 本仓库维护（`BSD-2-Clause-Patent`） | `armcpu-spi-counts.patch`、`armdt-options.patch` |
| `boards/zhiyu/`, `drivers/`, `shim/`, `tools/` | `PickaxeHit/zhiyu-macos`（`BSD-2-Clause-Patent`） | 联想 TB378FC 板级配置、自写驱动、裸机 `shim`、9008 提取与本地组装工具 |

所有第三方文件均保留原始 `SPDX-License-Identifier`、`.license` 与 `Copyright` 声明；`tools/project_identity.py` 在保留原驱动 `copyright` 的基础上附加本项目归属。
