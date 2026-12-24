# zhiyu-xnu-kernel-builder

Standalone GitHub Actions builder for the open-source XNU kernel (`kernel.macho`) targeting Lenovo Xiaoxin Pad Pro GT 13 (TB378FC / `zhiyu` / SM8750P) native macOS 27.3 (`26C62` / `mac17j`).

- Native compilation on free GitHub-hosted `macos-15` runners (no Docker).
- Produces only open-source kernel artifacts (`kernel.macho`, `kernel.macho.sha256`, `kernel-manifest.json`, `build.log`).
- No Apple proprietary binaries, KDK/SDK files, or Lenovo firmware are stored or redistributed.

See [docs/kernel-ci.md](docs/kernel-ci.md) for required/optional Secrets (`KDK_URL`, `KDK_SHA256`, `KDK_AUTH_HEADER`, `PATCHES_REPO_URL`, `PATCHES_REF`) and local linking with `tools/build-zhiyu.py --kernel <path>`.
