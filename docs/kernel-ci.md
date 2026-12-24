# zhiyu XNU Kernel CI (`kernel.macho`)

This repository builds **only** the open-source XNU kernel (`kernel.macho`, `xnu-12377.121.6`, `arm64e`, `DEVELOPMENT_ARM64_BCM2837`) for Lenovo Xiaoxin Pad Pro GT 13 (`TB378FC` / `zhiyu` / `SM8750P`) targeting macOS 27.3 (`26C62` / `mac17j`).

The workflow runs natively on the free GitHub-hosted **`macos-15`** runner (**no Docker**, no large/xlarge runners, no deprecated `macos-14`).

## Required & Optional Secrets / Inputs

Configure these under **Settings → Secrets and variables → Actions**:

| Name | Required | Purpose |
| --- | --- | --- |
| `KDK_URL` | Yes (unless `kdk_url` input is passed) | Direct download URL for the Apple Kernel Debug Kit `.dmg` providing the 4 private header groups. |
| `KDK_SHA256` | Recommended | Expected lowercase hex SHA-256 of the KDK `.dmg`. Verified before extraction. |
| `KDK_AUTH_HEADER` | Optional | HTTP auth header formatted as `Header-Name: value` (e.g. `Cookie: ...` or `Authorization: Bearer ...`) when fetching `KDK_URL`. |
| `PATCHES_REPO_URL` | Required while `refs/` is gitignored | Git URL containing `kernel/patches/xnu-12377.121.6/series` and `pins/kernel-build.lock.toml`. |
| `PATCHES_REF` | Optional | Branch, tag, or commit SHA for `PATCHES_REPO_URL` (defaults to `HEAD`). |

Manual trigger (`workflow_dispatch`) inputs:

- `version`: Version label written into `KERNEL_BUILD_OBJROOT` (`zhiyu-macos-<version>/xnu-12377.121.6`) and `kernel-manifest.json` (default: `26C62`).
- `clean_cache`: When `true`, bypasses cached `ccache` and upstream git checkouts.
- `kdk_url`: Optional per-run override for `secrets.KDK_URL`.

Tagging a commit with `v*` automatically publishes a GitHub Release with only the 4 allowlisted assets.

## Native `macos-15` Build Flow & Compliance

1. Checks the runner's preinstalled Xcode and `iPhoneOS.sdk` (requires iPhoneOS `17+`; fails immediately with a clear error if missing/incompatible).
2. Installs only missing lightweight Homebrew tools (`unifdef`, `ccache`, `cmake`, `ninja`).
3. Downloads the KDK `.dmg` to runner temporary storage, mounts it read-only via `hdiutil`, extracts **only** the 4 required header groups (`CoreEntitlements`, `TrustCache`, `CodeSignature`, `TrustedExecutionMonitor`), and removes the `.dmg` and extracted headers afterward.
4. Clones `Droid-VM/macOS-DroidVM` at `854aac22da246ae8ddacf253e19ad9b04c37d2dd` and `apple-oss-distributions/xnu` at `ac9718fb1af618d5ce8678d0dc6e8a58f252216f`, applies XNU patches in `series` order, builds `libkext_pgo_stub.a`, `libArmDTPlatform.a` (`armdt-options.patch`), and `libArmCpu.a` (`armcpu-spi-counts.patch`), and links `kernel.macho` with all 17 `mac17j_segments` (`0xfffffff007004000 + offset`) and `-Wl,-rename_section,__TEXT,__cstring,__TEXT_EXEC,__cstring`.
5. Runs strict self-checks before uploading:
   - Valid `Mach-O 64-bit arm64e` `MH_EXECUTE` header.
   - All 17 `mac17j_segments` virtual addresses match `kernel-build.lock.toml` exactly (verified via pure-Python Mach-O parser and cross-checked with `otool -l` on macOS).
   - Kernel version string contains `zhiyu-macos` and does **not** contain `onepluspad-2pro-macos` or `yzddmr6`.
6. Uploads **only** these 4 assets to the Artifact / Release:
   - `kernel.macho`
   - `kernel.macho.sha256`
   - `kernel-manifest.json`
   - `build.log`

No KDK headers, Apple SDK files, proprietary Apple binaries, or Lenovo closed-source firmware are committed, cached, or redistributed.

## SDAM Offset Note

`boards/zhiyu/board.toml` currently has **no `[sleep]` section / `sdam_poll_offset` key**; it only sets `sm8750-rtc-sdam-offset=0x60` in `m3_kernel_args`. The CI workflow and `tools/build-kernel-ci.py` explicitly pass `SM8750_SLEEP_SDAM_OFFSET=0x60` (within the valid `0x40..0x78` SDAM2 window). If you later add `[sleep] sdam_poll_offset` to `boards/zhiyu/board.toml` (for example, `0x68` as on `erhai` to separate RTC from s2idle forensics), remove `--sdam-offset 0x60` from the workflow so it reads the board file directly.

## Linking Locally with `tools/build-zhiyu.py`

After downloading `kernel.macho` (and verifying `shasum -a 256 -c kernel.macho.sha256`):

```bash
# Option A: CLI flag (highest precedence)
python3 tools/build-zhiyu.py --kernel /path/to/kernel.macho

# Option B: environment variable
ZHIYU_KERNEL_MACHO=/path/to/kernel.macho python3 tools/build-zhiyu.py
```

If neither is set, `tools/build-zhiyu.py` keeps its existing default (`.sources/erhai-prebuilt/extracted/builder/out/k27/kernel.macho`).

## Local Script Checks

```bash
python3 -m py_compile tools/build-kernel-ci.py tools/build-zhiyu.py
python3 tools/build-kernel-ci.py --self-test
python3 tools/build-kernel-ci.py --dry-run
python3 -c "import yaml, pathlib; yaml.safe_load(pathlib.Path('.github/workflows/build-kernel.yml').read_text()); print('YAML OK')"
```
