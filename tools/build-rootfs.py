#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Build the complete macOS 27.3 (26C62) APFS rootfs, project image, and trustcache for Lenovo TB378FC (zhiyu).

Runs entirely offline on x86_64 Linux using a throwaway QEMU/KVM guest with the pinned
linux-apfs-rw kernel module and apfsprogs (never loading apfs.ko into the host kernel).

Outputs under out/rootfs/:
  - disk.img             Full macOS 27.3 APFS system disk (OS + Data + Preboot/Cryptexes + VM)
  - disk.json            APFS container/volume layout metadata
  - scratch-disk.img     Empty seed carried by the boot bundle for Data volume binding
  - project.img          APFS Project volume (Lenovo vendor FW + HiDPI + SM8750 userland)
  - scratch-project.img  PackedRAMDisk-compressed Project volume for the boot bundle
  - apple.trustcache     Apple 26C62 combined trustcache
  - final.trustcache     Full Mach-O scanned trustcache (Apple + Project/Data binaries)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import plistlib
import runpy
import struct
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IMAGE_DIR = ROOT / "image"
APPLE_CACHE = ROOT / ".sources/inputs/apple/26C62"
VENDOR_FW = ROOT / ".sources/vendor-fw-zhiyu"
PREBUILT_TOOLS = ROOT / ".sources/erhai-prebuilt/extracted/host-tools"
PREBUILT_USERLAND = ROOT / ".sources/erhai-prebuilt/extracted/userland"
GUEST_ROOT = ROOT / ".sources/apfs-guest/root"
BOARD_TOML = ROOT / "boards/zhiyu/board.toml"
FW_MANIFEST = ROOT / "boards/zhiyu/vendor-firmware.toml"

DEFAULT_USER = "zhiyu"
DEFAULT_PASSWORD = "zhiyu"
DEFAULT_SIZE_MIB = 65536  # 64 GiB logical sparse APFS system disk (system_disk.py minimum)

# Directories in the Project APFS volume mounted read-only over Data / System at boot.
# Kept minimal/pure: firmware (GPU/Wi-Fi/Touch) is loaded in-kernel from GpuAddon, and
# ErhaiStatus.app / camera / legacy upload daemons are excluded.
PROJECT_MOUNTS = (
    "Library/Application Support/zhiyu-macos",
    "Library/Firmware/Sm8750Video",
    "System/Library/Extensions",
    "System/Library/LaunchAgents",
    "System/Library/LaunchDaemons",
    "System/Library/Video/Plug-Ins",
    "opt/erhai",
)

# Shared Data directories stay writable; Project files targeting them are relocated into opt/erhai
# and linked from Data by erhai-project-links at boot.
RELOCATED = (
    ("usr/local/bin/", "opt/erhai/bin/", True),
    ("usr/local/libexec/", "opt/erhai/libexec/", False),
    ("Library/PrivilegedHelperTools/", "opt/erhai/libexec/", False),
    ("Applications/", "opt/erhai/Applications/", True),
    ("Library/LaunchDaemons/", "System/Library/LaunchDaemons/", False),
    ("Library/LaunchAgents/", "System/Library/LaunchAgents/", False),
    ("Library/Displays/", "opt/erhai/share/Displays/", True),
)
RELOCATED_LIST = "opt/erhai/share/relocated"

# Exclude OnePlus-only apps/tools and ErhaiStatus.app for a clean macOS desktop.
SKIP_UTILITY_PREFIXES = (
    "Applications/ErhaiCamera.app/",
    "Applications/ErhaiStatus.app/",
    "usr/local/libexec/ErhaiCameraExtension.systemextension/",
    "Library/LaunchDaemons/org.erhai.camera.extension.plist",
    "usr/local/bin/erhai-camera",
    "usr/local/bin/erhai-torch",
    "usr/local/bin/erhai-pen",
    "usr/local/bin/boot-switch",
    "usr/local/bin/erhai-bt-probe",
    "usr/local/bin/erhai-abi-probe",
)

# Exclude legacy userland firmware uploaders (loaded directly in-kernel from GpuAddon).
SKIP_WIFI_PREFIXES = (
    "Library/LaunchDaemons/org.erhai.wcn7860-firmware.plist",
    "usr/local/libexec/wcn7860-firmware",
)

UTILITY_EXECS = {
    "usr/local/bin/gop-shot",
    "usr/local/bin/erhai-bench",
    "usr/local/libexec/sm8750-usb-shell",
    "usr/local/libexec/erhai-osk",
    "usr/local/libexec/erhai-thermald",
    "System/Library/Video/Plug-Ins/Sm8750VideoService.bundle/Contents/MacOS/Sm8750VideoService",
}


def find_static_busybox() -> Path:
    for candidate in (
        ROOT / ".sources/apfs-guest/busybox-root/usr/bin/busybox",
        ROOT / ".sources/apfs-guest/busybox-root/bin/busybox",
        Path("/usr/bin/busybox"),
        Path("/bin/busybox"),
    ):
        if candidate.is_file():
            out = subprocess.check_output(["file", "-L", str(candidate)], text=True)
            if "x86-64" in out and "statically linked" in out:
                return candidate
    raise RuntimeError("No x86-64 statically linked busybox (with --install) found")


def verify_sha256(path: Path, expected_size: int, expected_sha: str) -> None:
    if not path.is_file():
        raise FileNotFoundError(f"Missing vendor firmware: {path}")
    actual_size = path.stat().st_size
    if actual_size != expected_size:
        raise ValueError(f"{path}: size {actual_size} != expected {expected_size}")
    with path.open("rb") as f:
        actual_sha = hashlib.file_digest(f, "sha256").hexdigest()
    if actual_sha != expected_sha:
        raise ValueError(f"{path}: sha256 {actual_sha} != expected {expected_sha}")


def generate_display_override(board: dict, staging: Path) -> tuple[Path, str]:
    display = board["display"]
    width, height = display["panel"]["active"]
    hidpi = display["hidpi"]
    vendor, product = hidpi["vendor_id"], hidpi["product_id"]
    modes = [
        struct.pack(">II", 2 * ((width * 100 + pct // 2) // pct), 2 * ((height * 100 + pct // 2) // pct))
        for pct in hidpi["scales_percent"]
    ]
    out = staging / "display-override.plist"
    out.write_bytes(
        plistlib.dumps(
            {
                "DisplayVendorID": vendor,
                "DisplayProductID": product,
                "IOGFlags": 4,
                "scale-resolutions": modes,
            }
        )
    )
    rel = f"Library/Displays/Contents/Resources/Overrides/DisplayVendorID-{vendor:x}/DisplayProductID-{product:x}"
    return out, rel


def relocate_project_files(files: list[dict], staging: Path) -> Path:
    moved: dict[str, str] = {}
    links: dict[str, str] = {}
    for item in files:
        if item["volume"] != "Project":
            continue
        for old, new, link in RELOCATED:
            if item["path"].startswith(old):
                target = new + item["path"][len(old) :]
                moved["/" + item["path"]] = "/" + target
                if link:
                    parts = 2 if old == "Applications/" else None
                    head = "/".join(item["path"].split("/")[:parts])
                    links[head] = new + head[len(old) :]
                item["path"] = target
                break

    reloc_dir = staging / "relocated"
    for index, item in enumerate(files):
        if item["volume"] != "Project":
            continue
        data = Path(item["source"]).read_bytes()
        named = [old for old in moved if old.encode() in data]
        if not named:
            continue
        if data[:4] in (b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe"):
            raise ValueError(f"Mach-O {item['source']} references relocated path {named[0]}")
        for old in sorted(named, key=len, reverse=True):
            data = data.replace(old.encode(), moved[old].encode())
        copy = reloc_dir / str(index) / Path(item["path"]).name
        copy.parent.mkdir(parents=True, exist_ok=True)
        copy.write_bytes(data)
        item["source"] = str(copy)

    listing = reloc_dir / "list"
    listing.parent.mkdir(parents=True, exist_ok=True)
    listing.write_text("".join(f"{old}\t{new}\n" for old, new in sorted(links.items())))
    files.extend(dict(path=old, link="/" + new, volume="Data") for old, new in sorted(links.items()))
    return listing


def build_recipe(
    board: dict, fw_manifest: dict, work: Path, user: str, password: str, turnip_bundle: Path | None = None
) -> dict:
    staging = work / "staging"
    staging.mkdir(parents=True, exist_ok=True)

    files: list[dict] = []

    def add(source: Path, target: str, volume: str = "Project", mode: int = 0o644) -> None:
        files.append(dict(source=str(source.resolve()), path=target, volume=volume, mode=mode))

    # 1. Verified Lenovo TB378FC video firmware only (GPU/Wi-Fi/Touch FW are loaded in-kernel from GpuAddon)
    for entry in fw_manifest["file"]:
        if not entry["path"].startswith("Sm8750Video/"):
            continue
        src = VENDOR_FW / entry["path"]
        verify_sha256(src, entry["size"], entry["sha256"])
        add(src, "Library/Firmware/" + entry["path"], mode=0o644)

    # 2. Board identity metadata (clean desktop: no ErhaiStatus.app)
    ver_file = staging / "VERSION"
    ver_file.write_text("zhiyu-macos-27.3\n")
    add(ver_file, "Library/Application Support/zhiyu-macos/VERSION")
    add(BOARD_TOML, "Library/Application Support/zhiyu-macos/board.toml")

    # 3. 3504x2190 HiDPI display override
    ov_src, ov_dst = generate_display_override(board, staging)
    add(ov_src, ov_dst)

    # 4. SM8750 graphics stack (custom optimized TurnipMetal.bundle)
    default_custom = ROOT / "out/metal-build/build/graphics/TurnipMetal.bundle"
    if turnip_bundle is not None:
        bundle = turnip_bundle.resolve()
    elif default_custom.is_dir():
        bundle = default_custom
    else:
        raise FileNotFoundError(
            f"Missing TurnipMetal.bundle ({default_custom}); run tools/build-turnip-metal.py or pass --turnip-bundle"
        )
    print(f"      TurnipMetal.bundle: {bundle}")
    for src in sorted(p for p in bundle.rglob("*") if p.is_file()):
        target = Path("System/Library/Extensions/TurnipMetal.bundle") / src.relative_to(bundle)
        add(src, target.as_posix(), mode=src.stat().st_mode & 0o777)

    # 5. Prebuilt SM8750 Wi-Fi control/supplicant services (excluding legacy wcn7860-firmware daemon)
    wifi_root = PREBUILT_USERLAND / "wifi/install"
    for src in sorted(p for p in wifi_root.rglob("*") if p.is_file()):
        rel = src.relative_to(wifi_root).as_posix()
        if any(rel == pref or rel.startswith(pref) for pref in SKIP_WIFI_PREFIXES):
            continue
        mode = 0o755 if rel.startswith("usr/local/libexec/") else 0o644
        add(src, rel, mode=mode)

    # 6. Board-neutral SM8750 utilities (thermald, usb-shell, osk, gop-shot)
    util_root = PREBUILT_USERLAND / "utilities/install"
    for src in sorted(p for p in util_root.rglob("*") if p.is_file()):
        rel = src.relative_to(util_root).as_posix()
        if any(rel == pref or rel.startswith(pref) for pref in SKIP_UTILITY_PREFIXES):
            continue
        mode = 0o755 if rel in UTILITY_EXECS else 0o644
        add(src, rel, mode=mode)

    # 7. Core boot/persist/relocation scripts & LaunchDaemons (in-repo image/)
    add(IMAGE_DIR / "project-links.sh", "opt/erhai/libexec/erhai-project-links", mode=0o755)
    add(IMAGE_DIR / "disabled-jobs", "opt/erhai/share/disabled-jobs")
    add(IMAGE_DIR / "org.zhiyu.project-links.plist", "System/Library/LaunchDaemons/org.zhiyu.project-links.plist")
    add(IMAGE_DIR / "zhiyu-persist.sh", "opt/erhai/libexec/erhai-persist", mode=0o755)
    add(IMAGE_DIR / "org.zhiyu.persist.plist", "System/Library/LaunchDaemons/org.zhiyu.persist.plist")
    add(IMAGE_DIR / "bringup/zhiyu-state.sh", "opt/erhai/libexec/erhai-state.sh", mode=0o755)
    add(IMAGE_DIR / "desktop-rc.sh", "private/etc/rc.server", volume="Data", mode=0o755)

    # 9. Relocate shared paths into opt/erhai and emit symlinks into Data
    reloc_list = relocate_project_files(files, staging)
    add(reloc_list, RELOCATED_LIST, volume="Project", mode=0o644)

    used_mounts = [
        m for m in PROJECT_MOUNTS if any(f["volume"] == "Project" and Path(f["path"]).is_relative_to(m) for f in files)
    ]

    settings = {
        "user": user,
        "password": password,
        "auto_login": True,
        "accessibility_keyboard": True,
        "skip_setup": True,
        "language": "zh-Hans",
        "locale": "zh_CN",
        "time_zone": "Asia/Shanghai",
    }

    recipe = {
        "base": work,
        "project_mounts": used_mounts,
        "settings": settings,
        "file": files,
    }

    # Persist recipe summary (without plaintext password) for auditability
    audit = {
        "board": board["board"],
        "project_mounts": used_mounts,
        "project_file_count": sum(1 for f in files if f["volume"] == "Project"),
        "data_file_count": sum(1 for f in files if f["volume"] == "Data"),
        "keyboard_types": board["desktop"]["keyboard_types"],
        "hidpi": board["display"]["hidpi"],
    }
    (work / "recipe-summary.json").write_text(json.dumps(audit, indent=2) + "\n")
    return recipe


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", type=Path, default=ROOT / "out/rootfs")
    parser.add_argument("--size-mib", type=int, default=DEFAULT_SIZE_MIB)
    parser.add_argument("--user", default=DEFAULT_USER)
    parser.add_argument("--password", default=DEFAULT_PASSWORD)
    parser.add_argument("--skip-disk", action="store_true", help="Reuse existing disk.img if already built")
    parser.add_argument("--turnip-bundle", type=Path, default=None, help="Path to TurnipMetal.bundle to embed")
    args = parser.parse_args()

    work = args.work.resolve()
    work.mkdir(parents=True, exist_ok=True)

    busybox = find_static_busybox()
    os.environ["PATH"] = f"{busybox.parent}:{os.environ.get('PATH', '')}"
    os.environ["APFS_PREBUILT_DIR"] = str(PREBUILT_TOOLS.resolve())
    os.environ["APFS_GUEST_ROOT"] = str(GUEST_ROOT.resolve())
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

    board = tomllib.loads(BOARD_TOML.read_text())
    fw_manifest = tomllib.loads(FW_MANIFEST.read_text())

    # Import in-repo APFS VM & volume builder modules
    sys.path.insert(0, str(IMAGE_DIR))
    import apfs_vm
    import build_volumes
    import packed_ramdisk
    import seed_settings
    import system_disk
    import trust_gate

    # Patch seed_settings.files so com.apple.keyboardtype.plist uses zhiyu's keyboard_types
    # (Lenovo TB378FC Pogo 25266-6127-0 + USB gadget 20565-6900-0).
    orig_seed_files = seed_settings.files
    zhiyu_kb_types = dict(board["desktop"]["keyboard_types"])

    def zhiyu_seed_files(settings, originals):
        user_plist = f"private/var/db/dslocal/nodes/Default/users/{settings.get('user', '')}.plist"
        for path, data, mode, uid, gid in orig_seed_files(settings, originals):
            if path == "Library/Preferences/com.apple.keyboardtype.plist":
                vals = plistlib.loads(originals[path]) if path in originals else {}
                vals["keyboardtype"] = zhiyu_kb_types
                data = plistlib.dumps(vals, fmt=plistlib.FMT_BINARY)
            elif settings.get("user") and path == user_plist:
                # Omit ;DisabledTags;SecureToken so opendirectoryd grants a software SecureToken on auth
                # (required by LocalAuthentication / Gatekeeper "Open Anyway" admin dialogs).
                rec = plistlib.loads(data)
                auth = rec.get("authentication_authority", [])
                if ";DisabledTags;SecureToken" in auth:
                    rec["authentication_authority"] = [a for a in auth if a != ";DisabledTags;SecureToken"]
                    data = plistlib.dumps(rec, fmt=plistlib.FMT_BINARY)
            yield path, data, mode, uid, gid

    seed_settings.files = zhiyu_seed_files

    print(f"[1/5] Staging zhiyu recipe (user={args.user}, disk={args.size_mib} MiB, busybox={busybox})...")
    recipe = build_recipe(board, fw_manifest, work, args.user, args.password, turnip_bundle=args.turnip_bundle)

    apple_lock = tomllib.loads((ROOT / "pins/apple.lock.toml").read_text())["member"]

    def apple_image(component: str) -> Path:
        (member,) = (m for m in apple_lock if m["component"] == component and m["source"] == "26C62")
        p = APPLE_CACHE / member.get("plain", member["file"])
        if not p.is_file():
            raise FileNotFoundError(f"Missing Apple 26C62 input: {p}")
        return p

    tools = apfs_vm.Tools(work)
    print(f"      APFS guest kernel: {tools.kernel()}")
    print(f"      APFS module:       {tools.module()}")

    # 2. Build macOS 27.3 APFS system disk (OS + Data + Preboot/Cryptexes + VM) + apfsck
    disk_out = work / "disk.img"
    disk_json = work / "disk.json"
    scratch_disk = work / "scratch-disk.img"
    if args.skip_disk and disk_out.is_file() and disk_json.is_file() and scratch_disk.is_file():
        print("[2/5] Reusing existing APFS system disk (disk.img)")
    else:
        print(f"[2/5] Building macOS 27.3 APFS system disk ({args.size_mib} MiB) inside KVM...")
        with tempfile.TemporaryDirectory(dir=work) as tmpdir:
            tmp = Path(tmpdir)
            disk_tmp = tmp / "disk.img"
            layout = build_volumes.system(tools, disk_tmp, args.size_mib << 20, apple_image, recipe, False)
            (tmp / "disk.json").write_text(json.dumps(layout, indent=2) + "\n")
            system_disk.empty_seed(tmp / "scratch-disk.img", args.size_mib << 20)
            for name in ("disk.img", "scratch-disk.img", "disk.json"):
                (tmp / name).chmod(0o600)
                (tmp / name).replace(work / name)
        print(f"      Built {disk_out} ({disk_out.stat().st_size // (1024 * 1024)} MiB logical) + apfsck PASS")

    # 3. Build Project APFS volume + PackedRAMDisk scratch-project.img + apfsck
    print("[3/5] Building zhiyu Project APFS volume and PackedRAMDisk...")
    with tempfile.TemporaryDirectory(dir=work) as tmpdir:
        tmp = Path(tmpdir)
        proj_tmp = tmp / "project.img"
        proj_mib = build_volumes.project_size_mib(recipe)
        build_volumes.empty(proj_tmp, proj_mib << 20)
        apfs_vm.run([tools.mkapfs(), "-L", "Project", "-u", build_volumes.UUID["Project"], proj_tmp])
        build_volumes.project(tools, proj_tmp, tmp, recipe)
        packed_tmp = tmp / "scratch-project.img"
        print("      " + str(packed_ramdisk.pack(proj_tmp, packed_tmp)))
        for name in ("project.img", "scratch-project.img"):
            (tmp / name).chmod(0o600)
            (tmp / name).replace(work / name)
    (work / "combined-seed.img").write_bytes(
        scratch_disk.read_bytes() + (work / "scratch-project.img").read_bytes()
    )

    # 4. Build Apple 26C62 combined trustcache
    apple_tc = work / "apple.trustcache"
    if args.skip_disk and apple_tc.is_file():
        print("[4/5] Reusing existing Apple 26C62 trustcache...")
    else:
        print("[4/5] Building Apple 26C62 trustcache...")
        apple_tc.unlink(missing_ok=True)
        subprocess.run(
            [sys.executable, str(IMAGE_DIR / "apple_trust.py"), str(APPLE_CACHE), str(apple_tc)],
            check=True,
        )

    # 5. Full Mach-O inventory scan across OS + Preboot + Data + Project -> final.trustcache
    root_inv = work / "root-inventory.json" if (args.skip_disk and (work / "root-inventory.json").is_file()) else None
    if root_inv is not None:
        print("[5/5] Scanning Project APFS Mach-O slices (reusing root-inventory.json)...")
    else:
        print("[5/5] Scanning all APFS Mach-O slices and generating final.trustcache...")
    scanner = trust_gate.prepare_scanner(work)
    inventory = trust_gate.scan(
        disk_out,
        scratch_disk,
        work,
        scanner,
        root_inventory=root_inv,
        project_image=work / "scratch-project.img",
        tools=tools,
    )
    final_tc = work / "final.trustcache"
    final_tc.write_bytes(trust_gate.make_trust(inventory["records"], apple_tc.read_bytes()))
    print(
        f"DONE: disk.img={disk_out.stat().st_size // (1024*1024)} MiB, "
        f"scratch-project.img={((work / 'scratch-project.img').stat().st_size) / (1024*1024):.2f} MiB, "
        f"final.trustcache={final_tc.stat().st_size} B ({len(inventory['records'])} Mach-O slices scanned)"
    )


if __name__ == "__main__":
    main()
