#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Build host APFS tools (macho-inventory, mkapfs, apfsck) from pinned open-source code.

Zero prebuilt binaries! Outputs under out/host-tools/.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import tomllib

ROOT = Path(__file__).resolve().parents[1]
LOCK = ROOT / "pins/image-tools.lock.toml"
IMAGE = ROOT / "image"
OUT = ROOT / "out/host-tools"


def sha256_file(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def pin_identity(lock: dict, name: str) -> str:
    pin = lock[name]
    patch_ids = [sha256_file(IMAGE / p) for p in pin.get("patches", ())]
    return "\n".join([pin["commit"], *patch_ids])


def build_macho_inventory(out_dir: Path) -> Path:
    src = ROOT / "image/macho_inventory.c"
    dst = out_dir / "macho-inventory"
    cc = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
    if not cc:
        raise RuntimeError("No host C compiler found for macho-inventory")
    subprocess.run([cc, "-O2", "-Wall", "-Wextra", str(src), "-o", str(dst)], check=True)
    dst.chmod(0o755)
    print(f"[host-tools] Built {dst}")
    return dst


def build_apfsprogs(out_dir: Path, skip_fetch: bool = False) -> None:
    lock = tomllib.loads(LOCK.read_text())["apfsprogs"]
    src_cache = ROOT / "out/src-cache/apfsprogs"
    if not (src_cache / ".git").is_dir():
        if skip_fetch:
            raise FileNotFoundError(f"Missing {src_cache} and --skip-fetch given")
        src_cache.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "clone", "--depth=1", lock["git"], str(src_cache)], check=True)
        subprocess.run(["git", "-C", str(src_cache), "fetch", "--depth=1", "origin", lock["commit"]], check=True)
        subprocess.run(["git", "-C", str(src_cache), "checkout", "--force", lock["commit"]], check=True)

    with tempfile.TemporaryDirectory(dir=out_dir) as td:
        work = Path(td) / "apfsprogs"
        shutil.copytree(src_cache, work, ignore=shutil.ignore_patterns(".git"))
        for rel in lock.get("patches", ()):
            patch = ROOT / "image" / rel
            if patch.is_file():
                subprocess.run(["patch", "-p1", "-i", str(patch)], cwd=work, check=True)
        for sub in ("mkapfs", "apfsck"):
            subprocess.run(["make", "-C", str(work / sub), "-j"], check=True)
            dst = out_dir / sub
            shutil.copy2(work / sub / sub, dst)
            dst.chmod(0o755)
            print(f"[host-tools] Built {dst}")


def build_apfs_ko(out_dir: Path, headers: Path, release: str, skip_fetch: bool = False) -> Path | None:
    if not headers.is_dir():
        print(f"[host-tools] Guest headers not found ({headers}); skipping apfs-{release}.ko")
        return None
    lock = tomllib.loads(LOCK.read_text())["linux-apfs-rw"]
    src_cache = ROOT / "out/src-cache/linux-apfs-rw"
    if not (src_cache / ".git").is_dir():
        if skip_fetch:
            raise FileNotFoundError(f"Missing {src_cache} and --skip-fetch given")
        src_cache.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "clone", "--depth=1", lock["git"], str(src_cache)], check=True)
        subprocess.run(["git", "-C", str(src_cache), "fetch", "--depth=1", "origin", lock["commit"]], check=True)
        subprocess.run(["git", "-C", str(src_cache), "checkout", "--force", lock["commit"]], check=True)

    with tempfile.TemporaryDirectory(dir=out_dir) as td:
        work = Path(td) / "linux-apfs-rw"
        shutil.copytree(src_cache, work, ignore=shutil.ignore_patterns(".git"))
        for rel in lock.get("patches", ()):
            patch = IMAGE / rel
            if patch.is_file():
                subprocess.run(["patch", "-p1", "-i", str(patch)], cwd=work, check=True)
        (work / "version.h").write_text(f'#define GIT_COMMIT "{lock["commit"][:8]}"\n')
        subprocess.run(
            ["make", "-C", str(headers), f"M={work}", "modules", "-j"],
            check=True,
        )
        dst = out_dir / f"apfs-{release}.ko"
        shutil.copy2(work / "apfs.ko", dst)
        print(f"[host-tools] Built {dst}")
        return dst


def write_manifest(out_dir: Path, release: str) -> None:
    lock = tomllib.loads(LOCK.read_text())
    files = {}
    for name in ("macho-inventory", "mkapfs", "apfsck", f"apfs-{release}.ko"):
        p = out_dir / name
        if p.is_file():
            files[name] = sha256_file(p)
    meta = {
        "guest_release": release,
        "apfsprogs_identity": pin_identity(lock, "apfsprogs"),
        "linux_apfs_rw_identity": pin_identity(lock, "linux-apfs-rw"),
        "macho_inventory_sha256": sha256_file(IMAGE / "macho_inventory.c"),
        "files": files,
    }
    manifest = out_dir / "host-tools.json"
    manifest.write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n")
    print(f"[host-tools] Wrote {manifest}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=OUT)
    parser.add_argument("--guest-root", type=Path, default=Path(os.environ.get("APFS_GUEST_ROOT", ROOT / ".sources/apfs-guest/root")))
    parser.add_argument("--macho-inventory-only", action="store_true")
    parser.add_argument("--skip-fetch", action="store_true")
    args = parser.parse_args()

    out_dir = args.out.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir = ROOT / "out/tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("TMPDIR", str(tmp_dir))
    lock = tomllib.loads(LOCK.read_text())
    release = lock["guest"]["release"]
    build_macho_inventory(out_dir)
    if not args.macho_inventory_only:
        build_apfsprogs(out_dir, skip_fetch=args.skip_fetch)
        headers = args.guest_root / "usr/src" / f"linux-headers-{release}"
        build_apfs_ko(out_dir, headers, release, skip_fetch=args.skip_fetch)
    write_manifest(out_dir, release)


if __name__ == "__main__":
    main()
