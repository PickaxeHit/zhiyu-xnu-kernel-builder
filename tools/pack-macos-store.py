#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Wrap a raw macOS APFS disk image into a SHNGDATA + SHNGEXT1 system-disk store
and optionally flash it safely via userspace fastbootd on your working OS slot.

Why two sparse images?
  NativeRamBlock (data-persist=2) expects block 0 of the `macos` partition to carry a
  valid `SHNGDATA` v1 header plus a `SHNGEXT1` extension with flags=5
  (`SELF_CONTAINED | SYSTEM`). Flashing a raw GPT/APFS `disk.img` leaves block 0
  zeroed, causing `header 1` / volatile RAM disk fallback with no root filesystem.

  1. `macos-store.simg` writes a zeroed block 0, the presence bitmap, and every
     non-zero 4 KiB page.
  2. `macos-store-header.simg` commits block 0 only after step 1 succeeds (leaving
     the rest of the partition DONT_CARE).

  Large sparse images should be flashed via userspace `fastbootd` (booted from
  whichever slot holds your working OS) rather than Lenovo's bootloader ABL.
"""
from __future__ import annotations

import argparse
import re
import struct
import subprocess
import sys
import time
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "image"))
import system_disk  # noqa: E402

EXPECTED_FLAGS = system_disk.SELF_CONTAINED | system_disk.SYSTEM  # 1 | 4 = 5
PAGE = system_disk.PAGE
MIB = system_disk.MIB
SPARSE_MAGIC = system_disk.SPARSE_MAGIC


def parse_size(value: str) -> int:
    text = value.strip()
    if text.lower().startswith("0x"):
        return int(text, 16)
    return int(text, 10)


def validate_slot(slot: str, label: str) -> str:
    s = slot.strip().lower()
    if s not in ("a", "b"):
        raise ValueError(f"{label} must be 'a' or 'b', got {slot!r}")
    return s


def fastboot_getvar(serial: str | None, var: str) -> str:
    cmd = ["fastboot"]
    if serial:
        cmd += ["-s", serial]
    cmd += ["getvar", var]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    combined = (res.stdout + "\n" + res.stderr).strip()
    if res.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)} failed (rc={res.returncode}): {combined}")
    pattern = re.compile(rf"^{re.escape(var)}:\s*(.+)$", re.MULTILINE)
    m = pattern.search(combined)
    if not m:
        raise RuntimeError(f"Could not parse '{var}' from fastboot output:\n{combined}")
    return m.group(1).strip()


def verify_header_image(header_path: Path, expected_pages: int | None = None,
                        expected_present: int | None = None,
                        expected_partition_bytes: int | None = None) -> dict:
    if not header_path.is_file():
        raise FileNotFoundError(f"Header image not found: {header_path}")
    with header_path.open("rb") as f:
        sparse_hdr = f.read(28)
        chunk_hdr = f.read(12)
        block = f.read(PAGE)
    if len(sparse_hdr) != 28 or len(chunk_hdr) != 12 or len(block) != PAGE:
        raise ValueError(f"{header_path}: truncated sparse header image")

    magic, maj, minv, fhdr_sz, chdr_sz, bsz, total_blocks, chunks, _csum = struct.unpack(
        "<IHHHHIIII", sparse_hdr
    )
    if (magic, maj, fhdr_sz, chdr_sz, bsz) != (SPARSE_MAGIC, 1, 28, 12, PAGE):
        raise ValueError(
            f"{header_path}: unexpected sparse header magic=0x{magic:08x} v={maj}.{minv} "
            f"fhdr={fhdr_sz} chdr={chdr_sz} blk={bsz}"
        )
    if chunks != 2:
        raise ValueError(f"{header_path}: expected 2 sparse chunks, got {chunks}")

    ctype, _cresv, cblocks, ctotal = struct.unpack("<HHII", chunk_hdr)
    if ctype != system_disk.RAW or cblocks != 1 or ctotal != 12 + PAGE:
        raise ValueError(
            f"{header_path}: chunk 0 must be 1 RAW 4 KiB block (got type=0x{ctype:x} blocks={cblocks})"
        )

    if expected_partition_bytes is not None:
        exp_blocks = expected_partition_bytes // PAGE
        if total_blocks != exp_blocks:
            raise ValueError(
                f"{header_path}: sparse total_blocks={total_blocks} does not match "
                f"partition blocks={exp_blocks}"
            )

    smagic, sver, shlen, spages, sseed, sgen, scrc = struct.unpack_from("<8sIIQ32sII", block, 0)
    if (smagic, sver, shlen) != (b"SHNGDATA", 1, 64):
        raise ValueError(f"{header_path}: invalid SHNGDATA header magic={smagic!r} ver={sver} len={shlen}")
    calc_crc = zlib.crc32(block[:60]) & 0xFFFFFFFF
    if scrc != calc_crc:
        raise ValueError(f"{header_path}: SHNGDATA CRC mismatch (stored=0x{scrc:08x}, calc=0x{calc_crc:08x})")

    emagic, eflags, eresv, epresent = struct.unpack_from("<8sIIQ", block, 64)
    (ecrc,) = struct.unpack_from("<I", block, 124)
    if emagic != b"SHNGEXT1":
        raise ValueError(f"{header_path}: invalid extension magic={emagic!r}")
    calc_ecrc = zlib.crc32(block[:60] + block[64:124]) & 0xFFFFFFFF
    if ecrc != calc_ecrc:
        raise ValueError(f"{header_path}: SHNGEXT1 CRC mismatch (stored=0x{ecrc:08x}, calc=0x{calc_ecrc:08x})")
    if (eflags & EXPECTED_FLAGS) != EXPECTED_FLAGS:
        raise ValueError(
            f"{header_path}: unexpected SHNGEXT1 flags={eflags} (expected {EXPECTED_FLAGS} = SELF_CONTAINED|SYSTEM)"
        )

    if expected_pages is not None and spages != expected_pages:
        raise ValueError(f"{header_path}: pages={spages} != expected {expected_pages}")
    if expected_present is not None and epresent != expected_present:
        raise ValueError(f"{header_path}: present={epresent} != expected {expected_present}")

    expected_seed = system_disk.logical_hash(spages * PAGE, [])
    actual_seed = sseed.hex()
    if actual_seed != expected_seed:
        raise ValueError(
            f"{header_path}: seed mismatch (header={actual_seed[:16]}..., expected={expected_seed[:16]}...)"
        )

    return {
        "total_blocks": total_blocks,
        "pages": spages,
        "generation": sgen,
        "flags": eflags,
        "reserved": eresv,
        "present": epresent,
        "seed": actual_seed,
        "seed_tag": actual_seed[:8],
        "crc_ok": True,
        "ext_crc_ok": True,
    }


def flash_cmd(serial: str | None, args: list[str]) -> None:
    cmd = ["fastboot"]
    if serial:
        cmd += ["-s", serial]
    cmd += args
    print(f"+ {' '.join(cmd)}", flush=True)
    res = subprocess.run(cmd, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"Command failed with exit code {res.returncode}: {' '.join(cmd)}")


def do_flash(serial: str | None, store_simg: Path, header_simg: Path,
             boot_img: Path | None, working_slot: str | None,
             macos_slot: str | None, reboot_macos: bool) -> None:
    if not store_simg.is_file():
        raise FileNotFoundError(f"Store image not found: {store_simg}")
    if not header_simg.is_file():
        raise FileNotFoundError(f"Header image not found: {header_simg}")

    is_userspace = fastboot_getvar(serial, "is-userspace").lower()
    current_slot = fastboot_getvar(serial, "current-slot").lower()
    part_size_str = fastboot_getvar(serial, "partition-size:macos")
    part_bytes = parse_size(part_size_str)

    print(f"fastbootd check: is-userspace={is_userspace}, current-slot={current_slot}, "
          f"partition-size:macos={part_size_str} ({part_bytes} bytes)")

    if is_userspace != "yes":
        raise RuntimeError(
            "Device is NOT in userspace fastbootd (is-userspace != yes). "
            "Boot into fastbootd from your working OS slot first to avoid Lenovo ABL bugs."
        )
    if working_slot is not None:
        ws = validate_slot(working_slot, "--working-slot")
        if current_slot != ws:
            raise RuntimeError(
                f"Device current-slot is '{current_slot}', expected working slot '{ws}'."
            )

    target_slot: str | None = None
    if macos_slot is not None:
        target_slot = validate_slot(macos_slot, "--macos-slot")
        if target_slot == current_slot:
            raise RuntimeError(
                f"--macos-slot '{target_slot}' matches the currently active fastbootd slot '{current_slot}'. "
                "Refusing to overwrite your active working OS slot."
            )

    if boot_img is not None and target_slot is None:
        raise RuntimeError("--flash-boot requires --macos-slot (a or b) so the active OS slot is not overwritten.")
    if reboot_macos and target_slot is None:
        raise RuntimeError("--reboot-macos requires --macos-slot (a or b).")

    info = verify_header_image(header_simg, expected_partition_bytes=part_bytes)
    required_bytes = (1 + system_disk.bitmap_blocks(info["pages"]) + info["pages"]) * PAGE
    if required_bytes > part_bytes:
        raise RuntimeError(
            f"Store requires {required_bytes} bytes, exceeding partition-size:macos={part_bytes}"
        )

    if boot_img is not None:
        if not boot_img.is_file():
            raise FileNotFoundError(f"Boot image not found: {boot_img}")
        flash_cmd(serial, ["flash", f"boot_{target_slot}", str(boot_img)])

    print("\n=== Step 1/2: Flashing macos store data (zeroed header + bitmap + non-zero pages) ===", flush=True)
    flash_cmd(serial, ["flash", "macos", str(store_simg)])

    print("\n=== Step 2/2: Committing SHNGDATA + SHNGEXT1 header to block 0 ===", flush=True)
    flash_cmd(serial, ["flash", "macos", str(header_simg)])

    if reboot_macos:
        print(f"\n=== Switching active slot to '{target_slot}' and rebooting ===", flush=True)
        flash_cmd(serial, ["set_active", target_slot])
        flash_cmd(serial, ["reboot"])
    else:
        hint = target_slot if target_slot else "<macos_slot>"
        print(f"\nFlash complete. Next: fastboot set_active {hint} && fastboot reboot")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Wrap raw disk.img into SHNGDATA+SHNGEXT1 sparse store images and optionally flash via fastbootd."
    )
    parser.add_argument("--disk", type=Path, default=ROOT / "out/rootfs/disk.img",
                        help="Path to raw 64+ GiB APFS disk.img")
    parser.add_argument("--out-dir", type=Path, default=ROOT / "out/rootfs",
                        help="Output directory for macos-store.simg and macos-store-header.simg")
    parser.add_argument("--partition-bytes", type=str, default=None,
                        help="Exact byte size of the macos partition (decimal or 0x hex)")
    parser.add_argument("--query-fastboot", action="store_true",
                        help="Query partition-size:macos from a connected fastboot/fastbootd device")
    parser.add_argument("--serial", "-s", type=str, default=None,
                        help="Fastboot device serial number")
    parser.add_argument("--force", action="store_true",
                        help="Overwrite existing macos-store.simg / macos-store-header.simg")
    parser.add_argument("--verify-only", action="store_true",
                        help="Only verify an existing macos-store-header.simg without rebuilding")
    parser.add_argument("--flash", action="store_true",
                        help="Safely flash both sparse images via userspace fastbootd (is-userspace: yes)")
    parser.add_argument("--working-slot", type=str, default=None,
                        help="With --flash, verify current-slot matches the slot holding your working OS (a or b)")
    parser.add_argument("--macos-slot", type=str, default=None,
                        help="Target slot for macOS boot image / reboot (a or b); must differ from active fastbootd slot")
    parser.add_argument("--flash-boot", type=Path, default=None,
                        help="With --flash and --macos-slot, flash this standalone boot-v4 image to boot_<macos_slot> first")
    parser.add_argument("--reboot-macos", action="store_true",
                        help="With --flash and --macos-slot, switch active slot to <macos_slot> and reboot after success")
    args = parser.parse_args()

    out_dir = args.out_dir.resolve()
    store_simg = out_dir / "macos-store.simg"
    header_simg = out_dir / "macos-store-header.simg"

    part_bytes: int | None = None
    if args.partition_bytes:
        part_bytes = parse_size(args.partition_bytes)
    elif args.query_fastboot or (args.flash and not args.verify_only):
        size_str = fastboot_getvar(args.serial, "partition-size:macos")
        part_bytes = parse_size(size_str)
        print(f"Queried partition-size:macos = {size_str} ({part_bytes} bytes)")

    if args.verify_only:
        info = verify_header_image(header_simg, expected_partition_bytes=part_bytes)
        print(f"VERIFIED {header_simg}:")
        print(f"  pages={info['pages']} present={info['present']} total_blocks={info['total_blocks']}")
        print(f"  flags={info['flags']} (SELF_CONTAINED|SYSTEM) generation={info['generation']}")
        print(f"  seed_tag={info['seed_tag']} seed={info['seed']}")
        print(f"  crc_ok={info['crc_ok']} ext_crc_ok={info['ext_crc_ok']}")
        if args.flash:
            do_flash(
                args.serial, store_simg, header_simg, args.flash_boot,
                args.working_slot, args.macos_slot, args.reboot_macos,
            )
        return

    if not args.disk.is_file():
        raise SystemExit(f"ERROR: disk image not found: {args.disk}")
    if part_bytes is None:
        raise SystemExit(
            "ERROR: supply --partition-bytes (e.g. 0x19007FB000) or --query-fastboot so sparse images match the partition."
        )

    logical = args.disk.stat().st_size
    if logical % MIB or logical < 64 * 1024 * MIB:
        raise SystemExit(f"ERROR: disk.img must be whole MiB and >= 64 GiB (got {logical} bytes)")
    pages = logical // PAGE
    bb = system_disk.bitmap_blocks(pages)
    store_blocks = 1 + bb + pages
    part_blocks = part_bytes // PAGE
    if store_blocks > part_blocks:
        raise SystemExit(
            f"ERROR: wrapped store needs {store_blocks} blocks ({store_blocks * PAGE} bytes), "
            f"but macos partition has only {part_blocks} blocks ({part_bytes} bytes)"
        )

    print(f"Disk: {args.disk} ({logical} bytes, {pages} pages)")
    print(f"Store layout: 1 header + {bb} bitmap + {pages} data = {store_blocks} blocks "
          f"(partition has {part_blocks} blocks, {(part_blocks - store_blocks) * PAGE // MIB} MiB headroom)")

    out_dir.mkdir(parents=True, exist_ok=True)
    for p in (store_simg, header_simg):
        if p.exists():
            if args.force:
                p.unlink()
            else:
                raise SystemExit(f"ERROR: {p} already exists (pass --force to overwrite)")

    t0 = time.time()
    print(f"Building {store_simg} ...", flush=True)
    out_pages, present, meta_sha = system_disk.store_image(str(args.disk), str(store_simg), part_bytes)
    print(f"Built {store_simg} in {time.time() - t0:.1f}s: pages={out_pages} present={present} "
          f"size={store_simg.stat().st_size} bytes meta_sha256={meta_sha}")

    system_disk.store_header_image(str(header_simg), part_bytes, out_pages, present)
    info = verify_header_image(
        header_simg,
        expected_pages=out_pages,
        expected_present=present,
        expected_partition_bytes=part_bytes,
    )
    print(f"Verified {header_simg} ({header_simg.stat().st_size} bytes):")
    print(f"  SHNGDATA ver=1 pages={info['pages']} gen={info['generation']} seed_tag={info['seed_tag']} crc_ok=True")
    print(f"  SHNGEXT1 flags={info['flags']} (SELF_CONTAINED|SYSTEM) present={info['present']} ext_crc_ok=True")

    if args.flash:
        do_flash(
            args.serial, store_simg, header_simg, args.flash_boot,
            args.working_slot, args.macos_slot, args.reboot_macos,
        )
    else:
        print("\nNext steps (safe fastbootd flash via your working OS slot):")
        print("  fastboot getvar current-slot   # confirm <working_slot> (e.g. a or b)")
        print("  fastboot set_active <working_slot> && fastboot reboot fastboot")
        print(f"  python3 tools/pack-macos-store.py --verify-only --flash --out-dir {out_dir} "
              "--working-slot <working_slot> --macos-slot <macos_slot> --reboot-macos")


if __name__ == "__main__":
    main()
