#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Cross-compile the minimal zhiyu macOS userland stack natively on Linux (NO Docker required).

Included (minimal desktop + VPU decode + thermal pressure + Wi-Fi):
  - System/Library/Video/Plug-Ins/Sm8750VideoService.bundle
  - usr/local/libexec/zhiyu-thermald + Library/LaunchDaemons/org.zhiyu.thermald.plist
  - usr/local/libexec/sm8750-wifi-{supplicant,controls,join} + sm8750-airportd-kick
  - Library/LaunchDaemons/org.zhiyu.sm8750-*.plist

Requires: clang/clang++, aarch64-apple-darwin-ld (cctools-port), rcodesign, and macOS SDK.
Run `python3 tools/build-apple-toolchain.py` once to install the open-source Apple cross-linker
natively into out/apple-toolchain/ (zero Docker).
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
TOOLCHAIN = Path(os.environ.get("APPLE_TOOLCHAIN", ROOT / "out/apple-toolchain"))


def find_tool(name: str, extra: tuple[Path, ...] = ()) -> str:
    for p in extra:
        if p.is_file():
            return str(p)
    found = shutil.which(name)
    if found:
        return found
    raise FileNotFoundError(
        f"Missing required native tool '{name}'. Install it or run `python3 tools/build-apple-toolchain.py`."
    )


def build_userland(sdk: Path, work: Path, toolchain: Path) -> Path:
    tc_bin = toolchain / "bin"
    tc_lib = toolchain / "lib"
    env = dict(os.environ)
    if tc_lib.is_dir():
        prev = env.get("LD_LIBRARY_PATH", "")
        env["LD_LIBRARY_PATH"] = f"{tc_lib}:{prev}" if prev else str(tc_lib)

    cc = find_tool("clang", (Path("/usr/lib/llvm-21/bin/clang"),))
    cxx = find_tool("clang++", (Path("/usr/lib/llvm-21/bin/clang++"),))
    ld_arm64e = find_tool("aarch64-apple-darwin-ld", (tc_bin / "aarch64-apple-darwin-ld", Path("/opt/apple-toolchain/bin/aarch64-apple-darwin-ld")))
    signer = find_tool("rcodesign", (tc_bin / "rcodesign", Path("/opt/apple-toolchain/bin/rcodesign")))

    sys.path.insert(0, str(ROOT / "tools"))
    from project_identity import bundle as stamp_bundle

    inst = work / "install"
    if inst.exists():
        shutil.rmtree(inst)
    obj_dir = work / "obj"
    obj_dir.mkdir(parents=True, exist_ok=True)
    libexec = inst / "usr/local/libexec"
    daemons = inst / "Library/LaunchDaemons"
    for d in (libexec, daemons):
        d.mkdir(parents=True, exist_ok=True)

    def run(cmd: list[str]) -> None:
        subprocess.run(cmd, env=env, check=True)

    def link_bin(out_path: Path, objs: list[Path], frameworks: list[str], *, bundle: bool = False, is_objc: bool = False, arm64_only: bool = False) -> None:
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
            cmd += ["-o", str(out_path), *[str(o) for o in objs]]
            for fw in frameworks:
                cmd += ["-framework", fw]
            if is_objc:
                cmd += ["-lobjc"]
            cmd += ["-lSystem"]
        run(cmd)

    # 1. Sm8750VideoService.bundle (Iris VPU 3.5 hardware decode service for sandboxed apps)
    print("[userland] Building Sm8750VideoService.bundle...")
    vs_src = USERLAND / "video-service"
    vs_drv = DRIVERS / "soc/video"
    vs_work = work / "video-service"
    vs_work.mkdir(parents=True, exist_ok=True)
    (vs_work / "ZhiyuVideoBoard.h").write_text(
        "#pragma once\n"
        "#define ZHIYU_VIDEO_CARVEOUT_BASE 0x9c300000ULL\n"
        "#define ZHIYU_VIDEO_CARVEOUT_SIZE 0x800000ULL\n"
        '#define ZHIYU_VIDEO_FIRMWARE_PATH "Sm8750Video/vpu35_4v.mbn"\n'
        "#define ZHIYU_VIDEO_FIRMWARE_SIZE 2409160u\n"
        '#define ZHIYU_VIDEO_FIRMWARE_SHA256 "523468f5bc86"\n'
    )
    inv_tool = vs_work / "video-service-inventory"
    run([cxx, "-std=c++17", "-O1", "-I", str(vs_work), "-I", str(vs_drv), "-I", str(vs_drv / "vt"),
         str(vs_src / "inventory.cpp"), "-o", str(inv_tool)])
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
    run([cxx, "-target", "arm64e-apple-macos14.0", "-isysroot", str(sdk), "-std=c++17",
         "-fno-exceptions", "-fno-rtti", "-Wall", "-Wextra", "-Werror", "-O2",
         "-I", str(vs_drv / "vt"), "-c", str(vs_src / "Sm8750VideoService.cpp"), "-o", str(vs_obj)])
    vs_bin = vs_bundle / "Contents/MacOS/Sm8750VideoService"
    link_bin(vs_bin, [vs_obj], ["VideoToolbox", "CoreFoundation"], bundle=True)
    run([signer, "sign", "--config-file", "/dev/null", str(vs_bundle)])
    vs_bin.chmod(0o755)

    # 2. zhiyu-thermald (event-driven thermal pressure & Low Power Mode daemon)
    print("[userland] Building zhiyu-thermald...")
    th_src = USERLAND / "thermald"
    th_obj = obj_dir / "zhiyu-thermald.o"
    run([cc, "-target", "arm64e-apple-macos14.0", "-isysroot", str(sdk), "-D_DARWIN_C_SOURCE",
         "-Wall", "-Wextra", "-Werror", "-O2", "-fobjc-arc", "-fblocks",
         "-I", str(th_src), "-c", str(th_src / "zhiyu-thermald.m"), "-o", str(th_obj)])
    th_bin = libexec / "zhiyu-thermald"
    link_bin(th_bin, [th_obj], ["Foundation", "CoreFoundation", "IOKit"], is_objc=True)
    run([signer, "sign", "--config-file", "/dev/null", "--binary-identifier", "org.zhiyu.thermald", str(th_bin)])
    th_bin.chmod(0o755)
    shutil.copyfile(th_src / "org.zhiyu.thermald.plist", daemons / "org.zhiyu.thermald.plist")

    # 3. WCN7860 Wi-Fi services (supplicant, controls, join, airportd-kick)
    print("[userland] Building WCN7860 wifi services...")
    wifi_src = USERLAND / "wifi-services"
    wifi_inc = DRIVERS / "soc/wifi/Sm8750Wifi"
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
        run([cc, "-target", "arm64-apple-macos14.0", "-isysroot", str(sdk), "-O2",
             "-Wall", "-Wextra", "-I", str(wifi_src), "-I", str(wifi_inc), *flags,
             "-c", str(code), "-o", str(obj)])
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

    print(f"ALL USERLAND BUILT -> {inst}")
    return inst


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sdk", type=Path, default=SDK)
    parser.add_argument("--work", type=Path, default=WORK)
    parser.add_argument("--toolchain", type=Path, default=TOOLCHAIN)
    args = parser.parse_args()

    if not args.sdk.is_dir():
        raise FileNotFoundError(f"Missing macOS SDK: {args.sdk}")
    build_userland(args.sdk.resolve(), args.work.resolve(), args.toolchain.resolve())


if __name__ == "__main__":
    main()
