# zhiyu-xnu-kernel-builder

Standalone GitHub Actions builder for the open-source XNU kernel (`kernel.macho`) targeting Lenovo Xiaoxin Pad Pro GT 13 (TB378FC / `zhiyu` / SM8750P) native macOS 27.3 (`26C62` / `mac17j`).

- Fetches the pre-patched kernel directly from [`PickaxeHit/xnu-zhiyu`](https://github.com/PickaxeHit/xnu-zhiyu) (`zhiyu-12377.121.6`) — no 162-patch queue and no `PATCHES_REPO_URL` secret.
- Vendors only the two tiny platform driver patches in `patches/platform/` (`armcpu-spi-counts.patch`, `armdt-options.patch`).
- Supports the default 3-job Linux cross-compile pipeline (`ubuntu-latest` default, `ubuntu-24.04-arm` optional): extracts `iPhoneOS.sdk` once on `macos-15-intel` into private `actions/cache@v4` (never uploaded as a public artifact), then builds on Linux with zero macOS time on subsequent runs. Manual native macOS fallback (`macos-15`, `macos-14`, `macos-15-intel`) is retained with bottle-only Homebrew flags.
- Produces only open-source kernel artifacts (`kernel.macho`, `kernel.macho.sha256`, `kernel-manifest.json`, `build.log`).
- No Apple proprietary binaries, KDK/SDK files, or Lenovo firmware are stored or redistributed.

See [docs/kernel-ci.md](docs/kernel-ci.md) for Secrets (`KDK_URL`, `KDK_SHA256`, `KDK_AUTH_HEADER`, and optional `IOS_SDK_URL` to skip macOS SDK extraction) and local linking with `tools/build-zhiyu.py --kernel <path>`.
