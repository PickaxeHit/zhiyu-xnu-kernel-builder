#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""CI driver to build ONLY the open-source XNU kernel.macho for zhiyu (TB378FC / SM8750P).

Targets macOS 27.3 (26C62 / mac17j) from PickaxeHit/xnu-zhiyu (branch zhiyu-12377.121.6),
supporting both native macOS runners (macos-15-intel, macos-14, macos-15) and Linux cross-compile
runners (ubuntu-24.04-arm, ubuntu-latest) with no PATCHES_REPO_URL dependency.

Outputs (in --output-dir, default out/ci-kernel):
  - kernel.macho
  - kernel.macho.sha256
  - kernel-manifest.json
  - build.log (when invoked via workflow or --log-file)
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import lzma
import os
import platform
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import urllib.request
import xml.etree.ElementTree as ElementTree
import zipfile
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REF_ROOT = ROOT / "refs/onepluspad-2pro-macos"
DEFAULT_BOARD_TOML = ROOT / "boards/zhiyu/board.toml"
DEFAULT_PLATFORM_PATCHES_DIR = ROOT / "patches/platform"

# Pinned upstream specifications aligned with 26C62 / mac17j.
KERNEL_BASE_ADDR = 0xFFFFFFF007004000
TARGET_BUILD = "26C62"
TARGET_MEMBER = "kernelcache.release.mac17j"
XNU_VERSION = "xnu-12377.121.6"
XNU_URL = "https://github.com/PickaxeHit/xnu-zhiyu.git"
XNU_REF = "zhiyu-12377.121.6"
BUILDER_URL = "https://github.com/Droid-VM/macOS-DroidVM.git"
BUILDER_COMMIT = "854aac22da246ae8ddacf253e19ad9b04c37d2dd"

# Pinned open-source header/support repos from macOS-DroidVM configs/env.lock.json.
AVAILABILITY_URL = "https://github.com/apple-oss-distributions/AvailabilityVersions.git"
AVAILABILITY_COMMIT = "149b1777f3e8c2133042d8e188f72e3adf6a7110"
LIBPLATFORM_URL = "https://github.com/apple-oss-distributions/libplatform.git"
LIBPLATFORM_COMMIT = "b7ed7cf5cf7dd12b98672435db2225a860f199d8"
LIBDISPATCH_URL = "https://github.com/apple-oss-distributions/libdispatch.git"
LIBDISPATCH_COMMIT = "701f4d1a24ae9c6863901bbbb22624b7d1b87321"
ARMCPU_URL = "https://github.com/UniXNU/ArmCpu.git"
ARMCPU_COMMIT = "1951cc8444b340d7d8879e9418220cf29eb711d7"
ARMDTPLATFORM_URL = "https://github.com/UniXNU/ArmDTPlatform.git"
ARMDTPLATFORM_COMMIT = "0d544705c2e89725caabc0542bb96bc8febd8c70"

XNU_ARCH = "arm64e"
XNU_CONFIG = "DEVELOPMENT_ARM64_BCM2837"
DEPLOYMENT_TARGET_FLAGS = "-miphoneos-version-min=26.0 -DXNU_TARGET_OS_OSX"
DEFAULT_SDAM_OFFSET = 0x60
SDAM_OFFSET_MIN = 0x40
SDAM_OFFSET_MAX = 0x78
KERNEL_BUILDER = "zhiyu"
REQUIRED_VERSION_MARKER = "zhiyu-macos"
FORBIDDEN_VERSION_MARKERS = ("onepluspad-2pro-macos", "yzddmr6")
SEGADDRS_RENAME_FLAG = "-Wl,-rename_section,__TEXT,__cstring,__TEXT_EXEC,__cstring"

# Embedded fallback matching refs/onepluspad-2pro-macos/pins/kernel-build.lock.toml [mac17j_segments]
# so the CI driver remains standalone even when gitignored refs/ is absent on GitHub Actions.
DEFAULT_MAC17J_SEGMENTS: dict[str, int] = {
    "__TEXT": 0x4000,
    "__DATA_CONST": 0xDC4000,
    "__LASTDATA_CONST": 0xF3C000,
    "__TEXT_EXEC": 0x4A1C000,
    "__KLD": 0x54A8000,
    "__LAST": 0x54B8000,
    "__KLDDATA": 0x58B0000,
    "__DATA": 0x58B8000,
    "__BOOTDATA": 0x5A2C000,
    "__PRELINK_TEXT": 0x54C4000,
    "__PRELINK_DATA": 0x5B10000,
    "__PRELINK_INFO": 0x5B14000,
    "__PLK_TEXT_EXEC": 0x5B18000,
    "__PLK_DATA_CONST": 0x5B1C000,
    "__PLK_LLVM_COV": 0x5B20000,
    "__PLK_LINKEDIT": 0x5B24000,
    "__LINKINFO": 0x5D48000,
}

# Only the 4 private header groups missing from open-source xnu-12377 are extracted from the KDK.
KDK_PLATFORM_PREFIX = "System/Library/Frameworks/Kernel.framework/Versions/A/PrivateHeaders/platform/"
KDK_HEADER_MODULES = ("CoreEntitlements", "TrustCache", "CodeSignature", "TrustedExecutionMonitor")
KDK_WANTED_PAYLOADS = {
    "KDK_SDK.pkg/Payload": tuple(KDK_PLATFORM_PREFIX + name + "/" for name in KDK_HEADER_MODULES),
    "KDK.pkg/Payload": ("System/Library/KernelSupport/CoreEntitlements/",),
}

# OSKextGrabPgoDataLocked() (libkern/c++/OSKext.cpp) references these symbols for PGO-instrumented kexts only.
PGO_STUB_SOURCE = """/* SPDX-License-Identifier: BSD-2-Clause-Patent */
#include <stddef.h>
#include <stdint.h>

uint64_t __llvm_profile_get_size_for_buffer_internal(
    const char *data_begin, const char *data_end,
    const char *counters_begin, const char *counters_end,
    const char *bitmap_begin, const char *bitmap_end,
    const char *names_begin, const char *names_end,
    const char *vtable_begin, const char *vtable_end,
    const char *vnames_begin, const char *vnames_end) {
  (void)data_begin; (void)data_end; (void)counters_begin; (void)counters_end;
  (void)bitmap_begin; (void)bitmap_end; (void)names_begin; (void)names_end;
  (void)vtable_begin; (void)vtable_end; (void)vnames_begin; (void)vnames_end;
  return 0;
}

int __llvm_profile_write_buffer_internal(
    char *buffer,
    const char *data_begin, const char *data_end,
    const char *counters_begin, const char *counters_end,
    const char *bitmap_begin, const char *bitmap_end,
    const char *names_begin, const char *names_end) {
  (void)buffer; (void)data_begin; (void)data_end; (void)counters_begin;
  (void)counters_end; (void)bitmap_begin; (void)bitmap_end;
  (void)names_begin; (void)names_end;
  return -1;
}
"""

# Mach-O 64-bit constants
MH_MAGIC_64 = 0xFEEDFACF
CPU_TYPE_ARM64 = 0x0100000C
CPU_SUBTYPE_ARM64E = 2
CPU_SUBTYPE_MASK = 0x00FFFFFF
MH_EXECUTE = 2
LC_SEGMENT_64 = 0x19


def run(*args, **kwargs) -> subprocess.CompletedProcess:
    cmd = [str(a) for a in args]
    return subprocess.run(cmd, check=True, **kwargs)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def load_mac17j_segments(lock_file: Path | None) -> tuple[dict[str, int], str]:
    if lock_file and lock_file.is_file():
        data = tomllib.loads(lock_file.read_text())
        if "mac17j_segments" in data:
            return dict(data["mac17j_segments"]), str(lock_file)
    return dict(DEFAULT_MAC17J_SEGMENTS), "embedded-default"


def resolve_sdam_offset(board_toml: Path, override: int | None) -> tuple[int, str]:
    if override is not None:
        sdam_off = override
        source = "cli-override"
    elif board_toml.is_file():
        cfg = tomllib.loads(board_toml.read_text())
        sleep_cfg = cfg.get("sleep")
        if isinstance(sleep_cfg, dict) and "sdam_poll_offset" in sleep_cfg:
            sdam_off = int(sleep_cfg["sdam_poll_offset"])
            source = f"{board_toml}:[sleep].sdam_poll_offset"
        else:
            sdam_off = DEFAULT_SDAM_OFFSET
            source = (
                f"default ({DEFAULT_SDAM_OFFSET:#x}; note: {board_toml.name} has no "
                "[sleep].sdam_poll_offset)"
            )
    else:
        sdam_off = DEFAULT_SDAM_OFFSET
        source = f"default ({DEFAULT_SDAM_OFFSET:#x})"

    if not (SDAM_OFFSET_MIN <= sdam_off <= SDAM_OFFSET_MAX):
        raise ValueError(
            f"SM8750_SLEEP_SDAM_OFFSET {sdam_off:#x} outside SDAM2 nvmem window "
            f"{SDAM_OFFSET_MIN:#x}..{SDAM_OFFSET_MAX:#x}"
        )
    return sdam_off, source


def build_extra_cflags(sdam_off: int) -> str:
    return (
        "-DXNU_NATIVE_CS_HASH_CACHE=1 "
        "-DXNU_VM_GUEST=0 "
        "-DXNU_OWNER_DATA_MOUNT=1 "
        "-DXNU_NATIVE_RAM_BLOCK=1 "
        "-DXNU_OWNER_CACHE_MOUNT=1 "
        "-DXNU_OWNER_BOOT_MANIFEST=1 "
        f"-DSM8750_SLEEP_SDAM_OFFSET={sdam_off:#x}"
    )


def build_segaddrs_flag(segments: dict[str, int]) -> str:
    layout = " ".join(
        f"-Wl,-segaddr,{name},{KERNEL_BASE_ADDR + offset:#x}"
        for name, offset in segments.items()
    )
    return f"{SEGADDRS_RENAME_FLAG} {layout}"


def git_head_sha(repo: Path) -> str:
    try:
        res = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        )
        return res.stdout.strip()
    except (subprocess.SubprocessError, FileNotFoundError):
        return "unknown"


# ---------------------------------------------------------------------------
# Pure-Python Mach-O 64-bit arm64e parser & strict self-checks
# ---------------------------------------------------------------------------

def parse_macho_64(data: bytes) -> dict:
    """Parse a 64-bit little-endian Mach-O header and all LC_SEGMENT_64 commands."""
    if len(data) < 32:
        raise ValueError("File too small to be a Mach-O 64-bit binary")
    magic, cputype, cpusubtype, filetype, ncmds, sizeofcmds, flags, _reserved = struct.unpack_from(
        "<IIIIIIII", data, 0
    )
    if magic != MH_MAGIC_64:
        raise ValueError(f"Invalid Mach-O 64-bit magic: {magic:#x} (expected {MH_MAGIC_64:#x})")
    if 32 + sizeofcmds > len(data):
        raise ValueError("Mach-O load commands extend past end of file")

    segments: dict[str, dict[str, int]] = {}
    offset = 32
    for _ in range(ncmds):
        if offset + 8 > len(data):
            raise ValueError("Truncated Mach-O load command header")
        cmd, cmdsize = struct.unpack_from("<II", data, offset)
        if cmdsize < 8 or offset + cmdsize > len(data):
            raise ValueError(f"Invalid load command size {cmdsize} at offset {offset:#x}")
        if cmd == LC_SEGMENT_64:
            if cmdsize < 72:
                raise ValueError(f"Truncated LC_SEGMENT_64 at offset {offset:#x}")
            segname_raw, vmaddr, vmsize, fileoff, filesize, maxprot, initprot, nsects, segflags = (
                struct.unpack_from("<16sQQQQIIII", data, offset + 8)
            )
            segname = segname_raw.split(b"\x00", 1)[0].decode("ascii", errors="replace")
            segments[segname] = {
                "vmaddr": vmaddr,
                "vmsize": vmsize,
                "fileoff": fileoff,
                "filesize": filesize,
                "maxprot": maxprot,
                "initprot": initprot,
                "nsects": nsects,
                "flags": segflags,
            }
        offset += cmdsize

    return {
        "magic": magic,
        "cputype": cputype,
        "cpusubtype": cpusubtype,
        "filetype": filetype,
        "ncmds": ncmds,
        "sizeofcmds": sizeofcmds,
        "flags": flags,
        "segments": segments,
    }


def extract_darwin_version_strings(data: bytes) -> list[str]:
    """Find embedded Darwin Kernel Version strings inside kernel.macho."""
    matches = re.findall(rb"Darwin Kernel Version [^\x00\n]{1,512}", data)
    return [m.decode("utf-8", errors="replace") for m in matches]


def verify_kernel_macho(
    kernel_path: Path,
    expected_segments: dict[str, int],
    *,
    required_marker: str = REQUIRED_VERSION_MARKER,
    forbidden_markers: tuple[str, ...] = FORBIDDEN_VERSION_MARKERS,
    cross_check_otool: bool = True,
) -> dict:
    """Strictly verify Mach-O header, mac17j_segments addresses, and kernel version identity."""
    if not kernel_path.is_file():
        raise FileNotFoundError(f"kernel.macho not found: {kernel_path}")

    data = kernel_path.read_bytes()
    info = parse_macho_64(data)
    errors: list[str] = []

    if info["cputype"] != CPU_TYPE_ARM64:
        errors.append(f"cputype {info['cputype']:#x} != CPU_TYPE_ARM64 ({CPU_TYPE_ARM64:#x})")
    subtype_base = info["cpusubtype"] & CPU_SUBTYPE_MASK
    if subtype_base != CPU_SUBTYPE_ARM64E:
        errors.append(f"cpusubtype {subtype_base} != CPU_SUBTYPE_ARM64E ({CPU_SUBTYPE_ARM64E})")
    if info["filetype"] != MH_EXECUTE:
        errors.append(f"filetype {info['filetype']} != MH_EXECUTE ({MH_EXECUTE})")

    # Segment address verification against kernel-build.lock.toml [mac17j_segments]
    segment_report: dict[str, dict] = {}
    actual_segs = info["segments"]
    for seg_name, rel_off in expected_segments.items():
        expected_va = KERNEL_BASE_ADDR + rel_off
        if seg_name not in actual_segs:
            errors.append(f"Missing required mac17j segment: {seg_name} (expected {expected_va:#x})")
            segment_report[seg_name] = {
                "expected_va": f"{expected_va:#x}",
                "actual_va": None,
                "ok": False,
            }
        else:
            actual_va = actual_segs[seg_name]["vmaddr"]
            ok = actual_va == expected_va
            if not ok:
                errors.append(
                    f"Segment {seg_name} vmaddr mismatch: actual {actual_va:#x} != expected {expected_va:#x}"
                )
            segment_report[seg_name] = {
                "expected_va": f"{expected_va:#x}",
                "actual_va": f"{actual_va:#x}",
                "vmsize": f"{actual_segs[seg_name]['vmsize']:#x}",
                "ok": ok,
            }

    # Optional cross-check with macOS otool -l when running on macOS
    otool_checked = False
    if cross_check_otool and platform.system() == "Darwin" and shutil.which("otool"):
        try:
            res = subprocess.run(["otool", "-l", str(kernel_path)], capture_output=True, text=True, check=True)
            otool_checked = True
            cur_seg = None
            for line in res.stdout.splitlines():
                s = line.strip()
                if s.startswith("segname "):
                    cur_seg = s.split(None, 1)[1].strip()
                elif s.startswith("vmaddr ") and cur_seg in expected_segments:
                    vm_val = int(s.split(None, 1)[1].strip(), 16)
                    exp_val = KERNEL_BASE_ADDR + expected_segments[cur_seg]
                    if vm_val != exp_val:
                        errors.append(
                            f"otool mismatch for {cur_seg}: {vm_val:#x} != expected {exp_val:#x}"
                        )
                    cur_seg = None
        except subprocess.SubprocessError as exc:
            errors.append(f"otool -l cross-check failed: {exc}")

    # Version string identity verification
    version_strings = extract_darwin_version_strings(data)
    if not version_strings:
        errors.append("No embedded 'Darwin Kernel Version ...' string found in kernel.macho")
    else:
        if not any(required_marker in s for s in version_strings):
            errors.append(
                f"Kernel version string does not contain required marker {required_marker!r}: "
                f"{version_strings[0]!r}"
            )
    for bad in forbidden_markers:
        if any(bad in s for s in version_strings):
            errors.append(f"Kernel version string contains forbidden marker {bad!r}")

    # Also ensure forbidden builder markers do not appear anywhere in the embedded strings
    for bad in forbidden_markers:
        if bad.encode("utf-8") in data:
            errors.append(f"kernel.macho contains forbidden string {bad!r}")

    result = {
        "ok": len(errors) == 0,
        "errors": errors,
        "file_size": len(data),
        "sha256": sha256_file(kernel_path),
        "macho": {
            "magic": f"{info['magic']:#x}",
            "cputype": "ARM64",
            "cpusubtype": f"ARM64E (raw {info['cpusubtype']:#x})",
            "filetype": "MH_EXECUTE",
            "ncmds": info["ncmds"],
            "otool_cross_checked": otool_checked,
        },
        "version_strings": version_strings,
        "segments_verified": sum(1 for v in segment_report.values() if v["ok"]),
        "segments_expected": len(expected_segments),
        "segments": segment_report,
    }
    return result


def write_outputs(
    output_dir: Path,
    kernel_path: Path,
    verify_result: dict,
    *,
    sdam_off: int,
    sdam_source: str,
    version: str,
    lock_source: str,
    sdk_info: dict | None = None,
    host_mode: str = "macos",
    xnu_url: str = XNU_URL,
    xnu_ref: str = XNU_REF,
    xnu_commit: str = "unknown",
) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    sha_hex = verify_result["sha256"]
    (output_dir / "kernel.macho.sha256").write_text(f"{sha_hex}  kernel.macho\n")

    manifest = {
        "board": "zhiyu",
        "model": "Lenovo TB378FC",
        "soc": "SM8750P",
        "target_build": TARGET_BUILD,
        "target_member": TARGET_MEMBER,
        "version": version,
        "host_mode": host_mode,
        "git_commit": os.environ.get("GITHUB_SHA") or git_head_sha(ROOT),
        "xnu": {
            "version": XNU_VERSION,
            "url": xnu_url,
            "ref": xnu_ref,
            "commit": xnu_commit,
            "arch": XNU_ARCH,
            "config": XNU_CONFIG,
            "deployment_flags": DEPLOYMENT_TARGET_FLAGS,
        },
        "builder": {
            "url": BUILDER_URL,
            "commit": BUILDER_COMMIT,
            "kernel_builder": KERNEL_BUILDER,
            "objroot": f"zhiyu-macos-{version}/{XNU_VERSION}",
        },
        "sdam": {
            "sleep_sdam_offset": f"{sdam_off:#x}",
            "source": sdam_source,
        },
        "extra_cflags": build_extra_cflags(sdam_off),
        "sdk": sdk_info or {},
        "lock_source": lock_source,
        "kernel": {
            "filename": "kernel.macho",
            "size_bytes": verify_result["file_size"],
            "sha256": sha_hex,
            "base_addr": f"{KERNEL_BASE_ADDR:#x}",
            "macho": verify_result["macho"],
            "version_strings": verify_result["version_strings"],
            "segments_verified": verify_result["segments_verified"],
            "segments_expected": verify_result["segments_expected"],
            "segments": verify_result["segments"],
        },
        "generated_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
    }
    (output_dir / "kernel-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    print(f"[manifest] Wrote {output_dir / 'kernel.macho.sha256'}")
    print(f"[manifest] Wrote {output_dir / 'kernel-manifest.json'}")


# ---------------------------------------------------------------------------
# KDK 4-module header extraction (native macOS hdiutil or 7z fallback)
# ---------------------------------------------------------------------------

def _xar_entries(pkg: Path) -> dict[str, tuple[int, int, str]]:
    with pkg.open("rb") as handle:
        magic, header_size, _, toc_packed, _, _ = struct.unpack(">4sHHQQI", handle.read(28))
        if magic != b"xar!":
            raise RuntimeError(f"{pkg}: not a xar archive")
        handle.seek(header_size)
        toc = ElementTree.fromstring(zlib.decompress(handle.read(toc_packed)))
    heap = header_size + toc_packed
    entries: dict[str, tuple[int, int, str]] = {}

    def walk(node, prefix: str) -> None:
        for item in node.findall("file"):
            path = prefix + item.findtext("name")
            data = item.find("data")
            if data is not None:
                encoding = data.find("encoding").get("style")
                entries[path] = (
                    heap + int(data.findtext("offset")),
                    int(data.findtext("length")),
                    encoding,
                )
            walk(item, path + "/")

    walk(toc.find("toc"), "")
    return entries


def _pbzx_chunks(handle, length: int):
    end = handle.tell() + length
    if handle.read(4) != b"pbzx":
        raise RuntimeError("KDK payload is not pbzx")
    handle.read(8)
    while handle.tell() < end:
        _, size = struct.unpack(">QQ", handle.read(16))
        chunk = handle.read(size)
        yield lzma.decompress(chunk) if chunk.startswith(b"\xfd7zXZ\x00") else chunk


class _ChunkStream:
    def __init__(self, chunks):
        self.chunks = chunks
        self.buf = bytearray()

    def read(self, size: int) -> bytes:
        while len(self.buf) < size:
            chunk = next(self.chunks, None)
            if chunk is None:
                raise RuntimeError("KDK payload ends inside a cpio record")
            self.buf += chunk
        out = bytes(self.buf[:size])
        del self.buf[:size]
        return out


def _extract_cpio(stream: _ChunkStream, prefixes: tuple[str, ...], output: Path) -> int:
    count = 0
    while True:
        header = stream.read(76)
        if header[:6] != b"070707":
            raise RuntimeError("KDK payload is not an odc cpio archive")
        mode = int(header[18:24], 8)
        name_size = int(header[59:65], 8)
        file_size = int(header[65:76], 8)
        name = stream.read(name_size)[:-1].decode()
        data = stream.read(file_size)
        if name == "TRAILER!!!":
            return count
        name = name.removeprefix("./")
        if mode & 0o170000 == 0o100000 and name.startswith(prefixes):
            target = output / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            count += 1


def _copy_kdk_pkg_from_dmg(dmg: Path, work: Path) -> Path:
    target = work / "KernelDebugKit.pkg"
    if platform.system() == "Darwin" and shutil.which("hdiutil"):
        mountpoint = work / "kdk-mount"
        mountpoint.mkdir(parents=True, exist_ok=True)
        run("hdiutil", "attach", "-readonly", "-nobrowse", "-quiet", "-mountpoint", mountpoint, dmg)
        try:
            matches = list(mountpoint.rglob("KernelDebugKit.pkg"))
            if not matches:
                raise FileNotFoundError(f"{dmg}: no KernelDebugKit.pkg found in mounted DMG")
            shutil.copyfile(matches[0], target)
        finally:
            subprocess.run(["hdiutil", "detach", "-quiet", str(mountpoint)], check=False)
    else:
        run("7z", "e", "-y", f"-o{work}", dmg, "*/KernelDebugKit.pkg", "-r", stdout=subprocess.DEVNULL)
    if not target.is_file():
        raise FileNotFoundError(f"{dmg}: failed to extract KernelDebugKit.pkg")
    return target


def download_kdk(url: str, dest: Path, sha256_expected: str | None, auth_header: str | None) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    partial = dest.with_suffix(dest.suffix + ".part")
    req = urllib.request.Request(url)
    if auth_header:
        if ":" not in auth_header:
            raise ValueError("KDK_AUTH_HEADER must be formatted as 'Header-Name: value'")
        k, v = auth_header.split(":", 1)
        req.add_header(k.strip(), v.strip())
    print(f"[kdk] Downloading KDK to temporary path {dest} ...", flush=True)
    with urllib.request.urlopen(req, timeout=180) as resp, partial.open("wb") as out:
        shutil.copyfileobj(resp, out, 1 << 20)
    if sha256_expected:
        got = sha256_file(partial)
        if got.lower() != sha256_expected.lower():
            partial.unlink(missing_ok=True)
            raise ValueError(f"KDK SHA-256 mismatch: got {got}, expected {sha256_expected}")
        print(f"[kdk] SHA-256 verified: {got}", flush=True)
    partial.rename(dest)
    return dest


def extract_kdk_headers(dmg: Path, output: Path, sha256_expected: str | None = None) -> None:
    if sha256_expected:
        got = sha256_file(dmg)
        if got.lower() != sha256_expected.lower():
            raise ValueError(f"{dmg}: SHA-256 mismatch (got {got}, expected {sha256_expected})")
    if output.exists():
        shutil.rmtree(output)
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="zhiyu-kdk-") as tmp:
        work = Path(tmp)
        pkg = _copy_kdk_pkg_from_dmg(dmg.resolve(), work)
        entries = _xar_entries(pkg)
        with pkg.open("rb") as handle:
            for payload, prefixes in KDK_WANTED_PAYLOADS.items():
                if payload not in entries:
                    raise RuntimeError(f"{dmg}: {payload} missing from KernelDebugKit.pkg")
                offset, length, encoding = entries[payload]
                if encoding != "application/octet-stream":
                    raise RuntimeError(f"{payload}: unexpected xar encoding {encoding}")
                handle.seek(offset)
                count = _extract_cpio(_ChunkStream(_pbzx_chunks(handle, length)), prefixes, output)
                if not count:
                    raise RuntimeError(f"{payload}: none of {prefixes} found")
                print(f"[kdk] Extracted {count} headers from {payload}", flush=True)
    # Log only non-proprietary metadata (relative paths, sizes, symbol presence) for CI diagnosis.
    for hdr in sorted(p for p in output.rglob("*") if p.is_file() and not p.name.startswith(".")):
        rel = hdr.relative_to(output)
        raw = hdr.read_bytes()
        flags = [sym for sym in ("CEContext_t", "TrustCache_t", "TCReturn_t", "kUUIDSize", "TCType_t") if sym.encode() in raw]
        flag_str = f" symbols={','.join(flags)}" if flags else ""
        print(f"[kdk]   {rel} ({len(raw)} B){flag_str}", flush=True)
    (output / ".kdk-headers").write_text(f"{','.join(KDK_HEADER_MODULES)}\n")


# ---------------------------------------------------------------------------
# Native macOS toolchain & SDK overlay helpers
# ---------------------------------------------------------------------------

def detect_native_xcode_and_sdk() -> dict:
    if platform.system() != "Darwin":
        raise RuntimeError(
            "Native kernel compilation requires macOS (GitHub-hosted macos-15 runner). "
            f"Current OS: {platform.system()}"
        )
    xcode_ver = subprocess.run(
        ["xcodebuild", "-version"], capture_output=True, text=True, check=True
    ).stdout.strip().replace("\n", " | ")
    sdk_path = Path(
        subprocess.run(
            ["xcrun", "--sdk", "iphoneos", "--show-sdk-path"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    )
    sdk_ver = subprocess.run(
        ["xcrun", "--sdk", "iphoneos", "--show-sdk-version"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    settings_path = sdk_path / "SDKSettings.json"
    if not settings_path.is_file():
        raise FileNotFoundError(f"Missing SDKSettings.json in iPhoneOS SDK: {sdk_path}")
    settings = json.loads(settings_path.read_text())
    major = int(sdk_ver.split(".", 1)[0])
    if "iphoneos" not in settings.get("SupportedTargets", {}) or major < 17:
        raise RuntimeError(
            f"Incompatible iPhoneOS SDK {sdk_ver} at {sdk_path}; XNU {XNU_VERSION} requires iPhoneOS 17+"
        )
    for rel in ("usr/include/TargetConditionals.h", "usr/include/mach/mach_types.h", "usr/include/sys/cdefs.h"):
        if not (sdk_path / rel).is_file():
            raise RuntimeError(f"Incomplete iPhoneOS SDK at {sdk_path}: missing {rel}")

    return {
        "xcode": xcode_ver,
        "iphoneos_sdk_path": str(sdk_path),
        "iphoneos_sdk_version": sdk_ver,
        "sdk_settings_sha256": sha256_file(settings_path),
    }


def _symlink_overlay(dst: Path, src: Path, mutable: list[tuple[str, ...]]) -> None:
    """Create a shallow symlink tree of src at dst, leaving relative paths in mutable writable."""
    dst.mkdir(parents=True, exist_ok=True)
    recurse = {parts[0] for parts in mutable if len(parts) > 1}
    skip = {parts[0] for parts in mutable if len(parts) == 1}
    for entry in src.iterdir():
        name = entry.name
        child = dst / name
        if name in skip:
            if child.is_symlink():
                child.unlink()
            if not child.exists() and entry.is_file():
                shutil.copyfile(entry, child)
            continue
        if name in recurse and entry.is_dir():
            sub = [parts[1:] for parts in mutable if parts[0] == name and len(parts) > 1]
            _symlink_overlay(child, entry, sub)
        elif not child.is_symlink() or os.readlink(child) != str(entry):
            if child.is_symlink() or child.is_file():
                child.unlink()
            elif child.is_dir():
                shutil.rmtree(child)
            child.symlink_to(entry)
    for parts in mutable:
        if len(parts) > 1 and not (dst / Path(*parts[:-1])).exists():
            (dst / Path(*parts[:-1])).mkdir(parents=True, exist_ok=True)


def stage_ios_sdk(target: Path, sdk_path: Path) -> None:
    _symlink_overlay(
        target,
        sdk_path,
        [
            ("usr", "include", "AvailabilityVersions.h"),
            ("usr", "local", "libexec", "availability.pl"),
        ],
    )


def build_pgo_stub_macos(archive: Path) -> None:
    archive.parent.mkdir(parents=True, exist_ok=True)
    source = archive.with_suffix(".c")
    obj = archive.with_suffix(".o")
    source.write_text(PGO_STUB_SOURCE)
    clang = subprocess.run(
        ["xcrun", "--find", "clang"], capture_output=True, text=True, check=True
    ).stdout.strip()
    ar = subprocess.run(
        ["xcrun", "--find", "ar"], capture_output=True, text=True, check=True
    ).stdout.strip()
    run(
        clang, "-target", "arm64e-apple-ios26.0", "-ffreestanding",
        "-fno-stack-protector", "-mno-implicit-float", "-O2",
        "-Wall", "-Wextra", "-Werror", "-c", source, "-o", obj,
    )
    archive.unlink(missing_ok=True)
    run(ar, "rcs", archive, obj)


def resolve_platform_patch(platform_patches_dir: Path, patches_dir: Path | None, filename: str) -> Path:
    """Locate a vendored platform patch file (preferring --platform-patches-dir)."""
    candidates = [platform_patches_dir / filename]
    if patches_dir is not None:
        candidates.append(patches_dir / "platform" / filename)
        candidates.append(patches_dir / filename)
    for path in candidates:
        if path.is_file():
            return path
    raise FileNotFoundError(f"Missing platform patch {filename}; checked: {', '.join(str(p) for p in candidates)}")


def apply_patch_idempotent(patch_file: Path, cwd: Path) -> bool:
    """Apply patch with -E (remove emptied files) unless already applied. Returns True if newly applied."""
    applied = subprocess.run(
        ["patch", "-E", "--dry-run", "--reverse", "--force", "--batch", "--fuzz=0", "-p1", "-i", str(patch_file)],
        cwd=cwd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if applied.returncode == 0:
        return False
    run("patch", "-E", "--batch", "--forward", "--fuzz=0", "-p1", "-i", patch_file, cwd=cwd)
    return True


def verify_xnu_tree_clean(xnu_tree: Path) -> None:
    """Guard against BSD patch leaving empty/shadowing files under EXTERNAL_HEADERS (e.g. TrustCache/API.h)."""
    ext_dir = xnu_tree / "EXTERNAL_HEADERS"
    if not ext_dir.is_dir():
        return
    shadow = ext_dir / "TrustCache/API.h"
    if shadow.exists():
        raise RuntimeError(
            f"Forbidden shadowing header present in XNU tree: {shadow} "
            "(would shadow KDK TrustCache headers and break amfi.h)"
        )
    empty_files = [
        str(p.relative_to(xnu_tree))
        for p in sorted(ext_dir.rglob("*"))
        if p.is_file() and p.stat().st_size == 0
    ]
    if empty_files:
        raise RuntimeError(
            f"Found 0-byte leftover file(s) under EXTERNAL_HEADERS/: {', '.join(empty_files[:10])}"
        )


def resolve_multiarch() -> str:
    """Resolve Debian multiarch libdir name dynamically (aarch64-linux-gnu or x86_64-linux-gnu)."""
    try:
        res = subprocess.run(
            ["dpkg-architecture", "-qDEB_HOST_MULTIARCH"],
            capture_output=True,
            text=True,
            check=True,
        )
        if res.stdout.strip():
            return res.stdout.strip()
    except (subprocess.SubprocessError, FileNotFoundError):
        pass
    machine = platform.machine().lower()
    if machine in ("aarch64", "arm64"):
        return "aarch64-linux-gnu"
    if machine in ("x86_64", "amd64"):
        return "x86_64-linux-gnu"
    return f"{machine}-linux-gnu"


def detect_linux_toolchain(apple_tc: Path) -> dict:
    """Discover LLVM 21, host multiarch static libs, and open-source Apple cross-toolchain on Linux."""
    if platform.system() != "Linux":
        raise RuntimeError(f"Linux cross-compile mode requires Linux host; current OS: {platform.system()}")

    def pick_llvm(name: str, alt: str | None = None) -> str:
        for cand in (Path("/usr/lib/llvm-21/bin") / name,):
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)
        for nm in ([alt] if alt else []) + [name]:
            found = shutil.which(nm)
            if found:
                return found
        return ""

    clang = pick_llvm("clang", "clang-21")
    clangxx = pick_llvm("clang++", "clang++-21")
    llvm_ar = pick_llvm("llvm-ar", "llvm-ar-21")
    dsymutil = pick_llvm("dsymutil", "dsymutil-21")
    for label, path in (("clang-21", clang), ("clang++-21", clangxx), ("dsymutil", dsymutil)):
        if not path:
            raise RuntimeError(f"Missing required Linux LLVM 21 tool: {label}")

    tc_bin = apple_tc / "bin"
    required_tc = [
        tc_bin / "mig",
        tc_bin / "migcom",
        *(tc_bin / f"aarch64-apple-darwin-{t}" for t in ("ld", "ar", "nm", "lipo", "libtool", "otool", "strip", "nmedit")),
        apple_tc / "cctools-dev/lib/libmacho.a",
        apple_tc / "cctools-dev/lib/libstuff.a",
        apple_tc / "python-deps",
    ]
    missing = [str(p) for p in required_tc if not p.exists()]
    if missing:
        raise RuntimeError(f"Incomplete Apple cross-toolchain at {apple_tc}; missing: {', '.join(missing)}")

    multiarch = resolve_multiarch()
    lib_dir = Path("/usr/lib") / multiarch
    libbsd = lib_dir / "libbsd.a"
    libmd = lib_dir / "libmd.a"
    if not libbsd.is_file() or not libmd.is_file():
        raise RuntimeError(
            f"Missing static host libs in {lib_dir} (install libbsd-dev and libmd-dev): "
            f"libbsd.a={libbsd.is_file()}, libmd.a={libmd.is_file()}"
        )

    for host_tool in ("flex", "bison", "m4", "pax", "unifdef", "cmake", "ninja", "git", "patch", "7z"):
        if not shutil.which(host_tool):
            raise RuntimeError(f"Missing required host tool in PATH: {host_tool}")

    return {
        "mode": "linux",
        "multiarch": multiarch,
        "llvm_bin_dir": str(Path(clang).parent),
        "clang": clang,
        "clangxx": clangxx,
        "llvm_ar": llvm_ar or str(tc_bin / "aarch64-apple-darwin-ar"),
        "dsymutil": dsymutil,
        "apple_tc": str(apple_tc),
        "libbsd": str(libbsd),
        "libmd": str(libmd),
    }


def _validate_ios_sdk_dir(sdk_path: Path) -> dict:
    settings_path = sdk_path / "SDKSettings.json"
    if not settings_path.is_file():
        raise FileNotFoundError(f"Missing SDKSettings.json in iPhoneOS SDK: {sdk_path}")
    settings = json.loads(settings_path.read_text())
    sdk_ver = str(settings.get("Version", ""))
    if not sdk_ver:
        raise RuntimeError(f"SDKSettings.json missing Version in {sdk_path}")
    major = int(sdk_ver.split(".", 1)[0])
    if "iphoneos" not in settings.get("SupportedTargets", {}) or major < 17:
        raise RuntimeError(
            f"Incompatible iPhoneOS SDK {sdk_ver} at {sdk_path}; XNU {XNU_VERSION} requires iPhoneOS 17+"
        )
    for rel in ("usr/include/TargetConditionals.h", "usr/include/mach/mach_types.h", "usr/include/sys/cdefs.h"):
        if not (sdk_path / rel).is_file():
            raise RuntimeError(f"Incomplete iPhoneOS SDK at {sdk_path}: missing {rel}")
    return {
        "iphoneos_sdk_path": str(sdk_path),
        "iphoneos_sdk_version": sdk_ver,
        "sdk_settings_sha256": sha256_file(settings_path),
    }


def download_file(url: str, dest: Path, sha256_expected: str | None, auth_header: str | None, label: str) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    partial = dest.with_suffix(dest.suffix + ".part")
    req = urllib.request.Request(url)
    if auth_header:
        if ":" not in auth_header:
            raise ValueError(f"{label} auth header must be formatted as 'Header-Name: value'")
        k, v = auth_header.split(":", 1)
        req.add_header(k.strip(), v.strip())
    print(f"[{label}] Downloading to temporary path {dest} ...", flush=True)
    with urllib.request.urlopen(req, timeout=180) as resp, partial.open("wb") as out:
        shutil.copyfileobj(resp, out, 1 << 20)
    if sha256_expected:
        got = sha256_file(partial)
        if got.lower() != sha256_expected.lower():
            partial.unlink(missing_ok=True)
            raise ValueError(f"{label} SHA-256 mismatch: got {got}, expected {sha256_expected}")
        print(f"[{label}] SHA-256 verified: {got}", flush=True)
    partial.rename(dest)
    return dest


def extract_ios_sdk_archive(archive: Path, dest_root: Path) -> Path:
    """Extract an iPhoneOS.sdk archive (.tar.gz/.tar.xz/.tar.zst/.zip) and locate SDKSettings.json."""
    if dest_root.exists():
        shutil.rmtree(dest_root)
    dest_root.mkdir(parents=True, exist_ok=True)
    lower = archive.name.lower()
    if lower.endswith(".zip"):
        with zipfile.ZipFile(archive) as zf:
            zf.extractall(dest_root)
    elif lower.endswith((".tar.zst", ".tzst")):
        run("tar", "--zstd", "-xf", archive, "-C", dest_root)
    elif lower.endswith((".tar.gz", ".tgz", ".tar.xz", ".txz", ".tar.bz2", ".tar")):
        with tarfile.open(archive, "r:*") as tf:
            tf.extractall(dest_root)
    else:
        raise RuntimeError(f"Unsupported iPhoneOS SDK archive format: {archive.name}")

    # Prefer a directory named iPhoneOS*.sdk containing SDKSettings.json.
    matches = sorted(
        (p.parent for p in dest_root.rglob("SDKSettings.json")),
        key=lambda p: (0 if "iphoneos" in p.name.lower() and p.name.endswith(".sdk") else 1, len(p.parts)),
    )
    if not matches:
        raise FileNotFoundError(f"No SDKSettings.json found after extracting {archive}")
    return matches[0]


def build_pgo_stub(archive: Path, clang_bin: str, ar_bin: str) -> None:
    archive.parent.mkdir(parents=True, exist_ok=True)
    source = archive.with_suffix(".c")
    obj = archive.with_suffix(".o")
    source.write_text(PGO_STUB_SOURCE)
    run(
        clang_bin, "-target", f"{XNU_ARCH}-apple-ios26.0", "-ffreestanding",
        "-fno-stack-protector", "-mno-implicit-float", "-O2",
        "-Wall", "-Wextra", "-Werror", "-c", source, "-o", obj,
    )
    archive.unlink(missing_ok=True)
    run(ar_bin, "rcs", archive, obj)


def build_pgo_stub_macos(archive: Path) -> None:
    clang = subprocess.run(["xcrun", "--find", "clang"], capture_output=True, text=True, check=True).stdout.strip()
    ar = subprocess.run(["xcrun", "--find", "ar"], capture_output=True, text=True, check=True).stdout.strip()
    build_pgo_stub(archive, clang, ar)


def setup_linux_bin26(
    builder_dir: Path,
    staged_sdk: Path,
    sdk_info: dict,
    linux_tc: dict,
) -> Path:
    """Create toolchains/linux/bin26 adapters and linux-toolchain.json matching macOS-DroidVM."""
    tc_dir = builder_dir / "toolchains/linux"
    bin26 = tc_dir / "bin26"
    bin26.mkdir(parents=True, exist_ok=True)
    apple_tc = Path(linux_tc["apple_tc"])
    tc_bin = apple_tc / "bin"
    llvm_bin = Path(linux_tc["llvm_bin_dir"])

    py_deps = tc_dir / "python-deps"
    if not py_deps.is_symlink() or os.readlink(py_deps) != str(apple_tc / "python-deps"):
        if py_deps.is_symlink() or py_deps.is_file():
            py_deps.unlink()
        elif py_deps.is_dir():
            shutil.rmtree(py_deps)
        py_deps.symlink_to(apple_tc / "python-deps")

    adapter = builder_dir / "compat/xnu-linux/linux/darwin-tool.py"
    if not adapter.is_file():
        raise FileNotFoundError(f"Missing Linux darwin-tool adapter: {adapter}")
    for name in ("xcrun", "target-clang", "target-clang++", "target-iig", "plutil", "ditto"):
        link = bin26 / name
        if not link.is_symlink() or os.readlink(link) != str(adapter):
            link.unlink(missing_ok=True)
            link.symlink_to(adapter)

    tools = {
        "clang": str(bin26 / "target-clang"),
        "clang++": str(bin26 / "target-clang++"),
        "mig": str(tc_bin / "mig"),
        "migcom": str(tc_bin / "migcom"),
        "git": shutil.which("git") or "/usr/bin/git",
        "cmake": shutil.which("cmake") or "/usr/bin/cmake",
        "ninja": shutil.which("ninja") or "/usr/bin/ninja",
        "unifdef": shutil.which("unifdef") or "/usr/bin/unifdef",
        "python3": sys.executable,
        "dsymutil": linux_tc["dsymutil"],
    }
    for name in ("ar", "nm", "lipo", "libtool", "otool", "strip", "nmedit"):
        tools[name] = str(tc_bin / f"aarch64-apple-darwin-{name}")

    config: dict = {
        "sdk": str(staged_sdk),
        "sdk_version": sdk_info["iphoneos_sdk_version"],
        "clang": linux_tc["clang"],
        "clangxx": linux_tc["clangxx"],
        "ld": str(tc_bin / "aarch64-apple-darwin-ld"),
        "tools": tools,
        "python_deps": str(apple_tc / "python-deps"),
        "sdk_settings_sha256": sdk_info["sdk_settings_sha256"],
        "xnu_build_verified": False,
    }
    env_lock = builder_dir / "configs/env.lock.json"
    if env_lock.is_file():
        lock_data = json.loads(env_lock.read_text())
        bin26_cfg = lock_data.get("toolchain", {}).get("bin26", {})
        if isinstance(bin26_cfg, dict):
            config.update(bin26_cfg)
    else:
        config.update({
            "native_compile": True,
            "drop_args": ["-mno-implicit-sme"],
            "extra_args": [
                "-fno-caret-diagnostics",
                "-fno-diagnostics-show-note-include-stack",
                "-Wno-reserved-identifier",
                "-Wno-unsafe-buffer-usage",
            ],
        })
    (bin26 / "linux-toolchain.json").write_text(json.dumps(config, indent=2) + "\n")
    # Ensure llvm_bin is referenced cleanly in case callers inspect it.
    _ = llvm_bin
    return bin26


def write_gunyah_mk_linux(
    builder_dir: Path,
    xnu_tree: Path,
    staged_sdk: Path,
    sdk_info: dict,
    pgo_stub: Path,
    bin26: Path,
    linux_tc: dict,
) -> Path:
    """Write gunyah-linux.mk directly for Linux cross-compilation (dynamic multiarch libbsd/libmd)."""
    try:
        mem_bytes = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (ValueError, OSError, AttributeError):
        mem_bytes = 16 * 1024 * 1024 * 1024
    ncpu = os.cpu_count() or 4
    apple_tc = Path(linux_tc["apple_tc"])
    cctools = apple_tc / "cctools-dev"
    tc_bin = apple_tc / "bin"

    values = {
        "XCRUN": str(bin26 / "xcrun"),
        "SDKROOT_RESOLVED": str(staged_sdk),
        "HOST_SDKROOT_RESOLVED": "/",
        "SDKVERSION": sdk_info["iphoneos_sdk_version"],
        "PLATFORM": "iPhoneOS",
        "HOST_PLATFORM": "Linux",
        "HOST_OS_VERSION": "",
        "HOST_CC": linux_tc["clang"],
        "HOST_FLEX": shutil.which("flex") or "/usr/bin/flex",
        "HOST_BISON": shutil.which("bison") or "/usr/bin/bison",
        "HOST_GM4": shutil.which("m4") or "/usr/bin/m4",
        "CC": str(bin26 / "target-clang"),
        "CXX": str(bin26 / "target-clang++"),
        "PLUTIL": str(bin26 / "plutil"),
        "PAX": shutil.which("pax") or "/usr/bin/pax",
        "LINUX_HOST_CFLAGS": (
            f"-I{builder_dir}/compat/xnu-linux/linux -I{cctools}/include "
            f"-idirafter {cctools}/include/foreign -include bsd/stdlib.h "
            "-include bsd/unistd.h -D__private_extern__=extern"
        ),
        "LINUX_HOST_LIBS": (
            f"{cctools}/lib/libmacho.a {cctools}/lib/libstuff.a "
            f"{linux_tc['libbsd']} {linux_tc['libmd']} -luuid"
        ),
        "MEMORY_SIZE": str(mem_bytes),
        "SYSCTL_HW_PHYSICALCPU": str(ncpu),
        "SYSCTL_HW_LOGICALCPU": str(ncpu),
        "DO_CTFMERGE": "0",
        "IIG": str(bin26 / "target-iig"),
        "SCAN_BUILD": "",
        "CTFINSERT": "",
        "CTFCONVERT": "",
        "CTFMERGE": "",
        "CTFDUMP": "",
        "DOCC": "",
        "HOST_CODESIGN_ALLOCATE": "",
        "LD_KERNEL_LIBS": str(pgo_stub),
        "MIG": str(tc_bin / "mig"),
        "MIGCOM": str(tc_bin / "migcom"),
        "STRIP": str(tc_bin / "aarch64-apple-darwin-strip"),
        "LIPO": str(tc_bin / "aarch64-apple-darwin-lipo"),
        "LIBTOOL": str(tc_bin / "aarch64-apple-darwin-libtool"),
        "OTOOL": str(tc_bin / "aarch64-apple-darwin-otool"),
        "NM": str(tc_bin / "aarch64-apple-darwin-nm"),
        "UNIFDEF": shutil.which("unifdef") or "/usr/bin/unifdef",
        "DSYMUTIL": linux_tc["dsymutil"],
        "NMEDIT": str(tc_bin / "aarch64-apple-darwin-nmedit"),
        "GIT": shutil.which("git") or "/usr/bin/git",
        "PYTHON": sys.executable,
    }
    lines = [f"# Generated Linux ({linux_tc['multiarch']}) host/iPhoneOS target tool selection for zhiyu CI."]
    for key, val in values.items():
        lines.append(f"override {key} := {val}")
    content = "\n".join(lines) + "\n"

    out_mk = builder_dir / "out/x12377/gunyah-linux.mk"
    out_mk.parent.mkdir(parents=True, exist_ok=True)
    out_mk.write_text(content)
    tree_mk = xnu_tree / "gunyah-linux.mk"
    if tree_mk.parent.is_dir():
        tree_mk.write_text(content)
    print(f"[build] Wrote Linux ({linux_tc['multiarch']}) gunyah-linux.mk -> {out_mk}", flush=True)
    return out_mk


def compile_platform_object(
    work: Path,
    platform_patches_dir: Path,
    patches_dir: Path | None,
    name: str,
    source: str,
    obj_name: str = "native-obj",
) -> None:
    """Compile a single platform driver object using the kernel's C++ recipe."""
    x_dir = work / "macOS-DroidVM/out/x12377"
    tree = x_dir / "build/xnu" / obj_name / XNU_CONFIG
    cpo_path = tree / "iokit/DEVELOPMENT/IOPlatformExpert.cpo.json"
    record = json.JSONDecoder().raw_decode(cpo_path.read_text())[0]
    src_path = Path(source).resolve()

    if name == "ArmCpu":
        counts = resolve_platform_patch(platform_patches_dir, patches_dir, "armcpu-spi-counts.patch")
        apply_patch_idempotent(counts, src_path.parent)

    out = x_dir / "native-kexts" / name
    out.mkdir(parents=True, exist_ok=True)
    destination = out / (src_path.stem + ".o")

    command: list[str] = []
    if shutil.which("ccache"):
        command.append(shutil.which("ccache"))
    arguments = record["arguments"]
    index = 0
    while index < len(arguments):
        value = arguments[index]
        if value == record["file"]:
            command.append(str(src_path))
        elif value == "-o":
            command += ["-o", str(destination)]
            index += 1
        elif value in ("-MF", "-MJ", "-MT", "-MQ"):
            index += 1
        elif value == "-Xclang" and index + 1 < len(arguments) and arguments[index + 1].startswith("-W"):
            index += 1
        elif value not in ("-MD", "-MMD", "-MP", "-g") and not value.startswith("-W"):
            command.append(value)
        index += 1
    command += [
        "-Wall", "-Wextra", "-Werror",
        "-Wno-unknown-warning-option",
        "-Wno-unused-parameter", "-Wno-c99-designator",
        "-Wno-reorder-init-list", "-Wno-deprecated-enum-enum-conversion",
        "-Wno-unnecessary-virtual-specifier",
        "-Wno-missing-designated-field-initializers",
    ]
    env = dict(os.environ, CCC_OVERRIDE_OPTIONS="+-Wno-error=missing-designated-field-initializers")
    result = subprocess.run(command, cwd=record["directory"], capture_output=True, text=True, env=env)
    if result.returncode:
        sys.exit(result.stdout + result.stderr)
    (out / "objects.json").write_text(json.dumps([str(destination)], indent=1) + "\n")
    print(f"[platform] {name}: 1 object(s) in {out}", flush=True)


def checkout_git_ref(dest: Path, url: str, ref: str) -> str:
    """Checkout a branch, tag, or commit SHA at depth 1 and return the resolved HEAD SHA."""
    is_sha = bool(re.fullmatch(r"[0-9a-fA-F]{40}", ref))
    if (dest / ".git").is_dir():
        cur_url = subprocess.run(
            ["git", "-C", str(dest), "remote", "get-url", "origin"],
            capture_output=True, text=True, check=False,
        ).stdout.strip()
        if cur_url != url:
            run("git", "-C", dest, "remote", "set-url", "origin", url)
        head = git_head_sha(dest)
        if is_sha and head.lower() == ref.lower():
            print(f"[git] Reusing {dest} at pinned commit {ref}", flush=True)
            run("git", "-C", dest, "checkout", "-q", "-f", "HEAD")
            run("git", "-C", dest, "clean", "-fdq")
            return head
    else:
        dest.mkdir(parents=True, exist_ok=True)
        run("git", "init", "-q", dest)
        run("git", "-C", dest, "remote", "add", "origin", url)
    print(f"[git] Fetching {url} @ {ref} ...", flush=True)
    run("git", "-C", dest, "fetch", "-q", "--depth", "1", "origin", ref)
    run("git", "-C", dest, "checkout", "-q", "-f", "FETCH_HEAD")
    run("git", "-C", dest, "clean", "-fdq")
    resolved = git_head_sha(dest)
    print(f"[git] {dest.name} -> {resolved}", flush=True)
    return resolved


def checkout_pinned_git(dest: Path, url: str, commit: str) -> None:
    checkout_git_ref(dest, url, commit)


def _find_macos_tool(tool: str, *, sdk: str | None = None) -> str:
    cmd = ["xcrun"]
    if sdk:
        cmd += ["--sdk", sdk]
    cmd += ["--find", tool]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode == 0 and res.stdout.strip():
        return res.stdout.strip()
    return shutil.which(tool) or ""


def write_native_gunyah_mk_macos(
    builder_dir: Path,
    xnu_tree: Path,
    staged_sdk: Path,
    sdk_info: dict,
    pgo_stub: Path,
) -> Path:
    """Write a native macOS gunyah-linux.mk directly without calling setup-env.py:gunyah_mk().

    droidvm/0002 creates k27/xnu/gunyah-linux.mk with hardcoded Linux cross-compile paths, while
    macOS-DroidVM/scripts/setup-env.py:gunyah_mk() expects out/k27/xnu/gunyah-linux.mk to already
    exist. Generating the native Darwin version directly fixes that FileNotFoundError and keeps all
    host/target tools pointed at Xcode and Homebrew.
    """
    host_sdk_res = subprocess.run(
        ["xcrun", "--sdk", "macosx", "--show-sdk-path"],
        capture_output=True,
        text=True,
        check=False,
    )
    host_sdk = host_sdk_res.stdout.strip() if host_sdk_res.returncode == 0 else "/"
    try:
        mem_bytes = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (ValueError, OSError, AttributeError):
        mem_bytes = 16 * 1024 * 1024 * 1024
    ncpu = os.cpu_count() or 4

    values = {
        "XCRUN": shutil.which("xcrun") or "/usr/bin/xcrun",
        "SDKROOT_RESOLVED": str(staged_sdk),
        "HOST_SDKROOT_RESOLVED": host_sdk,
        "SDKVERSION": sdk_info["iphoneos_sdk_version"],
        "PLATFORM": "iPhoneOS",
        "HOST_PLATFORM": "Darwin",
        "HOST_OS_VERSION": platform.mac_ver()[0],
        "HOST_CC": _find_macos_tool("clang", sdk="macosx"),
        "HOST_FLEX": _find_macos_tool("flex"),
        "HOST_BISON": _find_macos_tool("bison"),
        "HOST_GM4": _find_macos_tool("m4"),
        "CC": _find_macos_tool("clang", sdk="iphoneos"),
        "CXX": _find_macos_tool("clang++", sdk="iphoneos"),
        "PLUTIL": _find_macos_tool("plutil"),
        "PAX": _find_macos_tool("pax"),
        "LINUX_HOST_CFLAGS": "",
        "LINUX_HOST_LIBS": "",
        "MEMORY_SIZE": str(mem_bytes),
        "SYSCTL_HW_PHYSICALCPU": str(ncpu),
        "SYSCTL_HW_LOGICALCPU": str(ncpu),
        "DO_CTFMERGE": "0",
        "IIG": _find_macos_tool("iig"),
        "SCAN_BUILD": "",
        "CTFINSERT": "",
        "CTFCONVERT": "",
        "CTFMERGE": "",
        "CTFDUMP": "",
        "DOCC": "",
        "HOST_CODESIGN_ALLOCATE": "",
        "LD_KERNEL_LIBS": str(pgo_stub),
        "MIG": _find_macos_tool("mig"),
        "MIGCOM": _find_macos_tool("migcom"),
        "STRIP": _find_macos_tool("strip"),
        "LIPO": _find_macos_tool("lipo"),
        "LIBTOOL": _find_macos_tool("libtool"),
        "OTOOL": _find_macos_tool("otool"),
        "NM": _find_macos_tool("nm"),
        "UNIFDEF": _find_macos_tool("unifdef"),
        "DSYMUTIL": _find_macos_tool("dsymutil"),
        "NMEDIT": _find_macos_tool("nmedit"),
        "GIT": _find_macos_tool("git"),
        "PYTHON": sys.executable,
    }
    lines = ["# Generated native macOS host/iPhoneOS target tool selection for zhiyu CI."]
    for key, val in values.items():
        lines.append(f"override {key} := {val}")
    content = "\n".join(lines) + "\n"

    out_mk = builder_dir / "out/x12377/gunyah-linux.mk"
    out_mk.parent.mkdir(parents=True, exist_ok=True)
    out_mk.write_text(content)
    # Also update the patched XNU tree copy if droidvm/0002 created it, so neither path keeps Linux paths.
    tree_mk = xnu_tree / "gunyah-linux.mk"
    if tree_mk.parent.is_dir():
        tree_mk.write_text(content)
    print(f"[build] Wrote native macOS gunyah-linux.mk -> {out_mk}", flush=True)
    return out_mk


def _dump_log_tail(log_path: Path, max_lines: int = 80) -> None:
    if not log_path.is_file():
        return
    try:
        lines = log_path.read_text(errors="replace").splitlines()
    except OSError:
        return
    err_re = re.compile(
        r"(?:\bfatal error:|\berror:|Undefined symbols|\bld:|\bclang: error:|\*\*\* \[)",
        re.IGNORECASE,
    )
    fatal_matches: list[str] = []
    for idx, line in enumerate(lines):
        if "fatal error:" in line.lower() or "file not found" in line.lower():
            fatal_matches.append(f"{idx + 1}: {line}")
            if len(fatal_matches) >= 40:
                break
    if fatal_matches:
        print(f"--- fatal/missing lines in {log_path} ({len(fatal_matches)} shown) ---", file=sys.stderr, flush=True)
        for m in fatal_matches:
            print(m, file=sys.stderr, flush=True)
        print(f"--- end fatal/missing lines ---", file=sys.stderr, flush=True)
    matches: list[str] = []
    seen_idx: set[int] = set()
    for idx, line in enumerate(lines):
        if err_re.search(line):
            for j in range(max(0, idx - 1), min(len(lines), idx + 2)):
                if j not in seen_idx:
                    seen_idx.add(j)
                    matches.append(f"{j + 1}: {lines[j]}")
            if len(matches) >= 120:
                break
    if matches:
        print(f"--- error lines in {log_path} ({len(matches)} shown / {len(lines)} total lines) ---", file=sys.stderr, flush=True)
        for m in matches:
            print(m, file=sys.stderr, flush=True)
        print(f"--- end error lines in {log_path} ---", file=sys.stderr, flush=True)
    tail = lines[-max_lines:]
    print(f"--- tail of {log_path} ({len(tail)}/{len(lines)} lines) ---", file=sys.stderr, flush=True)
    for line in tail:
        print(line, file=sys.stderr, flush=True)
    print(f"--- end tail of {log_path} ---", file=sys.stderr, flush=True)


def run_native_xnu_make(
    *,
    builder_x: Path,
    xnu_tree: Path,
    staged_sdk: Path,
    fakeroot: Path,
    kdk_root: Path,
    gunyah_mk: Path,
    target: str,
    obj_name: str,
    jobs: str,
    extra_env: dict[str, str],
    log_path: Path,
    ios_clang: str,
    ios_clangxx: str,
    extra_path_dirs: list[str] | None = None,
    arm_dt_platform: str = "1",
    armcpu: str = "1",
    deployment_flags: str = DEPLOYMENT_TARGET_FLAGS,
    extra_cflags: str = "",
    ld_archives: str = "",
    archive_deps: str = "",
) -> subprocess.CompletedProcess[str]:
    """Invoke XNU make directly (native macOS or Linux cross-compile)."""
    if not ios_clang or not ios_clangxx:
        raise RuntimeError("Missing iPhoneOS clang/clang++")

    build_xnu = builder_x / "build/xnu"
    objroot = build_xnu / f"{obj_name}-obj"
    symroot = build_xnu / f"{obj_name}-sym"
    dstroot = build_xnu / f"{obj_name}-dst"
    objdir = objroot / XNU_CONFIG

    # Match upstream build-kernel.sh: make does not track per-object feature flags.
    for rel in (
        "osfmk/DEVELOPMENT/start.o",
        "osfmk/DEVELOPMENT/machine_routines.o",
        "pexpert/DEVELOPMENT/pe_init.o",
        "osfmk/DEVELOPMENT/startup.o",
        "osfmk/DEVELOPMENT/copyio.o",
        "osfmk/DEVELOPMENT/pcb.o",
        "osfmk/DEVELOPMENT/platform_tests.o",
        "iokit/DEVELOPMENT/KernelConfigTables.cpo",
        "osfmk/DEVELOPMENT/prng_random.o",
        "pexpert/DEVELOPMENT/pe_serial.o",
        "osfmk/DEVELOPMENT/rtclock.o",
    ):
        (objdir / rel).unlink(missing_ok=True)

    arm64e_flags = "-D__PTRAUTH_INTRINSICS__=1 -fptrauth-function-pointer-type-discrimination"
    x_cflags = (
        f"{arm64e_flags} -DXNU_SOURCE_CORECRYPTO14=0 -DXNU_SOURCE_PTHREAD=0 "
        f"-DXNU_NATIVE_PAN=1 -DXNU_ARM_DT_PLATFORM={arm_dt_platform} -DXNU_ARMCPU={armcpu} "
        "-Wno-unknown-warning-option -Wno-reserved-identifier -Wno-pre-c11-compat "
        "-Wno-missing-designated-field-initializers -Wno-suggest-override "
        "-Wno-unnecessary-virtual-specifier -Wno-suggest-destructor-override "
        "-Wno-ms-bitfield-padding"
    )
    if extra_cflags:
        x_cflags = f"{x_cflags} {extra_cflags}"

    env = dict(os.environ)
    env.update(extra_env)
    if extra_path_dirs:
        env["PATH"] = os.pathsep.join([*extra_path_dirs, env.get("PATH", "")])
    env.update(
        SDKROOT=str(staged_sdk),
        KERNEL_SDKROOT=str(fakeroot),
        GUNYAH_APPLE_TARGET=f"{XNU_ARCH}-apple-ios26.0",
        GUNYAH_LINUX="1",
        GUNYAH_LINUX_MAKEFILE=str(gunyah_mk),
        GUNYAH_LINUX_CC=ios_clang,
        GUNYAH_LINUX_CXX=ios_clangxx,
        GUNYAH_LINUX_C_SUPPORT="0",
    )

    cmd = [
        "make",
        "-C", str(xnu_tree),
        target,
        f"SDKROOT={staged_sdk}",
        "ARCH_CONFIGS=ARM64",
        "MACHINE_CONFIGS=BCM2837",
        "KERNEL_CONFIGS=DEVELOPMENT",
        f"KDKROOT={kdk_root}",
        f"CFLAGS_EXTRA={x_cflags}",
        "start.o_SFLAGS_ADD=-DXNU_NATIVE_ARCH_TIMER=1",
        "machine_routines.o_CFLAGS_ADD=-DXNU_VIRTUAL_TIMER_ONLY=0",
        "pe_init.o_CFLAGS_ADD=-DXNU_DT_PANIC_REGION=1",
        "startup.o_CFLAGS_ADD=-DXNU_NATIVE_TRUST_CACHE=1",
        "copyio.o_CFLAGS_ADD=-march=armv8.1-a",
        "pcb.o_CFLAGS_ADD=-march=armv8.1-a",
        "platform_tests.o_CFLAGS_ADD=-march=armv8.1-a",
        f"ARCH_STRING_FOR_CURRENT_MACHINE_CONFIG={XNU_ARCH}",
        "LARGE_MEMORY_DEFINE=-UARM_LARGE_MEMORY",
        "ARM64_LINK_ADDR=0xfffffff007004000",
        "ARM64_PLKSEG_ADDR=0xfffffff004004000",
        f"DEPLOYMENT_TARGET_FLAGS={deployment_flags}",
        "DEPLOYMENT_LINKER_FLAGS=-Wl,-ios_version_min,26.0",
        "RC_DARWIN_KERNEL_VERSION=25.5.0",
        "RC_ProjectSourceVersion=12377.121.6",
        "BUILD_LTO=0",
        "BOUND_CHECKS=0",
        "BUILD_WERROR=0",
        f"MAKEJOBS=-j{jobs}",
        "-k",
        f"OBJROOT={objroot}",
        f"SYMROOT={symroot}",
        f"DSTROOT={dstroot}",
    ]
    if ld_archives:
        cmd += [
            f"LD_KERNEL_ARCHIVES={ld_archives}",
            f"XNU_EXTERNAL_KERNEL_ARCHIVES={archive_deps}",
        ]

    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("w") as stream:
        return subprocess.run(cmd, cwd=builder_x, env=env, stdout=stream, stderr=subprocess.STDOUT, text=True)


def build_fakeroot(
    *,
    builder_dir: Path,
    builder_x: Path,
    xnu_tree: Path,
    staged_sdk: Path,
    kdk_root: Path,
    gunyah_mk: Path,
    jobs: str,
    logs_dir: Path,
    ios_clang: str,
    ios_clangxx: str,
    raw_clang: str,
    ar_bin: str,
    extra_path_dirs: list[str] | None = None,
) -> Path:
    """Build out/x12377/fakeroot (AvailabilityVersions, libplatform, libdispatch headers, installhdrs, libfirehose_kernel.a)."""
    fakeroot = builder_x / "fakeroot"
    firehose_lib = fakeroot / f"usr/local/lib/kernel-{XNU_ARCH}/libfirehose_kernel.a"
    avail_hdr = staged_sdk / "usr/include/AvailabilityVersions.h"
    avail_pl = staged_sdk / "usr/local/libexec/availability.pl"
    if firehose_lib.is_file() and avail_hdr.is_file() and avail_pl.is_file():
        print(f"[fakeroot] Reusing existing {fakeroot}", flush=True)
        return fakeroot

    logs_dir.mkdir(parents=True, exist_ok=True)
    avail_src = builder_x / "refer-AvailabilityVersions"
    libplat_src = builder_x / "refer-libplatform"
    libdisp_src = builder_x / "refer-libdispatch"
    checkout_pinned_git(avail_src, AVAILABILITY_URL, AVAILABILITY_COMMIT)
    checkout_pinned_git(libplat_src, LIBPLATFORM_URL, LIBPLATFORM_COMMIT)
    checkout_pinned_git(libdisp_src, LIBDISPATCH_URL, LIBDISPATCH_COMMIT)

    # 1. AvailabilityVersions -> fakeroot and writable staged_sdk overlay.
    cmake_bin = shutil.which("cmake") or "cmake"
    ninja_bin = shutil.which("ninja") or "ninja"
    avail_log = logs_dir / "availability.log"
    print("[fakeroot] Installing AvailabilityVersions ...", flush=True)
    with avail_log.open("w") as stream:
        res = subprocess.run(
            [
                "make", "-C", str(avail_src), "install", f"-j{jobs}",
                f"OBJROOT={builder_x / 'build/availability'}",
                f"SYMROOT={builder_x / 'build/availability'}",
                f"DSTROOT={fakeroot}",
                f"CMAKE={cmake_bin}",
                f"NINJA={ninja_bin}",
            ],
            cwd=builder_x,
            stdout=stream,
            stderr=subprocess.STDOUT,
            text=True,
        )
    if res.returncode != 0:
        _dump_log_tail(avail_log)
        raise RuntimeError(f"AvailabilityVersions install failed; see {avail_log}")

    for rel in ("usr/local/libexec/availability.pl", "usr/include/AvailabilityVersions.h"):
        dst = staged_sdk / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(fakeroot / rel, dst)

    # 2. libplatform headers.
    for src_rel, dst_rel in (
        ("include", "usr/local/include"),
        ("private", "usr/local/include"),
        ("private/platform", "System/Library/Frameworks/Kernel.framework/Versions/A/PrivateHeaders/platform"),
    ):
        src_dir = libplat_src / src_rel
        if src_dir.is_dir():
            shutil.copytree(src_dir, fakeroot / dst_rel, dirs_exist_ok=True, symlinks=True)

    # 3. libdispatch kernel headers via unifdef.
    unifdef_bin = shutil.which("unifdef") or "unifdef"
    os_headers = fakeroot / "usr/local/include/os"
    os_headers.mkdir(parents=True, exist_ok=True)
    for header in (libdisp_src / "os").glob("*.h"):
        result = subprocess.run(
            [
                unifdef_bin, "-DKERNEL=1", "-DOS_FIREHOSE_SPI=1",
                "-DOS_VOUCHER_ACTIVITY_SPI_TYPES=1", "-UOS_VOUCHER_ACTIVITY_SPI",
                str(header),
            ],
            capture_output=True,
        )
        if result.returncode not in (0, 1):
            raise RuntimeError(f"unifdef failed on {header}: {result.stderr.decode(errors='replace')}")
        (os_headers / header.name).write_bytes(result.stdout)

    (fakeroot / "AppleInternal").mkdir(parents=True, exist_ok=True)

    # 4. XNU installhdrs using k27/iig pre-generated outputs.
    iig_dir = builder_dir / "k27/iig"
    hdrs_obj = builder_x / "build/xnu/hdrs-obj"
    if iig_dir.is_dir():
        for source in iig_dir.rglob("*"):
            if source.is_file():
                target = hdrs_obj / source.relative_to(iig_dir)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(source, target)

    installhdrs_log = logs_dir / "installhdrs.log"
    print("[fakeroot] Running XNU installhdrs ...", flush=True)
    res = run_native_xnu_make(
        builder_x=builder_x,
        xnu_tree=xnu_tree,
        staged_sdk=staged_sdk,
        fakeroot=fakeroot,
        kdk_root=kdk_root,
        gunyah_mk=gunyah_mk,
        target="installhdrs",
        obj_name="hdrs",
        jobs=jobs,
        extra_env={"CCC_OVERRIDE_OPTIONS": "+-Wno-error=missing-designated-field-initializers"},
        log_path=installhdrs_log,
        ios_clang=ios_clang,
        ios_clangxx=ios_clangxx,
        extra_path_dirs=extra_path_dirs,
        arm_dt_platform="0",
        armcpu="0",
    )
    if res.returncode != 0:
        _dump_log_tail(installhdrs_log)
        raise RuntimeError(f"XNU installhdrs failed; see {installhdrs_log}")
    run("cp", "-a", f"{builder_x / 'build/xnu/hdrs-dst'}/.", str(fakeroot))

    # 5. Build libfirehose_kernel.a for arm64e.
    res_dir = subprocess.run(
        [raw_clang, "-print-resource-dir"], capture_output=True, text=True, check=True
    ).stdout.strip()
    k_fw = fakeroot / "System/Library/Frameworks/Kernel.framework/Versions/A"
    fh_obj_dir = builder_x / f"build/firehose-{XNU_ARCH}"
    fh_obj_dir.mkdir(parents=True, exist_ok=True)
    firehose_lib.parent.mkdir(parents=True, exist_ok=True)
    fh_obj = fh_obj_dir / "firehose_buffer.o"
    fh_log = logs_dir / "firehose.log"
    print(f"[fakeroot] Building {firehose_lib.name} ({XNU_ARCH}) ...", flush=True)
    with fh_log.open("w") as stream:
        res = subprocess.run(
            [
                raw_clang,
                "-target", f"{XNU_ARCH}-apple-ios26.0",
                "-isysroot", str(staged_sdk),
                "-ffreestanding", "-nostdinc", "-fno-stack-protector",
                "-mno-implicit-float", "-fblocks", "-O2", "-std=gnu11",
                "-DKERNEL=1", "-DDISPATCH_USE_DTRACE=0",
                "-DOS_ATOMIC_CONFIG_MEMORY_ORDER_DEPENDENCY=1",
                "-DOS_ATOMIC_CONFIG_STARVATION_FREE_ONLY=0",
                "-D__PTRAUTH_INTRINSICS__=1",
                "-fptrauth-function-pointer-type-discrimination",
                "-Wno-packed", "-Wno-deprecated-declarations",
                "-I", str(libdisp_src),
                "-I", str(k_fw / "PrivateHeaders"),
                "-I", str(k_fw / "Headers"),
                "-I", str(fakeroot / "usr/local/include/os"),
                "-I", str(fakeroot / "usr/local/include/firehose"),
                "-I", str(xnu_tree / "EXTERNAL_HEADERS"),
                "-I", str(staged_sdk / "usr/include"),
                "-I", f"{res_dir}/include",
                "-c", str(libdisp_src / "src/firehose/firehose_buffer.c"),
                "-o", str(fh_obj),
            ],
            cwd=builder_x,
            stdout=stream,
            stderr=subprocess.STDOUT,
            text=True,
        )
    if res.returncode != 0:
        _dump_log_tail(fh_log)
        raise RuntimeError(f"libfirehose_kernel.a compile failed; see {fh_log}")
    firehose_lib.unlink(missing_ok=True)
    run(ar_bin, "rcs", firehose_lib, fh_obj)
    return fakeroot


def resolve_build_mode(requested: str) -> str:
    if requested != "auto":
        return requested
    sys_name = platform.system()
    if sys_name == "Darwin":
        return "macos"
    if sys_name == "Linux":
        return "linux"
    raise RuntimeError(f"Unsupported host OS for auto mode: {sys_name}")


def run_build(args: argparse.Namespace) -> None:
    mode = resolve_build_mode(args.mode)
    segments, lock_source = load_mac17j_segments(args.lock_file)
    sdam_off, sdam_source = resolve_sdam_offset(args.board_toml, args.sdam_offset)
    cflags = build_extra_cflags(sdam_off)
    segaddrs = build_segaddrs_flag(segments)

    platform_patches_dir = args.platform_patches_dir.resolve()
    patches_dir = args.patches_dir.resolve() if args.patches_dir else None
    armcpu_patch = resolve_platform_patch(platform_patches_dir, patches_dir, "armcpu-spi-counts.patch")
    armdt_patch = resolve_platform_patch(platform_patches_dir, patches_dir, "armdt-options.patch")
    print(f"[mode] {mode} | platform patches: {armcpu_patch.name}, {armdt_patch.name}", flush=True)

    work = args.work_dir.resolve()
    work.mkdir(parents=True, exist_ok=True)
    output_dir = args.output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    x_dir = work / "out/x12377"
    x_dir.mkdir(parents=True, exist_ok=True)
    jobs = str(args.jobs or os.cpu_count() or 4)

    # 1. Prepare host toolchain, writable iPhoneOS SDK overlay, and PGO stub.
    builder_dir = work / "macOS-DroidVM"
    builder_x = builder_dir / "out/x12377"
    builder_x.mkdir(parents=True, exist_ok=True)
    checkout_pinned_git(builder_dir, BUILDER_URL, BUILDER_COMMIT)

    extra_path_dirs: list[str] = []
    if mode == "macos":
        sdk_info = detect_native_xcode_and_sdk()
        print(f"[sdk] Xcode: {sdk_info['xcode']}", flush=True)
        print(f"[sdk] iPhoneOS SDK: {sdk_info['iphoneos_sdk_version']} ({sdk_info['iphoneos_sdk_path']})", flush=True)
        tc_dir = work / "toolchains/macos"
        tc_dir.mkdir(parents=True, exist_ok=True)
        staged_sdk = tc_dir / "iPhoneOS.sdk"
        stage_ios_sdk(staged_sdk, Path(sdk_info["iphoneos_sdk_path"]))
        pgo_stub = tc_dir / "libkext_pgo_stub.a"
        build_pgo_stub_macos(pgo_stub)
        ios_clang = _find_macos_tool("clang", sdk="iphoneos")
        ios_clangxx = _find_macos_tool("clang++", sdk="iphoneos")
        raw_clang = ios_clang
        ar_bin = _find_macos_tool("ar")
        linux_tc = None
    else:
        apple_tc = args.apple_toolchain_dir.resolve()
        linux_tc = detect_linux_toolchain(apple_tc)
        print(f"[tc] Linux {linux_tc['multiarch']} | LLVM: {linux_tc['clang']} | Apple TC: {apple_tc}", flush=True)
        tc_dir = work / "toolchains/linux"
        tc_dir.mkdir(parents=True, exist_ok=True)
        staged_sdk = tc_dir / "iPhoneOS.sdk"

        if args.ios_sdk_dir:
            src_sdk = args.ios_sdk_dir.resolve()
            sdk_info = _validate_ios_sdk_dir(src_sdk)
            stage_ios_sdk(staged_sdk, src_sdk)
        elif args.ios_sdk_url:
            sdk_extract_root = tc_dir / "ios-sdk-src"
            with tempfile.TemporaryDirectory(prefix="zhiyu-sdk-dl-") as tmp_dl:
                url_path = args.ios_sdk_url.split("?", 1)[0]
                suffix = "".join(Path(url_path).suffixes[-2:]) or ".tar.gz"
                archive_path = Path(tmp_dl) / f"ios-sdk{suffix}"
                download_file(args.ios_sdk_url, archive_path, args.ios_sdk_sha256, args.ios_sdk_auth_header, "sdk")
                extracted_sdk = extract_ios_sdk_archive(archive_path, sdk_extract_root)
            sdk_info = _validate_ios_sdk_dir(extracted_sdk)
            stage_ios_sdk(staged_sdk, extracted_sdk)
        elif (staged_sdk / "SDKSettings.json").is_file():
            sdk_info = _validate_ios_sdk_dir(staged_sdk)
        else:
            raise RuntimeError(
                "Linux cross-compile requires an iPhoneOS 17+ SDK via --ios-sdk-dir or --ios-sdk-url "
                "(or env IOS_SDK_URL)."
            )
        sdk_info["host_multiarch"] = linux_tc["multiarch"]
        print(f"[sdk] iPhoneOS SDK: {sdk_info['iphoneos_sdk_version']} ({sdk_info['iphoneos_sdk_path']})", flush=True)

        pgo_stub = tc_dir / "libkext_pgo_stub.a"
        ar_bin = str(apple_tc / "bin/aarch64-apple-darwin-ar")
        build_pgo_stub(pgo_stub, linux_tc["clang"], ar_bin)
        bin26 = setup_linux_bin26(builder_dir, staged_sdk, sdk_info, linux_tc)
        ios_clang = str(bin26 / "target-clang")
        ios_clangxx = str(bin26 / "target-clang++")
        raw_clang = linux_tc["clang"]
        extra_path_dirs = [str(apple_tc / "bin"), linux_tc["llvm_bin_dir"]]

    # 2. Prepare KDK headers-only root (ONLY the 4 required header modules).
    kdk_root = x_dir / "kdk"
    if args.kdk_dmg:
        extract_kdk_headers(args.kdk_dmg, kdk_root, args.kdk_sha256)
    elif args.kdk_url:
        with tempfile.TemporaryDirectory(prefix="zhiyu-kdk-dl-") as tmp_dl:
            dmg_path = Path(tmp_dl) / "kdk.dmg"
            download_kdk(args.kdk_url, dmg_path, args.kdk_sha256, args.kdk_auth_header)
            extract_kdk_headers(dmg_path, kdk_root, None)
    elif not (kdk_root.is_dir() and any(kdk_root.rglob("*.h"))):
        raise RuntimeError(
            "No KDK source provided. Supply --kdk-dmg, --kdk-url (or KDK_URL secret), "
            "so the 4 private header groups (CoreEntitlements, TrustCache, CodeSignature, "
            "TrustedExecutionMonitor) can be extracted to a temporary directory."
        )

    # 3. Checkout pre-patched PickaxeHit/xnu-zhiyu branch/ref & platform driver repos.
    xnu_tree = builder_dir / "k27/xnu"
    xnu_commit = checkout_git_ref(xnu_tree, args.xnu_url, args.xnu_ref)
    verify_xnu_tree_clean(xnu_tree)

    un_dir = builder_x / "un"
    checkout_pinned_git(un_dir / "drivers/ArmDTPlatform", ARMDTPLATFORM_URL, ARMDTPLATFORM_COMMIT)
    checkout_pinned_git(un_dir / "drivers/ArmCpu", ARMCPU_URL, ARMCPU_COMMIT)

    # 4. Generate host-specific gunyah-linux.mk.
    if mode == "macos":
        gunyah_mk = write_native_gunyah_mk_macos(builder_dir, xnu_tree, staged_sdk, sdk_info, pgo_stub)
    else:
        assert linux_tc is not None
        gunyah_mk = write_gunyah_mk_linux(builder_dir, xnu_tree, staged_sdk, sdk_info, pgo_stub, bin26, linux_tc)

    # 5. Build fakeroot headers & libfirehose_kernel.a.
    fakeroot = build_fakeroot(
        builder_dir=builder_dir,
        builder_x=builder_x,
        xnu_tree=xnu_tree,
        staged_sdk=staged_sdk,
        kdk_root=kdk_root,
        gunyah_mk=gunyah_mk,
        jobs=jobs,
        logs_dir=output_dir,
        ios_clang=ios_clang,
        ios_clangxx=ios_clangxx,
        raw_clang=raw_clang,
        ar_bin=ar_bin,
        extra_path_dirs=extra_path_dirs,
    )

    # 6. Apply vendored ArmDTPlatform options patch (with patch -E).
    platform_dir = un_dir / "build/platform-12377-arm64e"
    if un_dir.is_dir():
        if apply_patch_idempotent(armdt_patch, un_dir):
            for stale in (platform_dir / "ArmDTPlatform").rglob("*.a"):
                stale.unlink()
            for stale in un_dir.rglob("*.o"):
                if "ArmDTPlatform" in str(stale):
                    stale.unlink()

    # 7. Configure XNU build environment (zhiyu identity, SM8750_SLEEP_SDAM_OFFSET).
    obj = builder_x / "build/xnu/native-obj"
    iig_dir = builder_dir / "k27/iig"
    if iig_dir.is_dir() and not obj.is_dir():
        shutil.copytree(iig_dir, obj, copy_function=shutil.copy)

    firehose = fakeroot / f"usr/local/lib/kernel-{XNU_ARCH}"
    linker = f"-Wl,-no_fixup_chains -Wl,-threaded_starts_section -Wl,-oso_prefix,{work}/ -L{firehose} -lfirehose_kernel"
    base_env = {
        "KERNEL_BUILDER": KERNEL_BUILDER,
        "KERNEL_BUILD_OBJROOT": f"zhiyu-macos-{args.version}/{XNU_VERSION}",
        "CCC_OVERRIDE_OPTIONS": "+-Wno-error=missing-designated-field-initializers",
        "XNU_KC_SEGADDRS": segaddrs,
    }

    (obj / XNU_CONFIG / "version.c").unlink(missing_ok=True)

    # Bootstrap compile (generates IOPlatformExpert.cpo.json for platform archives).
    bootstrap_log = output_dir / "bootstrap.log"
    print("[build] Running XNU bootstrap compile ...", flush=True)
    res = run_native_xnu_make(
        builder_x=builder_x,
        xnu_tree=xnu_tree,
        staged_sdk=staged_sdk,
        fakeroot=fakeroot,
        kdk_root=kdk_root,
        gunyah_mk=gunyah_mk,
        target="build",
        obj_name="native",
        jobs=jobs,
        extra_env=base_env,
        log_path=bootstrap_log,
        ios_clang=ios_clang,
        ios_clangxx=ios_clangxx,
        extra_path_dirs=extra_path_dirs,
        extra_cflags=cflags,
        ld_archives=linker,
    )
    cpo_json = obj / XNU_CONFIG / "iokit/DEVELOPMENT/IOPlatformExpert.cpo.json"
    if res.returncode and not cpo_json.is_file():
        _dump_log_tail(bootstrap_log)
        raise RuntimeError(f"XNU bootstrap failed; see {bootstrap_log}")

    # 8. Build libArmDTPlatform.a and libArmCpu.a using --platform-compile.
    platform_ar = ar_bin if mode == "macos" else (linux_tc["llvm_ar"] if linux_tc else ar_bin)
    archives = [platform_dir / name / f"lib{name}.a" for name in ("ArmDTPlatform", "ArmCpu")]
    for name, script in (("ArmDTPlatform", "rtc"), ("ArmCpu", "cpu")):
        (platform_dir / name).mkdir(parents=True, exist_ok=True)
        recipe_path = builder_dir / f"k27/build-platform-{script}.sh"
        if not recipe_path.is_file():
            raise FileNotFoundError(f"Missing platform archive script: {recipe_path}")
        recipe = recipe_path.read_text()
        recipe = recipe.replace("--obj k27-obj", "--obj native-obj")
        self_cmd = (
            f"{sys.executable} {Path(__file__).resolve()} "
            f"--work-dir {work} --platform-patches-dir {platform_patches_dir} --platform-compile"
        )
        recipe = recipe.replace("python3 scripts/build-native-kext.py", self_cmd)
        recipe = recipe.replace("/usr/lib/llvm-21/bin/llvm-ar", platform_ar)
        if name == "ArmDTPlatform":
            power = builder_dir / "patches/drivers/ArmDTPlatform-power-hierarchy.patch"
            if power.is_file():
                adjusted = builder_dir / "k27/ArmDTPlatform-power-hierarchy.patch"
                adjusted.write_text(power.read_text().replace('  return "()";', '  return "(\'options\')";'))
                recipe = recipe.replace("patches/drivers/ArmDTPlatform-power-hierarchy.patch", str(adjusted))
        adapted = builder_dir / f"k27/build-native-{script}.sh"
        adapted.write_text(recipe)
        print(f"[platform] Building lib{name}.a ...", flush=True)
        sub_env = dict(os.environ, **base_env)
        if extra_path_dirs:
            sub_env["PATH"] = os.pathsep.join([*extra_path_dirs, sub_env.get("PATH", "")])
        run("bash", adapted, cwd=builder_dir, env=sub_env)

    # 9. Final link with -Wl,-force_load for both platform archives.
    kernel_log = output_dir / "kernel-link.log"
    print("[build] Running final XNU kernel link ...", flush=True)
    res = run_native_xnu_make(
        builder_x=builder_x,
        xnu_tree=xnu_tree,
        staged_sdk=staged_sdk,
        fakeroot=fakeroot,
        kdk_root=kdk_root,
        gunyah_mk=gunyah_mk,
        target="build",
        obj_name="native",
        jobs=jobs,
        extra_env=base_env,
        log_path=kernel_log,
        ios_clang=ios_clang,
        ios_clangxx=ios_clangxx,
        extra_path_dirs=extra_path_dirs,
        extra_cflags=cflags,
        ld_archives=linker + "".join(f" -Wl,-force_load,{a}" for a in archives),
        archive_deps=" ".join(str(a) for a in archives),
    )
    if res.returncode != 0:
        _dump_log_tail(kernel_log)
        raise RuntimeError(f"Final XNU kernel link failed; see {kernel_log}")

    produced = obj / XNU_CONFIG / "mach.development.bcm2837.unstripped.noctf"
    kernel_out = output_dir / "kernel.macho"
    shutil.copyfile(produced, kernel_out)

    # 10. Strict self-checks & manifest generation.
    verify_result = verify_kernel_macho(kernel_out, segments)
    if not verify_result["ok"]:
        for err in verify_result["errors"]:
            print(f"[verify] FAIL: {err}", file=sys.stderr)
        sys.exit(1)

    write_outputs(
        output_dir,
        kernel_out,
        verify_result,
        sdam_off=sdam_off,
        sdam_source=sdam_source,
        version=args.version,
        lock_source=lock_source,
        sdk_info=sdk_info,
        host_mode=mode,
        xnu_url=args.xnu_url,
        xnu_ref=args.xnu_ref,
        xnu_commit=xnu_commit,
    )
    print(f"[ok] Built and verified {kernel_out} ({verify_result['file_size'] / 1048576:.2f} MiB)")


# ---------------------------------------------------------------------------
# Unit self-test for Mach-O parser, segment checker, and version identity
# ---------------------------------------------------------------------------

def _make_synthetic_macho(
    segments: dict[str, int],
    version_string: str,
    *,
    cpusubtype: int = CPU_SUBTYPE_ARM64E,
    filetype: int = MH_EXECUTE,
) -> bytes:
    ncmds = len(segments)
    sizeofcmds = ncmds * 72
    header = struct.pack(
        "<IIIIIIII",
        MH_MAGIC_64,
        CPU_TYPE_ARM64,
        cpusubtype,
        filetype,
        ncmds,
        sizeofcmds,
        0,
        0,
    )
    cmds = bytearray()
    for name, rel_off in segments.items():
        segname_bytes = name.encode("ascii").ljust(16, b"\x00")[:16]
        cmds += struct.pack(
            "<II16sQQQQIIII",
            LC_SEGMENT_64,
            72,
            segname_bytes,
            KERNEL_BASE_ADDR + rel_off,
            0x4000,
            0,
            0,
            5,
            5,
            0,
            0,
        )
    payload = version_string.encode("utf-8") + b"\x00"
    return header + bytes(cmds) + payload


def run_self_test() -> int:
    print("[self-test] Testing pure-Python Mach-O 64-bit arm64e parser & validators...")
    good_ver = (
        f"Darwin Kernel Version 25.0.0: Fri Dec 25 00:00:00 CST 2026; "
        f"{KERNEL_BUILDER}:zhiyu-macos-26C62/{XNU_VERSION}/{XNU_CONFIG}"
    )
    with tempfile.TemporaryDirectory(prefix="zhiyu-selftest-") as tmp:
        tdir = Path(tmp)

        # Case 1: valid synthetic kernel.macho
        good_path = tdir / "kernel.macho"
        good_path.write_bytes(_make_synthetic_macho(DEFAULT_MAC17J_SEGMENTS, good_ver))
        res = verify_kernel_macho(good_path, DEFAULT_MAC17J_SEGMENTS, cross_check_otool=False)
        assert res["ok"], f"Expected valid kernel to pass, got errors: {res['errors']}"
        assert res["segments_verified"] == len(DEFAULT_MAC17J_SEGMENTS)

        out_dir = tdir / "out"
        write_outputs(
            out_dir,
            good_path,
            res,
            sdam_off=DEFAULT_SDAM_OFFSET,
            sdam_source="self-test",
            version=TARGET_BUILD,
            lock_source="embedded-default",
        )
        manifest = json.loads((out_dir / "kernel-manifest.json").read_text())
        assert manifest["sdam"]["sleep_sdam_offset"] == "0x60"
        assert manifest["kernel"]["segments_verified"] == len(DEFAULT_MAC17J_SEGMENTS)
        assert (out_dir / "kernel.macho.sha256").is_file()

        # Case 2: mismatched segment vmaddr MUST fail
        bad_segs = dict(DEFAULT_MAC17J_SEGMENTS)
        bad_segs["__TEXT_EXEC"] += 0x1000
        bad_seg_path = tdir / "bad-seg.macho"
        bad_seg_path.write_bytes(_make_synthetic_macho(bad_segs, good_ver))
        res_bad_seg = verify_kernel_macho(bad_seg_path, DEFAULT_MAC17J_SEGMENTS, cross_check_otool=False)
        assert not res_bad_seg["ok"], "Expected segment mismatch to fail"
        assert any("__TEXT_EXEC" in e for e in res_bad_seg["errors"])

        # Case 3: leaked onepluspad-2pro-macos identity MUST fail
        bad_ver_path = tdir / "bad-ver.macho"
        bad_ver = "Darwin Kernel Version 25.0.0: yzddmr6:onepluspad-2pro-macos-0.1/xnu-12377.121.6/DEVELOPMENT_ARM64_BCM2837"
        bad_ver_path.write_bytes(_make_synthetic_macho(DEFAULT_MAC17J_SEGMENTS, bad_ver))
        res_bad_ver = verify_kernel_macho(bad_ver_path, DEFAULT_MAC17J_SEGMENTS, cross_check_otool=False)
        assert not res_bad_ver["ok"], "Expected forbidden version marker to fail"
        assert any("onepluspad-2pro-macos" in e for e in res_bad_ver["errors"])

        # Case 4: wrong cpusubtype (arm64 instead of arm64e) MUST fail
        bad_arch_path = tdir / "bad-arch.macho"
        bad_arch_path.write_bytes(_make_synthetic_macho(DEFAULT_MAC17J_SEGMENTS, good_ver, cpusubtype=0))
        res_bad_arch = verify_kernel_macho(bad_arch_path, DEFAULT_MAC17J_SEGMENTS, cross_check_otool=False)
        assert not res_bad_arch["ok"], "Expected non-arm64e cpusubtype to fail"

        # Case 5: clean EXTERNAL_HEADERS without TrustCache/API.h MUST pass
        clean_xnu = tdir / "xnu-clean"
        (clean_xnu / "EXTERNAL_HEADERS").mkdir(parents=True)
        (clean_xnu / "EXTERNAL_HEADERS/stddef.h").write_text("// ok\n")
        verify_xnu_tree_clean(clean_xnu)

        # Case 6: 0-byte EXTERNAL_HEADERS/TrustCache/API.h shadow file MUST fail
        dirty_xnu = tdir / "xnu-dirty"
        shadow = dirty_xnu / "EXTERNAL_HEADERS/TrustCache/API.h"
        shadow.parent.mkdir(parents=True)
        shadow.write_bytes(b"")
        try:
            verify_xnu_tree_clean(dirty_xnu)
            raise AssertionError("Expected 0-byte TrustCache/API.h shadow file to fail")
        except RuntimeError as exc:
            assert "TrustCache/API.h" in str(exc)

    print(
        f"[self-test] PASS (6/6 cases, {len(DEFAULT_MAC17J_SEGMENTS)} mac17j segments verified, "
        "TrustCache shadow guard, manifest & sha256 validated)"
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--version", default=TARGET_BUILD, help=f"Build/release version tag (default: {TARGET_BUILD})")
    parser.add_argument("--mode", choices=("auto", "macos", "linux"), default="auto", help="Host build mode (default: auto)")
    parser.add_argument("--xnu-url", default=XNU_URL, help=f"Pre-patched XNU git repository URL (default: {XNU_URL})")
    parser.add_argument("--xnu-ref", default=XNU_REF, help=f"XNU branch, tag, or commit SHA (default: {XNU_REF})")
    parser.add_argument("--work-dir", type=Path, default=ROOT / "out/ci-kernel-work", help="Temporary build workspace")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "out/ci-kernel", help="Directory for kernel.macho and manifest")
    parser.add_argument(
        "--lock-file",
        type=Path,
        default=DEFAULT_REF_ROOT / "pins/kernel-build.lock.toml",
        help="Path to kernel-build.lock.toml (falls back to embedded mac17j_segments if absent)",
    )
    parser.add_argument(
        "--platform-patches-dir",
        type=Path,
        default=DEFAULT_PLATFORM_PATCHES_DIR,
        help="Directory holding vendored armcpu-spi-counts.patch and armdt-options.patch",
    )
    parser.add_argument(
        "--patches-dir",
        type=Path,
        default=None,
        help="Optional legacy fallback directory containing platform/*.patch (series file no longer required)",
    )
    parser.add_argument("--board-toml", type=Path, default=DEFAULT_BOARD_TOML, help="Path to boards/zhiyu/board.toml")
    parser.add_argument("--sdam-offset", type=lambda v: int(v, 0), default=None, help="Override SM8750_SLEEP_SDAM_OFFSET (default: 0x60)")
    parser.add_argument("--jobs", type=int, default=0, help="Parallel build jobs (default: CPU count)")
    parser.add_argument("--kdk-dmg", type=Path, default=None, help="Local path to Kernel Debug Kit .dmg (never committed)")
    parser.add_argument("--kdk-url", default=os.environ.get("KDK_URL", ""), help="URL to fetch KDK .dmg (or env KDK_URL)")
    parser.add_argument("--kdk-sha256", default=os.environ.get("KDK_SHA256", "") or None, help="Expected SHA-256 of KDK .dmg")
    parser.add_argument("--kdk-auth-header", default=os.environ.get("KDK_AUTH_HEADER", "") or None, help="Optional HTTP auth header 'Name: Value'")
    parser.add_argument("--ios-sdk-dir", type=Path, default=None, help="Linux mode: local extracted iPhoneOS.sdk directory")
    parser.add_argument("--ios-sdk-url", default=os.environ.get("IOS_SDK_URL", ""), help="Linux mode: URL to iPhoneOS.sdk archive (or env IOS_SDK_URL)")
    parser.add_argument("--ios-sdk-sha256", default=os.environ.get("IOS_SDK_SHA256", "") or None, help="Expected SHA-256 of iPhoneOS.sdk archive")
    parser.add_argument("--ios-sdk-auth-header", default=os.environ.get("IOS_SDK_AUTH_HEADER", "") or None, help="Optional HTTP auth header for IOS_SDK_URL")
    parser.add_argument("--apple-toolchain-dir", type=Path, default=Path("/opt/apple-toolchain"), help="Linux mode: path to open-source Apple cross-toolchain")
    parser.add_argument("--platform-compile", nargs=2, metavar=("NAME", "SOURCE"), help=argparse.SUPPRESS)
    parser.add_argument("--obj", default="native-obj", help=argparse.SUPPRESS)
    parser.add_argument("--verify-only", type=Path, default=None, help="Verify an existing kernel.macho and write sha256/manifest")
    parser.add_argument("--dry-run", action="store_true", help="Print resolved build plan without cloning, downloading, or compiling")
    parser.add_argument("--self-test", action="store_true", help="Run built-in unit self-tests on the Mach-O parser, TrustCache guard, and validators")
    args = parser.parse_args()

    if args.platform_compile:
        name, source = args.platform_compile
        compile_platform_object(args.work_dir, args.platform_patches_dir, args.patches_dir, name, source, args.obj)
        return 0

    if args.self_test:
        return run_self_test()

    segments, lock_source = load_mac17j_segments(args.lock_file)
    sdam_off, sdam_source = resolve_sdam_offset(args.board_toml, args.sdam_offset)

    if args.verify_only:
        res = verify_kernel_macho(args.verify_only, segments)
        if not res["ok"]:
            for err in res["errors"]:
                print(f"[verify] FAIL: {err}", file=sys.stderr)
            return 1
        write_outputs(
            args.output_dir,
            args.verify_only,
            res,
            sdam_off=sdam_off,
            sdam_source=sdam_source,
            version=args.version,
            lock_source=lock_source,
            xnu_url=args.xnu_url,
            xnu_ref=args.xnu_ref,
        )
        print(f"[verify] PASS: {args.verify_only} ({res['segments_verified']}/{res['segments_expected']} segments)")
        return 0

    if args.dry_run:
        effective_mode = resolve_build_mode(args.mode)
        armcpu_ok = (args.platform_patches_dir / "armcpu-spi-counts.patch").is_file()
        armdt_ok = (args.platform_patches_dir / "armdt-options.patch").is_file()
        plan = {
            "mode": f"dry-run-{effective_mode}",
            "host_mode": effective_mode,
            "version": args.version,
            "xnu_url": args.xnu_url,
            "xnu_ref": args.xnu_ref,
            "builder": f"{BUILDER_URL} @ {BUILDER_COMMIT}",
            "arch": XNU_ARCH,
            "config": XNU_CONFIG,
            "deployment_flags": DEPLOYMENT_TARGET_FLAGS,
            "kernel_builder": KERNEL_BUILDER,
            "objroot": f"zhiyu-macos-{args.version}/{XNU_VERSION}",
            "sdam_offset": f"{sdam_off:#x}",
            "sdam_source": sdam_source,
            "extra_cflags": build_extra_cflags(sdam_off),
            "lock_source": lock_source,
            "mac17j_segments_count": len(segments),
            "platform_patches_dir": str(args.platform_patches_dir),
            "platform_patches_exist": armcpu_ok and armdt_ok,
            "kdk_header_modules": list(KDK_HEADER_MODULES),
            "host_os": platform.system(),
            "host_multiarch": resolve_multiarch() if effective_mode == "linux" else "darwin",
            "apple_toolchain_dir": str(args.apple_toolchain_dir) if effective_mode == "linux" else None,
        }
        print(json.dumps(plan, indent=2))
        return 0

    run_build(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
