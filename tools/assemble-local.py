#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""End-to-end local assembler for Lenovo TB378FC (zhiyu) macOS 27.3 (26C62) boot images.

Combines:
  1. CI-built artifacts (kernel.macho, optional TurnipMetal.bundle / CI bundle)
  2. Stock Lenovo ZUXOS 9008 unpacked image directory (NON-HLOS.bin + super_7.img)
  3. Apple macOS 27.3 (26C62) official IPSW components (local cache under .sources/inputs/apple/26C62)

Runs on x86_64 Linux with QEMU/KVM (no macOS, no Xcode, no Docker, no root required).
Never flashes any partition automatically; only prints fastboot commands.
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_KERNEL = ROOT / "out/ci-kernel-26C62/kernel.macho"
DEFAULT_FW_DIR = ROOT / ".sources/vendor-fw-zhiyu"
DEFAULT_APPLE_CACHE = ROOT / ".sources/inputs/apple/26C62"
DEFAULT_ROOTFS = ROOT / "out/rootfs"
DEFAULT_TMP = ROOT / "out/tmp"


def check_env(args: argparse.Namespace) -> list[str]:
    issues: list[str] = []
    print("=== Preflight Environment Check ===")

    for tool in ("python3", "debugfs", "dtc", "fastboot"):
        path = shutil.which(tool)
        print(f"  [{'OK' if path else 'MISS':4s}] tool: {tool} -> {path or 'not found'}")
        if not path:
            issues.append(f"Missing required tool: {tool}")

    qemu = shutil.which("qemu-system-x86_64")
    kvm = Path("/dev/kvm").exists() and os.access("/dev/kvm", os.R_OK | os.W_OK)
    print(f"  [{'OK' if qemu else 'MISS':4s}] qemu-system-x86_64 -> {qemu or 'not found'}")
    print(f"  [{'OK' if kvm else 'WARN':4s}] /dev/kvm -> {'rw' if kvm else 'missing or no rw (will be slow)'}")
    if not qemu:
        issues.append("Missing qemu-system-x86_64 (needed for safe APFS guest VM)")

    free_gb = shutil.disk_usage(ROOT).free / (1024**3)
    print(f"  [{'OK' if free_gb >= (5 if args.skip_disk else 75) else 'WARN':4s}] free disk on {ROOT}: {free_gb:.1f} GiB")

    if args.images_dir:
        for fname in ("NON-HLOS.bin", "super_7.img"):
            p = args.images_dir / fname
            print(f"  [{'OK' if p.is_file() else 'MISS':4s}] 9008 image: {p}")
            if not p.is_file():
                issues.append(f"Missing 9008 firmware image: {p}")
    elif not args.skip_fw:
        fw_ok = args.fw_dir.is_dir() and any(args.fw_dir.rglob("*"))
        print(f"  [{'OK' if fw_ok else 'MISS':4s}] staged firmware dir: {args.fw_dir}")
        if not fw_ok:
            issues.append(f"No firmware staged at {args.fw_dir}; pass --images-dir <9008_image_dir>")

    k_ok = args.kernel.is_file()
    print(f"  [{'OK' if k_ok else 'MISS':4s}] kernel.macho: {args.kernel}")
    if not k_ok:
        issues.append(f"Missing kernel.macho: {args.kernel}")

    if args.skip_disk:
        for name in ("disk.img", "disk.json", "scratch-disk.img"):
            p = args.rootfs / name
            print(f"  [{'OK' if p.is_file() else 'MISS':4s}] cached rootfs: {p}")
            if not p.is_file():
                issues.append(f"--skip-disk requires existing {p}")
    else:
        a_ok = args.apple_cache.is_dir() and any(args.apple_cache.iterdir())
        print(f"  [{'OK' if a_ok else 'MISS':4s}] Apple 26C62 cache: {args.apple_cache}")
        if not a_ok:
            issues.append(f"Missing Apple 26C62 IPSW components in {args.apple_cache}")

    if args.turnip_bundle:
        tb_ok = args.turnip_bundle.is_dir()
        print(f"  [{'OK' if tb_ok else 'MISS':4s}] TurnipMetal.bundle: {args.turnip_bundle}")
        if not tb_ok:
            issues.append(f"Missing TurnipMetal.bundle: {args.turnip_bundle}")

    return issues


def run_step(label: str, cmd: list[str], env: dict[str, str]) -> None:
    print(f"\n=== {label} ===", flush=True)
    print("+", " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True, env=env)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--images-dir", type=Path, default=None, help="Unpacked ZUXOS 9008 image/ directory (NON-HLOS.bin + super_7.img)")
    p.add_argument("--bdwlan", type=Path, default=None, help="Optional board-specific bdwlan.elf override")
    p.add_argument("--fw-dir", type=Path, default=DEFAULT_FW_DIR, help="Firmware staging directory")
    p.add_argument("--skip-fw", action="store_true", help="Skip 9008 extraction and reuse --fw-dir")
    p.add_argument("--strict-fw-sha", action="store_true", help="Fail if extracted firmware SHA-256 differs from vendor-firmware.toml")
    p.add_argument("--kernel", type=Path, default=DEFAULT_KERNEL, help="CI-built kernel.macho")
    p.add_argument("--turnip-bundle", type=Path, default=None, help="Optional CI-built TurnipMetal.bundle")
    p.add_argument("--apple-cache", type=Path, default=DEFAULT_APPLE_CACHE)
    p.add_argument("--rootfs", type=Path, default=DEFAULT_ROOTFS)
    p.add_argument("--skip-disk", action="store_true", help="Reuse existing disk.img and root-inventory.json")
    p.add_argument("--v2-only", action="store_true", help="Only pack zero-flash out/zhiyu-v2.img")
    p.add_argument("--check", action="store_true", help="Run preflight checks only and exit")
    args = p.parse_args()

    issues = check_env(args)
    if args.check:
        if issues:
            print("\nPREFLIGHT FAILED:")
            for item in issues:
                print("  -", item)
            sys.exit(1)
        print("\nPREFLIGHT PASSED.")
        return
    if issues:
        for item in issues:
            print("ERROR:", item, file=sys.stderr)
        sys.exit(2)

    DEFAULT_TMP.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, TMPDIR=str(DEFAULT_TMP))

    # 1. Extract vendor firmware from unpacked ZUXOS 9008 images/ directory
    if args.images_dir and not args.skip_fw:
        cmd = [
            sys.executable,
            str(ROOT / "tools/extract-zuxos-fw.py"),
            "--images-dir", str(args.images_dir.resolve()),
            "--output", str(args.fw_dir.resolve()),
        ]
        if args.bdwlan:
            cmd += ["--bdwlan", str(args.bdwlan.resolve())]
        if args.strict_fw_sha:
            cmd.append("--strict-sha")
        run_step("1/3 Extract ZUXOS 9008 Vendor Firmware", cmd, env)
    else:
        print(f"\n=== 1/3 Reusing staged firmware at {args.fw_dir} ===")

    # 2. Build/repack APFS Project volume (+ System disk unless --skip-disk) & final.trustcache
    rootfs_cmd = [
        sys.executable,
        str(ROOT / "tools/build-rootfs.py"),
        "--work", str(args.rootfs.resolve()),
    ]
    if args.skip_disk:
        rootfs_cmd.append("--skip-disk")
    if args.turnip_bundle:
        rootfs_cmd += ["--turnip-bundle", str(args.turnip_bundle.resolve())]
    run_step("2/3 Build APFS Rootfs & Trustcache (QEMU/KVM)", rootfs_cmd, env)

    # 3. Link KC with CI kernel.macho + pack zhiyu-v2.img (+ zhiyu-boot-v4.img)
    boot_cmd = [
        sys.executable,
        str(ROOT / "tools/build-zhiyu.py"),
        "--kernel", str(args.kernel.resolve()),
        "--rootfs", str(args.rootfs.resolve()),
    ]
    if args.v2_only:
        boot_cmd.append("--v2-only")
    run_step("3/3 Link Kernel Collection & Pack Boot Images", boot_cmd, env)

    print("\n=== DONE (no partitions flashed) ===")
    print(f"  Zero-flash test: fastboot boot {ROOT / 'out/zhiyu-v2.img'}")
    if not args.v2_only:
        print(f"  Standalone boot: fastboot flash boot_a {ROOT / 'out/zhiyu-boot-v4.img'}")


if __name__ == "__main__":
    main()
