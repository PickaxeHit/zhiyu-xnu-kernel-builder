# zhiyu-macos

[简体中文](README.md) | English

Self-contained native **macOS 27.3 (`26C62` / `mac17j`)** port, scripts, drivers, bare-metal bootloader (`shim/`), and unified GitHub Actions CI/Release builder for **Lenovo Xiaoxin Pad Pro GT 13** (`Lenovo TB378FC`, codename `zhiyu`, Qualcomm `SM8750P` / Adreno 830v1).

> **No proprietary binaries included**: This repository contains only open-source code, build scripts, and board configs. No Apple macOS binaries, KDK/SDK files, or Lenovo firmware are committed or redistributed.

## Repository Layout

- `boards/zhiyu/` — TB378FC hardware config (`board.toml`, `zhiyu.dts`, `gop.toml`, `vendor-firmware.toml`)
- `drivers/` — Lenovo `zhiyu`-specific drivers & host unit tests (backlight, touch, display/panel, audio, keyboard, persist MAC, BWMON)
- `shim/` — Bare-metal AArch64 boot shim (`ZHYB` bundle loader, LZ4 decompression, SMEM identity derivation, ADT patching)
- `tools/` — Local assembly, firmware extraction, kext/KC building, `TurnipMetal.bundle` builder, store packer/flasher, and kernel CI scripts
  - `tools/extract-zuxos-fw.py` — Pure-Python + `debugfs` extractor for stock ZUXOS 9008 `image/` (`NON-HLOS.bin` + `super_7.img`)
  - `tools/assemble-local.py` — One-command local preflight & boot image assembler
  - `tools/build-zhiyu.py` — Compiles kexts, links `zhiyu-kc.bin`, packs `zhiyu-v2.img` (zero-flash) & `zhiyu-boot-v4.img` (standalone `boot_<macos_slot>`)
  - `tools/build-rootfs.py` — Builds macOS 27.3 APFS system disk (`disk.img`), `project.img`, and `final.trustcache` (includes SecureToken fix)
  - `tools/pack-macos-store.py` — Wraps raw `disk.img` into two-step `SHNGDATA` + `SHNGEXT1` sparse images (`macos-store.simg`, `macos-store-header.simg`), verifies headers/CRCs/seed, and safely flashes via userspace `fastbootd` on your working OS slot
  - `tools/build-turnip-metal.py` — Builds optimized `TurnipMetal.bundle`
  - `tools/build-kernel-ci.py` — Open-source XNU kernel builder (used by CI)
- `boot/`, `image/`, `kernel/config/`, `pins/`, `third_party/sm8750/` — Self-contained inlined open-source SM8750 dependencies (see [docs/PROVENANCE.md](docs/PROVENANCE.md))
- `patches/platform/` — Platform kernel patches (`armcpu-spi-counts.patch`, `armdt-options.patch`)
- `docs/` — [PORTING-LOG.md](docs/PORTING-LOG.md), [LOCAL-BUILD-ARCHITECTURE.md](docs/LOCAL-BUILD-ARCHITECTURE.md), [kernel-ci.md](docs/kernel-ci.md), [PROVENANCE.md](docs/PROVENANCE.md)

## Environment & System Requirements

### Host Machine (Zero-Compile Assembly)
- **OS:** Linux `x86_64` with KVM (`/dev/kvm`) recommended for faster APFS image assembly.
- **Disk space:** At least **120 GB free** recommended (64 GiB raw `disk.img`, ~21 GiB sparse `macos-store.simg`, plus cached firmware/release artifacts).
- **Packages:** `python3`, `debugfs` (`e2fsprogs`), `liblzfse1`, `dpkg`, `qemu-system-x86_64`, `busybox-static`, `fastboot` (Android platform-tools), and a USB serial tool for console logs (`pyserial`, `minicom`, or `screen`).
  - Optional: `img2simg` (not needed for `tools/pack-macos-store.py`, which writes Android sparse images directly).
  - **No local compiler, Xcode, SDK, KDK, XNU source tree, or Docker is needed** when using the CI release bundle.
- **USB serial permissions:** `/dev/ttyACM*` is typically owned by `root:uucp` (`0660`) on Arch Linux (or `root:dialout` on Debian/Ubuntu); add your user to that group or read with `sudo`.

### Target Device
- **Hardware:** Lenovo Xiaoxin Pad Pro GT 13 (`TB378FC`, `SM8750P`, 12 GB RAM / 256 GB UFS).
- **Bootloader:** Unlocked (`fastboot` accessible).
- **Inputs (provided by you, never committed):**
  - Stock ZUXOS 9008 `image/` directory (`NON-HLOS.bin`, `super_7.img`, etc.).
  - Release bundle `zhiyu-macos-<tag>.tar.zst` from GitHub Releases.

## Partition & A/B Slot Requirements

Before flashing, boot into bootloader `fastboot` and run `fastboot getvar current-slot` to confirm which slot holds your **working OS** (Android / existing system). Below, call that slot `<working_slot>` and the other slot `<macos_slot>` (for example, if `<working_slot>` is `b`, `<macos_slot>` is `a`; if `<working_slot>` is `a`, `<macos_slot>` is `b`).

| Partition | Role | Size Requirement | Notes |
| --- | --- | --- | --- |
| `macos` | Self-contained `SHNGDATA` + `SHNGEXT1` system-disk overlay store | **≥ 64.002 GiB** (`16,777,729` × 4 KiB blocks minimum) | Formula: `1` header block + `ceil(pages / 32768)` bitmap blocks + `pages` data blocks. For a 64 GiB disk (`16,777,216` pages): `1 + 512 + 16,777,216 = 16,777,729` blocks. Verified working on **~100.01 GiB** (`0x19007FB000` / `26,216,443` blocks). |
| `boot_<macos_slot>` | Standalone macOS boot image (`zhiyu-boot-v4.img`) | 96 MiB (AVB-signed boot-v4) | Target boot slot for macOS (never overwrite `<working_slot>`'s boot partition). |
| `<working_slot>` (working OS slot) | **Keep intact** for userspace `fastbootd` flashing | Stock / existing working OS | **Always flash large `macos` sparse images through `fastbootd` on `<working_slot>`** (`is-userspace: yes`), because Lenovo's bootloader ABL fails/aborts on large sparse writes. |

> **Important:** Do **not** flash raw `out/rootfs/disk.img` (or a plain `img2simg disk.img`) directly to `macos`. Under `data-persist=2`, `NativeRamBlock` requires a `SHNGDATA` v1 header plus a `SHNGEXT1` extension (`flags=5`: `SELF_CONTAINED | SYSTEM`) at block 0. Flashing a raw image leaves block 0 zeroed, causing `header 1` / volatile RAM-disk fallback where no root filesystem mounts and the GUI never starts.

## Full Workflow

### 1. Preflight & Zero-Compile Local Assembly

Download and extract the CI release bundle (`zhiyu-macos-<tag>.tar.zst`), which already contains `kernel.macho`, all 22 compiled kexts, `zhiyu-xnu-shim.bin`, minimal userland, `TurnipMetal.bundle`, and APFS host tools (`mkapfs`, `apfsck`, `macho-inventory`, `apfs.ko`).

```bash
# 1. Preflight check
python3 tools/assemble-local.py --check --fetch-apple \
  --images-dir /path/to/TB378_ZUXOS_2.0.10.252_Tool/image

# 2. First full zero-compile assembly (add --no-proxy if bypassing HTTP proxy for Apple CDN)
python3 tools/assemble-local.py --fetch-apple --no-proxy \
  --user myuser --password '<your-password>' \
  --images-dir /path/to/TB378_ZUXOS_2.0.10.252_Tool/image

# 3. Incremental update (reuses disk.img & firmware)
python3 tools/assemble-local.py --skip-fw --skip-disk
```

This outputs:
- `out/zhiyu-v2.img` — zero-flash test image (`fastboot boot`)
- `out/zhiyu-boot-v4.img` — standalone AVB-signed `boot_<macos_slot>` image
- `out/rootfs/disk.img` — raw 64 GiB GPT/APFS system disk

### 2. Wrap `disk.img` into `SHNGDATA` + `SHNGEXT1` Sparse Store Images

Build the two-step sparse store matching your tablet's `macos` partition size:

```bash
# Option A: auto-query partition-size:macos from a connected device in fastboot/fastbootd
python3 tools/pack-macos-store.py --query-fastboot

# Option B: pass exact partition size explicitly (e.g. verified TB378FC size 0x19007FB000)
python3 tools/pack-macos-store.py --partition-bytes 0x19007FB000
```

This produces and verifies:
- `out/rootfs/macos-store.simg` (~21 GiB) — zeroed block 0, presence bitmap, and all non-zero 4 KiB pages.
- `out/rootfs/macos-store-header.simg` (~4 KiB) — block 0 with `SHNGDATA` v1 + `SHNGEXT1` (`flags=5`), seed hash, `present` count, and valid CRCs (`DONT_CARE` for the rest of the partition).

### 3. Flash via `<working_slot>` `fastbootd`

```bash
# 1. Confirm which slot holds your working OS (<working_slot>; the other is <macos_slot>)
fastboot getvar current-slot

# 2. Ensure <working_slot> is active, then enter userspace fastbootd
fastboot set_active <working_slot>
fastboot reboot fastboot

# 3. Verify fastbootd mode and slot
fastboot getvar is-userspace    # must print: yes
fastboot getvar current-slot    # must print: <working_slot>

# 4. Flash boot_<macos_slot>, store data, header commit (only on rc=0), then switch to <macos_slot> and reboot
#    (refuses to overwrite your active <working_slot>)
python3 tools/pack-macos-store.py --verify-only --flash \
  --working-slot <working_slot> \
  --macos-slot <macos_slot> \
  --flash-boot out/zhiyu-boot-v4.img \
  --reboot-macos
```

Expect `macos-store.simg` (~85 sparse chunks) to take roughly 10–11 minutes over USB; `macos-store-header.simg` finishes in < 1 second.

### 4. Serial Console Debugging (`/dev/ttyACM0`)

After rebooting into `<macos_slot>`, the tablet re-enumerates over USB within ~10–20 seconds as `1209:0001` (`Lenovo-Zhiyu`, `zhiyu macOS debug`), exposing:
- `/dev/ttyACM0` — XNU kernel console (retains the boot log from `zhiyu-shim` onward).
- `/dev/ttyACM1` — user pipe (active when booted with `sm8750-usb-shell=1`).
- `/dev/ttyACM2` — auxiliary CDC ACM interface.

```bash
# Quick check of USB enumeration and kernel console output (use sudo if not in uucp/dialout)
lsusb | grep 1209:0001
sudo cat /dev/ttyACM0 | tee /tmp/zhiyu-boot.log
```

**Healthy boot markers to look for:**
- `NativeRamBlock: self-contained store (made with seed <tag>, <N> pages written by the installer; this seed <tag>)`
- `NativeRamBlock: Data store state 2 (...), header 0, ..., flags 5, generation 1, present <N>`
- `Got boot device = .../Macintosh HD@1`
- `NativeGopDisplay: first frame (swap 1); boot console released from the screen`
- `Sm8750Dpu: flip 1: 3504x2190 ... latched in ... (1 vsync interrupts)`
- `ZHIYU-STATE ... WindowServer=1 loginwindow=1 ...`

If you see `NativeRamBlock: the macos partition holds no system disk (header 1)` or `Data is volatile this boot (state 4, data-persist=2)`, `disk.img` was flashed raw without running `tools/pack-macos-store.py` (or the header step did not finish).

## CI Workflows

- [`.github/workflows/release.yml`](.github/workflows/release.yml) — Unified zero-local-compile CI & release pipeline:
  - Extracts `MacOSX.sdk` (`macos-15-intel`) and `iPhoneOS.sdk` (`build-kernel.yml`) **once** into private Actions cache; all heavy builds run on `ubuntu-latest` (zero Docker).
  - Builds `zhiyu-xnu-shim.bin`, APFS host tools + `apfs-6.14.0-29-generic.ko`, `kernel.macho` (`PickaxeHit/xnu-zhiyu`), minimal userland, `TurnipMetal.bundle`, and all 22 kexts (portable relative paths).
  - Packages everything into a single `zhiyu-macos-<tag>.tar.zst` + `sha256sums.txt` (zero Apple binaries included).
- [`.github/workflows/build-kernel.yml`](.github/workflows/build-kernel.yml) — Reusable XNU kernel builder (see [docs/kernel-ci.md](docs/kernel-ci.md) for Secrets).
