#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Fetch and extract the pinned Ubuntu guest kernel + headers for safe QEMU/KVM APFS assembly.

Reads pins/image-tools.lock.toml [guest] debs, verifies SHA-256, and extracts into
.sources/apfs-guest/root/ (and checks for a static busybox binary).
No root required.
"""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tomllib
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
LOCK = ROOT / "pins/image-tools.lock.toml"
DEFAULT_DEST = ROOT / ".sources/apfs-guest"


def sha256_file(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def download(url: str, mirror: str, dest: Path, expected_sha: str) -> None:
    if dest.is_file() and sha256_file(dest) == expected_sha:
        print(f"[apfs-guest] Verified cached {dest.name}")
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    last_err: Exception | None = None
    for candidate in (url, mirror):
        if not candidate:
            continue
        try:
            print(f"[apfs-guest] Downloading {candidate} -> {dest.name}")
            tmp = dest.with_suffix(dest.suffix + ".part")
            urllib.request.urlretrieve(candidate, tmp)
            actual = sha256_file(tmp)
            if actual != expected_sha:
                tmp.unlink(missing_ok=True)
                raise RuntimeError(f"{dest.name}: sha256 {actual} != expected {expected_sha}")
            tmp.replace(dest)
            return
        except Exception as exc:
            last_err = exc
            print(f"[apfs-guest] warn: {candidate} failed: {exc}")
    raise RuntimeError(f"Failed to fetch {dest.name}: {last_err}")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--dest", type=Path, default=DEFAULT_DEST)
    p.add_argument("--headers-only", action="store_true", help="Only fetch/extract kernel headers (for building apfs.ko)")
    args = p.parse_args()

    if not shutil.which("dpkg-deb"):
        raise RuntimeError("Missing required tool: dpkg-deb (install dpkg)")

    dest = args.dest.resolve()
    debs_dir = dest / "debs"
    root_dir = dest / "root"
    debs_dir.mkdir(parents=True, exist_ok=True)
    root_dir.mkdir(parents=True, exist_ok=True)

    guest = tomllib.loads(LOCK.read_text())["guest"]
    for item in guest["debs"]:
        name = item["filename"]
        if args.headers_only and "headers" not in name:
            continue
        deb_path = debs_dir / name
        download(item["url"], item.get("mirror", ""), deb_path, item["sha256"])
        subprocess.run(["dpkg-deb", "-x", str(deb_path), str(root_dir)], check=True)
        print(f"[apfs-guest] Extracted {name} -> {root_dir}")

    if not args.headers_only:
        release = guest["release"]
        vmlinuz = root_dir / "boot" / f"vmlinuz-{release}"
        if not vmlinuz.is_file():
            raise FileNotFoundError(f"Expected guest kernel missing after extract: {vmlinuz}")
        vmlinuz.chmod(0o644)
        bb = shutil.which("busybox")
        bb_local = dest / "busybox-root/usr/bin/busybox"
        if bb_local.is_file():
            print(f"[apfs-guest] Static busybox present: {bb_local}")
        elif bb and "statically linked" in subprocess.check_output(["file", "-L", bb], text=True):
            print(f"[apfs-guest] Static busybox present on PATH: {bb}")
        else:
            print(
                "[apfs-guest] NOTE: Install busybox-static (e.g. `sudo apt install busybox-static`) "
                f"or extract it under {dest / 'busybox-root/usr/bin/busybox'} before running build-rootfs.py."
            )

    print(f"[apfs-guest] Ready: {root_dir}")


if __name__ == "__main__":
    main()
