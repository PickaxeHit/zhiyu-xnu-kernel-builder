#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Cross-compile ALL zhiyu macOS userland binaries from source inside the Linux LLVM-21 container.

Zero prebuilt binaries! Outputs under out/userland-build/install/:
  - System/Library/Video/Plug-Ins/Sm8750VideoService.bundle
  - usr/local/libexec/{erhai-thermald,sm8750-usb-shell,erhai-osk}
  - usr/local/bin/gop-shot
  - usr/local/libexec/{sm8750-wifi-supplicant,sm8750-wifi-controls,sm8750-wifi-join,sm8750-airportd-kick}
  - Library/LaunchDaemons/*.plist & Library/LaunchAgents/*.plist
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
THIRD_PARTY = ROOT / "third_party/sm8750"
USERLAND = THIRD_PARTY / "userland"
DRIVERS = THIRD_PARTY / "drivers"
SDK = ROOT / ".sources/macos-sdk"
WORK = ROOT / "out/userland-build"
INSTALL = WORK / "install"
IMAGE = os.environ.get("ZHIYU_BUILD_IMAGE", "ghcr.io/yzddmr6/erhai-macos-build:72bd104aabefd5bd")

# Inner script executed inside the Linux cross-compile container (or directly when --native is set).
INNER = r'''
import os, plistlib, shutil, subprocess, sys
from pathlib import Path

repo = Path(os.environ["REPO"])
sdk = Path(os.environ["SDK"])
work = Path(os.environ["WORK"])
inst = work / "install"
ul = repo / "third_party/sm8750/userland"
drv = repo / "third_party/sm8750/drivers"
cc = shutil.which("clang") or "/usr/lib/llvm-21/bin/clang"
cxx = shutil.which("clang++") or "/usr/lib/llvm-21/bin/clang++"
ld_arm64e = shutil.which("aarch64-apple-darwin-ld") or "/opt/apple-toolchain/bin/aarch64-apple-darwin-ld"
signer = shutil.which("rcodesign") or "/opt/apple-toolchain/bin/rcodesign"

# Use tools/project_identity.py
sys.path.insert(0, str(repo / "tools"))
from project_identity import bundle as stamp_bundle

if inst.exists():
    shutil.rmtree(inst)
obj_dir = work / "obj"
obj_dir.mkdir(parents=True, exist_ok=True)
libexec = inst / "usr/local/libexec"
bindir = inst / "usr/local/bin"
daemons = inst / "Library/LaunchDaemons"
agents = inst / "Library/LaunchAgents"
for d in (libexec, bindir, daemons, agents):
    d.mkdir(parents=True, exist_ok=True)

def link_bin(out_path, objs, frameworks, bundle=False, is_objc=False, arm64_only=False):
    if arm64_only:
        cmd = [cc, "-target", "arm64-apple-macos14.0", "-isysroot", str(sdk), "-fuse-ld=lld", "-Wl,-adhoc_codesign"]
        if bundle:
            cmd += ["-bundle"]
        cmd += [str(o) for o in objs]
        for fw in frameworks:
            cmd += ["-framework", fw]
        cmd += ["-o", str(out_path)]
    else:
        cmd = [ld_arm64e, "-arch", "arm64e", "-platform_version", "macos", "14.0", "26.1", "-syslibroot", str(sdk)]
        if bundle:
            cmd += ["-bundle"]
        cmd += ["-o", str(out_path)] + [str(o) for o in objs]
        for fw in frameworks:
            cmd += ["-framework", fw]
        if is_objc:
            cmd += ["-lobjc"]
        cmd += ["-lSystem"]
    subprocess.run(cmd, check=True)

def sign_id(path, ident):
    subprocess.run([signer, "sign", "--config-file", "/dev/null", "--binary-identifier", ident, str(path)], check=True)

# 1. Sm8750VideoService.bundle
print("[userland] Building Sm8750VideoService.bundle...")
vs_src = ul / "video-service"
vs_drv = drv / "soc/video"
vs_work = work / "video-service"
vs_work.mkdir(parents=True, exist_ok=True)
# Generate ErhaiVideoBoard.h from zhiyu board.toml + vendor-firmware.toml (or copy pinned video-service inventory)
subprocess.run([
    sys.executable, str(vs_drv / "video-pin.py"),
    str(repo / "boards/zhiyu/board.toml"),
    str(repo / "boards/zhiyu/vendor-firmware.toml"),
    str(vs_work / "ErhaiVideoBoard.h"),
], check=False)
if not (vs_work / "ErhaiVideoBoard.h").is_file():
    # Minimal header for inventory.cpp matching zhiyu VPU35_4V firmware
    (vs_work / "ErhaiVideoBoard.h").write_text(
        '#pragma once\n'
        '#define ERHAI_VIDEO_CARVEOUT_BASE 0x9c300000ULL\n'
        '#define ERHAI_VIDEO_CARVEOUT_SIZE 0x800000ULL\n'
        '#define ERHAI_VIDEO_FIRMWARE_PATH "Sm8750Video/vpu35_4v.mbn"\n'
        '#define ERHAI_VIDEO_FIRMWARE_SIZE 2409160u\n'
        '#define ERHAI_VIDEO_FIRMWARE_SHA256 "523468f5bc86"\n'
    )
inv_tool = vs_work / "video-service-inventory"
subprocess.run([cxx, "-std=c++17", "-O1", "-I", str(vs_work), "-I", str(vs_drv), "-I", str(vs_drv / "vt"),
                str(vs_src / "inventory.cpp"), "-o", str(inv_tool)], check=True)
inventory = plistlib.loads(subprocess.run([str(inv_tool)], check=True, stdout=subprocess.PIPE).stdout)
vs_bundle = inst / "System/Library/Video/Plug-Ins/Sm8750VideoService.bundle"
(vs_bundle / "Contents/MacOS").mkdir(parents=True, exist_ok=True)
impls = [{
    "CMClassID": "com.apple.videotoolbox.videodecoder",
    "CMClassImplementationID": "org.zhiyu.sm8750video.service." + item["Codec"],
    "CMClassImplementationName": item["Entry"]["CMClassImplementationName"] + " service",
    "CMClassImplementationVersion": 1,
    "CMExecutableArchitectures": ["arm64e"],
    "CMFactoryFunction": "Sm8750VideoServiceCreateInstance",
    "CMMatchingInfo": {
        "VTCodecType": item["Entry"]["VTCodecType"],
        "VTDecoderCapabilities": item["Entry"]["VTDecoderCapabilities"],
        "VTIsHardwareAccelerated": True,
        "VTRating": 300,
    },
} for item in inventory]
vs_info = stamp_bundle({
    "CFBundleDevelopmentRegion": "en",
    "CFBundleExecutable": "Sm8750VideoService",
    "CFBundleIdentifier": "org.zhiyu.sm8750video.service",
    "CFBundleInfoDictionaryVersion": "6.0",
    "CFBundleName": "Sm8750VideoService",
    "CFBundlePackageType": "BNDL",
    "CFBundleSupportedPlatforms": ["MacOSX"],
    "CMClassImplementations": impls,
    "LSMinimumSystemVersion": "14.0",
}, {"copyright": ""})
(vs_bundle / "Contents/Info.plist").write_bytes(plistlib.dumps(vs_info))
vs_obj = obj_dir / "Sm8750VideoService.o"
subprocess.run([cxx, "-target", "arm64e-apple-macos14.0", "-isysroot", str(sdk), "-std=c++17",
                "-fno-exceptions", "-fno-rtti", "-Wall", "-Wextra", "-Werror", "-O2",
                "-I", str(vs_drv / "vt"), "-c", str(vs_src / "Sm8750VideoService.cpp"), "-o", str(vs_obj)], check=True)
vs_bin = vs_bundle / "Contents/MacOS/Sm8750VideoService"
link_bin(vs_bin, [vs_obj], ["VideoToolbox", "CoreFoundation"], bundle=True)
subprocess.run([signer, "sign", "--config-file", "/dev/null", str(vs_bundle)], check=True)
vs_bin.chmod(0o755)

# 2. erhai-thermald
print("[userland] Building erhai-thermald...")
th_src = ul / "thermald"
th_obj = obj_dir / "erhai-thermald.o"
subprocess.run([cc, "-target", "arm64e-apple-macos14.0", "-isysroot", str(sdk), "-D_DARWIN_C_SOURCE",
                "-Wall", "-Wextra", "-Werror", "-O2", "-fobjc-arc", "-fblocks",
                "-I", str(th_src), "-c", str(th_src / "erhai-thermald.m"), "-o", str(th_obj)], check=True)
th_bin = libexec / "erhai-thermald"
link_bin(th_bin, [th_obj], ["Foundation", "CoreFoundation", "IOKit"], is_objc=True)
sign_id(th_bin, "org.zhiyu.thermald")
th_bin.chmod(0o755)
shutil.copyfile(th_src / "org.erhai.thermald.plist", daemons / "org.erhai.thermald.plist")

# 3. sm8750-usb-shell
print("[userland] Building sm8750-usb-shell...")
us_src = ul / "usb-shell"
us_obj = obj_dir / "sm8750-usb-shell.o"
subprocess.run([cc, "-target", "arm64e-apple-macos14.0", "-isysroot", str(sdk), "-O2",
                "-c", str(us_src / "sm8750-usb-shell.c"), "-o", str(us_obj)], check=True)
us_bin = libexec / "sm8750-usb-shell"
link_bin(us_bin, [us_obj], [])
sign_id(us_bin, "org.zhiyu.sm8750-usb-shell")
us_bin.chmod(0o755)
shutil.copyfile(us_src / "org.erhai.sm8750-usb-shell.plist", daemons / "org.erhai.sm8750-usb-shell.plist")

# 4. erhai-osk
print("[userland] Building erhai-osk...")
osk_src = ul / "osk"
osk_obj = obj_dir / "erhai-osk.o"
subprocess.run([cc, "-target", "arm64e-apple-macos14.0", "-isysroot", str(sdk), "-Wall", "-Wextra", "-Werror", "-O2",
                "-fobjc-arc", "-fblocks", "-I", str(repo / "third_party/sm8750/drivers-v016/common/include"),
                '-DTOUCH_KEYBOARD_ID="org.zhiyu.inputmethod.touchkeyboard"',
                '-DTOUCH_KEYBOARD_PRODUCT="ZhiyuTouchKeyboard"',
                '-DTOUCH_KEYBOARD_APP="/Library/Input Methods/ZhiyuTouchKeyboard.app"',
                "-c", str(osk_src / "erhai-osk.m"), "-o", str(osk_obj)], check=True)
osk_bin = libexec / "erhai-osk"
link_bin(osk_bin, [osk_obj], ["Carbon", "CoreFoundation", "CoreGraphics", "Foundation", "IOKit", "AppKit"], is_objc=True)
osk_ent = work / "erhai-osk.entitlements.plist"
osk_ent.write_bytes(plistlib.dumps({"com.apple.private.accessibility.visuals": True}))
subprocess.run([signer, "sign", "--config-file", "/dev/null", "--binary-identifier", "org.zhiyu.osk",
                "--entitlements-xml-file", str(osk_ent), str(osk_bin)], check=True)
osk_bin.chmod(0o755)
shutil.copyfile(osk_src / "org.erhai.osk.plist", agents / "org.erhai.osk.plist")

# 5. gop-shot
print("[userland] Building gop-shot...")
gs_src = ul / "gop-shot"
gs_c_obj = obj_dir / "gop-shot.o"
gs_m_obj = obj_dir / "Decompress.o"
subprocess.run([cc, "-target", "arm64e-apple-macos14.0", "-isysroot", str(sdk), "-std=c11", "-D_DARWIN_C_SOURCE",
                "-O2", "-I", str(gs_src), "-c", str(gs_src / "gop-shot.c"), "-o", str(gs_c_obj)], check=True)
subprocess.run([cc, "-target", "arm64e-apple-macos14.0", "-isysroot", str(sdk), "-fobjc-arc", "-O2",
                "-I", str(gs_src), "-c", str(gs_src / "Decompress.m"), "-o", str(gs_m_obj)], check=True)
gs_bin = bindir / "gop-shot"
link_bin(gs_bin, [gs_c_obj, gs_m_obj], ["CoreFoundation", "CoreGraphics", "ImageIO", "Foundation", "Metal"], is_objc=True)
gs_bin.chmod(0o755)

# 6. Wi-Fi userland services (no legacy wcn7860-firmware; firmware loads in-kernel from GpuAddon)
print("[userland] Building WCN7860 wifi services...")
wifi_src = ul / "wifi-services"
wifi_inc = drv / "soc/wifi/Sm8750Wifi"
wifi_defs = {
    "sm8750-wifi-supplicant": ([], False),
    "sm8750-wifi-controls": (["CoreFoundation", "SystemConfiguration", "IOKit"], False),
    "sm8750-wifi-join": (["Foundation", "CoreWLAN", "Security", "CoreLocation", "IOKit", "CoreFoundation"], True),
}
for name, (fws, objc) in wifi_defs.items():
    folder = wifi_src / name
    code = folder / (name + (".m" if objc else ".c"))
    obj = obj_dir / (name + ".o")
    flags = ["-fobjc-arc"] if objc else []
    subprocess.run([cc, "-target", "arm64-apple-macos14.0", "-isysroot", str(sdk), "-O2",
                    "-Wall", "-Wextra", "-I", str(wifi_src), "-I", str(wifi_inc), *flags,
                    "-c", str(code), "-o", str(obj)], check=True)
    out_bin = libexec / name
    link_bin(out_bin, [obj], fws, arm64_only=True)
    out_bin.chmod(0o755)
    pl, = folder.glob("*.plist")
    shutil.copyfile(pl, daemons / pl.name)

kick_dir = wifi_src / "sm8750-airportd-kick"
kick_bin = libexec / "sm8750-airportd-kick"
shutil.copyfile(kick_dir / "sm8750-airportd-kick.sh", kick_bin)
kick_bin.chmod(0o755)
kick_pl, = kick_dir.glob("*.plist")
shutil.copyfile(kick_pl, daemons / kick_pl.name)

print("ALL USERLAND BUILT ->", inst)
'''


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--native", action="store_true", help="Run directly on host (e.g. inside CI container)")
    parser.add_argument("--sdk", type=Path, default=SDK)
    args = parser.parse_args()

    WORK.mkdir(parents=True, exist_ok=True)
    inner_py = WORK / "_inner_build.py"
    inner_py.write_text(INNER)

    if args.native:
        env = dict(os.environ, REPO=str(ROOT), SDK=str(args.sdk.resolve()), WORK=str(WORK))
        subprocess.run([sys.executable, str(inner_py)], env=env, check=True)
    else:
        if not args.sdk.is_dir():
            raise FileNotFoundError(f"Missing macOS SDK: {args.sdk}")
        subprocess.run(
            [
                "docker", "run", "--rm", "--platform", "linux/amd64", "--network=none",
                "--user", f"{os.getuid()}:{os.getgid()}",
                "-v", f"{ROOT}:/repo:ro",
                "-v", f"{args.sdk.resolve()}:/sdk:ro",
                "-v", f"{WORK}:/work",
                "-e", "REPO=/repo", "-e", "SDK=/sdk", "-e", "WORK=/work",
                "-e", "PYTHONDONTWRITEBYTECODE=1",
                IMAGE,
                "python3", "/work/_inner_build.py",
            ],
            check=True,
        )


if __name__ == "__main__":
    main()
