# zhiyu-macos

Self-contained native **macOS 27.3 (`26C62` / `mac17j`)** port, scripts, drivers, bare-metal bootloader (`shim/`), and unified GitHub Actions CI/Release builder for **Lenovo Xiaoxin Pad Pro GT 13** (`Lenovo TB378FC`, codename `zhiyu`, Qualcomm `SM8750P` / Adreno 830v1).

> **No proprietary binaries included**: This repository contains only open-source code, build scripts, and board configs. No Apple macOS binaries, KDK/SDK files, or Lenovo firmware are committed or redistributed.

## Repository Layout

- `boards/zhiyu/` — TB378FC hardware config (`board.toml`, `zhiyu.dts`, `gop.toml`, `vendor-firmware.toml`)
- `drivers/` — Lenovo `zhiyu`-specific drivers & host unit tests (backlight, touch, display/panel, audio, keyboard, persist MAC, BWMON)
- `shim/` — Bare-metal AArch64 boot shim (`ZHYB` bundle loader, LZ4 decompression, SMEM identity derivation, ADT patching)
- `tools/` — Local assembly, firmware extraction, kext/KC building, `TurnipMetal.bundle` builder, and kernel CI scripts
  - `tools/extract-zuxos-fw.py` — Pure-Python + `debugfs` extractor for stock ZUXOS 9008 `image/` (`NON-HLOS.bin` + `super_7.img`)
  - `tools/assemble-local.py` — One-command local preflight & boot image assembler
  - `tools/build-zhiyu.py` — Compiles kexts, links `zhiyu-kc.bin`, packs `zhiyu-v2.img` (zero-flash) & `zhiyu-boot-v4.img` (standalone `boot_a`)
  - `tools/build-rootfs.py` — Builds macOS 27.3 APFS system disk, `project.img`, and `final.trustcache` (includes SecureToken fix)
  - `tools/build-turnip-metal.py` — Builds optimized `TurnipMetal.bundle`
  - `tools/build-kernel-ci.py` — Open-source XNU kernel builder (used by CI)
- `boot/`, `image/`, `kernel/config/`, `pins/`, `third_party/sm8750/` — Self-contained inlined open-source SM8750 dependencies (see [docs/PROVENANCE.md](docs/PROVENANCE.md))
- `patches/platform/` — Platform kernel patches (`armcpu-spi-counts.patch`, `armdt-options.patch`)
- `docs/` — [PORTING-LOG.md](docs/PORTING-LOG.md), [LOCAL-BUILD-ARCHITECTURE.md](docs/LOCAL-BUILD-ARCHITECTURE.md), [kernel-ci.md](docs/kernel-ci.md), [PROVENANCE.md](docs/PROVENANCE.md)

## Quick Start (Local Linux x86_64 Assembly)

```bash
# 1. Extract all 14 stock firmware files from ZUXOS 9008 image/ (no root, no loop mount)
python3 tools/extract-zuxos-fw.py --images-dir /path/to/TB378_ZUXOS_2.0.10.252_Tool/image --strict-sha

# 2. Preflight check
python3 tools/assemble-local.py --check --images-dir /path/to/TB378_ZUXOS_2.0.10.252_Tool/image

# 3. Full build / incremental kernel+project update
python3 tools/assemble-local.py --images-dir /path/to/TB378_ZUXOS_2.0.10.252_Tool/image
python3 tools/assemble-local.py --skip-fw --skip-disk --kernel /path/to/kernel.macho
```

## CI Workflows

- [`.github/workflows/release.yml`](.github/workflows/release.yml) — Unified CI & release pipeline:
  - Always validates Python syntax, runs `build-kernel-ci.py --self-test`, compiles `shim/zhiyu-xnu-shim.bin`, and runs `shim` + `drivers` host unit tests.
  - On `v*` tags (or manual `build_kernel=true`), invokes `build-kernel.yml` to cross-compile `kernel.macho` from [`PickaxeHit/xnu-zhiyu`](https://github.com/PickaxeHit/xnu-zhiyu) on Linux (`ubuntu-latest` default, `iPhoneOS.sdk` extracted once into private Actions cache).
  - Packages `zhiyu-macos-<tag>.tar.zst` + `sha256sums.txt` and publishes the GitHub Release (tags or `publish_release=true`).
- [`.github/workflows/build-kernel.yml`](.github/workflows/build-kernel.yml) — Reusable XNU kernel builder (see [docs/kernel-ci.md](docs/kernel-ci.md) for Secrets).
