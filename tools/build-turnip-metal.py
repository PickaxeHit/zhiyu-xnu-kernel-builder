#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Stage, patch (U1/U2/U3), and cross-compile an optimized TurnipMetal.bundle for zhiyu.

Copies in-repo third_party/sm8750/ sources into out/metal-build/stage-repo/,
applies targeted driver and compiler optimizations, runs the host hazards unit test, prepares the
pinned Mesa tree, and executes metal_backend.py -> metal_compiler.py -> metal_driver.py natively
using APPLE_TOOLCHAIN (built by tools/build-apple-toolchain.py; zero Docker required).
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
THIRD_PARTY = ROOT / "third_party/sm8750"
SDK = ROOT / ".sources/macos-sdk"
WORK = ROOT / "out/metal-build"
BUILD = WORK / "build"
STAGE = WORK / "stage-repo"
CCACHE = WORK / "ccache"
APPLE_TOOLCHAIN = Path(os.environ.get("APPLE_TOOLCHAIN", ROOT / "out/apple-toolchain"))
TOOLCHAIN_ID = "zhiyu-native-apple-toolchain-sdk26.5"

COPY_MAP = (
    (ROOT / "pins/mesa.lock.toml", "pins/mesa.lock.toml"),
    (ROOT / "pins/metal-compiler.lock.toml", "pins/metal-compiler.lock.toml"),
    (ROOT / "tools/build-support/metal_backend.py", "tools/build-support/metal_backend.py"),
    (ROOT / "tools/build-support/metal_compiler.py", "tools/build-support/metal_compiler.py"),
    (ROOT / "tools/build-support/metal_driver.py", "tools/build-support/metal_driver.py"),
    (THIRD_PARTY / "drivers-v016/soc/gpu/Sm8750Gpu/gpu_abi.h", "drivers/soc/gpu/Sm8750Gpu/gpu_abi.h"),
    (THIRD_PARTY / "drivers-v016/common/include/SurfacePixels.h", "drivers/common/include/SurfacePixels.h"),
)


def replace_once(path: Path, old: str, new: str, label: str) -> None:
    text = path.read_text()
    count = text.count(old)
    if count != 1:
        raise RuntimeError(f"{label}: expected 1 match in {path}, found {count}")
    path.write_text(text.replace(old, new, 1))


def stage_sources() -> None:
    if STAGE.exists():
        shutil.rmtree(STAGE)
    STAGE.mkdir(parents=True)
    for src, rel in COPY_MAP:
        dst = STAGE / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    shutil.copytree(THIRD_PARTY / "userland/metal", STAGE / "userland/metal")


def apply_u1() -> None:
    cap = STAGE / "userland/metal/driver/Capabilities.mm"
    replace_once(
        cap,
        "- (NSUInteger)gpuCoreCount { return 3; }               // shader processors; MPS has no device without a count",
        "- (NSUInteger)gpuCoreCount { return 8; }               // match NativeAdrenoMetal for MPS tiling/concurrency heuristics",
        "U1 Capabilities.mm gpuCoreCount",
    )


def apply_u2() -> None:
    driver = STAGE / "userland/metal/driver"

    # Hazards.h: track which units wrote during the command buffer.
    hazards = driver / "Hazards.h"
    replace_once(
        hazards,
        "    void access(Memory *memory, Units reads, Units writes) {\n"
        "        State &state = _table[memory];\n",
        "    void access(Memory *memory, Units reads, Units writes) {\n"
        "        _everWritten |= writes;\n"
        "        State &state = _table[memory];\n",
        "U2 Hazards.h access",
    )
    replace_once(
        hazards,
        "    bool accessed(const Memory *memory) const { return _table.contains(memory); }\n",
        "    bool accessed(const Memory *memory) const { return _table.contains(memory); }\n"
        "    Units writtenUnits() const { return _everWritten; }\n",
        "U2 Hazards.h writtenUnits",
    )
    replace_once(
        hazards,
        "        _barrier = {};\n"
        "    }\n",
        "        _barrier = {};\n"
        "        _everWritten = 0;\n"
        "    }\n",
        "U2 Hazards.h clear",
    )
    replace_once(
        hazards,
        "    Barrier _barrier;\n"
        "};",
        "    Barrier _barrier;\n"
        "    Units _everWritten = 0;\n"
        "};",
        "U2 Hazards.h field",
    )

    # CommandBuffer.h: declare closeWithTrailingBarrier:.
    cb_h = driver / "CommandBuffer.h"
    replace_once(
        cb_h,
        "- (void)close;                                         // before it is submitted\n",
        "- (void)close;                                         // before it is submitted\n"
        "- (void)closeWithTrailingBarrier:(bool)trailingBarrier;\n",
        "U2 CommandBuffer.h",
    )

    # CommandBuffer.mm: skip redundant trailing Barrier everything on compute-only final submissions.
    cb_mm = driver / "CommandBuffer.mm"
    old_close = """- (void)close {
    VkCommandBuffer last = VK_NULL_HANDLE;
    for (const Segment &segment : _segments)
        if (segment.commands) last = segment.commands;
    if (!last && _segments.empty()) _segments.emplace_back();
    if (_times != Timestamps::none)
        vkCmdWriteTimestamp2(last, VK_PIPELINE_STAGE_2_ALL_COMMANDS_BIT, timestamps().pool(), _times + 1);
    // What later command buffers find in memory is what this one left there, so no hazard reaches from one into the next.
    Barrier everything;
    everything.add(everyUnit, everyUnit);
    for (const Segment &segment : _segments) {
        if (!segment.commands) continue;
        record(segment.commands, everything);
        if (vkEndCommandBuffer(segment.commands) != VK_SUCCESS) [self failWithoutMemoryFor:@"commands"];
    }
    if (_upkeep.lacksMemory()) [self failWithoutMemoryFor:@"arguments"];
    _hazards.forEach([&](AdrenoMemory *memory, bool) { if (memory->_givenUp) [self failWithoutMemoryFor:@"a resource that was purgeable"]; });
    // From here until it is done, and no longer, or their owners would find no surface free for the next frame.
    _hazards.forEach([](AdrenoMemory *memory, bool) { if (memory->_surface) IOSurfaceIncrementUseCount(memory->_surface); });
}"""
    new_close = """- (void)close { [self closeWithTrailingBarrier:true]; }

- (void)closeWithTrailingBarrier:(bool)trailingBarrier {
    VkCommandBuffer last = VK_NULL_HANDLE;
    for (const Segment &segment : _segments)
        if (segment.commands) last = segment.commands;
    if (!last && _segments.empty()) _segments.emplace_back();
    if (_times != Timestamps::none)
        vkCmdWriteTimestamp2(last, VK_PIPELINE_STAGE_2_ALL_COMMANDS_BIT, timestamps().pool(), _times + 1);
    // What later command buffers find in memory is what this one left there. When a segment ends a kernel submission,
    // NativeAdrenoRing::emitFramedFence() already runs BV/BR CACHE_CLEAN (UCHE) and the next emitPrologue() runs
    // CACHE_FLUSH7 + CACHE_INVALIDATE7 + WFI. Only non-compute writes (CCU/2D) need an explicit flush before
    // emitFramedFence()'s CCU_INVALIDATE_{COLOR,DEPTH}, whereas another CB batched into the same submit needs full barriers.
    Barrier everything;
    everything.add(everyUnit, everyUnit);
    const Units nonComputeWrites = _hazards.writtenUnits() & ~bit(UnitCompute);
    Barrier nonCompute;
    if (nonComputeWrites) nonCompute.add(nonComputeWrites, everyUnit);
    for (size_t s = 0; s < _segments.size(); s++) {
        const Segment &segment = _segments[s];
        if (!segment.commands) continue;
        const bool batchedNext = trailingBarrier && s + 1 == _segments.size() && segment.signals.empty();
        if (batchedNext) record(segment.commands, everything);
        else if (nonComputeWrites) record(segment.commands, nonCompute);
        if (vkEndCommandBuffer(segment.commands) != VK_SUCCESS) [self failWithoutMemoryFor:@"commands"];
    }
    if (_upkeep.lacksMemory()) [self failWithoutMemoryFor:@"arguments"];
    _hazards.forEach([&](AdrenoMemory *memory, bool) { if (memory->_givenUp) [self failWithoutMemoryFor:@"a resource that was purgeable"]; });
    // From here until it is done, and no longer, or their owners would find no surface free for the next frame.
    _hazards.forEach([](AdrenoMemory *memory, bool) { if (memory->_surface) IOSurfaceIncrementUseCount(memory->_surface); });
}"""
    replace_once(cb_mm, old_close, new_close, "U2 CommandBuffer.mm")

    # Queue.mm: pass trailingBarrier only when the next CB is batched into the same submit.
    queue_mm = driver / "Queue.mm"
    replace_once(
        queue_mm,
        "        [commandBuffer close];\n",
        "        bool moreInBatch = false;\n"
        "        if (i + 1 < count) {\n"
        "            AdrenoCommandBuffer *next = (AdrenoCommandBuffer *)commandBuffers[i + 1];\n"
        "            moreInBatch = next->_segments.empty() || next->_segments.front().waits.empty();\n"
        "        }\n"
        "        [commandBuffer closeWithTrailingBarrier:moreInBatch];\n",
        "U2 Queue.mm",
    )


def apply_u3() -> None:
    compiler = STAGE / "userland/metal/compiler"

    # translator.h: add SmallPtrSet + readOnlyBuffers + deviceWrites.
    tr_h = compiler / "translator.h"
    replace_once(
        tr_h,
        "#include <llvm/IR/DataLayout.h>\n",
        "#include <llvm/ADT/SmallPtrSet.h>\n"
        "#include <llvm/IR/DataLayout.h>\n",
        "U3 translator.h include",
    )
    replace_once(
        tr_h,
        "    bool privateResources = false;                     // whether pointers to resources may lead to the function's own memory\n",
        "    bool privateResources = false;                     // whether pointers to resources may lead to the function's own memory\n"
        "    llvm::SmallPtrSet<const llvm::Argument *, 16> readOnlyBuffers;\n"
        "    bool deviceWrites = false;\n",
        "U3 translator.h members",
    )

    # stage_io.cpp: detect any device-space writes and record read-only buffer entry args.
    stage_io = compiler / "stage_io.cpp"
    replace_once(
        stage_io,
        "// Every index has to be known before the first argument is read, because each one's place depends on the others.\n"
        "void Translator::assignArguments() {\n"
        "    privateResources = keepsPrivateResources(module);\n",
        "static bool hasDeviceWrites(const llvm::Module &module) {\n"
        "    for (auto &function : module)\n"
        "        for (auto &i : llvm::instructions(function)) {\n"
        "            if (auto *s = dyn_cast<llvm::StoreInst>(&i); s && s->getPointerAddressSpace() == Device) return true;\n"
        "            if (auto *r = dyn_cast<llvm::AtomicRMWInst>(&i); r && r->getPointerAddressSpace() == Device) return true;\n"
        "            if (auto *c = dyn_cast<llvm::AtomicCmpXchgInst>(&i); c && c->getPointerAddressSpace() == Device) return true;\n"
        "            if (auto *m = dyn_cast<llvm::MemIntrinsic>(&i); m && m->getDestAddressSpace() == Device) return true;\n"
        "        }\n"
        "    return false;\n"
        "}\n\n"
        "// Every index has to be known before the first argument is read, because each one's place depends on the others.\n"
        "void Translator::assignArguments() {\n"
        "    privateResources = keepsPrivateResources(module);\n"
        "    deviceWrites = hasDeviceWrites(module);\n",
        "U3 stage_io.cpp hasDeviceWrites",
    )
    replace_once(
        stage_io,
        "            else {\n"
        "                a.buffers |= 1u << n;\n"
        "                if (written) a.writtenBuffers |= 1u << n;\n"
        "            }\n",
        "            else {\n"
        "                a.buffers |= 1u << n;\n"
        "                if (written) a.writtenBuffers |= 1u << n;\n"
        "                else readOnlyBuffers.insert(input.argument);\n"
        "            }\n",
        "U3 stage_io.cpp readOnlyBuffers",
    )

    # memory.cpp: mark provably non-aliasing read-only Device loads as NON_WRITEABLE | CAN_REORDER.
    mem_cpp = compiler / "memory.cpp"
    old_access = """unsigned Translator::access(const llvm::Value *p, uint64_t bytes) {
    if (p->getType()->getPointerAddressSpace() != Constant) return 0;
    llvm::APInt offset(64, 0);
    auto *base = p->stripAndAccumulateConstantOffsets(layout, offset, true);
    auto *a = dyn_cast<llvm::Argument>(base);
    const bool readable = a && !offset.isNegative() && offset.getZExtValue() + bytes <= a->getDereferenceableBytes();
    return ACCESS_NON_WRITEABLE | ACCESS_CAN_REORDER | (readable ? ACCESS_CAN_SPECULATE : 0);
}"""
    new_access = """unsigned Translator::access(const llvm::Value *p, uint64_t bytes) {
    const unsigned space = p->getType()->getPointerAddressSpace();
    if (space == Device) {
        auto *base = p->stripPointerCasts();
        while (auto *gep = dyn_cast<llvm::GEPOperator>(base)) base = gep->getPointerOperand()->stripPointerCasts();
        auto *a = dyn_cast<llvm::Argument>(base);
        if (!a) return 0;
        const bool entryArg = a->getParent() == entry.function;
        const bool readOnly = a->onlyReadsMemory() || (entryArg && readOnlyBuffers.contains(a));
        if (!readOnly) return 0;
        const bool noAlias = a->hasNoAliasAttr() || !deviceWrites;
        return noAlias ? (ACCESS_NON_WRITEABLE | ACCESS_CAN_REORDER) : 0;
    }
    if (space != Constant) return 0;
    llvm::APInt offset(64, 0);
    auto *base = p->stripAndAccumulateConstantOffsets(layout, offset, true);
    auto *a = dyn_cast<llvm::Argument>(base);
    const bool readable = a && !offset.isNegative() && offset.getZExtValue() + bytes <= a->getDereferenceableBytes();
    return ACCESS_NON_WRITEABLE | ACCESS_CAN_REORDER | (readable ? ACCESS_CAN_SPECULATE : 0);
}"""
    replace_once(mem_cpp, old_access, new_access, "U3 memory.cpp access")


def run_hazards_test() -> None:
    tmp_dir = ROOT / "out/tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    out_bin = tmp_dir / "test_hazards"
    env = dict(os.environ, TMPDIR=str(tmp_dir))
    subprocess.run(
        [
            "clang++",
            "-std=c++20",
            "-I",
            str(STAGE / "userland/metal/driver"),
            str(UPSTREAM / "tests/metal/hazards.cpp"),
            "-o",
            str(out_bin),
        ],
        check=True,
        env=env,
    )
    subprocess.run([str(out_bin)], check=True, env=env)
    print("PASS: tests/metal/hazards.cpp")


def prepare_mesa() -> None:
    store = BUILD / "metal-backend/store"
    tree = BUILD / "metal-backend/mesa"
    if not store.is_dir():
        raise FileNotFoundError(f"Missing Mesa bare store: {store}")
    backend = runpy.run_path(str(STAGE / "tools/build-support/metal_backend.py"))
    backend["prepare"](store, tree)
    print(f"Prepared Mesa tree at {tree}")


def native_run(cmd: list[str], jobs: int) -> None:
    (BUILD / "graphics-tmp").mkdir(parents=True, exist_ok=True)
    (BUILD / "graphics").mkdir(parents=True, exist_ok=True)
    CCACHE.mkdir(parents=True, exist_ok=True)
    tc_bin = APPLE_TOOLCHAIN / "bin"
    tc_lib = APPLE_TOOLCHAIN / "lib"
    if not (tc_bin / "aarch64-apple-darwin-ld").is_file() and not shutil.which("aarch64-apple-darwin-ld"):
        raise FileNotFoundError(
            f"Missing native Apple cross-linker at {tc_bin / 'aarch64-apple-darwin-ld'}; "
            "run `python3 tools/build-apple-toolchain.py` once (zero Docker)."
        )
    env = dict(os.environ)
    env["HOME"] = str(BUILD)
    env["TMPDIR"] = str(BUILD / "graphics-tmp")
    env["CCACHE_DIR"] = str(CCACHE)
    env["MACOS_SDK"] = str(SDK.resolve())
    env["TOOLCHAIN"] = TOOLCHAIN_ID
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONHASHSEED"] = "1"
    env["ZERO_AR_DATE"] = "1"
    env["JOBS"] = str(jobs)
    env["PATH"] = f"{tc_bin}:{env.get('PATH', '')}"
    if tc_lib.is_dir():
        prev = env.get("LD_LIBRARY_PATH", "")
        env["LD_LIBRARY_PATH"] = f"{tc_lib}:{prev}" if prev else str(tc_lib)
    print("RUN:", " ".join(cmd), flush=True)
    subprocess.run(cmd, cwd=BUILD, env=env, check=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=24)
    parser.add_argument("--stage-only", action="store_true", help="Only stage, patch, and run host hazards test")
    parser.add_argument("--skip-stage", action="store_true", help="Reuse existing staged source tree")
    parser.add_argument("--step", choices=("all", "backend", "compiler", "driver"), default="all")
    args = parser.parse_args()

    if not args.skip_stage:
        stage_sources()
        apply_u1()
        apply_u2()
        apply_u3()
        run_hazards_test()
        print(f"Staged and patched U1/U2/U3 in {STAGE}")

    if args.stage_only:
        return

    if args.step in ("all", "backend"):
        prepare_mesa()
        native_run(["python3", str(STAGE / "tools/build-support/metal_backend.py")], args.jobs)
    if args.step in ("all", "compiler"):
        native_run(["python3", str(STAGE / "tools/build-support/metal_compiler.py")], args.jobs)
    if args.step in ("all", "driver"):
        native_run(
            [
                "python3", str(STAGE / "tools/build-support/metal_driver.py"),
                "--vulkan", str(BUILD / "metal-backend/mesa/include"),
                "--output", str(BUILD / "graphics"),
                "--backend", str(BUILD / "metal-backend/driver/libadreno.a"),
                "--compiler", str(BUILD / "metal-compiler/libMetalCompiler.dylib"),
            ],
            args.jobs,
        )
    bundle = BUILD / "graphics/TurnipMetal.bundle"
    print(f"DONE: {bundle}")


if __name__ == "__main__":
    main()
