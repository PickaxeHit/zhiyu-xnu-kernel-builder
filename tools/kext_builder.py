#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Native Linux arm64e XNU kext compiler using host LLVM + extracted MacOSX26.5.sdk.

Produces Mach-O arm64e (PAC00) relocatable objects that link directly into macOS 27.3
fileset kernel collections via kc-build273.py with 0 vtable/PAC problem slots.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
SUPPORT = ROOT / "tools/build-support"
DRIVERS = ROOT / "third_party/sm8750/drivers"
SDK = ROOT / ".sources/macos-sdk"
SDK_KERN = SDK / "System/Library/Frameworks/Kernel.framework/Headers"
GLUE = DRIVERS / "common/kext/NativeKextGlue.cpp"

BUILD_ROOT = ROOT / "out/kext-build"
COMPAT_INC = BUILD_ROOT / "compat-inc"
COMMON_INC = BUILD_ROOT / "include"

ZHIYU_COMMON_INCLUDES = (
    DRIVERS / "common/include",
    DRIVERS / "common/irq",
    DRIVERS / "common/smmu",
    DRIVERS / "common/scm",
    DRIVERS / "common/mdt",
    DRIVERS / "common/fat",
    DRIVERS / "common/rpmh",
    DRIVERS / "common/hid",
)

COMMON_BASE_FLAGS = (
    "-target", "arm64e-apple-macos15.0",
    "-fptrauth-calls",
    "-fptrauth-intrinsics",
    "-fptrauth-function-pointer-type-discrimination",
    "-fptrauth-auth-traps",
    "-nostdinc",
    "-mkernel",
    "-fno-builtin",
    "-fno-common",
    "-fno-strict-aliasing",
    "-fno-stack-protector",
    "-O2",
    "-D__PTRAUTH_INTRINSICS__=1",
    "-DKERNEL",
    "-DAPPLE",
    "-DNeXT",
    "-D__APPLE_API_UNSTABLE",
    "-D__APPLE_API_PRIVATE",
)

CXX_ONLY_FLAGS = (
    "-fapple-kext",
    "-std=gnu++20",
    "-fno-exceptions",
    "-fno-rtti",
    "-fno-c++-static-destructors",
    "-fno-use-cxa-atexit",
    "-fno-threadsafe-statics",
)

C_ONLY_FLAGS = (
    "-std=gnu11",
)

WARN_FLAGS = (
    "-Wall",
    "-Wextra",
    "-Wno-unused-parameter",
    "-Wno-c99-designator",
    "-Wno-reorder-init-list",
    "-Wno-deprecated-enum-enum-conversion",
    "-Wno-unnecessary-virtual-specifier",
    "-Wno-missing-designated-field-initializers",
    "-Wno-unused-function",
)

_CLANG_BUILTIN_INC: str | None = None


def _clang_builtin_inc() -> str:
    global _CLANG_BUILTIN_INC
    if _CLANG_BUILTIN_INC is None:
        _CLANG_BUILTIN_INC = subprocess.check_output(
            ["clang++", "-print-file-name=include"], text=True
        ).strip()
    return _CLANG_BUILTIN_INC


def _ensure_link(dst: Path, src: Path) -> None:
    if dst.is_symlink() and os.readlink(dst) == str(src):
        return
    if dst.exists() or dst.is_symlink():
        dst.unlink()
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.symlink_to(src)


def _write_if_changed(dst: Path, data: bytes) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if not dst.is_file() or dst.read_bytes() != data:
        dst.write_bytes(data)


def prepare_toolchain() -> None:
    """Prepare compat header overlays and SDK/zhiyu shared includes."""
    if not SDK_KERN.is_dir():
        raise SystemExit(f"Missing MacOSX SDK kernel headers at {SDK_KERN}")

    COMPAT_INC.mkdir(parents=True, exist_ok=True)
    COMMON_INC.mkdir(parents=True, exist_ok=True)

    # 1. IOKit/hid/IOHIDPrivateKeys.h was removed from MacOSX26.5.sdk while IOHIDDevice.h still includes it.
    _write_if_changed(COMPAT_INC / "IOKit/hid/IOHIDPrivateKeys.h", b"#pragma once\n")

    # 2. Strip Apple-Xcode-only 4th __ptrauth argument (", \"authenticates-null-values\"") in os/base.h.
    os_base = (SDK_KERN / "os/base.h").read_text()
    os_base_patched = os_base.replace(', "authenticates-null-values"', "")
    _write_if_changed(COMPAT_INC / "os/base.h", os_base_patched.encode())

    # 3. TargetConditionals.h from usr/include
    _ensure_link(COMPAT_INC / "TargetConditionals.h", SDK / "usr/include/TargetConditionals.h")

    # 3b. Minimal XNU private header shims (plain extern C calls, zero private struct layouts)
    _write_if_changed(COMPAT_INC / "pexpert/arm64/board_config.h", b"#pragma once\n")
    _write_if_changed(
        COMPAT_INC / "kern/cpu_data.h",
        b"#pragma once\n"
        b"#ifdef __cplusplus\n"
        b'extern "C" {\n'
        b"#endif\n"
        b"void _disable_preemption(void);\n"
        b"void _enable_preemption(void);\n"
        b"#define disable_preemption() _disable_preemption()\n"
        b"#define enable_preemption() _enable_preemption()\n"
        b"#ifdef __cplusplus\n"
        b"}\n"
        b"#endif\n",
    )
    _write_if_changed(
        COMPAT_INC / "vm/vm_map.h",
        b"#pragma once\n"
        b"#include <mach/vm_types.h>\n"
        b"#ifdef __cplusplus\n"
        b'extern "C" {\n'
        b"#endif\n"
        b"extern vm_map_t kernel_map;\n"
        b"int vm_map_page_size(vm_map_t map);\n"
        b"#ifdef __cplusplus\n"
        b"}\n"
        b"#endif\n",
    )
    _write_if_changed(
        COMPAT_INC / "sys/codesign.h",
        b"#pragma once\n"
        b"#include <sys/proc.h>\n"
        b"#ifdef __cplusplus\n"
        b'extern "C" {\n'
        b"#endif\n"
        b"int csproc_get_platform_binary(proc_t p);\n"
        b"const char *cs_identity_get(proc_t p);\n"
        b"#ifdef __cplusplus\n"
        b"}\n"
        b"#endif\n",
    )

    # 4. Pre-included compat header for private XNU kernel prototypes missing from public SDK headers
    compat_h = (
        "#pragma once\n"
        "#ifdef __cplusplus\n"
        'extern "C" {\n'
        "#endif\n"
        "#include <kern/sched_prim.h>\n"
        "#include <kern/task.h>\n"
        "kern_return_t clear_wait(thread_t thread, wait_result_t result);\n"
        "void delay_for_interval(uint32_t interval, uint32_t scale_factor);\n"
        "int task_get_platform_binary(task_t task);\n"
        "struct vfs_context;\n"
        "struct vfs_context *vfs_context_kernel(void);\n"
        "#ifdef __cplusplus\n"
        "}\n"
        "#endif\n"
        "#ifndef IOMallocType\n"
        "#define IOMallocType(type) ((type *)IOMallocZeroData(sizeof(type)))\n"
        "#endif\n"
        "#ifndef IOFreeType\n"
        "#define IOFreeType(ptr, type) do { void *__p = (void *)(ptr); if (__p) IOFreeData(__p, sizeof(type)); } while (0)\n"
        "#endif\n"
        "#ifndef __builtin_xnu_types_compatible\n"
        "#define __builtin_xnu_types_compatible(a, b) (1)\n"
        "#endif\n"
    )
    _write_if_changed(COMPAT_INC / "zhiyu_kext_compat.h", compat_h.encode())

    # 5. Stage zhiyu common headers & SDK IOKit header links into COMMON_INC (matching drivers.py)
    for src in (
        DRIVERS / "common/smmu/Sm8750SmmuLock.h",
        DRIVERS / "common/smmu/DramStage1.h",
        DRIVERS / "common/log/LogLine.h",
        DRIVERS / "soc/frametrace/FrameTrace.h",
        DRIVERS / "soc/gpu/DisplayHold.h",
    ):
        _write_if_changed(COMMON_INC / src.name, src.read_bytes())

    for group in ("storage", "graphics", "hidsystem", "hid", "hidevent"):
        _ensure_link(COMMON_INC / "IOKit" / group, SDK_KERN / "IOKit" / group)
    _ensure_link(COMMON_INC / "IOKit/network", DRIVERS / "common/network/include")
    _ensure_link(COMMON_INC / "HIDDriverKit", SDK_KERN / "HIDDriverKit")
    _ensure_link(COMMON_INC / "TargetConditionals.h", SDK / "usr/include/TargetConditionals.h")


def ensure_iomfb_abi(base_kc: Path) -> Path:
    """Generate IOMobileFramebufferABI.h from the target macOS 27.3 kernel collection."""
    header = COMMON_INC / "IOMobileFramebufferABI.h"
    header.parent.mkdir(parents=True, exist_ok=True)
    if not header.is_file():
        subprocess.run(
            [sys.executable, str(SUPPORT / "kc/gen-iomfb-abi.py"), str(base_kc), str(header)],
            check=True,
        )
    return header


def compile_objects(
    name: str,
    sources: list[Path],
    target_dir: Path,
    includes: list[Path] | tuple[Path, ...] = (),
    defines: list[str] | tuple[str, ...] = (),
    jobs: int | None = None,
) -> Path:
    """Compile C/C++ sources to arm64e Mach-O .o files and write objects.json."""
    prepare_toolchain()
    target_dir.mkdir(parents=True, exist_ok=True)
    builtin_inc = _clang_builtin_inc()
    tag_name = re.sub(r"^(Sm8750|Adreno830|Zhiyu|Zhiyu)", "", name) or name

    def build_one(src: Path) -> str:
        source = Path(src).resolve()
        is_c = source.suffix == ".c"
        dst = target_dir / (source.stem + ".o")
        cmd = [
            "clang" if is_c else "clang++",
            *COMMON_BASE_FLAGS,
            *(C_ONLY_FLAGS if is_c else CXX_ONLY_FLAGS),
            *WARN_FLAGS,
            f'-DSM8750_KEXT_NAME="{tag_name}"',
        ]
        for d in defines:
            if d.startswith("U:"):
                cmd += ["-U", d[2:]]
            else:
                cmd += ["-D", d]
        # Priority order: caller includes -> compat overlay -> SDK kernel headers -> common -> zhiyu common -> clang builtins
        for inc in includes:
            cmd += ["-I", str(inc)]
        cmd += [
            "-I", str(COMPAT_INC),
            "-I", str(COMMON_INC),
            "-I", str(ROOT / "drivers/common"),
        ]
        for inc in ZHIYU_COMMON_INCLUDES:
            cmd += ["-I", str(inc)]
        cmd += [
            "-isystem", str(SDK_KERN),
            "-isystem", builtin_inc,
            "-include", str(COMPAT_INC / "zhiyu_kext_compat.h"),
            "-c", str(source),
            "-o", str(dst),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(
                f"Compile failed for {name} ({source.name}):\n"
                f"CMD: {' '.join(cmd)}\n{res.stdout}{res.stderr}"
            )
        return str(dst)

    max_workers = jobs or min(os.cpu_count() or 4, max(1, len(sources)))
    if len(sources) > 1 and max_workers > 1:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            objs = list(pool.map(build_one, sources))
    else:
        objs = [build_one(s) for s in sources]

    rel_objs = [os.path.relpath(Path(o).resolve(), target_dir.resolve()) for o in objs]
    listing = target_dir / "objects.json"
    listing.write_text(json.dumps(rel_objs, indent=1) + "\n")
    return listing


def compile_driver(
    name: str,
    sources: list[Path],
    includes: list[Path] | tuple[Path, ...] = (),
    defines: list[str] | tuple[str, ...] = (),
    descriptor: Path | dict | None = None,
    out_root: Path | None = None,
    coalesce_weak: bool = False,
    add_glue: bool = True,
) -> Path:
    """Compile a full kext (sources + NativeKextGlue.cpp), optionally coalesce weak symbols, write <name>.json."""
    out_root = out_root or (BUILD_ROOT / "kexts")
    target = out_root / name
    shutil.rmtree(target, ignore_errors=True)
    all_sources = [*sources, GLUE] if add_glue else list(sources)
    objects = compile_objects(name, all_sources, target, includes=includes, defines=defines)
    if coalesce_weak:
        coalesced_dir = target / "coalesced"
        subprocess.run(
            [sys.executable, str(SUPPORT / "coalesce-weak.py"), str(objects), str(coalesced_dir)],
            check=True,
        )
        objects = coalesced_dir / "objects.json"
        # Normalize coalesced objects.json entries relative to coalesced_dir for portability.
        raw_coal = json.loads(objects.read_text())
        rel_coal = []
        for entry in raw_coal:
            ep = Path(entry)
            if not ep.is_absolute():
                ep = (coalesced_dir / ep).resolve()
            rel_coal.append(os.path.relpath(ep.resolve(), coalesced_dir.resolve()))
        objects.write_text(json.dumps(rel_coal, indent=1) + "\n")

    if descriptor is None:
        raise ValueError(f"Missing descriptor for {name}")
    spec = json.loads(descriptor.read_text()) if isinstance(descriptor, Path) else dict(descriptor)
    spec["objects"] = os.path.relpath(objects.resolve(), out_root.resolve())
    spec_path = out_root / f"{name}.json"
    spec_path.write_text(json.dumps(spec, indent=2) + "\n")
    print(f"[kext] Built {name}: {len(json.loads(objects.read_text()))} object(s) -> {spec_path}")
    return spec_path
