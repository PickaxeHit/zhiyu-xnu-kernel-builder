#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Generate the Lenovo TB378FC (zhiyu) Apple Device Tree (ADT) from boards/zhiyu/{zhiyu.dts,board.toml,gop.toml}."""
import argparse
import contextlib
import re
import struct
import subprocess
import sys
import uuid
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "boot/adt"))

from unixnu.config import load_toml  # noqa: E402
from unixnu import devicetree  # noqa: E402
from unixnu.devicetree import generate  # noqa: E402

APPLE_VENDOR_GUID = uuid.UUID("4D1EDE05-38C7-4A6A-9CC6-4BCCA8B38C14").bytes
TOKEN_RE = re.compile(r"^[0-9A-Z]+$")


def validate_token(value: str, length: int, label: str) -> str:
    if len(value) != length or not TOKEN_RE.fullmatch(value):
        raise SystemExit(f"Invalid {label}: must be {length} uppercase ASCII alphanumeric chars")
    return value


def validate_mac(value: str, label: str) -> bytes:
    clean = value.replace(":", "").replace("-", "").lower()
    if len(clean) != 12 or not re.fullmatch(r"[0-9a-f]{12}", clean):
        raise SystemExit(f"Invalid {label}: must be 12 hex digits")
    raw = bytes.fromhex(clean)
    if not any(raw) or (raw[0] & 1):
        raise SystemExit(f"Invalid {label}: must be non-zero unicast MAC")
    return raw


def build_nvram_proxy(mlb: str | None, rom: bytes | None):
    """Encode an Apple Silicon V3 NVRAM bank pre-populated with MLB and ROM."""
    image = bytearray(b"\xff" * devicetree.NVRAM_V3_BANK_SIZE)
    struct.pack_into(
        "<IIIBBBBII",
        image,
        0,
        devicetree.NVRAM_V3_SIGNATURE,
        devicetree.NVRAM_V3_BANK_SIZE,
        1,  # generation
        0,  # state
        0,  # flags
        devicetree.NVRAM_V3_VERSION,
        0,  # reserved1
        devicetree.NVRAM_V3_SYSTEM_SIZE,
        devicetree.NVRAM_V3_COMMON_SIZE,
    )
    off = 24
    entries = []
    if mlb is not None:
        entries.append((b"MLB\0", mlb.encode("ascii")))
    if rom is not None:
        entries.append((b"ROM\0", rom))
    for name_nul, val in entries:
        entry_len = 36 + len(name_nul) + len(val)
        if off + entry_len > devicetree.NVRAM_V3_BANK_SIZE:
            raise SystemExit("V3 NVRAM bank overflow")
        crc = zlib.crc32(val) & 0xFFFFFFFF
        hdr = struct.pack(
            "<HBBIII16sI",
            0x55AA,
            0x7F,
            0,
            0,
            len(name_nul),
            len(val),
            APPLE_VENDOR_GUID,
            crc,
        )
        image[off:off + 36] = hdr
        off += 36
        image[off:off + len(name_nul)] = name_nul
        off += len(name_nul)
        image[off:off + len(val)] = val
        off += len(val)
    return [
        ("nvram-bank-size", struct.pack("<I", len(image))),
        ("nvram-bank-count", struct.pack("<I", 1)),
        ("nvram-current-bank", struct.pack("<I", 0)),
        ("nvram-raw", struct.pack("<I", 0)),
        ("nvram-proxy-data", bytes(image)),
    ]


@contextlib.contextmanager
def nvram_proxy_override(mlb: str | None, rom: bytes | None):
    original = devicetree.empty_nvram_proxy
    if mlb is None and rom is None:
        yield
        return

    def populated():
        return build_nvram_proxy(mlb, rom)

    devicetree.empty_nvram_proxy = populated
    try:
        yield
    finally:
        devicetree.empty_nvram_proxy = original


@contextlib.contextmanager
def arm_io_children(extra):
    original = devicetree.node

    def node(name, properties=(), children=()):
        return original(name, properties, [*children, *extra] if name == "arm-io" else children)

    devicetree.node = node
    try:
        yield
    finally:
        devicetree.node = original


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("output", type=Path)
    p.add_argument("--unique-chip-id", default="0011223344556677",
                   help="16-hex-digit ECID placeholder (use a unique value per device)")
    p.add_argument("--serial", default=None, help="10-char uppercase alphanumeric root /serial-number")
    p.add_argument("--mlb", default=None, help="17-char uppercase alphanumeric MLB (root + V3 NVRAM)")
    p.add_argument("--wifi-mac", default=None, help="12-hex-digit unicast Wi-Fi MAC (/chosen + V3 NVRAM ROM)")
    p.add_argument("--bt-mac", default=None, help="optional 12-hex-digit unicast BT MAC (/arm-io/sm8750-bt)")
    p.add_argument("--data", action="store_true", help="include /chosen/memory-map/PackedRAMDisk slot")
    p.add_argument("--trust", action="store_true", help="include /chosen/memory-map/TrustCache slot")
    p.add_argument("--addon", action="store_true", help="include /chosen/memory-map/GpuAddon slot")
    p.add_argument("--root-volume-uuid", default=None, help="APFS OS System volume UUID for /chosen/root-matching")
    p.add_argument("--persistent-data", action="store_true", help="mount persistent UFS system disk (omit ephemeral-storage)")
    p.add_argument("--dtb-out", type=Path, default=None)
    args = p.parse_args()

    serial = validate_token(args.serial, 10, "serial") if args.serial else None
    mlb = validate_token(args.mlb, 17, "MLB") if args.mlb else None
    wifi_mac = validate_mac(args.wifi_mac, "wifi-mac") if args.wifi_mac else None
    bt_mac = validate_mac(args.bt_mac, "bt-mac") if args.bt_mac else None

    board_dir = ROOT / "boards/zhiyu"
    dtb = args.dtb_out or args.output.with_suffix(".hw.dtb")
    dtb.parent.mkdir(parents=True, exist_ok=True)

    subprocess.run(
        ["dtc", "-q", "-I", "dts", "-O", "dtb",
         "-i", str(ROOT / "boot/adt/dts"),
         "-o", str(dtb),
         str(board_dir / "zhiyu.dts")],
        check=True,
    )

    config = load_toml(board_dir / "board.toml")
    if args.root_volume_uuid:
        config.setdefault("payload", {}).setdefault("adt", {})["root_match_volume_uuid"] = args.root_volume_uuid
    if args.persistent_data:
        config.setdefault("payload", {}).setdefault("adt", {})["persistent_data"] = True
    if serial:
        config.setdefault("adt", {}).setdefault("root", {}).setdefault("string", {})["serial-number"] = serial
    if mlb:
        config.setdefault("adt", {}).setdefault("root", {}).setdefault("string", {})["mlb-serial-number"] = mlb
    if wifi_mac:
        config.setdefault("adt", {}).setdefault("chosen", {}).setdefault("bytes", {})["mac-address-wifi0"] = wifi_mac.hex()
    gop = load_toml(board_dir / "gop.toml").get("arm-io", {})
    extra = [devicetree.platform_node(name, table) for name, table in gop.items()]
    extra.append(devicetree.node("bluetooth", [
        ("device_type", b"bluetooth\0"),
        ("transport-encoding", struct.pack("<I", 1)),
        ("transport-speed", struct.pack("<I", 3200000)),
    ]))
    if bt_mac:
        extra.append(devicetree.node("sm8750-bt", [("bt-address", bt_mac)]))
    else:
        extra.append(devicetree.node("sm8750-bt", []))

    with arm_io_children(extra), nvram_proxy_override(mlb, wifi_mac):
        tree = generate(dtb, config, unique_chip_id=args.unique_chip_id,
                        data=args.data, trust=args.trust, addon=args.addon)

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_bytes(tree)
    print(f"{args.output}: {len(tree)} bytes (dtb={dtb}, data={args.data}, trust={args.trust}, addon={args.addon}, "
          f"id={bool(serial or mlb or wifi_mac)})")


if __name__ == "__main__":
    main()
