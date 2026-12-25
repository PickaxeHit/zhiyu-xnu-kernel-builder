#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Extract Lenovo TB378FC (zhiyu) vendor firmware from an unpacked ZUXOS 9008 image directory.

Reads:
  - <images_dir>/NON-HLOS.bin   (FAT16/32 modem image, via built-in read-only parser)
  - <images_dir>/super_7.img    (ext2/ext4 vendor image, via debugfs; sparse handled via simg2img)

Outputs under --output (default: .sources/vendor-fw-zhiyu):
  - Adreno830/{gen80000_gmu.bin,gen80000_sqe.fw,gen80000_aqe.fw,gen80000_zap.mbn}
  - Sm8750Video/vpu35_4v.mbn
  - WCN7860/{amss20.bin,phy_ucode20.elf,aux_ucode20.elf,regdb.bin,qdss_trace_config_v2.cfg,bdwlan.elf}
  - audio/aw882xx_acf.bin
  - novatek/novatek_ts_fw.bin     (from /firmware/novatek_ts_fw.bin)
  - sensors/sm8750-sensors.pack (SSCPACK1 built from /etc/sensors/{sns_reg_config,config/**} + SM8750P QRD soc0)

No root privileges, loop mounts, or external repositories required.
"""
from __future__ import annotations

import argparse
import hashlib
import shutil
import struct
import subprocess
import tempfile
import tomllib
import zlib
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MANIFEST = ROOT / "boards/zhiyu/vendor-firmware.toml"
ANDROID_SPARSE_MAGIC = 0xED26FF3A

NON_HLOS_MAP = {
    "WCN7860/amss20.bin": "image/peach/amss20.bin",
    "WCN7860/phy_ucode20.elf": "image/peach/phy_ucode20.elf",
    "WCN7860/aux_ucode20.elf": "image/peach/aux_ucode20.elf",
    "WCN7860/regdb.bin": "image/peach/regdb.bin",
    "WCN7860/qdss_trace_config_v2.cfg": "image/peach/qdss_trace_config_v2.cfg",
    "WCN7860/bdwlan.elf": "image/peach/bdwlan.elf",
}

VENDOR_MAP = {
    "Adreno830/gen80000_gmu.bin": "/firmware/gen80000_gmu.bin",
    "Adreno830/gen80000_sqe.fw": "/firmware/gen80000_sqe.fw",
    "Adreno830/gen80000_aqe.fw": "/firmware/gen80000_aqe.fw",
    "Adreno830/gen80000_zap.mbn": "/firmware/gen80000_zap.mbn",
    "Sm8750Video/vpu35_4v.mbn": "/firmware/vpu35_4v.mbn",
    "audio/aw882xx_acf.bin": "/firmware/aw882xx_acf.bin",
    "novatek/novatek_ts_fw.bin": "/firmware/novatek_ts_fw.bin",
}

SOC0_QRD = {
    "hw_platform": b"QRD\n",
    "platform_subtype": b"Unknown\n",
    "platform_subtype_id": b"0\n",
    "platform_version": b"131072\n",
    "soc_id": b"639\n",
    "revision": b"2.0\n",
}


class FatReader:
    """Minimal read-only FAT16/FAT32 reader with LFN support for Qualcomm NON-HLOS.bin."""

    def __init__(self, image: Path) -> None:
        self.f = image.open("rb")
        bpb = self.f.read(512)
        if len(bpb) < 512 or bpb[510:512] != b"\x55\xaa":
            raise ValueError(f"{image}: not a valid FAT boot sector")
        self.bps = struct.unpack_from("<H", bpb, 11)[0]
        self.spc = bpb[13]
        self.reserved = struct.unpack_from("<H", bpb, 14)[0]
        self.num_fats = bpb[16]
        self.root_entries = struct.unpack_from("<H", bpb, 17)[0]
        tot16 = struct.unpack_from("<H", bpb, 19)[0]
        fat16 = struct.unpack_from("<H", bpb, 22)[0]
        tot32 = struct.unpack_from("<I", bpb, 32)[0]
        fat32 = struct.unpack_from("<I", bpb, 36)[0]
        self.root_cluster = struct.unpack_from("<I", bpb, 44)[0]
        self.fat_sectors = fat16 if fat16 else fat32
        self.total_sectors = tot16 if tot16 else tot32
        self.fat_off = self.reserved * self.bps
        self.root_dir_sectors = ((self.root_entries * 32) + (self.bps - 1)) // self.bps
        self.first_data_sector = self.reserved + (self.num_fats * self.fat_sectors) + self.root_dir_sectors
        data_sectors = self.total_sectors - self.first_data_sector
        cluster_count = data_sectors // self.spc
        self.is_fat32 = (fat16 == 0) or (cluster_count >= 65525)
        self.cluster_size = self.bps * self.spc
        self.f.seek(self.fat_off)
        self.fat = self.f.read(self.fat_sectors * self.bps)

    def close(self) -> None:
        self.f.close()

    def __enter__(self) -> "FatReader":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _next_cluster(self, clus: int) -> int:
        if self.is_fat32:
            val = struct.unpack_from("<I", self.fat, clus * 4)[0] & 0x0FFFFFFF
            return 0 if val >= 0x0FFFFFF8 else val
        val = struct.unpack_from("<H", self.fat, clus * 2)[0]
        return 0 if val >= 0xFFF8 else val

    def _read_cluster(self, clus: int) -> bytes:
        sector = self.first_data_sector + (clus - 2) * self.spc
        self.f.seek(sector * self.bps)
        return self.f.read(self.cluster_size)

    def _read_chain(self, start: int, max_bytes: int | None = None) -> bytes:
        out = bytearray()
        clus = start
        seen: set[int] = set()
        while clus >= 2 and clus not in seen:
            seen.add(clus)
            out += self._read_cluster(clus)
            if max_bytes is not None and len(out) >= max_bytes:
                return bytes(out[:max_bytes])
            clus = self._next_cluster(clus)
        return bytes(out if max_bytes is None else out[:max_bytes])

    def _parse_dir(self, raw: bytes) -> dict[str, tuple[bool, int, int]]:
        entries: dict[str, tuple[bool, int, int]] = {}
        lfn_parts: dict[int, str] = {}
        for off in range(0, len(raw), 32):
            rec = raw[off : off + 32]
            if len(rec) < 32 or rec[0] == 0x00:
                break
            if rec[0] == 0xE5:
                lfn_parts.clear()
                continue
            attr = rec[11]
            if attr == 0x0F:
                seq = rec[0] & 0x3F
                chars = rec[1:11] + rec[14:26] + rec[28:32]
                text = chars.decode("utf-16le", errors="ignore").split("\x00", 1)[0]
                lfn_parts[seq] = text
                continue
            if attr & 0x08:  # volume label
                lfn_parts.clear()
                continue
            if lfn_parts:
                name = "".join(lfn_parts[k] for k in sorted(lfn_parts))
                lfn_parts.clear()
            else:
                base = rec[0:8].decode("ascii", errors="replace").rstrip()
                ext = rec[8:11].decode("ascii", errors="replace").rstrip()
                name = f"{base}.{ext}" if ext else base
            if name in (".", ".."):
                continue
            hi = struct.unpack_from("<H", rec, 20)[0]
            lo = struct.unpack_from("<H", rec, 26)[0]
            size = struct.unpack_from("<I", rec, 28)[0]
            clus = (hi << 16) | lo
            is_dir = bool(attr & 0x10)
            entries[name.lower()] = (is_dir, clus, size)
        return entries

    def read_file(self, posix_path: str) -> bytes:
        parts = [p.lower() for p in PurePosixPath(posix_path).parts if p not in ("", "/")]
        if self.is_fat32:
            dir_raw = self._read_chain(self.root_cluster)
        else:
            root_off = (self.reserved + self.num_fats * self.fat_sectors) * self.bps
            self.f.seek(root_off)
            dir_raw = self.f.read(self.root_dir_sectors * self.bps)
        for idx, part in enumerate(parts):
            entries = self._parse_dir(dir_raw)
            if part not in entries:
                raise FileNotFoundError(f"FAT path not found: {posix_path} (missing {part!r})")
            is_dir, clus, size = entries[part]
            if idx + 1 == len(parts):
                if is_dir:
                    raise IsADirectoryError(posix_path)
                return self._read_chain(clus, max_bytes=size) if size else b""
            if not is_dir:
                raise NotADirectoryError(part)
            dir_raw = self._read_chain(clus)
        raise FileNotFoundError(posix_path)


def is_android_sparse(path: Path) -> bool:
    with path.open("rb") as f:
        head = f.read(4)
    return len(head) == 4 and struct.unpack("<I", head)[0] == ANDROID_SPARSE_MAGIC


def debugfs_dump(image: Path, remote_path: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    res = subprocess.run(
        ["debugfs", "-R", f"dump {remote_path} {dest}", str(image)],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0 or not dest.is_file() or dest.stat().st_size == 0:
        raise RuntimeError(f"debugfs failed for {remote_path} in {image}: {res.stderr.strip()}")


def build_sscpack1(vendor_img: Path, out_pack: Path) -> tuple[int, int]:
    """Build SSCPACK1 directly from super_7.img:/etc/sensors/{sns_reg_config,config/**} + SM8750P QRD soc0."""
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        reg_file = tmp / "sns_reg_config"
        debugfs_dump(vendor_img, "/etc/sensors/sns_reg_config", reg_file)
        cfg_root = tmp / "cfg"
        cfg_root.mkdir()
        res = subprocess.run(
            ["debugfs", "-R", f"rdump /etc/sensors/config {cfg_root}", str(vendor_img)],
            capture_output=True,
            text=True,
        )
        if res.returncode != 0:
            raise RuntimeError(f"debugfs rdump /etc/sensors/config failed: {res.stderr.strip()}")
        src_cfg = cfg_root / "config"
        if not src_cfg.is_dir():
            raise RuntimeError("debugfs rdump did not create config/ directory")

        files: dict[str, bytes] = {"/vendor/etc/sensors/sns_reg_config": reg_file.read_bytes()}
        for path in sorted(src_cfg.rglob("*")):
            if path.is_file():
                rel = path.relative_to(src_cfg).as_posix()
                files["/vendor/etc/sensors/config/" + rel] = path.read_bytes()
        for k, v in SOC0_QRD.items():
            files["/sys/devices/soc0/" + k] = v

    directories = {"/"}
    for p in files:
        parent = PurePosixPath(p).parent
        while str(parent) != "/":
            directories.add(str(parent))
            parent = parent.parent
    names = sorted(directories | set(files), key=lambda s: s.encode())
    area, offsets = bytearray(), {}
    for name in names:
        offsets[name] = len(area)
        area += name.encode() + b"\0"
    at = 32 + 24 * len(names) + len(area)
    table, data = bytearray(), []
    for name in names:
        if name in directories:
            table += struct.pack("<QQII", 0, 0, offsets[name], 1)
        else:
            body = files[name]
            table += struct.pack("<QQII", at, len(body), offsets[name], 0)
            data.append(body)
            at += len(body)
    head = bytes(table) + bytes(area)
    header = b"SSCPACK1" + struct.pack("<IIQII", len(names), len(area), at, sum(head) & 0xFFFFFFFF, 0)
    blob = header + head + b"".join(data)
    out_pack.parent.mkdir(parents=True, exist_ok=True)
    out_pack.write_bytes(blob)
    return len(files), len(blob)


def pack_addon(fw_root: Path, out_path: Path, level: int = 6) -> None:
    files = sorted(p for p in fw_root.rglob("*") if p.is_file())
    entries = bytearray()
    total_raw = 0
    for path in files:
        rel = path.relative_to(fw_root).as_posix()
        raw = path.read_bytes()
        stream = zlib.compress(raw, level)
        name_bytes = rel.encode("utf-8") + b"\x00"
        if len(name_bytes) > 160:
            raise ValueError(f"Firmware path too long (>160): {rel}")
        entries += struct.pack("<IIQQ", len(name_bytes), 0o444, len(raw), len(stream))
        entries += name_bytes + bytes((-len(name_bytes)) % 8)
        entries += stream + bytes((-len(stream)) % 8)
        total_raw += len(raw)
    total_bytes = 24 + len(entries)
    blob = b"NGPUADD2" + struct.pack("<IIQ", len(files), 0, total_bytes) + bytes(entries)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(blob)
    print(f"Packed NGPUADD2 ({len(files)} files, {total_raw/1048576:.2f} MiB raw -> {len(blob)/1048576:.2f} MiB zlib) -> {out_path}")


def extract(
    images_dir: Path,
    out_dir: Path,
    manifest_path: Path | None,
    bdwlan_override: Path | None,
    strict_sha: bool,
) -> list[str]:
    nonhlos = images_dir / "NON-HLOS.bin"
    super7 = images_dir / "super_7.img"
    if not nonhlos.is_file():
        raise FileNotFoundError(f"Missing {nonhlos}")
    if not super7.is_file():
        raise FileNotFoundError(f"Missing {super7}")

    out_dir.mkdir(parents=True, exist_ok=True)
    pinned: dict[str, tuple[int, str]] = {}
    if manifest_path and manifest_path.is_file():
        m = tomllib.loads(manifest_path.read_text())
        for entry in m.get("file", []):
            pinned[entry["path"]] = (int(entry["size"]), entry["sha256"])

    warnings: list[str] = []
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        vendor_img = super7
        if is_android_sparse(super7):
            vendor_img = tmp / "super_7.raw.img"
            subprocess.run(["simg2img", str(super7), str(vendor_img)], check=True)

        # 1. Extract Wi-Fi firmware from NON-HLOS.bin (FAT16/32)
        with FatReader(nonhlos) as fat:
            for rel, fat_path in NON_HLOS_MAP.items():
                dest = out_dir / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                if rel == "WCN7860/bdwlan.elf" and bdwlan_override is not None:
                    shutil.copy2(bdwlan_override, dest)
                    src_label = str(bdwlan_override)
                else:
                    dest.write_bytes(fat.read_file(fat_path))
                    src_label = f"NON-HLOS.bin:{fat_path}"
                data = dest.read_bytes()
                sha = hashlib.sha256(data).hexdigest()
                status = "OK"
                if rel in pinned:
                    exp_sz, exp_sha = pinned[rel]
                    if len(data) != exp_sz or sha != exp_sha:
                        msg = f"{rel}: got {len(data)} B ({sha[:12]}), manifest expects {exp_sz} B ({exp_sha[:12]})"
                        if strict_sha:
                            raise ValueError(msg)
                        warnings.append(msg)
                        status = "DIFF"
                print(f"  [{status:4s}] {rel:34s} {len(data):8d} B  {sha[:12]}  <- {src_label}")

        # 2. Extract GPU/VPU/Audio/Touch firmware from super_7.img (ext2/ext4 vendor)
        for rel, vpath in VENDOR_MAP.items():
            dest = out_dir / rel
            debugfs_dump(vendor_img, vpath, dest)
            data = dest.read_bytes()
            sha = hashlib.sha256(data).hexdigest()
            status = "OK"
            if rel in pinned:
                exp_sz, exp_sha = pinned[rel]
                if len(data) != exp_sz or sha != exp_sha:
                    msg = f"{rel}: got {len(data)} B ({sha[:12]}), manifest expects {exp_sz} B ({exp_sha[:12]})"
                    if strict_sha:
                        raise ValueError(msg)
                    warnings.append(msg)
                    status = "DIFF"
            print(f"  [{status:4s}] {rel:34s} {len(data):8d} B  {sha[:12]}  <- super_7.img:{vpath}")

        # 3. Build sensors/sm8750-sensors.pack from super_7.img:/etc/sensors
        pack_dest = out_dir / "sensors/sm8750-sensors.pack"
        cnt, size = build_sscpack1(vendor_img, pack_dest)
        sha = hashlib.file_digest(pack_dest.open("rb"), "sha256").hexdigest()
        print(f"  [OK  ] {'sensors/sm8750-sensors.pack':34s} {size:8d} B  {sha[:12]}  <- super_7.img:/etc/sensors ({cnt} files)")

    return warnings


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--images-dir", type=Path, required=True, help="Unpacked ZUXOS 9008 images directory (contains NON-HLOS.bin & super_7.img)")
    p.add_argument("-o", "--output", type=Path, default=ROOT / ".sources/vendor-fw-zhiyu")
    p.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    p.add_argument("--bdwlan", type=Path, default=None, help="Optional board-specific bdwlan.elf override")
    p.add_argument("--pack-addon", type=Path, default=None, help="Also pack extracted firmware into an NGPUADD2 addon file")
    p.add_argument("--strict-sha", action="store_true", help="Fail on any SHA-256 mismatch against vendor-firmware.toml")
    args = p.parse_args()

    warnings = extract(args.images_dir.resolve(), args.output.resolve(), args.manifest, args.bdwlan, args.strict_sha)
    if args.pack_addon:
        pack_addon(args.output.resolve(), args.pack_addon.resolve())
    if warnings:
        print("\nWARNINGS:")
        for w in warnings:
            print("  -", w)


if __name__ == "__main__":
    main()
