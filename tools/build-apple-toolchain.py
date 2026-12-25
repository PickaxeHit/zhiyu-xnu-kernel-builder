#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Build/install the open-source Apple cross-toolchain natively on Linux (NO Docker required).

Installs into out/apple-toolchain/ (or --prefix / APPLE_TOOLCHAIN env):
  - apple-libtapi       (commit 2a5705470a92691520fa2ff589482ea6c4039740)
  - apple-libdispatch   (commit 75d416fbffb9ef05e94559d193917ffb007c6f0d)
  - cctools-port (ld64) (commit 7c795a0577400813459beed403ac1399197cd9a5) -> aarch64-apple-darwin-ld
  - rcodesign 0.29.0    (SHA-256 verified musl binary)
  - openstep_parser     (2.0.3 wheel)

All components are open-source and retain their original licenses under <prefix>/share/doc/.
"""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PREFIX = ROOT / "out/apple-toolchain"

LIBTAPI_REPO = "https://github.com/tpoechtrager/apple-libtapi.git"
LIBTAPI_COMMIT = "2a5705470a92691520fa2ff589482ea6c4039740"
LIBDISPATCH_REPO = "https://github.com/tpoechtrager/apple-libdispatch.git"
LIBDISPATCH_COMMIT = "75d416fbffb9ef05e94559d193917ffb007c6f0d"
CCTOOLS_REPO = "https://github.com/tpoechtrager/cctools-port.git"
CCTOOLS_COMMIT = "7c795a0577400813459beed403ac1399197cd9a5"
RCODESIGN_URL = "https://github.com/indygreg/apple-platform-rs/releases/download/apple-codesign%2F0.29.0/apple-codesign-0.29.0-x86_64-unknown-linux-musl.tar.gz"
RCODESIGN_SHA256 = "dbe85cedd8ee4217b64e9a0e4c2aef92ab8bcaaa41f20bde99781ff02e600002"
OPENSTEP_URL = "https://files.pythonhosted.org/packages/b5/29/c8212e5b3f7e0f164b425e19f0b58780751d744773805dc35c5b16487a30/openstep_parser-2.0.3-py3-none-any.whl"
OPENSTEP_SHA256 = "f219954501e92ced2d3589781201786a930e9a8738128f193b4a425bbee517be"


def sha256_file(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def fetch_git(dest: Path, url: str, commit: str) -> None:
    if (dest / ".git").is_dir():
        cur = subprocess.check_output(["git", "-C", str(dest), "rev-parse", "HEAD"], text=True).strip()
        if cur == commit:
            return
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(dest)], check=True)
    subprocess.run(["git", "-C", str(dest), "remote", "add", "origin", url], check=True)
    subprocess.run(["git", "-C", str(dest), "fetch", "-q", "--depth", "1", "origin", commit], check=True)
    subprocess.run(["git", "-C", str(dest), "checkout", "-q", "FETCH_HEAD"], check=True)


def download_verified(url: str, dest: Path, expected_sha: str) -> None:
    if dest.is_file() and sha256_file(dest) == expected_sha:
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    urllib.request.urlretrieve(url, dest)
    actual = sha256_file(dest)
    if actual != expected_sha:
        dest.unlink(missing_ok=True)
        raise RuntimeError(f"{dest}: sha256 {actual} != expected {expected_sha}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prefix", type=Path, default=Path(os.environ.get("APPLE_TOOLCHAIN", DEFAULT_PREFIX)))
    parser.add_argument("--work", type=Path, default=ROOT / "out/apple-toolchain-src")
    parser.add_argument("--jobs", type=int, default=os.cpu_count() or 4)
    parser.add_argument("--rcodesign-only", action="store_true")
    args = parser.parse_args()

    prefix = args.prefix.resolve()
    work = args.work.resolve()
    bin_dir = prefix / "bin"
    doc_dir = prefix / "share/doc"
    py_deps = prefix / "python-deps"
    for d in (bin_dir, doc_dir, py_deps, work):
        d.mkdir(parents=True, exist_ok=True)
    tmp_dir = ROOT / "out/tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("TMPDIR", str(tmp_dir))

    # 1. rcodesign & openstep_parser (fast, pre-verified musl binary + pure-Python wheel)
    rc_tgz = work / "rcodesign.tar.gz"
    download_verified(RCODESIGN_URL, rc_tgz, RCODESIGN_SHA256)
    with tarfile.open(rc_tgz) as tf:
        for member in tf.getmembers():
            if member.name.endswith("/rcodesign"):
                dst = bin_dir / "rcodesign"
                with tf.extractfile(member) as src:
                    dst.write_bytes(src.read())
                dst.chmod(0o755)
            elif member.name.endswith("/COPYING"):
                out = doc_dir / "apple-codesign/COPYING"
                out.parent.mkdir(parents=True, exist_ok=True)
                with tf.extractfile(member) as src:
                    out.write_bytes(src.read())
    os_whl = work / "openstep_parser.whl"
    download_verified(OPENSTEP_URL, os_whl, OPENSTEP_SHA256)
    with zipfile.ZipFile(os_whl) as zf:
        zf.extractall(py_deps)
    print(f"[toolchain] Installed rcodesign + openstep_parser -> {prefix}")
    if args.rcodesign_only:
        return

    cc = shutil.which("clang-21") or shutil.which("clang")
    cxx = shutil.which("clang++-21") or shutil.which("clang++")
    llvm_cfg = shutil.which("llvm-config-21") or shutil.which("llvm-config")
    if not (cc and cxx and llvm_cfg):
        raise RuntimeError("Missing clang/clang++/llvm-config (install llvm-21 & clang-21)")

    # 2. apple-libtapi
    tapi_src = work / "apple-libtapi"
    tapi_bld = work / "build-tapi"
    if not (prefix / "lib/libtapi.so").is_file() and not list((prefix / "lib").glob("libtapi*")):
        fetch_git(tapi_src, LIBTAPI_REPO, LIBTAPI_COMMIT)
        subprocess.run([
            "cmake", "-G", "Ninja", "-S", str(tapi_src / "src/llvm"), "-B", str(tapi_bld),
            "-DCMAKE_BUILD_TYPE=Release",
            f"-DCMAKE_C_COMPILER={cc}", f"-DCMAKE_CXX_COMPILER={cxx}",
            "-DLLVM_INCLUDE_TESTS=OFF", "-DLLVM_INCLUDE_BENCHMARKS=OFF", "-DLLVM_INCLUDE_EXAMPLES=OFF",
            "-DLLVM_TARGETS_TO_BUILD=AArch64", '-DLLVM_ENABLE_PROJECTS=tapi;clang',
            f"-DCMAKE_INSTALL_PREFIX={prefix}",
            "-DTAPI_REPOSITORY_STRING=1600.0.11.8", "-DTAPI_FULL_VERSION=1600.0.11.8",
        ], check=True)
        subprocess.run(["ninja", "-C", str(tapi_bld), f"-j{args.jobs}", "clangBasic", "vt_gen"], check=True)
        subprocess.run(["ninja", "-C", str(tapi_bld), f"-j{args.jobs}", "libtapi"], check=True)
        subprocess.run(["ninja", "-C", str(tapi_bld), f"-j{args.jobs}", "install-libtapi", "install-tapi-headers"], check=True)
        (doc_dir / "apple-libtapi").mkdir(parents=True, exist_ok=True)
        shutil.copy2(tapi_src / "src/llvm/LICENSE.TXT", doc_dir / "apple-libtapi/LICENSE.TXT")
        shutil.rmtree(tapi_bld, ignore_errors=True)
        print("[toolchain] Built apple-libtapi")

    # 3. apple-libdispatch
    disp_src = work / "apple-libdispatch"
    disp_bld = work / "build-dispatch"
    if not list((prefix / "lib").glob("libdispatch*")):
        fetch_git(disp_src, LIBDISPATCH_REPO, LIBDISPATCH_COMMIT)
        subprocess.run([
            "cmake", "-G", "Ninja", "-S", str(disp_src), "-B", str(disp_bld),
            "-DCMAKE_BUILD_TYPE=Release",
            f"-DCMAKE_C_COMPILER={cc}", f"-DCMAKE_CXX_COMPILER={cxx}",
            f"-DCMAKE_INSTALL_PREFIX={prefix}", "-DENABLE_TESTING=OFF",
        ], check=True)
        subprocess.run(["ninja", "-C", str(disp_bld), f"-j{args.jobs}", "install"], check=True)
        (doc_dir / "apple-libdispatch").mkdir(parents=True, exist_ok=True)
        shutil.copy2(disp_src / "LICENSE", doc_dir / "apple-libdispatch/LICENSE")
        shutil.rmtree(disp_bld, ignore_errors=True)
        print("[toolchain] Built apple-libdispatch")

    # 4. cctools-port (aarch64-apple-darwin-ld)
    cc_src = work / "cctools-port"
    cc_bld = work / "build-cctools"
    ld_bin = bin_dir / "aarch64-apple-darwin-ld"
    if not ld_bin.is_file():
        fetch_git(cc_src, CCTOOLS_REPO, CCTOOLS_COMMIT)
        shutil.rmtree(cc_bld, ignore_errors=True)
        cc_bld.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ, CC=cc, CXX=cxx)
        subprocess.run([
            str(cc_src / "cctools/configure"),
            f"--prefix={prefix}",
            "--target=aarch64-apple-darwin",
            f"--with-libtapi={prefix}",
            f"--with-libdispatch={prefix}",
            f"--with-libblocksruntime={prefix}",
            f"--with-llvm-config={llvm_cfg}",
        ], cwd=cc_bld, env=env, check=True)
        subprocess.run(["make", f"-j{args.jobs}"], cwd=cc_bld, env=env, check=True)
        subprocess.run(["make", "install"], cwd=cc_bld, env=env, check=True)
        (doc_dir / "cctools-port").mkdir(parents=True, exist_ok=True)
        shutil.copy2(cc_src / "cctools/APPLE_LICENSE", doc_dir / "cctools-port/APPLE_LICENSE")
        shutil.rmtree(cc_bld, ignore_errors=True)
        print(f"[toolchain] Built {ld_bin}")

    print(f"READY: export APPLE_TOOLCHAIN={prefix} PATH={bin_dir}:$PATH LD_LIBRARY_PATH={prefix / 'lib'}:$LD_LIBRARY_PATH")


if __name__ == "__main__":
    main()
