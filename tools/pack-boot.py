#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Pack bare-metal zhiyu-xnu-shim + ZHYB payload bundle into a bootable Android v4 image.

Modes:
  --mode ram       : `fastboot boot` zero-flash RAM image (shim as --kernel, ZHYB as --ramdisk).
                     Best for development & M1 bring-up; touches zero partitions on UFS.
  --mode appended  : Single self-contained ARM64 Image with ZHYB appended right after shim BSS
                     (header image_size patched), then wrapped with mkbootimg v4 + optional AVB.
"""
import argparse
import hashlib
import struct
import subprocess
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DTB = ROOT / "out/zhiyu.hw.dtb"
ZHYB_MAGIC = 0x4259485A  # "ZHYB"
ZHYB_VER = 1
ZHYB_FLAG_KC_LZ4 = 1 << 0
ZHYB_HDR_BYTES = 48 + 1024
DEFAULT_AVB_KEY = ROOT / "out/avb-test-key.pem"
AVB_FOOTER_RESERVE = 65536


def write_v2_boot(kernel: bytes, ramdisk: bytes, dtb: bytes, cmdline: bytes) -> bytes:
    page = 4096
    ka, ra, tags, da = 0x80008000, 0x82000000, 0x81e00000, 0x81f00000
    version = (15 << 18) | (0 << 11) | ((2025 - 2000) << 4) | 6
    hdr = bytearray(page)
    struct.pack_into("<8s10I", hdr, 0, b"ANDROID!", len(kernel), ka, len(ramdisk), ra, 0, 0, tags, page, 2, version)
    hdr[64:64 + len(cmdline)] = cmdline
    digest = hashlib.sha1()
    for part in (kernel, ramdisk, b"", b"", dtb):
        digest.update(part)
        digest.update(struct.pack("<I", len(part)))
    hdr[576:596] = digest.digest()
    struct.pack_into("<IIQ", hdr, 1644, 1660, len(dtb), da)
    out = bytearray(hdr)
    for part in (kernel, ramdisk, dtb):
        if part:
            out += part + bytes((-len(part)) % page)
    return bytes(out)


def build_bundle(kernel: Path, adt: Path, cmdline: str,
                 seed: Path | None, trust: Path | None,
                 addon: Path | None, policy: Path | None,
                 compress_kernel: str = "none") -> bytes:
    raw_kdata = kernel.read_bytes()
    flags = 0
    raw_klen = 0
    if compress_kernel == "lz4":
        res = subprocess.run(
            ["/usr/bin/lz4", "-9", "-BI", "--no-frame-crc", "--content-size", "-c", str(kernel)],
            check=True, capture_output=True,
        )
        kdata = res.stdout
        flags = ZHYB_FLAG_KC_LZ4
        raw_klen = len(raw_kdata)
        print(f"  LZ4 kernel: {raw_klen / 1048576:.2f} MiB -> {len(kdata) / 1048576:.2f} MiB")
    else:
        kdata = raw_kdata
    adata = adt.read_bytes()
    sdata = seed.read_bytes() if seed else b""
    tdata = trust.read_bytes() if trust else b""
    gdata = addon.read_bytes() if addon else b""
    pdata = policy.read_bytes() if policy else b""

    cmd_bytes = cmdline.encode("ascii")
    if len(cmd_bytes) >= 1024:
        raise SystemExit(f"command line too long ({len(cmd_bytes)} >= 1024)")
    cmd_padded = cmd_bytes + b"\0" * (1024 - len(cmd_bytes))

    hdr = struct.pack(
        "<12I",
        ZHYB_MAGIC,
        ZHYB_VER,
        flags,
        ZHYB_HDR_BYTES,
        len(kdata),
        len(adata),
        len(sdata),
        len(tdata),
        len(gdata),
        len(pdata),
        raw_klen,
        0,
    ) + cmd_padded
    assert len(hdr) == ZHYB_HDR_BYTES
    return hdr + kdata + adata + sdata + tdata + gdata + pdata


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--shim", type=Path, default=ROOT / "out/zhiyu-xnu-shim.bin")
    p.add_argument("--kernel", type=Path, required=True, help="linked XNU kernel collection Mach-O")
    p.add_argument("--adt", type=Path, required=True, help="generated zhiyu.adt")
    p.add_argument("--seed", type=Path, default=None, help="optional PackedRAMDisk data seed")
    p.add_argument("--trust", type=Path, default=None, help="optional packed TrustCache blob")
    p.add_argument("--addon", type=Path, default=None, help="optional GpuAddon blob")
    p.add_argument("--policy", type=Path, default=None, help="optional RootPolicies blob")
    p.add_argument("--cmdline", default=None, help="override XNU boot-args (default: boards/zhiyu/board.toml m1_kernel_args)")
    p.add_argument("--dtb", type=Path, default=DEFAULT_DTB, help="DTB for v2-ram mode")
    p.add_argument("--compress-kernel", choices=("none", "lz4"), default="none", help="compress kernel Mach-O inside ZHYB")
    p.add_argument("--avb-key", type=Path, default=DEFAULT_AVB_KEY, help="AVB RSA-4096 signing key for boot-v4 mode")
    p.add_argument("--mode", choices=("ram", "v2-ram", "appended", "boot-v4"), default="v2-ram")
    p.add_argument("--output", "-o", type=Path, required=True)
    args = p.parse_args()

    board = tomllib.loads((ROOT / "boards/zhiyu/board.toml").read_text())
    cmdline = args.cmdline if args.cmdline is not None else " ".join(board["boot"]["m1_kernel_args"])

    shim_raw = bytearray(args.shim.read_bytes())
    if len(shim_raw) < 64 or shim_raw[56:60] != b"ARMd":
        raise SystemExit(f"{args.shim}: not a valid ARM64 Linux Image header")
    shim_image_size, = struct.unpack_from("<Q", shim_raw, 16)
    if shim_image_size < len(shim_raw):
        raise SystemExit(f"{args.shim}: invalid image_size {shim_image_size:#x} < file size {len(shim_raw):#x}")

    bundle = build_bundle(
        args.kernel, args.adt, cmdline, args.seed, args.trust, args.addon, args.policy,
        compress_kernel=args.compress_kernel,
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(dir=args.output.parent) as td:
        tmp = Path(td)
        if args.mode == "v2-ram":
            img = write_v2_boot(bytes(shim_raw), bundle, args.dtb.read_bytes(), b"zhiyu.xnu=1")
            args.output.write_bytes(img)
        elif args.mode == "ram":
            ramdisk = tmp / "zhiyu.zhyb"
            ramdisk.write_bytes(bundle)
            subprocess.run([
                "mkbootimg",
                "--header_version", "4",
                "--pagesize", str(board["boot"]["pagesize"]),
                "--kernel", str(args.shim),
                "--ramdisk", str(ramdisk),
                "--cmdline", "zhiyu.xnu=1",
                "--output", str(args.output),
            ], check=True)
        elif args.mode == "boot-v4":
            boot_bytes = int(board["boot"]["boot_bytes"])
            os_version = str(board["boot"].get("os_version", "15"))
            os_patch = str(board["boot"].get("os_patch", "2025-06-05"))
            if not args.avb_key.is_file():
                if args.avb_key == DEFAULT_AVB_KEY:
                    args.avb_key.parent.mkdir(parents=True, exist_ok=True)
                    subprocess.run(
                        ["/usr/bin/openssl", "genrsa", "-out", str(args.avb_key), "4096"],
                        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    )
                    print(f"  Generated local AVB test key: {args.avb_key}")
                else:
                    raise SystemExit(f"AVB key not found: {args.avb_key}")
            combined = bytearray(shim_raw) + bytes(shim_image_size - len(shim_raw)) + bundle
            new_size = (len(combined) + 4095) & ~4095
            combined += bytes(new_size - len(combined))
            struct.pack_into("<Q", combined, 16, new_size)
            img = tmp / "shim-with-bundle.bin"
            img.write_bytes(combined)
            boot_img = tmp / "boot.img"
            subprocess.run([
                "/usr/bin/mkbootimg",
                "--header_version", "4",
                "--pagesize", str(board["boot"]["pagesize"]),
                "--kernel", str(img),
                "--cmdline", "zhiyu.xnu=1",
                "--output", str(boot_img),
            ], check=True)
            raw_boot_size = boot_img.stat().st_size
            max_raw = boot_bytes - AVB_FOOTER_RESERVE
            if raw_boot_size > max_raw:
                raise SystemExit(
                    f"boot-v4 raw image too large: {raw_boot_size} > {max_raw} "
                    f"(boot_bytes={boot_bytes}, avb_reserve={AVB_FOOTER_RESERVE})"
                )
            subprocess.run([
                "/usr/bin/avbtool", "add_hash_footer",
                "--image", str(boot_img),
                "--partition_name", "boot",
                "--partition_size", str(boot_bytes),
                "--algorithm", "SHA256_RSA4096",
                "--key", str(args.avb_key),
                "--prop", f"com.android.build.boot.os_version:{os_version}",
                "--prop", f"com.android.build.boot.security_patch:{os_patch}",
            ], check=True, stdout=subprocess.DEVNULL)
            subprocess.run([
                "/usr/bin/avbtool", "verify_image",
                "--image", str(boot_img),
                "--key", str(args.avb_key),
            ], check=True, stdout=subprocess.DEVNULL)
            boot_img.replace(args.output)
            print(f"  AVB-signed boot-v4: raw {raw_boot_size / 1048576:.2f} MiB -> padded {boot_bytes / 1048576:.2f} MiB")
        else:
            # Pad shim binary to __bss_end (shim_image_size) so BSS zeroing never touches ZHYB.
            combined = bytearray(shim_raw) + bytes(shim_image_size - len(shim_raw)) + bundle
            new_size = (len(combined) + 4095) & ~4095
            combined += bytes(new_size - len(combined))
            struct.pack_into("<Q", combined, 16, new_size)
            img = tmp / "shim-with-bundle.bin"
            img.write_bytes(combined)
            subprocess.run([
                "mkbootimg",
                "--header_version", "4",
                "--pagesize", str(board["boot"]["pagesize"]),
                "--kernel", str(img),
                "--cmdline", "zhiyu.xnu=1",
                "--output", str(args.output),
            ], check=True)

    print(f"Packed {args.output} ({args.output.stat().st_size / 1048576:.2f} MiB, mode={args.mode})")
    print(f"  XNU boot-args: {cmdline}")
    if args.mode == "boot-v4":
        print(f"  Flash slot A: fastboot flash boot_a {args.output}")
    else:
        print(f"  Test zero-flash: fastboot boot {args.output}")


if __name__ == "__main__":
    main()
