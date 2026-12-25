# zhiyu XNU Kernel CI (`kernel.macho`)

This repository builds **only** the open-source XNU kernel (`kernel.macho`, `xnu-12377.121.6`, `arm64e`, `DEVELOPMENT_ARM64_BCM2837`) for Lenovo Xiaoxin Pad Pro GT 13 (`TB378FC` / `zhiyu` / `SM8750P`) targeting macOS 27.3 (`26C62` / `mac17j`).

The kernel source comes directly from [`PickaxeHit/xnu-zhiyu`](https://github.com/PickaxeHit/xnu-zhiyu) (branch `zhiyu-12377.121.6`), matching the repo+branch model of `linux-zhiyu`. The legacy 162-patch series and `PATCHES_REPO_URL` secret are no longer used; only the two platform driver patches (`patches/platform/armcpu-spi-counts.patch` and `patches/platform/armdt-options.patch`) are vendored here.

## Runner Matrix

| Runner | Mode | Notes |
| --- | --- | --- |
| `ubuntu-latest` (default & `v*` tags), `ubuntu-24.04-arm` | 3-job Linux cross-compile | `check-sdk-cache` checks `IOS_SDK_URL` or private Actions cache key `zhiyu-ios-sdk-v1-zstd` (relative path `.ios-sdk-cache` with `zstd`). On miss, `extract-ios-sdk` (`macos-15-intel`, no full `brew install`) packs `iPhoneOS.sdk` into private `actions/cache@v4` (never public artifacts). `build-linux` restores the cached SDK (or fetches `IOS_SDK_URL`), builds the open-source Apple cross-toolchain, and compiles/verifies `kernel.macho`. |
| `macos-15`, `macos-14`, `macos-15-intel` | Native macOS fallback | Optional manual `workflow_dispatch` fallback using `HOMEBREW_NO_AUTO_UPDATE=1` and `--force-bottle`. |

## Required & Optional Secrets / Inputs

Configure these under **Settings → Secrets and variables → Actions**:

| Name | Required | Purpose |
| --- | --- | --- |
| `KDK_URL` | Yes (unless `kdk_url` input is passed) | Direct download URL for the Apple Kernel Debug Kit `.dmg` providing the 4 private header groups. |
| `KDK_SHA256` | Recommended | Expected lowercase hex SHA-256 of the KDK `.dmg`. Verified before extraction. |
| `KDK_AUTH_HEADER` | Optional | HTTP auth header formatted as `Header-Name: value` when fetching `KDK_URL`. |
| `IOS_SDK_URL` | Optional | Archive URL (`.tar.gz`, `.tar.xz`, `.tar.zst`, or `.zip`) containing `iPhoneOS.sdk` (17+). When unset on Linux runners, `extract-ios-sdk` populates the private `actions/cache@v4` entry once and subsequent runs skip macOS completely. |
| `IOS_SDK_SHA256` | Optional | Expected SHA-256 of the `IOS_SDK_URL` archive. |
| `IOS_SDK_AUTH_HEADER` | Optional | HTTP auth header formatted as `Header-Name: value` when fetching `IOS_SDK_URL`. |

`PATCHES_REPO_URL` and `PATCHES_REF` are obsolete and may be deleted from repository secrets.

Manual trigger (`workflow_dispatch`) inputs:

- `runner`: Runner label (`ubuntu-latest` default, `ubuntu-24.04-arm`, `macos-15`, `macos-14`, `macos-15-intel`).
- `version`: Version label written into `KERNEL_BUILD_OBJROOT` (`zhiyu-macos-<version>/xnu-12377.121.6`) and `kernel-manifest.json` (default: `26C62`).
- `xnu_ref`: Branch, tag, or commit SHA in `PickaxeHit/xnu-zhiyu` (default: `zhiyu-12377.121.6`).
- `clean_cache`: When `true`, bypasses cached `ccache`, git checkouts, and the Linux Apple cross-toolchain.
- `kdk_url` / `ios_sdk_url`: Optional per-run overrides for the corresponding secrets.

Tagging a commit with `v*` runs the 3-job Linux cross-compile pipeline (default `ubuntu-latest`) and publishes a GitHub Release with only the 4 allowlisted assets.

## Build Flow & Safeguards

1. Fetches `PickaxeHit/xnu-zhiyu` at `xnu_ref` and asserts `EXTERNAL_HEADERS/TrustCache/API.h` does not exist and no 0-byte leftover files appear under `EXTERNAL_HEADERS/` (preventing BSD `patch` shadowing KDK headers).
2. Uses `patch -E` for the two vendored platform driver patches (`armcpu-spi-counts.patch`, `armdt-options.patch`).
3. Extracts **only** the 4 required KDK header modules (`CoreEntitlements`, `TrustCache`, `CodeSignature`, `TrustedExecutionMonitor`) into temporary storage and deletes them `if: always()`.
4. Builds `libkext_pgo_stub.a`, `libArmDTPlatform.a`, and `libArmCpu.a`, and links `kernel.macho` with all 17 `mac17j_segments` (`0xfffffff007004000 + offset`) and `-Wl,-rename_section,__TEXT,__cstring,__TEXT_EXEC,__cstring`.
5. Verifies `Mach-O 64-bit arm64e` `MH_EXECUTE`, all 17 `mac17j_segments` virtual addresses (plus `otool -l` on macOS), and kernel version identity (`zhiyu-macos` present; `onepluspad-2pro-macos`/`yzddmr6` absent).
6. Uploads **only** `kernel.macho`, `kernel.macho.sha256`, `kernel-manifest.json`, and `build.log`.

## Linking Locally with `tools/build-zhiyu.py`

```bash
# Option A: CLI flag (highest precedence)
python3 tools/build-zhiyu.py --kernel /path/to/kernel.macho

# Option B: environment variable
ZHIYU_KERNEL_MACHO=/path/to/kernel.macho python3 tools/build-zhiyu.py
```

## Local Script Checks

```bash
python3 -m py_compile tools/build-kernel-ci.py
python3 tools/build-kernel-ci.py --self-test
python3 tools/build-kernel-ci.py --dry-run --mode macos
python3 tools/build-kernel-ci.py --dry-run --mode linux
python3 -c "import yaml, pathlib; yaml.safe_load(pathlib.Path('.github/workflows/build-kernel.yml').read_text()); print('YAML OK')"
```
