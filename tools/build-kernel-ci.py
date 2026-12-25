#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Native macOS CI driver to build ONLY the open-source XNU kernel.macho for zhiyu (TB378FC / SM8750P).

Targets macOS 27.3 (26C62 / mac17j) using native Apple tools on GitHub-hosted macos-15 (NO Docker).
Adapts refs/onepluspad-2pro-macos/tools/build-support/kernel.py and kdk-headers.py for macOS host builds.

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
import tempfile
import tomllib
import urllib.request
import xml.etree.ElementTree as ElementTree
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REF_ROOT = ROOT / "refs/onepluspad-2pro-macos"
DEFAULT_BOARD_TOML = ROOT / "boards/zhiyu/board.toml"

# Pinned upstream specifications aligned with 26C62 / mac17j.
KERNEL_BASE_ADDR = 0xFFFFFFF007004000
TARGET_BUILD = "26C62"
TARGET_MEMBER = "kernelcache.release.mac17j"
XNU_VERSION = "xnu-12377.121.6"
XNU_URL = "https://github.com/apple-oss-distributions/xnu"
XNU_COMMIT = "ac9718fb1af618d5ce8678d0dc6e8a58f252216f"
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
        "git_commit": os.environ.get("GITHUB_SHA") or git_head_sha(ROOT),
        "xnu": {
            "version": XNU_VERSION,
            "url": XNU_URL,
            "commit": XNU_COMMIT,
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


def compile_platform_object(
    work: Path,
    patches_dir: Path,
    name: str,
    source: str,
    obj_name: str = "native-obj",
) -> None:
    """Compile a single platform driver object using the kernel's C++ recipe (native macOS)."""
    x_dir = work / "macOS-DroidVM/out/x12377"
    tree = x_dir / "build/xnu" / obj_name / XNU_CONFIG
    cpo_path = tree / "iokit/DEVELOPMENT/IOPlatformExpert.cpo.json"
    record = json.JSONDecoder().raw_decode(cpo_path.read_text())[0]
    src_path = Path(source).resolve()

    if name == "ArmCpu":
        counts = patches_dir / "platform/armcpu-spi-counts.patch"
        if not counts.is_file():
            raise FileNotFoundError(f"Missing ArmCpu patch: {counts}")
        applied = subprocess.run(
            ["patch", "--dry-run", "--reverse", "--force", "--batch", "--fuzz=0", "-p1", "-i", str(counts)],
            cwd=src_path.parent,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if applied.returncode:
            run("patch", "--batch", "--forward", "--fuzz=0", "-p1", "-i", counts, cwd=src_path.parent)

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
        "-Wno-missing-designated-field-initializers",
    ]
    env = dict(os.environ, CCC_OVERRIDE_OPTIONS="+-Wno-error=missing-designated-field-initializers")
    result = subprocess.run(command, cwd=record["directory"], capture_output=True, text=True, env=env)
    if result.returncode:
        sys.exit(result.stdout + result.stderr)
    (out / "objects.json").write_text(json.dumps([str(destination)], indent=1) + "\n")
    print(f"[platform] {name}: 1 object(s) in {out}", flush=True)


def checkout_pinned_git(dest: Path, url: str, commit: str) -> None:
    if (dest / ".git").is_dir():
        head = git_head_sha(dest)
        if head == commit:
            print(f"[git] Reusing {dest} at pinned commit {commit}", flush=True)
            return
    dest.mkdir(parents=True, exist_ok=True)
    if not (dest / ".git").is_dir():
        run("git", "init", "-q", dest)
        run("git", "-C", dest, "remote", "add", "origin", url)
    print(f"[git] Fetching {url} @ {commit} ...", flush=True)
    run("git", "-C", dest, "fetch", "-q", "--depth", "1", "origin", commit)
    run("git", "-C", dest, "checkout", "-q", "-f", "FETCH_HEAD")


def apply_xnu_patch_series(xnu_tree: Path, patches_dir: Path) -> int:
    series_file = patches_dir / "series"
    if not series_file.is_file():
        raise FileNotFoundError(
            f"Missing XNU patch series file: {series_file}. "
            "Provide --patches-dir pointing to kernel/patches/xnu-12377.121.6/."
        )
    applied_count = 0
    for raw_line in series_file.read_text().splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        patch_path = patches_dir / line
        if not patch_path.is_file():
            raise FileNotFoundError(f"Patch listed in series not found: {patch_path}")
        check = subprocess.run(
            ["patch", "--dry-run", "--reverse", "--force", "--batch", "--fuzz=0", "-p1", "-i", str(patch_path)],
            cwd=xnu_tree,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if check.returncode == 0:
            applied_count += 1
            continue
        run("patch", "--batch", "--forward", "--fuzz=0", "-p1", "-i", patch_path, cwd=xnu_tree)
        applied_count += 1
    print(f"[patch] Verified/applied {applied_count} XNU patches from {series_file}", flush=True)
    return applied_count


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
    arm_dt_platform: str = "1",
    armcpu: str = "1",
    deployment_flags: str = DEPLOYMENT_TARGET_FLAGS,
    extra_cflags: str = "",
    ld_archives: str = "",
    archive_deps: str = "",
) -> subprocess.CompletedProcess[str]:
    """Invoke XNU make directly on native macOS without sourcing upstream Linux env.sh/build-kernel.sh."""
    ios_clang = _find_macos_tool("clang", sdk="iphoneos")
    ios_clangxx = _find_macos_tool("clang++", sdk="iphoneos")
    if not ios_clang or not ios_clangxx:
        raise RuntimeError("Missing native iPhoneOS clang/clang++ from Xcode")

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
        "-Wno-missing-designated-field-initializers -Wno-ms-bitfield-padding"
    )
    if extra_cflags:
        x_cflags = f"{x_cflags} {extra_cflags}"

    env = dict(os.environ)
    env.update(extra_env)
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


def build_fakeroot_macos(
    *,
    builder_dir: Path,
    builder_x: Path,
    xnu_tree: Path,
    staged_sdk: Path,
    kdk_root: Path,
    gunyah_mk: Path,
    jobs: str,
    logs_dir: Path,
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
    cmake_bin = _find_macos_tool("cmake") or "cmake"
    ninja_bin = _find_macos_tool("ninja") or "ninja"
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
    unifdef_bin = _find_macos_tool("unifdef") or "unifdef"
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
        arm_dt_platform="0",
        armcpu="0",
    )
    if res.returncode != 0:
        _dump_log_tail(installhdrs_log)
        raise RuntimeError(f"XNU installhdrs failed; see {installhdrs_log}")
    run("cp", "-a", f"{builder_x / 'build/xnu/hdrs-dst'}/.", str(fakeroot))

    # 5. Build libfirehose_kernel.a natively for arm64e.
    ios_clang = _find_macos_tool("clang", sdk="iphoneos")
    ar_bin = _find_macos_tool("ar")
    res_dir = subprocess.run(
        [ios_clang, "-print-resource-dir"], capture_output=True, text=True, check=True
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
                ios_clang,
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


def run_native_build(args: argparse.Namespace) -> None:
    segments, lock_source = load_mac17j_segments(args.lock_file)
    sdam_off, sdam_source = resolve_sdam_offset(args.board_toml, args.sdam_offset)
    cflags = build_extra_cflags(sdam_off)
    segaddrs = build_segaddrs_flag(segments)

    patches_dir = args.patches_dir
    if not patches_dir.is_dir() or not (patches_dir / "series").is_file():
        raise FileNotFoundError(
            f"Patch series directory not found at {patches_dir}. "
            "Because refs/ is gitignored, pass --patches-dir or configure PATCHES_REPO_URL."
        )

    sdk_info = detect_native_xcode_and_sdk()
    print(f"[sdk] Xcode: {sdk_info['xcode']}", flush=True)
    print(f"[sdk] iPhoneOS SDK: {sdk_info['iphoneos_sdk_version']} ({sdk_info['iphoneos_sdk_path']})", flush=True)

    work = args.work_dir.resolve()
    work.mkdir(parents=True, exist_ok=True)
    output_dir = args.output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    x_dir = work / "out/x12377"
    x_dir.mkdir(parents=True, exist_ok=True)
    native_tc = work / "toolchains/macos"
    native_tc.mkdir(parents=True, exist_ok=True)
    jobs = str(args.jobs or os.cpu_count() or 4)

    # 1. Stage writable iPhoneOS SDK overlay for AvailabilityVersions.
    staged_sdk = native_tc / "iPhoneOS.sdk"
    stage_ios_sdk(staged_sdk, Path(sdk_info["iphoneos_sdk_path"]))

    # 2. Build freestanding PGO stub archive with native Apple clang/ar.
    pgo_stub = native_tc / "libkext_pgo_stub.a"
    build_pgo_stub_macos(pgo_stub)

    # 3. Prepare KDK headers-only root (ONLY the 4 required header modules).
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

    # 4. Clone/pin macOS-DroidVM builder, XNU source, and platform driver repos.
    builder_dir = work / "macOS-DroidVM"
    builder_x = builder_dir / "out/x12377"
    builder_x.mkdir(parents=True, exist_ok=True)
    checkout_pinned_git(builder_dir, BUILDER_URL, BUILDER_COMMIT)

    xnu_tree = builder_dir / "k27/xnu"
    checkout_pinned_git(xnu_tree, XNU_URL, XNU_COMMIT)
    apply_xnu_patch_series(xnu_tree, patches_dir)

    un_dir = builder_x / "un"
    checkout_pinned_git(un_dir / "drivers/ArmDTPlatform", ARMDTPLATFORM_URL, ARMDTPLATFORM_COMMIT)
    checkout_pinned_git(un_dir / "drivers/ArmCpu", ARMCPU_URL, ARMCPU_COMMIT)

    # 5. Generate native macOS gunyah-linux.mk directly (skips macOS-DroidVM Linux setup-env.py:gunyah_mk()).
    gunyah_mk = write_native_gunyah_mk_macos(builder_dir, xnu_tree, staged_sdk, sdk_info, pgo_stub)

    # 6. Build fakeroot headers & libfirehose_kernel.a natively on macOS.
    fakeroot = build_fakeroot_macos(
        builder_dir=builder_dir,
        builder_x=builder_x,
        xnu_tree=xnu_tree,
        staged_sdk=staged_sdk,
        kdk_root=kdk_root,
        gunyah_mk=gunyah_mk,
        jobs=jobs,
        logs_dir=output_dir,
    )

    # 7. Apply ArmDTPlatform options patch (if upstream tree is present).
    platform_dir = un_dir / "build/platform-12377-arm64e"
    armdt_patch = patches_dir / "platform/armdt-options.patch"
    if un_dir.is_dir() and armdt_patch.is_file():
        applied = subprocess.run(
            ["patch", "--dry-run", "--reverse", "--force", "--batch", "--fuzz=0", "-p1", "-i", str(armdt_patch)],
            cwd=un_dir,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if applied.returncode:
            run("patch", "--batch", "--forward", "--fuzz=0", "-p1", "-i", armdt_patch, cwd=un_dir)
            for stale in (platform_dir / "ArmDTPlatform").rglob("*.a"):
                stale.unlink()
            for stale in un_dir.rglob("*.o"):
                if "ArmDTPlatform" in str(stale):
                    stale.unlink()

    # 8. Configure native macOS XNU build environment (zhiyu identity, SM8750_SLEEP_SDAM_OFFSET=0x60).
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
        extra_cflags=cflags,
        ld_archives=linker,
    )
    cpo_json = obj / XNU_CONFIG / "iokit/DEVELOPMENT/IOPlatformExpert.cpo.json"
    if res.returncode and not cpo_json.is_file():
        _dump_log_tail(bootstrap_log)
        raise RuntimeError(f"XNU bootstrap failed; see {bootstrap_log}")

    # 9. Build libArmDTPlatform.a and libArmCpu.a using --platform-compile and native macOS ar.
    ar_bin = _find_macos_tool("ar")
    archives = [platform_dir / name / f"lib{name}.a" for name in ("ArmDTPlatform", "ArmCpu")]
    for name, script in (("ArmDTPlatform", "rtc"), ("ArmCpu", "cpu")):
        (platform_dir / name).mkdir(parents=True, exist_ok=True)
        recipe_path = builder_dir / f"k27/build-platform-{script}.sh"
        if not recipe_path.is_file():
            raise FileNotFoundError(f"Missing platform archive script: {recipe_path}")
        recipe = recipe_path.read_text()
        recipe = recipe.replace("--obj k27-obj", "--obj native-obj")
        self_cmd = f"{sys.executable} {Path(__file__).resolve()} --work-dir {work} --patches-dir {patches_dir} --platform-compile"
        recipe = recipe.replace("python3 scripts/build-native-kext.py", self_cmd)
        recipe = recipe.replace("/usr/lib/llvm-21/bin/llvm-ar", ar_bin)
        if name == "ArmDTPlatform":
            power = builder_dir / "patches/drivers/ArmDTPlatform-power-hierarchy.patch"
            if power.is_file():
                adjusted = builder_dir / "k27/ArmDTPlatform-power-hierarchy.patch"
                adjusted.write_text(power.read_text().replace('  return "()";', '  return "(\'options\')";'))
                recipe = recipe.replace("patches/drivers/ArmDTPlatform-power-hierarchy.patch", str(adjusted))
        adapted = builder_dir / f"k27/build-native-{script}.sh"
        adapted.write_text(recipe)
        print(f"[platform] Building lib{name}.a ...", flush=True)
        run("bash", adapted, cwd=builder_dir, env=dict(os.environ, **base_env))

    # 10. Final link with -Wl,-force_load for both platform archives.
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

    # 11. Strict self-checks & manifest generation.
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

    print(
        f"[self-test] PASS (4/4 cases, {len(DEFAULT_MAC17J_SEGMENTS)} mac17j segments verified, "
        "manifest & sha256 validated)"
    )
    return 0


def main() -> int:
    # Sub-mode matching kernel.py --platform-compile so adapted platform scripts can call back cleanly.
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--version", default=TARGET_BUILD, help=f"Build/release version tag (default: {TARGET_BUILD})")
    parser.add_argument("--work-dir", type=Path, default=ROOT / "out/ci-kernel-work", help="Temporary build workspace")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "out/ci-kernel", help="Directory for kernel.macho and manifest")
    parser.add_argument(
        "--lock-file",
        type=Path,
        default=DEFAULT_REF_ROOT / "pins/kernel-build.lock.toml",
        help="Path to kernel-build.lock.toml (falls back to embedded mac17j_segments if absent)",
    )
    parser.add_argument(
        "--patches-dir",
        type=Path,
        default=DEFAULT_REF_ROOT / f"kernel/patches/{XNU_VERSION}",
        help=f"Path to XNU patch series directory containing 'series' (default: refs/.../{XNU_VERSION})",
    )
    parser.add_argument("--board-toml", type=Path, default=DEFAULT_BOARD_TOML, help="Path to boards/zhiyu/board.toml")
    parser.add_argument("--sdam-offset", type=lambda v: int(v, 0), default=None, help="Override SM8750_SLEEP_SDAM_OFFSET (default: 0x60)")
    parser.add_argument("--jobs", type=int, default=0, help="Parallel build jobs (default: CPU count)")
    parser.add_argument("--kdk-dmg", type=Path, default=None, help="Local path to Kernel Debug Kit .dmg (never committed)")
    parser.add_argument("--kdk-url", default=os.environ.get("KDK_URL", ""), help="URL to fetch KDK .dmg (or env KDK_URL)")
    parser.add_argument("--kdk-sha256", default=os.environ.get("KDK_SHA256", "") or None, help="Expected SHA-256 of KDK .dmg")
    parser.add_argument("--kdk-auth-header", default=os.environ.get("KDK_AUTH_HEADER", "") or None, help="Optional HTTP auth header 'Name: Value'")
    parser.add_argument("--platform-compile", nargs=2, metavar=("NAME", "SOURCE"), help=argparse.SUPPRESS)
    parser.add_argument("--obj", default="native-obj", help=argparse.SUPPRESS)
    parser.add_argument("--verify-only", type=Path, default=None, help="Verify an existing kernel.macho and write sha256/manifest")
    parser.add_argument("--dry-run", action="store_true", help="Print resolved build plan without cloning, downloading, or compiling")
    parser.add_argument("--self-test", action="store_true", help="Run built-in unit self-tests on the Mach-O parser and validators")
    args = parser.parse_args()

    if args.platform_compile:
        name, source = args.platform_compile
        compile_platform_object(args.work_dir, args.patches_dir, name, source, args.obj)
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
        )
        print(f"[verify] PASS: {args.verify_only} ({res['segments_verified']}/{res['segments_expected']} segments)")
        return 0

    if args.dry_run:
        plan = {
            "mode": "dry-run-native-macos",
            "version": args.version,
            "xnu": f"{XNU_VERSION} @ {XNU_COMMIT}",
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
            "patches_dir": str(args.patches_dir),
            "patches_series_exists": (args.patches_dir / "series").is_file(),
            "kdk_header_modules": list(KDK_HEADER_MODULES),
            "host_os": platform.system(),
        }
        print(json.dumps(plan, indent=2))
        return 0

    run_native_build(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
