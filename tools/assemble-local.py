#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Zero-compile local assembler for Lenovo TB378FC (zhiyu) macOS 27.3 (26C62) images.

Combines:
  1. CI release bundle (kernel.macho, prebuilt kext objects, zhiyu-xnu-shim.bin,
     userland stack, TurnipMetal.bundle, static APFS host tools + apfs.ko)
  2. Stock Lenovo ZUXOS 9008 unpacked image/ directory (NON-HLOS.bin + super_7.img)
  3. Official Apple macOS 27.3 (26C62) IPSW components (auto-fetched via fetch-inputs.py)

Requires ZERO local compilation (no clang, no gcc, no make, no Xcode, no SDK, no KDK,
no XNU source tree, no Docker). Only Python, debugfs, liblzfse1, QEMU/KVM, busybox-static,
and fastboot are needed. Never flashes any partition automatically.
"""
from __future__ import annotations

import argparse
import ctypes.util
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_KERNEL = ROOT / "out/ci-kernel-26C62/kernel.macho"
LEGACY_KERNEL = ROOT / "prebuilt/kernel/kernel.macho"
DEFAULT_FW_DIR = ROOT / ".sources/vendor-fw-zhiyu"
DEFAULT_APPLE_ROOT = ROOT / ".sources/inputs/apple"
DEFAULT_APPLE_CACHE = DEFAULT_APPLE_ROOT / "26C62"
DEFAULT_BASE_KC = ROOT / "out/desktop_collection_26C62.bin"
DEFAULT_ROOTFS = ROOT / "out/rootfs"
DEFAULT_KEXTS = ROOT / "out/kext-build/kexts"
DEFAULT_SHIM = ROOT / "out/zhiyu-xnu-shim.bin"
DEFAULT_GUEST = ROOT / ".sources/apfs-guest"
DEFAULT_TMP = ROOT / "out/tmp"


def resolve_kernel(cli_kernel: Path | None) -> Path:
    if cli_kernel is not None:
        return cli_kernel
    if DEFAULT_KERNEL.is_file():
        return DEFAULT_KERNEL
    if LEGACY_KERNEL.is_file():
        return LEGACY_KERNEL
    return DEFAULT_KERNEL


def has_lzfse() -> bool:
    return bool(ctypes.util.find_library("lzfse"))


def strip_proxy_env(base: dict[str, str]) -> dict[str, str]:
    env = dict(base)
    for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
        env.pop(k, None)
    return env


def check_env(args: argparse.Namespace) -> list[str]:
    issues: list[str] = []
    print("=== Preflight Environment Check (zero-compile local assembly) ===")

    for tool in ("python3", "debugfs", "dpkg-deb", "fastboot"):
        path = shutil.which(tool)
        print(f"  [{'OK' if path else 'MISS':4s}] tool: {tool} -> {path or 'not found'}")
        if not path:
            issues.append(f"Missing required tool: {tool}")

    lzfse_ok = has_lzfse()
    print(f"  [{'OK' if lzfse_ok else 'WARN':4s}] liblzfse -> {'found' if lzfse_ok else 'not on loader path (install liblzfse1 or set LD_LIBRARY_PATH)'}")

    qemu = shutil.which("qemu-system-x86_64")
    kvm = Path("/dev/kvm").exists() and os.access("/dev/kvm", os.R_OK | os.W_OK)
    print(f"  [{'OK' if qemu else 'MISS':4s}] qemu-system-x86_64 -> {qemu or 'not found'}")
    print(f"  [{'OK' if kvm else 'WARN':4s}] /dev/kvm -> {'rw' if kvm else 'missing or no rw (will be slow)'}")
    if not qemu:
        issues.append("Missing qemu-system-x86_64 (needed for safe APFS guest VM)")

    free_gb = shutil.disk_usage(ROOT).free / (1024**3)
    need_gb = 5 if args.skip_disk else 60
    print(f"  [{'OK' if free_gb >= need_gb else 'WARN':4s}] free disk on {ROOT}: {free_gb:.1f} GiB (recommended >= {need_gb} GiB)")

    if args.images_dir and not args.skip_fw:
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

    kernel = resolve_kernel(args.kernel)
    print(f"  [{'OK' if kernel.is_file() else 'MISS':4s}] CI kernel.macho: {kernel}")
    if not kernel.is_file():
        issues.append(f"Missing kernel.macho: {kernel}")

    if args.skip_compile:
        kexts_ok = (DEFAULT_KEXTS / "Sm8750Gpu.json").is_file()
        print(f"  [{'OK' if kexts_ok else 'MISS':4s}] CI prebuilt kexts: {DEFAULT_KEXTS}")
        if not kexts_ok:
            issues.append(f"Missing CI prebuilt kexts at {DEFAULT_KEXTS}; download CI release bundle or pass --compile-local")
        shim_ok = DEFAULT_SHIM.is_file()
        print(f"  [{'OK' if shim_ok else 'MISS':4s}] CI prebuilt shim: {DEFAULT_SHIM}")
        if not shim_ok:
            issues.append(f"Missing CI prebuilt shim: {DEFAULT_SHIM}")

    if args.skip_disk:
        for name in ("disk.img", "disk.json", "scratch-disk.img"):
            p = args.rootfs / name
            print(f"  [{'OK' if p.is_file() else 'MISS':4s}] cached rootfs: {p}")
            if not p.is_file():
                issues.append(f"--skip-disk requires existing {p}")
    else:
        a_ok = (args.apple_cache / "141-78788-086.dmg").is_file()
        print(f"  [{'OK' if a_ok else 'INFO':4s}] Apple 26C62 cache: {args.apple_cache}{' (will auto-fetch)' if not a_ok else ''}")
        if not a_ok and not args.fetch_apple:
            issues.append(f"Missing Apple 26C62 DMGs in {args.apple_cache}; pass --fetch-apple")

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
    p.add_argument("--kernel", type=Path, default=None, help="CI-built kernel.macho (default: out/ci-kernel-26C62/kernel.macho)")
    p.add_argument("--turnip-bundle", type=Path, default=None, help="Optional CI-built TurnipMetal.bundle")
    p.add_argument("--apple-cache", type=Path, default=DEFAULT_APPLE_CACHE)
    p.add_argument("--fetch-apple", action="store_true", help="Auto-download & decrypt missing Apple 26C62 IPSW members via fetch-inputs.py")
    p.add_argument("--no-proxy", action="store_true", help="Disable HTTP/HTTPS/ALL proxy when downloading Apple rootfs")
    p.add_argument("--rootfs", type=Path, default=DEFAULT_ROOTFS)
    p.add_argument("--user", default="zhiyu", help="Local macOS account username for fresh rootfs")
    p.add_argument("--password", default="zhiyu", help="Local macOS account password for fresh rootfs")
    p.add_argument("--skip-disk", action="store_true", help="Reuse existing disk.img and root-inventory.json")
    p.add_argument("--compile-local", dest="skip_compile", action="store_false", default=True,
                   help="Compile kexts and shim locally instead of using CI prebuilt artifacts (requires XNU_SRC + macOS SDK + clang)")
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
    apple_env = strip_proxy_env(env) if args.no_proxy else env
    kernel = resolve_kernel(args.kernel)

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
        run_step("1/5 Extract ZUXOS 9008 Vendor Firmware", cmd, env)
    else:
        print(f"\n=== 1/5 Reusing staged firmware at {args.fw_dir} ===")

    # 2. Fetch Apple 26C62 IPSW components & decompress kernelcache base
    if args.fetch_apple and (not (args.apple_cache / "141-78788-086.dmg").is_file() or not (args.apple_cache / "kernelcache.release.mac17j").is_file()):
        apple_root = args.apple_cache.resolve().parent
        run_step(
            "2/5 Fetch & Decrypt Apple 26C62 IPSW Components",
            [sys.executable, str(ROOT / "tools/fetch-inputs.py"), "fetch",
             "--lock", str(ROOT / "pins/apple.lock.toml"),
             "--cache", str(apple_root), "--jobs", "8"],
            apple_env,
        )
    if not DEFAULT_BASE_KC.is_file():
        kc_im4p = args.apple_cache / "kernelcache.release.mac17j"
        pin = tomllib.loads((ROOT / "pins/kernel-build.lock.toml").read_text())["desktop_collection"]["sha256"]
        DEFAULT_BASE_KC.parent.mkdir(parents=True, exist_ok=True)
        run_step(
            "2/5 Decompress Apple kernelcache.release.mac17j",
            [sys.executable, str(ROOT / "tools/build-support/decompress-kernelcache.py"),
             str(kc_im4p), str(DEFAULT_BASE_KC), "--sha256", pin],
            env,
        )

    # 3. Ensure pinned APFS guest kernel is staged (no local compilation)
    guest_lock = tomllib.loads((ROOT / "pins/image-tools.lock.toml").read_text())["guest"]
    guest_vmlinuz = DEFAULT_GUEST / "root/boot" / f"vmlinuz-{guest_lock['release']}"
    if not guest_vmlinuz.is_file():
        run_step(
            "3/5 Fetch APFS Guest Kernel (QEMU/KVM)",
            [sys.executable, str(ROOT / "tools/fetch-apfs-guest.py"), "--dest", str(DEFAULT_GUEST)],
            env,
        )
    else:
        print(f"\n=== 3/5 Reusing APFS guest kernel at {guest_vmlinuz} ===")

    # 4. Build/repack APFS Project volume (+ System disk unless --skip-disk) & final.trustcache
    rootfs_cmd = [
        sys.executable,
        str(ROOT / "tools/build-rootfs.py"),
        "--work", str(args.rootfs.resolve()),
        "--user", args.user,
        "--password", args.password,
    ]
    if args.skip_disk:
        rootfs_cmd.append("--skip-disk")
    if args.turnip_bundle:
        rootfs_cmd += ["--turnip-bundle", str(args.turnip_bundle.resolve())]
    run_step("4/5 Assemble APFS Rootfs & Trustcache (QEMU/KVM, no compile)", rootfs_cmd, env)

    # 5. Link KC with CI kernel + CI kexts + pack zhiyu-v2.img (+ zhiyu-boot-v4.img)
    boot_cmd = [
        sys.executable,
        str(ROOT / "tools/build-zhiyu.py"),
        "--kernel", str(kernel.resolve()),
        "--base-kc", str(DEFAULT_BASE_KC.resolve()),
        "--rootfs", str(args.rootfs.resolve()),
    ]
    if args.skip_compile:
        boot_cmd += ["--skip-compile", "--prebuilt-shim"]
    if args.v2_only:
        boot_cmd.append("--v2-only")
    run_step("5/5 Link Kernel Collection & Pack Boot Images (no compile)", boot_cmd, env)

    print("\n=== DONE (no partitions flashed) ===")
    print(f"  Zero-flash test: fastboot boot {ROOT / 'out/zhiyu-v2.img'}")
    if not args.v2_only:
        print(f"  Standalone boot: fastboot flash boot_a {ROOT / 'out/zhiyu-boot-v4.img'}")


if __name__ == "__main__":
    main()
