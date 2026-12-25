# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Project version and attribution for zhiyu-macos (Lenovo TB378FC / SM8750P)."""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NAME = "zhiyu-macos"
URL = "https://github.com/PickaxeHit/" + NAME


def version() -> str:
    vf = ROOT / "VERSION"
    return vf.read_text().strip() if vf.is_file() else "0.2.0"


def bundle(info: dict, descriptor: dict) -> dict:
    authors = descriptor.get("copyright", "")
    if not isinstance(authors, str):
        raise ValueError("Bundle copyright must be a string")
    ver = version()
    info["CFBundleVersion"] = info["CFBundleShortVersionString"] = ver
    prefix = f"{authors}; " if authors else ""
    info["NSHumanReadableCopyright"] = prefix + f"Copyright © 2026 PickaxeHit · {URL}"
    return info


def kext_entries(entries: list[dict], descriptors: dict[str, dict]) -> None:
    ver = version()
    for entry in entries:
        identifier = entry.get("CFBundleIdentifier")
        if identifier in descriptors:
            bundle(entry, descriptors[identifier])
            if "OSBundleCompatibleVersion" in entry:
                entry["OSBundleCompatibleVersion"] = ver
        for dependency in entry.get("OSBundleLibraries", {}):
            if dependency in descriptors:
                entry["OSBundleLibraries"][dependency] = ver
