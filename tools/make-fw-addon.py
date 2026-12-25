#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Pack Lenovo TB378FC (zhiyu) vendor firmware blobs into an NGPUADD2 zlib addon container.

Carried by ZHYB's addon slot -> mapped by zhiyu-xnu-shim into /chosen/memory-map/GpuAddon
so kernel drivers (Sm8750Gpu, Sm8750Wifi, Sm8750Video, ZhiyuTouch, ZhiyuAudio, Sm8750Sensors)
load firmware directly in-kernel at boot without any userspace firmware daemon.
"""
from __future__ import annotations

import argparse
import hashlib
import struct
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MAGIC = b"NGPUADD2"


def pad8(data: bytes) -> bytes:
    return data + bytes((-len(data)) % 8)


def pack_addon(fw_root: Path, out_path: Path, level: int = 6) -> None:
    files = sorted(p for p in fw_root.rglob("*") if p.is_file())
    if not files:
        raise SystemExit(f"No firmware files found under {fw_root}")

    entries = bytearray()
    total_raw = 0
    for path in files:
        rel = path.relative_to(fw_root).as_posix()
        raw = path.read_bytes()
        stream = zlib.compress(raw, level)
        name_bytes = rel.encode("utf-8") + b"\x00"
        if len(name_bytes) > 160:
            raise SystemExit(f"Firmware path too long (>160): {rel}")
        entries += struct.pack("<IIQQ", len(name_bytes), 0o444, len(raw), len(stream))
        entries += pad8(name_bytes)
        entries += pad8(stream)
        total_raw += len(raw)
        print(f"  + {rel:36s} {len(raw):8d} -> {len(stream):8d} B (sha256 {hashlib.sha256(raw).hexdigest()[:12]})")

    total_bytes = 24 + len(entries)
    blob = MAGIC + struct.pack("<IIQ", len(files), 0, total_bytes) + bytes(entries)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(blob)
    print(f"Packed {len(files)} firmware files -> {out_path} ({total_raw/1048576:.2f} MiB raw -> {len(blob)/1048576:.2f} MiB zlib)")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--src", type=Path, default=ROOT / ".sources/vendor-fw-zhiyu")
    p.add_argument("-o", "--output", type=Path, default=ROOT / "out/zhiyu-fw.addon")
    p.add_argument("--level", type=int, default=6)
    args = p.parse_args()
    pack_addon(args.src, args.output, args.level)


if __name__ == "__main__":
    main()
