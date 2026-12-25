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

## Quick Start (Zero-Compile Local Linux x86_64 Assembly)

Download and extract the CI release bundle (`zhiyu-macos-<tag>.tar.zst`), which already contains `kernel.macho`, all 22 compiled kexts, `zhiyu-xnu-shim.bin`, minimal userland, `TurnipMetal.bundle`, and APFS host tools (`mkapfs`, `apfsck`, `macho-inventory`, `apfs.ko`). **No local compiler, SDK, KDK, XNU tree, or Docker is needed.**

Host packages: `python3`, `debugfs` (`e2fsprogs`), `liblzfse1`, `dpkg`, `qemu-system-x86_64`, `busybox-static`, `fastboot`.

```bash
# 1. Preflight check
python3 tools/assemble-local.py --check --fetch-apple --images-dir /path/to/TB378_ZUXOS_2.0.10.252_Tool/image

# 2. First full zero-compile assembly (add --no-proxy if bypassing HTTP proxy for Apple CDN)
python3 tools/assemble-local.py --fetch-apple --no-proxy \
  --user myuser --password '<your-password>' \
  --images-dir /path/to/TB378_ZUXOS_2.0.10.252_Tool/image

# 3. Incremental update (reuses disk.img & firmware)
python3 tools/assemble-local.py --skip-fw --skip-disk
```

## CI Workflows

- [`.github/workflows/release.yml`](.github/workflows/release.yml) — Unified zero-local-compile CI & release pipeline:
  - Extracts `MacOSX.sdk` (`macos-15-intel`) and `iPhoneOS.sdk` (`build-kernel.yml`) **once** into private Actions cache; all heavy builds run on `ubuntu-latest` (zero Docker).
  - Builds `zhiyu-xnu-shim.bin`, APFS host tools + `apfs-6.14.0-29-generic.ko`, `kernel.macho` (`PickaxeHit/xnu-zhiyu`), minimal userland, `TurnipMetal.bundle`, and all 22 kexts (portable relative paths).
  - Packages everything into a single `zhiyu-macos-<tag>.tar.zst` + `sha256sums.txt` (zero Apple binaries included).
- [`.github/workflows/build-kernel.yml`](.github/workflows/build-kernel.yml) — Reusable XNU kernel builder (see [docs/kernel-ci.md](docs/kernel-ci.md) for Secrets).
