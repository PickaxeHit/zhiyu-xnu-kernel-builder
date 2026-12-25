#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Build the Lenovo Xiaoxin Pad Pro GT 13 (TB378FC / zhiyu) native macOS 27.3 kernel collection & boot image.

Clear distinction between board-specific Zhiyu* drivers and shared SM8750 SoC drivers:
  Board-specific (Lenovo TB378FC / zhiyu hardware):
    - ZhiyuBacklight  (org.zhiyu.driver.Backlight) : dual AW99706 (GPIO 8/9 + 0/1)
    - ZhiyuTouch      (org.zhiyu.driver.Touch)     : Novatek NT36526E SPI (GPIO 48..51, IRQ 162, GpuAddon FW)
    - ZhiyuButtons    (org.zhiyu.driver.Buttons)   : swapped VolDown/VolUp on PMIC PON/GPIO6
    - ZhiyuDpu        (org.zhiyu.driver.Dpu)       : DPU 12.0 zero-copy flip + 120Hz VSYNC + PCC for CSOT NT36526
    - ZhiyuDisplay    (org.zhiyu.driver.Display)   : 3504x2190 CSOT NT36526 IOMFB ("Lenovo Xiaoxin Pad Pro GT 13")
    - ZhiyuAdsp       (org.zhiyu.driver.Adsp)      : ADSP/SoCCP PAS loader (adspslpi 0x3a80000 from UFS modem_a)
    - ZhiyuAudio      (org.zhiyu.driver.Audio)     : AudioReach 4-slot TDM0 + quad AW88480 (GPIO 52/53 I2C)
    - ZhiyuAudioOutput(org.zhiyu.driver.AudioOutput): CoreAudio IOAudio2 Built-in Speakers ("Lenovo")
  Board-tailored SoC drivers (SM8750 / WCN7860 with Lenovo OEM firmware from GpuAddon / bluetooth_a):
    - Sm8750Gpu       : Adreno 830v1 + Lenovo gen80000_zap.mbn from GpuAddon
    - Sm8750Wifi      : WCN7860 Wi-Fi 7 + Lenovo firmware from GpuAddon
    - Sm8750Bluetooth : WCN7860 BT + Lenovo 'brh' firmware from UFS bluetooth_a
  Shared SM8750 SoC / infrastructure:
    - ARMPlatformStandIn, NativeUfs, NativeRamBlock, SoftwareAES, Sm8750Dwc3,
      Sm8750WifiEthernet, Sm8750AirLink, Sm8750Thermal, Sm8750Policy

Produces:
  - out/zhiyu-fw.addon
  - out/zhiyu.adt
  - out/zhiyu-kc.bin
  - out/zhiyu-v2.img   (zero-flash fastboot boot image)
"""
from __future__ import annotations

import argparse
import json
import os
import plistlib
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
THIRD_PARTY = ROOT / "third_party/sm8750"
DRIVERS = THIRD_PARTY / "drivers"
DRIVERS_V016 = THIRD_PARTY / "drivers-v016"
USERLAND_V016 = THIRD_PARTY / "userland"
SUPPORT = ROOT / "tools/build-support"
KC_DIR = SUPPORT / "kc"
OUT = ROOT / "out"
GEN_SRC = OUT / "kext-build/gen-src"
KEXT_OUT = OUT / "kext-build/kexts"

sys.path.insert(0, str(ROOT / "tools"))
import kext_builder as kb  # noqa: E402

ZHIYU_MODULES = (
    # Core SM8750 / platform infrastructure (Sm8750Gpu exports bandwidth/GCC/SCM locks used by NativeUfs/Dwc3/Dpu/Thermal/Wifi/Touch)
    "ARMPlatformStandIn",
    "Sm8750Gpu",
    "NativeUfs",
    "NativeRamBlock",
    "SoftwareAES",
    # Board-tailored SM8750 / WCN7860 SoC drivers
    "Sm8750Video",
    "Sm8750Dwc3",
    "Sm8750Thermal",
    "Sm8750Policy",
    "Sm8750Wifi",
    "Sm8750WifiEthernet",
    "Sm8750AirLink",
    "Sm8750Bluetooth",
    # Lenovo TB378FC (zhiyu) board-specific drivers
    "ZhiyuDisplay",
    "ZhiyuDpu",
    "ZhiyuBacklight",
    "ZhiyuTouch",
    "ZhiyuButtons",
    "ZhiyuAdsp",
    "ZhiyuPower",
    "Sm8750Sensors",
    "ZhiyuAudio",
    "ZhiyuAudioOutput",
)


def replace_exact(text: str, old: str, new: str, label: str) -> str:
    cnt = text.count(old)
    if cnt != 1:
        raise RuntimeError(f"{label}: expected 1 match for {old!r}, got {cnt}")
    return text.replace(old, new)


def write_text_if_changed(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.is_file() or path.read_text() != text:
        path.write_text(text)
    return path


def generate_zhiyu_dpu_board_h(board_path: Path, out_h: Path) -> Path:
    cfg = tomllib.loads(board_path.read_text())
    display = cfg["display"]
    panel = display["panel"]
    dsc = panel["dsc"]
    power = panel["power"]
    on = panel["on_commands"]
    hidpi = display["hidpi"]
    gop = tomllib.loads(board_path.with_name("gop.toml").read_text())["arm-io"]["gop-display"]
    geometry = gop["u32"]
    memory = gop["u64"]

    pw, ph = panel["active"]
    backing = []
    for pct in hidpi["scales_percent"]:
        lw = (pw * 100 + pct // 2) // pct
        lh = (ph * 100 + pct // 2) // pct
        backing.append((2 * lw, 2 * lh))
    max_render_w = (max(w for w, _ in backing) + 127) & ~127
    max_render_h = (max(h for _, h in backing) + 127) & ~127

    needed_bytes = max_render_w * max_render_h * 4 + 5 * 4096
    slot_bytes = 32 << 20
    while slot_bytes < needed_bytes:
        slot_bytes <<= 1

    product_id = int(hidpi["product_id"])
    builtin_ascii = ("A" + str(product_id)).encode("ascii")
    builtin_product_id = int.from_bytes(builtin_ascii, "little")

    lines = [
        "// SPDX-License-Identifier: BSD-2-Clause-Patent",
        "#pragma once",
        "#include <stdint.h>",
        f'#define ERHAI_DPU_PANEL_NAME {json.dumps(panel["model"])}',
        "#define SM8750_DPU_COMMAND_PANEL 0",
        "#define SM8750_DPU_EXTERNAL 0",
        "namespace sm8750dpu {",
        "constexpr unsigned kPanelLinks = 2;",
        "constexpr bool kPanelCommand = false;",
        "constexpr bool kExternal = false;",
        f'constexpr char kProductName[] = {json.dumps(cfg["adt"]["product"]["string"]["product-name"])};',
    ]
    for name, field in [("kPanelWidth", "width"), ("kPanelHeight", "height"), ("kSplashStride", "stride")]:
        lines.append(f'constexpr uint32_t {name} = {geometry["framebuffer-" + field]};')
    for name, field in [("kSplash", "base"), ("kSplashBytes", "size")]:
        lines.append(f'constexpr uint64_t {name} = {memory["framebuffer-" + field]:#x}ULL;')
    for name in ("Red", "Green", "Blue", "White"):
        x, y = panel["chromaticity"][name.lower()]
        lines.append(f"constexpr uint32_t kPanel{name}X = {round(x * 65536)}u;")
        lines.append(f"constexpr uint32_t kPanel{name}Y = {round(y * 65536)}u;")
    lines += [
        f"constexpr uint32_t kRenderMaxWidth = {max_render_w}u;",
        f"constexpr uint32_t kRenderMaxHeight = {max_render_h}u;",
        f"constexpr uint32_t kSmmuSlotBytes = {slot_bytes:#x}u;",
        f"constexpr uint32_t kProductId = {product_id:#x}u;",
        f"constexpr uint64_t kBuiltinProductId = {builtin_product_id:#x}ULL;",
        f'constexpr uint32_t kDscMinor = {dsc["version"][1]}u;',
        f'constexpr uint32_t kDscBpc = {dsc["bpc"]}u;',
        f'constexpr uint32_t kDscBpp = {dsc["bpp"]}u;',
        f'constexpr uint32_t kSliceWidth = {dsc["slice"][0]}u;',
        f'constexpr uint32_t kSliceHeight = {dsc["slice"][1]}u;',
        f'constexpr uint32_t kSlicesPerLink = {dsc["slices_per_link"]}u;',
        f'constexpr bool kDscBlockPrediction = {"true" if dsc["block_prediction"] else "false"};',
        f'constexpr char kPanelVddio[] = {json.dumps(power["vddio"])};',
        f'constexpr unsigned kPanelVspGpio = {power["vsp_gpio"]}u, kPanelVsnGpio = {power["vsn_gpio"]}u, kPanelResetGpio = {power["reset_gpio"]}u;',
        f'constexpr uint32_t kPanelOnMs[3] = {{{", ".join(map(str, power["on_ms"]))}}};',
        f'constexpr uint32_t kPanelResetMs[3] = {{{", ".join(map(str, power["reset_ms"]))}}};',
        f'constexpr uint32_t kPanelOffMs[3] = {{{", ".join(map(str, power["off_ms"]))}}};',
        f'constexpr bool kPanelOffHs = {"true" if panel.get("off_commands_hs", False) else "false"};',
        f'constexpr uint32_t kPanelSleepOutMs = {power["sleep_out_ms"]}u;',
        f'constexpr uint32_t kPanelDisplayOnMs = {power["display_on_ms"]}u;',
        f'constexpr uint32_t kPanelDisplayOffMs = {power["display_off_ms"]}u;',
        f'constexpr uint32_t kPanelSleepInMs = {power["sleep_in_ms"]}u;',
        f"constexpr unsigned kPanelOnCount = {len(on)};",
        "constexpr uint8_t kPanelOn[] = {",
        *("  " + ", ".join(f"{b:#04x}" for b in [len(c), *c]) + "," for c in on),
        "};",
        "struct Mode { unsigned hz, hfp, hsync, hbp, vfp, vsync, vbp; };",
        "constexpr Mode kModes[] = {",
    ]
    for mode in panel["modes"]:
        row = (mode["hz"], *mode["h"], *mode["v"])
        lines.append("  {" + ", ".join(map(str, row)) + "},")
    lines += ["};", "} // namespace sm8750dpu", ""]
    return write_text_if_changed(out_h, "\n".join(lines))


XNU_SRC = Path(os.environ.get("XNU_SRC", ROOT / ".sources/xnu"))


def stage_xnu_priv_headers() -> Path:
    """Stage only missing private headers from the open-source XNU tree (never shadowing SDK headers)."""
    inc = GEN_SRC / "xnu-priv-inc"
    mapping = {
        "libkern/crypto/sha2.h": "libkern/libkern/crypto/sha2.h",
        "libkern/crypto/aes.h": "libkern/libkern/crypto/aes.h",
        "libkern/crypto/crypto_internal.h": "libkern/libkern/crypto/crypto_internal.h",
        "libkern/crypto/register_crypto.h": "libkern/libkern/crypto/register_crypto.h",
        "corecrypto": "EXTERNAL_HEADERS/corecrypto",
        "sys/msgbuf.h": "bsd/sys/msgbuf.h",
        "IOKit/pwr_mgt/IOPMPrivate.h": "iokit/IOKit/pwr_mgt/IOPMPrivate.h",
    }
    for dst_rel, src_rel in mapping.items():
        dst = inc / dst_rel
        src = (XNU_SRC / src_rel).resolve()
        if not src.exists():
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.is_symlink() and dst.resolve() == src:
            continue
        if dst.exists() or dst.is_symlink():
            dst.unlink()
        dst.symlink_to(src)
    return inc


def build_arm_platform_standin() -> Path:
    """Compile ALL ARMPlatformStandIn objects from source (using v0.16.0 KeyStoreStandIn.cpp
    for non-root coreautha kCapFileVault + ACM credType 1/10 injection, and 26C62-compatible
    ARMPlatformStandIn.cpp keeping AppleAudioClockLibs)."""
    target = KEXT_OUT / "ARMPlatformStandIn"
    target.mkdir(parents=True, exist_ok=True)
    plat_inc = stage_xnu_priv_headers()
    ks_raw = (DRIVERS_V016 / "common/platform/KeyStoreStandIn.cpp").read_text()
    ks_shim = (
        "#include <sys/vnode.h>\n"
        "#include <sys/proc.h>\n"
        "extern \"C\" {\n"
        "errno_t VNOP_READDIR(vnode_t, struct uio *, int, int *, int *, vfs_context_t);\n"
        "int vfs_context_copy_audit_token(vfs_context_t ctx, audit_token_t *token);\n"
        "struct proc *current_proc(void);\n"
        "}\n"
    )
    ks_src = write_text_if_changed(GEN_SRC / "platform/KeyStoreStandIn.cpp", ks_shim + ks_raw)
    plat = DRIVERS / "common/platform"
    spec = json.loads((plat / "ARMPlatformStandIn.json").read_text())
    spec["libraries"]["com.apple.kec.corecrypto"] = "1.0"
    return kb.compile_driver(
        "ARMPlatformStandIn",
        [
            plat / "ARMPlatformStandIn.cpp",
            plat / "UsbCableKeys.cpp",
            plat / "UsbHostStandIn.cpp",
            DRIVERS / "common/smmu/Sm8750SmmuLock.cpp",
            plat / "SepManagerStandIn.cpp",
            ks_src,
            plat / "DiagnosticDataReadOnly.cpp",
        ],
        includes=[plat_inc],
        defines=["U:TARGET_OS_OSX", "TARGET_OS_OSX=1"],
        descriptor=spec,
        out_root=KEXT_OUT,
    )


def build_native_ram_block() -> Path:
    return kb.compile_driver(
        "NativeRamBlock",
        [DRIVERS / "common/ramblock/NativeRamBlock.cpp"],
        includes=[DRIVERS / "common/ramblock", DRIVERS / "common/block-io", DRIVERS_V016 / "common/include", stage_xnu_priv_headers()],
        defines=["U:TARGET_OS_OSX", "TARGET_OS_OSX=1"],
        descriptor=DRIVERS / "common/ramblock/NativeRamBlock.json",
        out_root=KEXT_OUT,
    )


def build_software_aes() -> Path:
    crypto = DRIVERS / "common/crypto"
    return kb.compile_driver(
        "SoftwareAES",
        [crypto / "NativeAES.cpp"],
        includes=[crypto, stage_xnu_priv_headers()],
        defines=["NATIVE_AES_DARWIN26=1"],
        descriptor=crypto / "SoftwareAES.json",
        out_root=KEXT_OUT,
    )


def stage_xnu_bsd_headers() -> Path:
    """Create tiny shadow headers wrapping SDK headers + xnu_bsd_compat.h (zero XNU internal tree needed)."""
    inc = GEN_SRC / "xnu-bsd-inc"
    # Stage only a minimal sys/msgbuf.h wrapper using our verified ABI header.
    msgbuf_h = inc / "sys/msgbuf.h"
    msgbuf_h.parent.mkdir(parents=True, exist_ok=True)
    write_text_if_changed(msgbuf_h, '#pragma once\n#include <xnu_bsd_compat.h>\n')
    return inc


def build_sm8750_dwc3(board: dict) -> Path:
    usb = DRIVERS_V016 / "soc/usb"
    gen = GEN_SRC / "usb"
    gen.mkdir(parents=True, exist_ok=True)
    tuning = board["usb"]["repeater"]["tuning"]
    write_text_if_changed(
        gen / "ErhaiUsbRepeater.inc",
        "".join(f"{{0x{reg:02x}, 0x{val:02x}}},\n" for reg, val in tuning),
    )
    spec = json.loads((usb / "Sm8750Dwc3.json").read_text())
    spec.setdefault("libraries", {})["org.erhai.driver.ARMPlatformStandIn"] = "1.0.0"
    spec["libraries"]["org.erhai.driver.Sm8750Gpu"] = "1.0.0"
    usb_net_src = write_text_if_changed(
        gen / "Sm8750UsbNet.cpp",
        '#include <xnu_bsd_compat.h>\n' + (usb / "Sm8750Dwc3/Sm8750UsbNet.cpp").read_text(),
    )
    return kb.compile_driver(
        "Sm8750Dwc3",
        [usb / "Sm8750Dwc3/Sm8750Dwc3.cpp", usb_net_src],
        includes=[
            gen,
            usb / "Sm8750Dwc3",
            GEN_SRC / "wifi",
            DRIVERS / "soc/bluetooth",
            DRIVERS / "soc/power/Sm8750Power",
            DRIVERS_V016 / "common/include",
            DRIVERS_V016 / "common/rpmh",
            DRIVERS_V016 / "common/irq",
            DRIVERS_V016 / "common/smmu",
            stage_xnu_bsd_headers(),
        ],
        defines=["U:TARGET_OS_OSX", "TARGET_OS_OSX=1"],
        descriptor=spec,
        out_root=KEXT_OUT,
    )


def build_sm8750_policy() -> Path:
    pol = DRIVERS / "common/policy"
    return kb.compile_driver(
        "Sm8750Policy",
        [pol / "Sm8750Policy/Sm8750Policy.cpp"],
        includes=[pol / "Sm8750Policy", DRIVERS_V016 / "common/include", stage_xnu_priv_headers()],
        defines=["U:TARGET_OS_OSX", "TARGET_OS_OSX=1"],
        descriptor=pol / "Sm8750Policy.json",
        out_root=KEXT_OUT,
    )


def build_sm8750_wifi_net_and_airlink(wifi_inc: Path, base_kc: Path, kernel_path: Path) -> tuple[Path, Path]:
    wifi_root = DRIVERS / "soc/wifi"
    wifi = wifi_root / "Sm8750Wifi"
    eth_src = write_text_if_changed(
        GEN_SRC / "wifi/Sm8750WifiEthernet.cpp",
        '#include <xnu_bsd_compat.h>\n' + (wifi / "Sm8750WifiEthernet.cpp").read_text(),
    )
    eth_spec = kb.compile_driver(
        "Sm8750WifiEthernet",
        [eth_src],
        includes=[wifi_inc, wifi, wifi_root / "include", DRIVERS_V016 / "common/include", stage_xnu_bsd_headers()],
        defines=["U:TARGET_OS_OSX", "TARGET_OS_OSX=1"],
        descriptor=wifi_root / "Sm8750WifiEthernet.json",
        out_root=KEXT_OUT,
    )

    awdl_abi = wifi_root / "tooling/awdl-abi.py"
    airlink = wifi_root / "Sm8750AirLink"
    airlink_gen = GEN_SRC / "airlink-abi"
    airlink_gen.mkdir(parents=True, exist_ok=True)
    subprocess.run([sys.executable, str(awdl_abi), "check-kc", str(base_kc)], check=True)
    subprocess.run([sys.executable, str(awdl_abi), "header", "--out", str(airlink_gen)], check=True)
    al_srcs = [
        write_text_if_changed(
            GEN_SRC / f"airlink-src/{n}",
            '#include <xnu_bsd_compat.h>\n' + (airlink / n).read_text(),
        )
        for n in (
            "Sm8750AirLinkController.cpp",
            "Sm8750AirLinkInterface.cpp",
            "Sm8750AirLinkInfra.cpp",
            "Sm8750SkywalkQueues.cpp",
        )
    ]
    al_spec = kb.compile_driver(
        "Sm8750AirLink",
        al_srcs,
        includes=[airlink_gen, airlink, wifi_root / "include", DRIVERS_V016 / "common/include", stage_xnu_bsd_headers()],
        defines=["U:TARGET_OS_OSX", "TARGET_OS_OSX=1"],
        descriptor=wifi_root / "Sm8750AirLink.json",
        out_root=KEXT_OUT,
    )
    objcopy = shutil.which("llvm-objcopy") or "/usr/lib/llvm-21/bin/llvm-objcopy"
    dispatch = "__ZN15OSMetaClassBase25_RESERVEDOSMetaClassBase3Ev=__ZN15OSMetaClassBase8DispatchE5IORPC"
    al_objs = KEXT_OUT / "Sm8750AirLink"
    for name in (
        "Sm8750AirLinkController.o",
        "Sm8750AirLinkInterface.o",
        "Sm8750AirLinkInfra.o",
        "Sm8750SkywalkQueues.o",
    ):
        obj = al_objs / name
        remapped = obj.with_suffix(".remapped.o")
        subprocess.run([objcopy, f"--redefine-sym={dispatch}", str(obj), str(remapped)], check=True)
        remapped.replace(obj)
    for cls in ("Sm8750AirLinkController", "Sm8750AirLinkInterface", "Sm8750AirLinkInfra"):
        subprocess.run([sys.executable, str(awdl_abi), "check-object", "--class", cls, str(al_objs / f"{cls}.o")], check=True)
    subprocess.run(
        [
            sys.executable, str(awdl_abi), "check-imports",
            "--descriptor", str(wifi_root / "Sm8750AirLink.json"),
            "--kernel", str(kernel_path),
            str(base_kc),
            *(str(al_objs / n) for n in (
                "Sm8750AirLinkController.o",
                "Sm8750AirLinkInterface.o",
                "Sm8750AirLinkInfra.o",
                "Sm8750SkywalkQueues.o",
            )),
        ],
        check=True,
    )
    return eth_spec, al_spec


def build_zhiyu_buttons(board: dict) -> Path:
    inp = board["input"]
    inc = GEN_SRC / "buttons"
    write_text_if_changed(
        inc / "ErhaiInputBoard.h",
        "// SPDX-License-Identifier: BSD-2-Clause-Patent\n"
        "#pragma once\n"
        f"#define ERHAI_INPUT_PON_PPID {inp['pon_ppid']:#x}u\n"
        f"#define ERHAI_INPUT_PON_POWER_BIT {inp['pon_power_bit']:#x}u\n"
        f"#define ERHAI_INPUT_PON_VOL_UP_BIT {inp['pon_vol_up_bit']:#x}u\n"
        f"#define ERHAI_INPUT_PON_VOL_DOWN_BIT {inp['pon_vol_down_bit']:#x}u\n"
        f"#define ERHAI_INPUT_GPIO_PPID {inp['gpio_ppid']:#x}u\n"
        f"#define ERHAI_INPUT_GPIO_VOL_DOWN_BIT {inp['gpio_vol_down_bit']:#x}u\n"
        f"#define ERHAI_INPUT_GPIO_VOL_UP_BIT {inp['gpio_vol_up_bit']:#x}u\n",
    )
    tree = DRIVERS / "board/zhiyu/input"
    src = (tree / "ZhiyuButtons/ZhiyuButtons.cpp").read_text()
    src = (
        src.replace("ErhaiButtonsHID", "ZhiyuButtonsHID")
        .replace("ErhaiButtons", "ZhiyuButtons")
        .replace('"erhai-buttons"', '"zhiyu-buttons"')
    )
    gen_cpp = write_text_if_changed(inc / "ZhiyuButtons.cpp", src)

    spec = json.loads((tree / "ZhiyuButtons.json").read_text())
    spec["name"] = "ZhiyuButtons"
    spec["bundle"] = "org.zhiyu.driver.Buttons"
    spec["personalities"]["ZhiyuButtons"] = spec["personalities"].pop("ErhaiButtons")
    spec["personalities"]["ZhiyuButtons"]["CFBundleIdentifier"] = "org.zhiyu.driver.Buttons"
    spec["personalities"]["ZhiyuButtons"]["IOClass"] = "ZhiyuButtons"
    spec["personalities"]["ZhiyuButtons"]["IOMatchCategory"] = "ZhiyuButtons"
    spec["vtable"]["class"] = "ZhiyuButtonsHID"
    return kb.compile_driver(
        "ZhiyuButtons",
        [gen_cpp],
        includes=[inc, tree / "ZhiyuButtons"],
        defines=["U:TARGET_OS_OSX", "TARGET_OS_OSX=1", "ERHAI_INPUT_BOARD=1"],
        descriptor=spec,
        out_root=KEXT_OUT,
    )


def build_zhiyu_bluetooth(wifi_inc: Path) -> Path:
    bt = DRIVERS / "soc/bluetooth"
    gen = GEN_SRC / "bluetooth"
    qca = (bt / "QcaCodec.h").read_text()
    qca = replace_exact(qca, 'detail::put(out, cap, at, "gngbtfw")', 'detail::put(out, cap, at, "brhbtfw")', "QcaCodec.h rampatch")
    qca = replace_exact(qca, 'detail::put(out, cap, at, "gngbtnv")', 'detail::put(out, cap, at, "brhbtnv")', "QcaCodec.h nvm")
    write_text_if_changed(gen / "QcaCodec.h", qca)
    write_text_if_changed(gen / "BtBringup.h", (bt / "BtBringup.h").read_text())
    gen_bt_cpp = write_text_if_changed(gen / "Sm8750Bluetooth.cpp", (bt / "Sm8750Bluetooth.cpp").read_text())
    qbt_src = write_text_if_changed(
        GEN_SRC / "bluetooth/QbtTty.c",
        '#include <xnu_bsd_compat.h>\n' + (bt / "QbtTty.c").read_text(),
    )
    return kb.compile_driver(
        "Sm8750Bluetooth",
        [gen_bt_cpp, bt / "BtFirmware.c", qbt_src, DRIVERS / "common/fat/FatVolume.c"],
        includes=[gen, wifi_inc, bt, DRIVERS / "soc/power/Sm8750Power", stage_xnu_bsd_headers()],
        defines=["U:TARGET_OS_OSX", "TARGET_OS_OSX=1"],
        descriptor=bt / "Sm8750Bluetooth.json",
        out_root=KEXT_OUT,
    )


def build_zhiyu_display_and_dpu(board_path: Path, board: dict, base_kc: Path) -> tuple[Path, Path]:
    kb.ensure_iomfb_abi(base_kc)
    display = DRIVERS_V016 / "soc/display"
    dpu_src_dir = display / "Sm8750Dpu"
    gen = GEN_SRC / "display"
    gen.mkdir(parents=True, exist_ok=True)

    # 1. Shared board-specific DPU header for Lenovo CSOT NT36526 (3504x2190, 0xfc800000, DSC 1.2)
    generate_zhiyu_dpu_board_h(board_path, gen / "ErhaiDpuBoard.h")

    # 1b. Copy all Sm8750Dpu headers into gen/ so patched headers shadow upstream cleanly
    for hdr in sorted(dpu_src_dir.glob("*.h")):
        if hdr.name in ("ErhaiDpuBoard.h", "Sm8750DpuFlipClient.h"):
            continue
        text = hdr.read_text()
        if hdr.name == "DpuColdLink.h":
            text = replace_exact(
                text,
                "constexpr unsigned kLinks = 2, kLanes = 4, kRgbBpp = 24;",
                "constexpr unsigned kLinks = 2, kLanes = 4, kRgbBpp = kDscBpc * 3;",
                "DpuColdLink.h 10bpc RGB bpp",
            )
        elif hdr.name == "DpuCold.h":
            text = replace_exact(
                text,
                "  bool dcs(const uint8_t *bytes, unsigned n)\n"
                "  {\n"
                "    panel::Packet p;\n"
                '    if (!panel::dcsWrite(bytes, n, &p)) return fail("a command that is not a DCS write");\n'
                "    const panel::Sent sent = panel::sendPacket(io, p, bytes[0], panel::Options(), true);",
                "  bool dcs(const uint8_t *bytes, unsigned n, bool lowPower = true)\n"
                "  {\n"
                "    panel::Packet p;\n"
                '    if (!panel::dcsWrite(bytes, n, &p)) return fail("a command that is not a DCS write");\n'
                "    panel::Options o;\n"
                "    o.lowPower = lowPower;\n"
                "    const panel::Sent sent = panel::sendPacket(io, p, bytes[0], o, true);",
                "DpuCold.h dcs lowPower parameter",
            )
            text = replace_exact(
                text,
                "  bool dcs1(uint8_t command) { return dcs(&command, 1); }",
                "  bool dcs1(uint8_t command, bool lowPower = true) { return dcs(&command, 1, lowPower); }",
                "DpuCold.h dcs1 lowPower parameter",
            )
            text = replace_exact(
                text,
                '    if (!dcs1(panel::kDcsDisplayOff)) return fail("display-off was not sent");\n'
                "    ms(kPanelDisplayOffMs);\n"
                '    at("sleep-in");\n'
                '    if (!dcs1(panel::kDcsSleepIn)) return fail("sleep-in was not sent");',
                '    if (!dcs1(panel::kDcsDisplayOff, !kPanelOffHs)) return fail("display-off was not sent");\n'
                "    ms(kPanelDisplayOffMs);\n"
                '    at("sleep-in");\n'
                '    if (!dcs1(panel::kDcsSleepIn, !kPanelOffHs)) return fail("sleep-in was not sent");',
                "DpuCold.h panelOff HS mode support",
            )
        elif hdr.name == "DpuSlices.h":
            text = replace_exact(
                text,
                "    if (pa == intfReg(i, kIntfConfig) || pa == intfReg(i, kIntfProgFetch)) return true;",
                "    if (pa == intfReg(i, kIntfConfig) || pa == intfReg(i, kIntfProgFetch) ||\n"
                "        pa == intfReg(i, kIntfHsyncCtl) || pa == intfReg(i, kIntfVsyncPeriod) ||\n"
                "        pa == intfReg(i, kIntfVsyncWidth) || pa == intfReg(i, kIntfDispVStart) ||\n"
                "        pa == intfReg(i, kIntfDispVEnd) || pa == intfReg(i, kIntfDispHctl) ||\n"
                "        pa == intfReg(i, kIntfDataHctl)) return true;",
                "DpuSlices.h allow INTF DFPS timing regs",
            )
            text = replace_exact(
                text,
                "    const uint32_t at[] = {kDsiCtrl, kDsiCmdDmaCtrl, kDsiDmaLength, kDsiTrigDma, kDsiIntrCtrl, kDsiTpgCtrl, kDsiTpgFifo, kDsiDmaCtrl1,\n"
                "                           kDsiShadow[2]};",
                "    const uint32_t at[] = {kDsiCtrl, kDsiCmdDmaCtrl, kDsiDmaLength, kDsiTrigDma, kDsiIntrCtrl, kDsiTpgCtrl, kDsiTpgFifo, kDsiDmaCtrl1,\n"
                "                           kDsiActiveH, kDsiActiveV, kDsiTotal, kDsiActiveHsync, kDsiVsyncVpos,\n"
                "                           kDsiShadow[0], kDsiShadow[1], kDsiShadow[2]};",
                "DpuSlices.h allow DSI DFPS timing & shadow regs",
            )
        write_text_if_changed(gen / hdr.name, text)

    # 2. Override client service class headers so Display, Dpu, Backlight, and Touch use Zhiyu* names
    flip_client = (dpu_src_dir / "Sm8750DpuFlipClient.h").read_text()
    flip_client = replace_exact(
        flip_client,
        '#define kSm8750DpuServiceClass "Sm8750Dpu"',
        '#define kSm8750DpuServiceClass "ZhiyuDpu"',
        "Sm8750DpuFlipClient.h service class",
    )
    write_text_if_changed(gen / "Sm8750DpuFlipClient.h", flip_client)

    touch_client = (DRIVERS / "common/include/ZhiyuTouchClient.h").read_text()
    touch_client = replace_exact(
        touch_client,
        'constexpr const char *kServiceClass = "ErhaiTouch";',
        'constexpr const char *kServiceClass = "ZhiyuTouchHID";',
        "ZhiyuTouchClient.h service class",
    )
    write_text_if_changed(gen / "ZhiyuTouchClient.h", touch_client)

    bl_client = (DRIVERS / "common/include/ZhiyuBacklightClient.h").read_text()
    bl_client = replace_exact(
        bl_client,
        'constexpr const char *kServiceClass = "ErhaiBacklight";',
        'constexpr const char *kServiceClass = "ZhiyuBacklight";',
        "ZhiyuBacklightClient.h service class",
    )
    bl_client = (
        bl_client.replace('"ErhaiBacklightNits"', '"ZhiyuBacklightNits"')
        .replace('"ErhaiBacklightDisplay"', '"ZhiyuBacklightDisplay"')
        .replace('"ErhaiBacklightStep"', '"ZhiyuBacklightStep"')
    )
    write_text_if_changed(gen / "ZhiyuBacklightClient.h", bl_client)

    # 3. GopShot.h for 3504x2190 (from in-repo drivers/display/DisplayShot.h)
    w, h = board["display"]["panel"]["active"]
    gop_shot = (ROOT / "drivers/display/DisplayShot.h").read_text()
    gop_shot = replace_exact(gop_shot, "#define GOP_SHOT_WIDTH 3392u", f"#define GOP_SHOT_WIDTH {w}u", "GopShot.h width")
    gop_shot = replace_exact(gop_shot, "#define GOP_SHOT_HEIGHT 2400u", f"#define GOP_SHOT_HEIGHT {h}u", "GopShot.h height")
    write_text_if_changed(gen / "GopShot.h", gop_shot)

    # 4. Build ZhiyuDisplay (v0.16.0 NativeGopDisplay with GpuFrame.h + SurfacePixels.h UBWC 5.0 + Lenovo 60/90/120/144 Hz)
    gop_cpp = (display / "NativeGopDisplay/NativeGopDisplay.cpp").read_text()
    gop_cpp = replace_exact(
        gop_cpp,
        '#include "../Sm8750Dpu/Sm8750DpuFlipClient.h"',
        '#include "Sm8750DpuFlipClient.h"',
        "NativeGopDisplay.cpp include gen flip client",
    )
    gop_cpp = replace_exact(
        gop_cpp,
        '#include "../Sm8750Dpu/DpuHw.h"',
        '#include "DpuHw.h"',
        "NativeGopDisplay.cpp include DpuHw",
    )
    gop_cpp = replace_exact(
        gop_cpp,
        'OSDictionary *match = IOService::serviceMatching("Sm8750Dpu");',
        'OSDictionary *match = IOService::serviceMatching("ZhiyuDpu");',
        "NativeGopDisplay.cpp match ZhiyuDpu",
    )
    gop_cpp = gop_cpp.replace(
        'IOService::nameMatching(SM8750_BACKLIGHT_SERVICE)',
        'IOService::serviceMatching("ZhiyuBacklight")',
    )
    gop_cpp = replace_exact(
        gop_cpp,
        '    unsigned backlight = 0;\n'
        '    PE_parse_boot_argn("erhai-backlight", &backlight, sizeof(backlight));\n'
        '    fBacklightCallout = backlight >= 2;\n',
        '    unsigned backlight = 0, zhiyuBl = 0;\n'
        '    PE_parse_boot_argn("erhai-backlight", &backlight, sizeof(backlight));\n'
        '    PE_parse_boot_argn("zhiyu-backlight", &zhiyuBl, sizeof(zhiyuBl));\n'
        '    fBacklightCallout = (backlight >= 2) || (zhiyuBl != 0);\n',
        "NativeGopDisplay.cpp enable fBacklightCallout for zhiyu-backlight",
    )
    gop_cpp = replace_exact(
        gop_cpp,
        'IOReturn NativeGopDisplay::get_timing_attributes_gated(IOMFB::RefreshTimingAttributes *attributes, bool fixed) const\n'
        '{\n'
        '    uint64_t *words = reinterpret_cast<uint64_t *>(attributes);\n'
        '    if (!words || !goprefresh::fixedAttributes(fRefreshHz, [](uint64_t ns) {uint64_t abs = 0; nanoseconds_to_absolutetime(ns, &abs); return abs;},\n'
        '                                               words))\n'
        '        return 0;\n'
        '    if (++fTimingAttributeCalls <= 3)\n'
        '        GOPLOG("get_timing_attributes_gated(fixed %d): %u Hz, min = max %#llx\\n", fixed, fRefreshHz,\n'
        '               static_cast<unsigned long long>(words[goprefresh::kMinFixed]));\n'
        '    return 1;\n'
        '}',
        'IOReturn NativeGopDisplay::get_timing_attributes_gated(IOMFB::RefreshTimingAttributes *attributes, bool fixed) const\n'
        '{\n'
        '    uint64_t *words = reinterpret_cast<uint64_t *>(attributes);\n'
        '    if (!words)\n'
        '        return 0;\n'
        '    auto nsToAbs = [](uint64_t ns) { uint64_t abs = 0; nanoseconds_to_absolutetime(ns, &abs); return abs; };\n'
        '    if (fixed) {\n'
        '        if (!goprefresh::fixedAttributes(fRefreshHz, nsToAbs, words))\n'
        '            return 0;\n'
        '    } else {\n'
        '        uint32_t minHz = fRefreshHz, maxHz = fRefreshHz;\n'
        '        for (const auto &m : sm8750dpu::kModes) {\n'
        '            if (m.hz < minHz) minHz = m.hz;\n'
        '            if (m.hz > maxHz) maxHz = m.hz;\n'
        '        }\n'
        '        words[goprefresh::kMinFixed] = goprefresh::periodFixed(maxHz);\n'
        '        words[goprefresh::kMinAbs] = nsToAbs(goprefresh::periodNs(maxHz));\n'
        '        words[goprefresh::kMaxFixed] = goprefresh::periodFixed(minHz);\n'
        '        words[goprefresh::kMaxAbs] = nsToAbs(goprefresh::periodNs(minHz));\n'
        '        words[goprefresh::kStepFixed] = 0;\n'
        '        words[goprefresh::kStepAbs] = 0;\n'
        '    }\n'
        '    if (++fTimingAttributeCalls <= 6)\n'
        '        GOPLOG("get_timing_attributes_gated(fixed %d): cur %u Hz, min %#llx max %#llx\\n", fixed, fRefreshHz,\n'
        '               static_cast<unsigned long long>(words[goprefresh::kMinFixed]),\n'
        '               static_cast<unsigned long long>(words[goprefresh::kMaxFixed]));\n'
        '    return 1;\n'
        '}',
        "NativeGopDisplay.cpp get_timing_attributes_gated multi-refresh range",
    )
    gop_cpp = replace_exact(
        gop_cpp,
        '    if (!isExternal() && timingID != fTimingID) {\n'
        '        const uintptr_t mode = timingID - kTimingID;\n'
        '        if (mode >= kPanelModes)\n'
        '            return kIOReturnBadArgument;\n'
        '        // Outside the work loop\'s gate: it takes a few frames, and swaps go on meanwhile.\n'
        '        IOService *dpu = dpuService(true);\n'
        '        const IOReturn result = dpu ? dpu->callPlatformFunction(kSm8750DpuModeFunction, false, reinterpret_cast<void *>(mode), nullptr,\n'
        '                                                                nullptr, nullptr)\n'
        '                                    : kIOReturnNotReady;\n'
        '        if (result != kIOReturnSuccess) {\n'
        '            GOPLOG("the panel stays at %u Hz, not %u (%#x)\\n", fRefreshHz, sm8750dpu::kModes[mode].hz, result);\n'
        '            return result;\n'
        '        }\n'
        '    }',
        '    if (!isExternal() && timingID != fTimingID) {\n'
        '        const uintptr_t mode = timingID - kTimingID;\n'
        '        if (mode >= kPanelModes)\n'
        '            return kIOReturnBadArgument;\n'
        '        const uint32_t targetHz = sm8750dpu::kModes[mode].hz;\n'
        '        IOService *dpu = dpuService(true);\n'
        '        const IOReturn result = dpu ? dpu->callPlatformFunction("ZhiyuDpuSetRefresh", false,\n'
        '                                                                reinterpret_cast<void *>(uintptr_t(targetHz)),\n'
        '                                                                nullptr, nullptr, nullptr)\n'
        '                                    : kIOReturnNotReady;\n'
        '        if (result != kIOReturnSuccess) {\n'
        '            GOPLOG("the panel stays at %u Hz, not %u (%#x)\\n", fRefreshHz, targetHz, result);\n'
        '            return result;\n'
        '        }\n'
        '    }',
        "NativeGopDisplay.cpp set_digital_out_mode call ZhiyuDpuSetRefresh",
    )
    gop_cpp = replace_exact(
        gop_cpp,
        'appendString(product, "ManufacturerID", "OPL") && appendNumber(product, "LegacyManufacturerID", 0x3e0c)',
        'appendString(product, "ManufacturerID", "LEN") && appendNumber(product, "LegacyManufacturerID", 0x30ae)',
        "NativeGopDisplay.cpp Lenovo ManufacturerID",
    )
    gen_gop_cpp = write_text_if_changed(gen / "ZhiyuDisplay.cpp", gop_cpp)

    disp_spec = json.loads((display / "gop/NativeGopDisplay.json").read_text())
    disp_spec["name"] = "ZhiyuDisplay"
    disp_spec["bundle"] = "org.zhiyu.driver.Display"
    for p in disp_spec["personalities"].values():
        p["CFBundleIdentifier"] = "org.zhiyu.driver.Display"

    disp_spec_path = kb.compile_driver(
        "ZhiyuDisplay",
        [gen_gop_cpp],
        includes=[
            gen,
            display / "NativeGopDisplay",
            display,
            DRIVERS_V016 / "soc/gpu",
            DRIVERS_V016 / "common/include",
            ROOT / "drivers/display",
        ],
        defines=["NATIVE_GOP_IOMFB_ABI=2"],
        descriptor=disp_spec,
        out_root=KEXT_OUT,
    )

    # 5. Build ZhiyuDpu (DPU 12.0 zero-copy flip + 60/90/120/144Hz DFPS + VSYNC + PCC Night Shift for CSOT NT36526)
    dpu_cpp = (dpu_src_dir / "Sm8750Dpu.cpp").read_text()
    dpu_cpp = dpu_cpp.replace("class Sm8750Dpu :", "class ZhiyuDpu :")
    dpu_cpp = dpu_cpp.replace("OSDeclareDefaultStructors(Sm8750Dpu)", "OSDeclareDefaultStructors(ZhiyuDpu)")
    dpu_cpp = dpu_cpp.replace("OSDefineMetaClassAndStructors(Sm8750Dpu, IOService)", "OSDefineMetaClassAndStructors(ZhiyuDpu, IOService)")
    dpu_cpp = dpu_cpp.replace("Sm8750Dpu::", "ZhiyuDpu::")
    dpu_cpp = dpu_cpp.replace("static_cast<Sm8750Dpu *>", "static_cast<ZhiyuDpu *>")
    gen_dpu_cpp = write_text_if_changed(gen / "ZhiyuDpu.cpp", dpu_cpp)

    gen_flip_cpp = write_text_if_changed(gen / "DpuFlip.cpp", (dpu_src_dir / "DpuFlip.cpp").read_text())

    slices_cpp = (dpu_src_dir / "DpuSlices.cpp").read_text()
    slices_cpp = replace_exact(
        slices_cpp,
        '#include <sys/sysctl.h>\n',
        '#include <sys/errno.h>\n#include <sys/sysctl.h>\n',
        "DpuSlices.cpp include sys/errno.h",
    )
    slices_cpp = replace_exact(
        slices_cpp,
        '#include "DpuCold.h"\n',
        '#include "DpuCold.h"\n#include "ZhiyuDpuRefresh.h"\nSYSCTL_DECL(_machdep);\n',
        "DpuSlices.cpp include ZhiyuDpuRefresh.h & SYSCTL_DECL",
    )
    slices_cpp = replace_exact(
        slices_cpp,
        '  bool panelBusy = false, panelDone = false;\n'
        '  IOReturn panelResult = kIOReturnNotReady;\n'
        '#if SM8750_DPU_COMMAND_PANEL',
        '  bool panelBusy = false, panelDone = false;\n'
        '  IOReturn panelResult = kIOReturnNotReady;\n'
        '  uint32_t refreshWant = 0;\n'
        '  bool refreshBusy = false, refreshDone = false;\n'
        '  IOReturn refreshResult = kIOReturnNotReady;\n'
        '#if SM8750_DPU_COMMAND_PANEL',
        "DpuSlices.cpp Shared refresh fields",
    )
    slices_cpp = replace_exact(
        slices_cpp,
        'LivePath gPath;\n',
        'LivePath gPath;\n'
        'zhiyurefresh::BootTiming gBootTiming;\n'
        'uint32_t gRefreshHz = kModes[0].hz;\n'
        'struct sysctl_oid gRefreshOid;\n'
        'bool gRefreshSysctlRegistered;\n'
        '\n'
        'IOReturn zhiyuRequestRefresh(uint32_t hz)\n'
        '{\n'
        '  if (!zhiyurefresh::findMode(hz)) return kIOReturnBadArgument;\n'
        '  if (!__atomic_load_n(&gLock, __ATOMIC_ACQUIRE) || !gService) return kIOReturnNotReady;\n'
        '  IOLockLock(gLock);\n'
        '  if (gS.refreshBusy) {\n'
        '    IOLockUnlock(gLock);\n'
        '    return kIOReturnBusy;\n'
        '  }\n'
        '  gS.refreshBusy = true;\n'
        '  gS.refreshDone = false;\n'
        '  gS.refreshWant = hz;\n'
        '  gS.refreshResult = kIOReturnTimeout;\n'
        '  gS.wake = true;\n'
        '  IOLockWakeup(gLock, &gS, false);\n'
        '  uint64_t deadline = 0;\n'
        '  clock_interval_to_deadline(2000, kMillisecondScale, &deadline);\n'
        '  while (!gS.refreshDone && IOLockSleepDeadline(gLock, &gS.refreshDone, deadline, THREAD_UNINT) != THREAD_TIMED_OUT) {}\n'
        '  const IOReturn ret = gS.refreshDone ? gS.refreshResult : kIOReturnTimeout;\n'
        '  gS.refreshBusy = false;\n'
        '  IOLockUnlock(gLock);\n'
        '  return ret;\n'
        '}\n'
        '\n'
        'int zhiyuRefreshSysctl(struct sysctl_oid *oidp, void *, int, struct sysctl_req *req)\n'
        '{\n'
        '  int value = static_cast<int>(__atomic_load_n(&gRefreshHz, __ATOMIC_ACQUIRE));\n'
        '  const int err = sysctl_handle_int(oidp, &value, 0, req);\n'
        '  if (err || !req->newptr) return err;\n'
        '  const IOReturn r = zhiyuRequestRefresh(static_cast<uint32_t>(value));\n'
        '  return r == kIOReturnSuccess ? 0 : (r == kIOReturnBadArgument ? EINVAL : EIO);\n'
        '}\n'
        '\n'
        'void registerRefreshSysctl()\n'
        '{\n'
        '  if (gRefreshSysctlRegistered) return;\n'
        '  bzero(&gRefreshOid, sizeof gRefreshOid);\n'
        '  gRefreshOid.oid_parent = &sysctl__machdep_children;\n'
        '  gRefreshOid.oid_number = OID_AUTO;\n'
        '  gRefreshOid.oid_kind = int(CTLTYPE_INT | CTLFLAG_RW | CTLFLAG_LOCKED | CTLFLAG_OID2);\n'
        '  gRefreshOid.oid_name = "zhiyu_dpu_refresh";\n'
        '  gRefreshOid.oid_handler = zhiyuRefreshSysctl;\n'
        '  gRefreshOid.oid_fmt = "I";\n'
        '  gRefreshOid.oid_descr = "ZhiyuDpu DFPS refresh rate in Hz (60/90/120/144)";\n'
        '  gRefreshOid.oid_version = SYSCTL_OID_VERSION;\n'
        '  sysctl_register_oid(&gRefreshOid);\n'
        '  gRefreshSysctlRegistered = true;\n'
        '}\n',
        "DpuSlices.cpp refresh helpers & sysctl",
    )
    slices_cpp = replace_exact(
        slices_cpp,
        '    const int want = gS.panelWant;\n'
        '    gS.panelWant = -1;\n',
        '    const int want = gS.panelWant;\n'
        '    gS.panelWant = -1;\n'
        '    const uint32_t refreshWant = gS.refreshWant;\n'
        '    gS.refreshWant = 0;\n',
        "DpuSlices.cpp dequeue refreshWant",
    )
    slices_cpp = replace_exact(
        slices_cpp,
        '    bool panelOk = true;\n'
        '    if (want >= 0 && gA.panel) panelOk = want ? panelWake() : gAsleep || panelSleep();\n',
        '    bool panelOk = true;\n'
        '    if (want >= 0 && gA.panel) panelOk = want ? panelWake() : gAsleep || panelSleep();\n'
        '    if (refreshWant != 0) {\n'
        '      zhiyurefresh::SwitchResult res{};\n'
        '      res.hz = refreshWant;\n'
        '      if (gAsleep || gPanelUnsafe || gDisplayOff) {\n'
        '        res.why = "display is asleep";\n'
        '      } else {\n'
        '        IOLock *flipLock = flipTransactionLock();\n'
        '        if (!flipLock) {\n'
        '          res.why = "no CTL transaction lock";\n'
        '        } else {\n'
        '          IOLockLock(flipLock);\n'
        '          const LivePath curPath = readPath(gIo, gA.ahbVote == 1);\n'
        '          res = zhiyurefresh::applyRefreshLocked(gIo, curPath, gBootTiming, refreshWant);\n'
        '          if (res.ok) {\n'
        '            gPath = curPath;\n'
        '            flipInvalidateCleanEpochs();\n'
        '          }\n'
        '          IOLockUnlock(flipLock);\n'
        '          if (res.ok) zhiyurefresh::verifyRefresh(gIo, res);\n'
        '        }\n'
        '      }\n'
        '      char status[192];\n'
        '      snprintf(status, sizeof status, "target=%u ok=%u why=%s latch=%dus mHz=%llu lockstep=%u underrun=%#x",\n'
        '               res.hz, unsigned(res.ok), res.why, res.latchUs, (unsigned long long)res.milliHz,\n'
        '               unsigned(res.lockstep), res.underruns);\n'
        '      note("refresh: %s", status);\n'
        '      if (gService) {\n'
        '        gService->setProperty("zhiyu-dpu-refresh-status", status);\n'
        '        if (res.ok) {\n'
        '          __atomic_store_n(&gRefreshHz, res.hz, __ATOMIC_RELEASE);\n'
        '          gService->setProperty("zhiyu-dpu-refresh-hz", uint64_t(res.hz), 32);\n'
        '          if (res.milliHz) gService->setProperty("sm8750-dpu-refresh-mhz", res.milliHz, 64);\n'
        '          if (const Mode *m = zhiyurefresh::findMode(res.hz)) panelBandwidth(scanoutKbps(*m));\n'
        '        }\n'
        '      }\n'
        '      IOLockLock(gLock);\n'
        '      gS.refreshResult = res.ok ? kIOReturnSuccess : kIOReturnIOError;\n'
        '      gS.refreshDone = true;\n'
        '      IOLockWakeup(gLock, &gS.refreshDone, false);\n'
        '      IOLockUnlock(gLock);\n'
        '    }\n',
        "DpuSlices.cpp serve refreshWant",
    )
    slices_cpp = replace_exact(
        slices_cpp,
        '  gPath = p;\n'
        '  if (gA.panel && !kPanelCommand) {',
        '  gPath = p;\n'
        '  gBootTiming = zhiyurefresh::captureBootTiming(gIo);\n'
        '  {\n'
        '    char bt[224];\n'
        '    zhiyurefresh::formatBootTiming(gBootTiming, bt, sizeof bt);\n'
        '    note("refresh: boot timing: %s", bt);\n'
        '    if (gService) {\n'
        '      gService->setProperty("zhiyu-dpu-boot-timing", bt);\n'
        '      gService->setProperty("zhiyu-dpu-refresh-hz", uint64_t(gRefreshHz), 32);\n'
        '    }\n'
        '    registerRefreshSysctl();\n'
        '  }\n'
        '  if (gA.panel && !kPanelCommand) {',
        "DpuSlices.cpp capture boot timing & register sysctl",
    )
    slices_cpp = replace_exact(
        slices_cpp,
        'bool dpuSlicesWanted()\n'
        '{\n'
        '  return gA.wanted();\n'
        '}',
        'bool dpuSlicesWanted()\n'
        '{\n'
        '  return gA.wanted() || gA.level >= 2;\n'
        '}',
        "DpuSlices.cpp always run slices at level >= 2 for DFPS",
    )
    slices_cpp = replace_exact(
        slices_cpp,
        '  if (!name) return false;\n'
        '  if (!gLock) {',
        '  if (!name) return false;\n'
        '  if (name->isEqualTo("ZhiyuDpuSetRefresh")) {\n'
        '    *result = zhiyuRequestRefresh(uint32_t(uintptr_t(p1)));\n'
        '    return true;\n'
        '  }\n'
        '  if (!gLock) {',
        "DpuSlices.cpp ZhiyuDpuSetRefresh platform function",
    )
    slices_cpp = replace_exact(
        slices_cpp,
        '  note("cold: sm8750-dpu-cold=%u: vddio %s at %#x, mmcx.lvl at %#x (%u levels); a sleep with the internal display off powers it "\n'
        '       "down to depth %u", gColdDepth, kPanelVddio, gColdLdo, gColdMmcx.addr, gColdMmcx.count, gColdDepth);\n',
        '  note("cold: sm8750-dpu-cold=%u: vddio %s at %#x, mmcx.lvl at %#x (%u levels); a sleep with the internal display off powers it "\n'
        '       "down to depth %u", gColdDepth, kPanelVddio, gColdLdo, gColdMmcx.addr, gColdMmcx.count, gColdDepth);\n'
        '  note("cold: panel pins rst=gpio%u(%08x/%08x) vsp=gpio%u(%08x/%08x) vsn=gpio%u(%08x/%08x)",\n'
        '       kPanelResetGpio, gColdIo.rd(cold::pinCfg(kPanelResetGpio)), gColdIo.rd(cold::pinIo(kPanelResetGpio)),\n'
        '       kPanelVspGpio, gColdIo.rd(cold::pinCfg(kPanelVspGpio)), gColdIo.rd(cold::pinIo(kPanelVspGpio)),\n'
        '       kPanelVsnGpio, gColdIo.rd(cold::pinCfg(kPanelVsnGpio)), gColdIo.rd(cold::pinIo(kPanelVsnGpio)));\n',
        "DpuSlices.cpp log initial panel pin cfg/io",
    )
    gen_slices_cpp = write_text_if_changed(gen / "DpuSlices.cpp", slices_cpp)

    dpu_spec = json.loads((display / "dpu/Sm8750Dpu.json").read_text())
    dpu_spec["name"] = "ZhiyuDpu"
    dpu_spec["bundle"] = "org.zhiyu.driver.Dpu"
    dpu_spec["personalities"] = {
        "ZhiyuDpu": {
            "CFBundleIdentifier": "org.zhiyu.driver.Dpu",
            "IOClass": "ZhiyuDpu",
            "IOProviderClass": "IOPlatformExpertDevice",
            "IOProbeScore": 100,
            "IOMatchCategory": "ZhiyuDpu",
        }
    }
    dpu_spec_path = kb.compile_driver(
        "ZhiyuDpu",
        [gen_dpu_cpp, gen_flip_cpp, gen_slices_cpp],
        includes=[
            gen,
            ROOT / "drivers/display",
            display / "dpu",
            display / "Sm8750Dpu",
            DRIVERS_V016 / "common/include",
            DRIVERS_V016 / "common/rpmh",
            DRIVERS_V016 / "common/log",
            DRIVERS_V016 / "common/irq",
            DRIVERS_V016 / "common/smmu",
        ],
        defines=["SM8750_DPU_IOSURFACE_CACHE_MODE=1"],
        descriptor=dpu_spec,
        out_root=KEXT_OUT,
    )
    return disp_spec_path, dpu_spec_path


def build_sm8750_gpu() -> Path:
    gpu = DRIVERS_V016 / "soc/gpu"
    root = gpu / "Sm8750Gpu"
    core = root / "core"
    a = root / "adreno830"
    soc = a / "platform/sm8750"
    kits = root / "kits"
    board_dir = root / "board"
    gen = GEN_SRC / "gpu"

    fw_cpp = (a / "NativeAdrenoFirmware.cpp").read_text()
    fw_cpp = replace_exact(
        fw_cpp,
        '{0x1a,0xa7,0xaf,0x12,0x0c,0x4e,0xda,0x02,0xa3,0x72,0xc6,0xb1,0x93,0xf4,0xea,0xe9,\n'
        '      0x27,0x2d,0x92,0xe2,0x49,0x43,0x00,0xa1,0xb9,0xbb,0x0d,0x5a,0xd0,0xd9,0x3c,0x43}',
        '{0x55,0x55,0xa2,0x41,0x0e,0xf5,0xed,0x34,0xfa,0xa9,0x17,0x95,0xf0,0xd0,0x6c,0x51,\n'
        '      0x16,0xb8,0x4d,0xb3,0xf4,0x6a,0xca,0x41,0xc5,0x39,0x83,0xd9,0x52,0x3c,0xa2,0x4c}',
        "NativeAdrenoFirmware.cpp zap SHA-256",
    )
    gen_fw_cpp = write_text_if_changed(gen / "NativeAdrenoFirmware.cpp", fw_cpp)

    gpu_cpp = (board_dir / "Sm8750Gpu.cpp").read_text()
    gpu_cpp = replace_exact(
        gpu_cpp,
        '#include "VendorFirmware.h"\n',
        '#include "VendorFirmware.h"\nIOReturn retainAddonVendorFirmware();\n',
        "Sm8750Gpu.cpp declare retainAddonVendorFirmware",
    )
    gpu_cpp = replace_exact(
        gpu_cpp,
        'OSDictionary *matching = IOService::serviceMatching("Sm8750Dpu");',
        'OSDictionary *matching = IOService::serviceMatching("ZhiyuDpu");',
        "Sm8750Gpu.cpp match ZhiyuDpu",
    )
    gpu_cpp = replace_exact(
        gpu_cpp,
        "  registerService();\n"
        "  __atomic_store_n(&gStartDone, 1u, __ATOMIC_RELEASE);\n"
        "  return true;\n",
        "  registerService();\n"
        "  __atomic_store_n(&gStartDone, 1u, __ATOMIC_RELEASE);\n"
        "  if (retainAddonVendorFirmware() == kIOReturnSuccess) {\n"
        "    thread_t worker = nullptr;\n"
        "    if (kernel_thread_start(run, nullptr, &worker) == KERN_SUCCESS) {\n"
        "      thread_deallocate(worker);\n"
        '      sm8750_a830_note("loaded Adreno830 firmware from GpuAddon (in-kernel)");\n'
        "    } else {\n"
        "      releaseVendorFirmware();\n"
        "    }\n"
        "  }\n"
        "  return true;\n",
        "Sm8750Gpu.cpp auto-load GpuAddon in start()",
    )
    gpu_cpp = replace_exact(
        gpu_cpp,
        '  c.enabled = level >= 2 && bootArg("sm8750-gpu-suspend", 0) == 1;',
        '  c.enabled = level >= 2 && bootArg("sm8750-gpu-suspend", 1) == 1;',
        "Sm8750Gpu.cpp default sm8750-gpu-suspend=1",
    )
    gen_gpu_cpp = write_text_if_changed(gen / "Sm8750Gpu.cpp", gpu_cpp)

    board_cpp = (board_dir / "Sm8750GpuBoard.cpp").read_text()
    board_cpp = replace_exact(
        board_cpp,
        '  b->render_reserve_mib = argument("sm8750-gpu-mem-ws-reserve-mib", 0);',
        '  b->render_reserve_mib = argument("sm8750-gpu-mem-ws-reserve-mib", 1536);',
        "Sm8750GpuBoard.cpp default ws-reserve-mib=1536",
    )
    gen_board_cpp = write_text_if_changed(gen / "Sm8750GpuBoard.cpp", board_cpp)

    gov_h = (a / "A830Governor.h").read_text()
    gov_h = replace_exact(
        gov_h,
        "        BusyFull=900,",
        "        BusyFull=800,",
        "A830Governor.h lower BusyFull to 800",
    )
    gov_h = replace_exact(
        gov_h,
        "        ResumeKhz=700000,",
        "        ResumeKhz=967000,",
        "A830Governor.h raise ResumeKhz to 967000",
    )
    write_text_if_changed(gen / "A830Governor.h", gov_h)
    write_text_if_changed(gen / "A830Dcvs.h", (a / "A830Dcvs.h").read_text())

    dcvs_cpp = (a / "A830Dcvs.cpp").read_text()
    dcvs_cpp = replace_exact(
        dcvs_cpp,
        "A830Dcvs *gDcvs;\n",
        "A830Dcvs *gDcvs;\n"
        "uint32_t gVotedBw;   /* last acknowledged GMU BW word (AB + IB); keeps AB fresh at constant level/bus */\n",
        "A830Dcvs.cpp declare gVotedBw",
    )
    dcvs_cpp = replace_exact(
        dcvs_cpp,
        "    level_=config.initialLevel;bus_=config.initialBus;\n",
        "    level_=config.initialLevel;bus_=config.initialBus;gVotedBw=0;\n",
        "A830Dcvs.cpp reset gVotedBw in init",
    )
    dcvs_cpp = replace_exact(
        dcvs_cpp,
        "        if(power_->votedLevel()!=level_ || power_->votedBus()!=bus_) {\n"
        "            account(now);\n"
        "            bus_=power_->votedBus();\n"
        "            __atomic_store_n(&level_,power_->votedLevel(),__ATOMIC_RELEASE);\n"
        "            __atomic_store_n(&levelSince_,now,__ATOMIC_RELEASE);\n"
        "        }\n",
        "        if(power_->votedLevel()!=level_ || power_->votedBus()!=bus_) {\n"
        "            account(now);\n"
        "            bus_=power_->votedBus();\n"
        "            gVotedBw=0;\n"
        "            __atomic_store_n(&level_,power_->votedLevel(),__ATOMIC_RELEASE);\n"
        "            __atomic_store_n(&levelSince_,now,__ATOMIC_RELEASE);\n"
        "        }\n",
        "A830Dcvs.cpp reset gVotedBw after wake or recovery",
    )
    dcvs_cpp = replace_exact(
        dcvs_cpp,
        "        vote(now,level,busOf(level),lastBusyPermille_);",
        "        const uint32_t abBusy=haveSample_?lastBusyPermille_:1000u;\n"
        "        const uint8_t wantBus=(abBusy>=850 && level>=1 && level<=table_.count)?table_.levels[level-1].bus_max:busOf(level);\n"
        "        vote(now,level,wantBus,abBusy);",
        "A830Dcvs.cpp vote bus_max when busy >= 85% and default AB busy to 1000 before first sample",
    )
    dcvs_cpp = replace_exact(
        dcvs_cpp,
        "    if(level==level_ && bus==bus_)return;\n"
        "    /* The GMU refused this very vote: it goes again with the next window's decision, not on every tick before it. */\n"
        "    if(level==refusedLevel_ && bus==refusedBus_ && stats_.windows==refusedWindow_)return;\n"
        "    /* bw: the bus level under KGSL's no-AB mark 0xFFFF0000; the AB vote replaces the mark when the GMU takes one. */\n"
        "    uint32_t bw=bus|A830_HFI_BW_NO_AB;\n"
        "    if(config_.abVote) {\n"
        "        const uint32_t ddr=bus<table_.ddrLevels?table_.ddrKbps[bus]:0;\n"
        "        bw=abQuantize(uint32_t(uint64_t(ddr)*A830_DDR_CHANNELS*busyPermille/1000),table_.ddrKbps[table_.ddrLevels-1])|bus;\n"
        "    }\n",
        "    /* bw: the bus level under KGSL's no-AB mark 0xFFFF0000; the AB vote replaces the mark when the GMU takes one. */\n"
        "    uint32_t bw=bus|A830_HFI_BW_NO_AB;\n"
        "    if(config_.abVote) {\n"
        "        const uint32_t ddr=bus<table_.ddrLevels?table_.ddrKbps[bus]:0;\n"
        "        bw=abQuantize(uint32_t(uint64_t(ddr)*A830_DDR_CHANNELS*busyPermille/1000),table_.ddrKbps[table_.ddrLevels-1])|bus;\n"
        "    }\n"
        "    if(level==level_ && bus==bus_) {\n"
        "        if(!config_.abVote || (gVotedBw && bw==gVotedBw))return;\n"
        "        if(gVotedBw) {\n"
        "            const uint32_t oldAb=gVotedBw>>16, newAb=bw>>16;\n"
        "            const uint32_t diff=newAb>oldAb?newAb-oldAb:oldAb-newAb;\n"
        "            if(diff<0x1800u && !(newAb==0xfffeu && oldAb!=0xfffeu))return;\n"
        "        }\n"
        "    }\n"
        "    /* The GMU refused this very vote: it goes again with the next window's decision, not on every tick before it. */\n"
        "    if(level==refusedLevel_ && bus==refusedBus_ && stats_.windows==refusedWindow_)return;\n",
        "A830Dcvs.cpp allow AB re-voting at constant level/bus",
    )
    dcvs_cpp = replace_exact(
        dcvs_cpp,
        "    bus_=bus;\n",
        "    bus_=bus;\n    gVotedBw=bw;\n",
        "A830Dcvs.cpp record acknowledged gVotedBw",
    )
    gen_dcvs_cpp = write_text_if_changed(gen / "A830Dcvs.cpp", dcvs_cpp)

    # Mirror core/ headers & sources into gen/ and omit core/ from includes so every TU sees
    # the patched GpuScheduler.h without quoted-include header shadowing.
    for hdr in sorted(core.glob("*.h")):
        if hdr.name == "GpuScheduler.h":
            sched_h = hdr.read_text()
            sched_h = replace_exact(
                sched_h,
                "    enum : unsigned {RingDepth=2};",
                "    enum : unsigned {RingDepth=4};",
                "GpuScheduler.h raise RingDepth to 4",
            )
            sched_h = replace_exact(
                sched_h,
                "    static constexpr uint64_t DesktopNs=33333333;",
                "    static constexpr uint64_t DesktopNs=16666667;",
                "GpuScheduler.h tune DesktopNs for 120 Hz",
            )
            write_text_if_changed(gen / hdr.name, sched_h)
        else:
            write_text_if_changed(gen / hdr.name, hdr.read_text())

    core_sources: list[Path] = []
    for src in sorted(core.glob("*.cpp")):
        text = src.read_text()
        if src.name == "GpuUserClient.cpp":
            text = replace_exact(
                text,
                "const char *cs_identity_get(proc_t);\n}\n",
                "const char *cs_identity_get(proc_t);\n}\n"
                "// XNU KERNEL_PRIVATE static members (config/Private.exports); stripped from public macOS SDK headers.\n"
                "IOReturn copyObjectForPortNameInTask(task_t task, mach_port_name_t port_name, OSObject **object) "
                '__asm("__ZN12IOUserClient27copyObjectForPortNameInTaskEP4taskjPP8OSObject");\n'
                "IOReturn copyPortNameForObjectInTask(task_t task, OSObject *object, mach_port_name_t *port_name) "
                '__asm("__ZN12IOUserClient27copyPortNameForObjectInTaskEP4taskP8OSObjectPj");\n',
                "GpuUserClient.cpp declare KERNEL_PRIVATE IOUserClient port helpers",
            )
        core_sources.append(write_text_if_changed(gen / src.name, text))

    units = "Ring SmmuContext GmuContext GpuContext GmuMemory Pwrup FirmwareDefaults Sha256 KernelTime".split()
    sources: list[Path] = list(core_sources)
    sources += [a / ("NativeAdreno" + n + ".cpp") for n in units]
    sources += [gen_fw_cpp, a / "Adreno830Status.cpp"]
    sources += [
        gen_dcvs_cpp if n == "Dcvs" else (a / ("A830" + n + ".cpp"))
        for n in "Smmu GmuFirmware Gmu Votes Hfi Rings Cp Zap Irq Fence SelfTest PowerState Recovery Dcvs".split()
    ]
    sources += [a / "Adreno830Start.cpp"]
    sources += [soc / ("Sm8750" + n + ".c") for n in "GpuPower Rpmh SocInfo AossQmp Tsens".split()]
    sources += [soc / "Sm8750BandwidthVotes.cpp"]
    sources += [DRIVERS_V016 / "common/scm/Sm8750Scm.c"]
    sources += [kits / "AdrenoPM4/AdrenoPM4.c", *sorted((kits / "ArmSmmu4K").glob("ArmSmmu4K*.c"))]
    sources += [gen_gpu_cpp, gen_board_cpp, board_dir / "Sm8750GpuSurvey.cpp"]
    sources += [ROOT / "drivers/gpu/ZhiyuVendorFirmware.cpp"]

    target = KEXT_OUT / "Sm8750Gpu"
    if target.exists():
        shutil.rmtree(target)
    objects = kb.compile_objects(
        "Sm8750Gpu",
        [*sources, kb.GLUE],
        target,
        includes=[
            gen,
            ROOT / "drivers/gpu",
            root,
            a,
            soc,
            kits / "ArmSmmu4K",
            kits / "AdrenoPM4",
            board_dir,
            DRIVERS_V016 / "common/include",
            DRIVERS_V016 / "common/rpmh",
            DRIVERS_V016 / "common/log",
            DRIVERS_V016 / "common/irq",
            DRIVERS_V016 / "common/smmu",
            DRIVERS_V016 / "common/scm",
            DRIVERS_V016 / "soc/frametrace",
            gpu,
            DRIVERS_V016 / "board/zhiyu/gpu",
        ],
        defines=["ADRENO830_MACOS"],
    )
    coalesced_dir = target / "coalesced"
    subprocess.run(
        [sys.executable, str(SUPPORT / "coalesce-weak.py"), str(objects), str(coalesced_dir)],
        check=True,
    )
    spec = json.loads((gpu / "Sm8750Gpu.json").read_text())
    spec["objects"] = str(coalesced_dir / "objects.json")
    spec_path = KEXT_OUT / "Sm8750Gpu.json"
    spec_path.write_text(json.dumps(spec, indent=2) + "\n")
    print(f"[kext] Built Sm8750Gpu (v0.16.0 TurnipMetal): {len(sources) + 1} object(s) -> {spec_path}")
    return spec_path


def build_sm8750_wifi(wifi_inc: Path) -> Path:
    wifi_dir = DRIVERS / "soc/wifi"
    wifi = wifi_dir / "Sm8750Wifi"
    gen = GEN_SRC / "wifi"

    wifi_cpp = (wifi / "Sm8750Wifi.cpp").read_text()
    wifi_cpp = replace_exact(
        wifi_cpp,
        "IOReturn erhai_wifi_accept_firmware(OSData *&, OSDictionary *, uint64_t, bool *);\n",
        "IOReturn erhai_wifi_accept_firmware(OSData *&, OSDictionary *, uint64_t, bool *);\n"
        "IOReturn erhai_wifi_load_addon_firmware();\n",
        "Sm8750Wifi.cpp declare erhai_wifi_load_addon_firmware",
    )
    wifi_cpp = replace_exact(
        wifi_cpp,
        "  // Registered at once, whatever the level: Sm8750WifiEthernet matches this driver and publishes en0 before any firmware is here.\n"
        "  registerService();\n"
        "  return true;\n",
        "  // Registered at once, whatever the level: Sm8750WifiEthernet matches this driver and publishes en0 before any firmware is here.\n"
        "  registerService();\n"
        "  if (gArgs.level > 0) {\n"
        "    IOLockLock(firmwareLock);\n"
        "    if (erhai_wifi_load_addon_firmware() == kIOReturnSuccess) {\n"
        "      thread_t worker = nullptr;\n"
        "      retain();\n"
        "      __atomic_store_n(&hardwareWorkerStarted, true, __ATOMIC_RELEASE);\n"
        "      if (kernel_thread_start(&Sm8750Wifi::thread, this, &worker) == KERN_SUCCESS) {\n"
        "        thread_deallocate(worker);\n"
        '        IOLog("Sm8750Wifi: loaded WCN7860 firmware from GpuAddon (in-kernel); hardware worker started\\n");\n'
        "      } else {\n"
        "        __atomic_store_n(&hardwareWorkerStarted, false, __ATOMIC_RELEASE);\n"
        "        erhai_wifi_release_firmware();\n"
        "        release();\n"
        "      }\n"
        "    }\n"
        "    IOLockUnlock(firmwareLock);\n"
        "  }\n"
        "  return true;\n",
        "Sm8750Wifi.cpp auto-load GpuAddon in start()",
    )
    gen.mkdir(parents=True, exist_ok=True)
    for hdr in wifi.glob("*.h"):
        if hdr.name == "WifiHw.h":
            continue
        write_text_if_changed(gen / hdr.name, hdr.read_text())

    wifi_hw = (wifi / "WifiHw.h").read_text()
    wifi_hw = replace_exact(
        wifi_hw,
        "constexpr uint32_t kWmiCfgFlags2 = (1u << 9) | (1u << 18);\n",
        "// Lenovo WCN7860 firmware (WLAN.GNG.1.0-03969.5) leaves peer_metadata callback 0x01af1584 NULL\n"
        "// when WMI_RSRC_CFG_FLAGS2_RX_PEER_METADATA_VERSION (bits 5:4) is 0 (V0), causing WLAN_TX_DE to\n"
        "// jump to NULL on data TX. Match Linux ath12k wifi7/wmi.c (ATH12K_PEER_METADATA_V1A = 2).\n"
        "constexpr uint32_t kWmiCfgFlags2 = (2u << 4) | (1u << 9) | (1u << 18);\n",
        "WifiHw.h set WMI_RSRC_CFG_FLAGS2_RX_PEER_METADATA_VERSION = V1A",
    )
    write_text_if_changed(gen / "WifiHw.h", wifi_hw)
    gen_wifi_cpp = write_text_if_changed(gen / "Sm8750Wifi.cpp", wifi_cpp)

    return kb.compile_driver(
        "Sm8750Wifi",
        [
            gen_wifi_cpp,
            ROOT / "drivers/wifi/ZhiyuWifiFirmware.cpp",
            wifi / "WifiQrtr.c",
            wifi / "WifiProfileFile.c",
        ],
        includes=[gen, wifi_inc, wifi_dir / "include"],
        descriptor=wifi_dir / "Sm8750Wifi.json",
        out_root=KEXT_OUT,
    )


def build_zhiyu_backlight() -> Path:
    spec = {
        "copyright": "Copyright © 2026 Lenovo TB378FC macOS Port Contributors",
        "name": "ZhiyuBacklight",
        "bundle": "org.zhiyu.driver.Backlight",
        "version": "1.0.0",
        "start": "_native_kext_start",
        "stop": "_native_kext_stop",
        "libraries": {
            "com.apple.kpi.bsd": "18.0.0",
            "com.apple.kpi.iokit": "18.0.0",
            "com.apple.kpi.libkern": "18.0.0",
            "com.apple.kpi.mach": "18.0.0",
            "com.apple.kpi.private": "18.0.0",
            "com.apple.kpi.unsupported": "18.0.0",
        },
        "personalities": {
            "ZhiyuBacklight": {
                "CFBundleIdentifier": "org.zhiyu.driver.Backlight",
                "IOClass": "ZhiyuBacklight",
                "IOProviderClass": "IOPlatformExpertDevice",
                "IOProbeScore": 100,
                "IOMatchCategory": "ZhiyuBacklight",
            }
        },
    }
    return kb.compile_driver(
        "ZhiyuBacklight",
        [ROOT / "drivers/backlight/ZhiyuBacklight.cpp"],
        includes=[ROOT / "drivers/backlight"],
        defines=["U:TARGET_OS_OSX", "TARGET_OS_OSX=1"],
        descriptor=spec,
        out_root=KEXT_OUT,
    )


def build_zhiyu_touch(board_path: Path) -> Path:
    touch_dir = DRIVERS / "board/zhiyu/touch"
    gen = GEN_SRC / "touch"
    gen.mkdir(parents=True, exist_ok=True)

    # Copy all upstream touch headers except ZhiyuBoard.h and StylusHid.h into gen
    # so touch_dir is excluded from includes (no header-shadowing risk).
    for hdr in sorted(touch_dir.glob("*.h")):
        if hdr.name in ("ZhiyuBoard.h", "StylusHid.h"):
            continue
        write_text_if_changed(gen / hdr.name, hdr.read_text())

    subprocess.run(
        [sys.executable, str(touch_dir / "board-header.py"), str(board_path), str(gen / "TouchBoard.h")],
        check=True,
    )
    write_text_if_changed(
        gen / "ZhiyuBoard.h",
        "// SPDX-License-Identifier: BSD-2-Clause-Patent\n"
        "#pragma once\n"
        "#include <stdint.h>\n"
        "namespace erhai {\n"
        "constexpr uint32_t tlmm = 0xf100000, stride = 0x1000;\n"
        "constexpr unsigned miso = 48, mosi = 49, clk = 50, cs = 51, irq = 162;\n"
        "constexpr unsigned panelReset = 98, spiMaxHz = 9600000;\n"
        "constexpr int width = 2190, height = 3504;\n"
        'constexpr char firmwarePath[] = "novatek/novatek_ts_fw.bin";\n'
        "constexpr unsigned imageSize = 253952;\n"
        "constexpr uint8_t digest[] = {\n"
        "    0xcf,0x56,0xed,0x4a,0x44,0x9e,0x34,0xe3,0x14,0x15,0xf3,0xf7,0x39,0x68,0x5c,0xbc,\n"
        "    0x4b,0x07,0x20,0x22,0xf1,0x42,0x91,0x0b,0xfd,0x22,0xb4,0xa1,0x32,0xa2,0xef,0x02\n"
        "};\n"
        "}\n",
    )

    # Patch StylusHid.h for Lenovo NT36526E:
    # - 35040 x 21900 logical panel bounds (10x subpixel, landscape after mapSensorPen)
    # - 12-bit pressure (0..4095)
    # - Lenovo rep[65..77] packet format (no 14-byte pen checksum; byte 77 is pen battery;
    #   type 1=pen, 2=eraser, 0xf0=MAC, 0xf1=identity, anything else=release)
    stylus_h = (touch_dir / "StylusHid.h").read_text()
    stylus_h = replace_exact(
        stylus_h,
        "constexpr int32_t kPanelW=33920,kPanelH=24000;",
        "constexpr int32_t kPanelW=35040,kPanelH=21900;",
        "StylusHid panel dimensions",
    )
    stylus_h = replace_exact(
        stylus_h,
        "constexpr int32_t kPressureMax = 16384, kTiltMax = 60;",
        "constexpr int32_t kPressureMax = 4095, kTiltMax = 60;",
        "StylusHid 12-bit pressure max",
    )
    stylus_h = replace_exact(
        stylus_h,
        "struct NtPen {\n"
        "    PenSample last{};\n"
        "\n"
        "    PenDecode decodeFrame(const uint8_t *payload, size_t length, PenSample &sample) {\n"
        "        if (length != 120) return PenDecode::Ignore;\n"
        "        const uint8_t *p = payload + 65;\n"
        "        if (p[0] == 0xff) {\n"
        "            sample = last;\n"
        "            sample.axes = {};\n"
        "            return PenDecode::Release;\n"
        "        }\n"
        "        // Per yzddmr6/linux-sm8750@e87020348141 drivers/input/touchscreen/nt36536/nt36536.c:1008-1046,\n"
        "        // only format ID 0x01 carries pen coordinates while 0xf0 (Pen ID), 0x00 and unknown IDs leave\n"
        "        // the active stroke unchanged. Also ignore frames that fail the existing 14-byte pen checksum.\n"
        "        if (p[0] != 1 || !checksum(p, 14)) return PenDecode::Ignore;\n"
        "        auto be = [](const uint8_t *v) { return int32_t(v[0]) * 256 + v[1]; };\n"
        "        sample.point = {be(p + 1), be(p + 3)};\n"
        "        const int pressure = clamp(be(p + 5), 0, kPressureMax);\n"
        "        const int distance = be(p + 9);\n"
        "        sample.axes = {uint8_t((pressure ? kTip : 0) | ((pressure || distance) ? kInRange : 0) |\n"
        "                               ((p[11] & 1) ? kBarrel : 0) | ((p[11] & 2) ? kEraser : 0)),\n"
        "                       pressure, int8_t(p[7]), int8_t(p[8])};\n"
        "        if (!(sample.axes.flags & kInRange)) {\n"
        "            sample = last;\n"
        "            sample.axes = {};\n"
        "            return PenDecode::Release;\n"
        "        }\n"
        "        last = sample;\n"
        "        return PenDecode::Sample;\n"
        "    }\n"
        "};",
        "struct NtPen {\n"
        "    PenSample last{};\n"
        "    uint8_t lastBattery = 0xff;\n"
        "    uint8_t lastType = 0;\n"
        "\n"
        "    // Lenovo NT36526E pen block at payload[65..77] (linux-zhiyu nt36526e-thp/core.c):\n"
        "    //   p[0]     0xff=out of range, 1=pen, 2=eraser, 0xf0=MAC, 0xf1=identity\n"
        "    //   p[1..2]  X (BE16, 0..21900), p[3..4] Y (BE16, 0..35040)\n"
        "    //   p[5..6]  pressure (BE16, 12-bit 0..4095)\n"
        "    //   p[7..8]  signed tilt X/Y (clamped +-60 deg)\n"
        "    //   p[9..10] hover distance (BE16)\n"
        "    //   p[11]    bit0=BTN_STYLUS (barrel), bit1=BTN_STYLUS2\n"
        "    //   p[12]    pen battery 0..100 (0xff=invalid), no separate 14-byte pen checksum\n"
        "    PenDecode decodeFrame(const uint8_t *payload, size_t length, PenSample &sample) {\n"
        "        if (length < 78) return PenDecode::Ignore;\n"
        "        const uint8_t *p = payload + 65;\n"
        "        const uint8_t type = p[0];\n"
        "        if (type == 0xf0 || type == 0xf1) return PenDecode::Ignore;\n"
        "        if (type != 1 && type != 2) {\n"
        "            sample = last;\n"
        "            sample.axes = {};\n"
        "            return PenDecode::Release;\n"
        "        }\n"
        "        auto be = [](const uint8_t *v) { return int32_t(v[0]) * 256 + v[1]; };\n"
        "        const int32_t rawX = be(p + 1);\n"
        "        const int32_t rawY = be(p + 3);\n"
        "        if (rawX > kPanelH || rawY > kPanelW) return PenDecode::Ignore;\n"
        "        const int32_t pressure = clamp(be(p + 5), int32_t{0}, kPressureMax);\n"
        "        const int32_t tiltX = clamp(int32_t(int8_t(p[7])), -kTiltMax, kTiltMax);\n"
        "        const int32_t tiltY = clamp(int32_t(int8_t(p[8])), -kTiltMax, kTiltMax);\n"
        "        const int32_t distance = be(p + 9);\n"
        "        if (p[12] <= 100) lastBattery = p[12];\n"
        "        lastType = type;\n"
        "        const bool inRange = (pressure != 0 || distance != 0);\n"
        "        uint8_t flags = inRange ? kInRange : 0;\n"
        "        if (type == 2) {\n"
        "            flags |= kInvert | (pressure ? kEraser : 0) | ((p[11] & 1) ? kBarrel : 0);\n"
        "        } else {\n"
        "            flags |= (pressure ? kTip : 0) | ((p[11] & 1) ? kBarrel : 0) | ((p[11] & 2) ? kEraser : 0);\n"
        "        }\n"
        "        sample.point = {rawX, rawY};\n"
        "        sample.axes = {flags, pressure, tiltX, tiltY};\n"
        "        if (!inRange) {\n"
        "            sample = last;\n"
        "            sample.axes = {};\n"
        "            return PenDecode::Release;\n"
        "        }\n"
        "        last = sample;\n"
        "        return PenDecode::Sample;\n"
        "    }\n"
        "};",
        "StylusHid Lenovo NT36526E NtPen decoder",
    )
    write_text_if_changed(gen / "StylusHid.h", stylus_h)

    src = (touch_dir / "Nt36536.cpp").read_text()
    src = replace_exact(src, "#include <libkern/crypto/sha2.h>\n", '#include "WifiSha256.h"\n', "Touch sha256")
    src = replace_exact(src, '#include "ZhiyuBoard.h"\n', '#include "ZhiyuBoard.h"\n#include "ZhiyuFwAddon.h"\n', "Touch ZhiyuFwAddon")
    src = replace_exact(
        src,
        "IOBufferMemoryDescriptor *loadImage() {\n"
        "    auto ctx = vfs_context_kernel();\n"
        "    vnode_t file = nullptr;\n"
        "    if (vnode_lookup(firmwarePath, 0, &file, ctx)) return nullptr;\n"
        "    auto *buf = IOBufferMemoryDescriptor::withCapacity(imageSize, kIODirectionNone);\n"
        "    bool ok = false;\n"
        "    if (buf && vnode_isreg(file)) {\n"
        "        int residual = imageSize;\n"
        "        auto *data = static_cast<char *>(buf->getBytesNoCopy());\n"
        "        int err = vn_rdwr(UIO_READ, file, data, imageSize, 0, UIO_SYSSPACE, 0,\n"
        "                          vfs_context_ucred(ctx), &residual, kernproc);\n"
        "        if (!err && !residual) {\n"
        "            SHA256_CTX sha;\n"
        "            uint8_t hash[32];\n"
        "            SHA256_Init(&sha);\n"
        "            SHA256_Update(&sha, data, imageSize);\n"
        "            SHA256_Final(hash, &sha);\n"
        "            ok = memcmp(hash, digest, sizeof(hash)) == 0;\n"
        "        }\n"
        "    }\n"
        "    vnode_put(file);\n"
        "    if (!ok) OSSafeReleaseNULL(buf);\n"
        "    return buf;\n"
        "}\n",
        "IOBufferMemoryDescriptor *loadImage() {\n"
        "    OSData *fw = zhiyufw::loadAsOSData(firmwarePath);\n"
        "    if (!fw || fw->getLength() != imageSize) {\n"
        '        IOLog("ZhiyuTouch: GpuAddon missing or wrong-size %s (got %u)\\n", firmwarePath, fw ? fw->getLength() : 0u);\n'
        "        OSSafeReleaseNULL(fw);\n"
        "        return nullptr;\n"
        "    }\n"
        "    sm8750wifi::Sha256 sha{};\n"
        "    uint8_t hash[32];\n"
        "    sm8750wifi::sha256Update(sha, fw->getBytesNoCopy(), imageSize);\n"
        "    sm8750wifi::sha256Final(sha, hash);\n"
        "    if (memcmp(hash, digest, sizeof(hash)) != 0) {\n"
        '        IOLog("ZhiyuTouch: GpuAddon %s SHA-256 mismatch\\n", firmwarePath);\n'
        "        fw->release();\n"
        "        return nullptr;\n"
        "    }\n"
        "    auto *buf = IOBufferMemoryDescriptor::withBytes(fw->getBytesNoCopy(), imageSize, kIODirectionNone);\n"
        "    fw->release();\n"
        '    if (buf) IOLog("ZhiyuTouch: loaded %s (%u bytes) from GpuAddon (in-kernel)\\n", firmwarePath, imageSize);\n'
        "    return buf;\n"
        "}\n",
        "Touch loadImage from GpuAddon",
    )
    src = replace_exact(
        src,
        "    uint32_t penWanted=0;\n"
        "    uint8_t penApplied=0;\n"
        "    bool penKnown=false;\n",
        "    uint32_t penWanted=1;\n"
        "    uint8_t penApplied=0;\n"
        "    bool penKnown=false;\n"
        "    uint8_t penPublishedBattery=0xff;\n"
        "    bool penLoggedFirst=false;\n"
        "    bool penLoggedId=false;\n"
        "    uint64_t lastPenBoostMs=0;\n",
        "Touch default penWanted=1 and battery tracking",
    )
    src = replace_exact(
        src,
        "    bool applyPenScan(){return applyPenScan(uint8_t(__atomic_load_n(&penWanted,__ATOMIC_ACQUIRE)));}\n"
        "    bool applyPenScan(uint8_t wanted){\n"
        "        if(!penKnown)__atomic_store_n(&penApplied,erhaitouch::stylus::kPenTypeOff,__ATOMIC_RELAXED);\n"
        "        const uint8_t current=__atomic_load_n(&penApplied,__ATOMIC_RELAXED);\n"
        "        if(current && current!=wanted)releasePen();\n"
        "        // Stock nvt_enable_pen_mode sends the target 0x7f sub-command directly in one transaction.\n"
        "        const bool ok=erhaitouch::stylus::scanModeCommand(wanted,\n"
        "            [&](uint16_t command){word(0x130950,command,2);},\n"
        "            [&](){uint8_t value;read(0x130950,&value,1);return value;},\n"
        "            [](unsigned ms){IOSleep(ms);});\n"
        "        penKnown=true;\n"
        "        const uint8_t applied=ok?wanted:current;\n"
        "        if(ok)__atomic_store_n(&penApplied,applied,__ATOMIC_RELAXED);\n"
        '        setProperty("ErhaiPenType",uint64_t(applied),32);\n'
        '        setProperty("ErhaiPenScanError",!ok);\n'
        "        if(!applied)releasePen();\n"
        "        return ok;\n"
        "    }",
        "    bool sendHostCmd(const uint8_t *cmd, unsigned len, unsigned polls = 100) {\n"
        "        write(0x130950, cmd, len);\n"
        "        for (unsigned i = 0; i < polls; ++i) {\n"
        "            IOSleep(1);\n"
        "            uint8_t st = 0xff;\n"
        "            read(0x130950, &st, 1);\n"
        "            if (st == 0) return true;\n"
        "        }\n"
        "        return false;\n"
        "    }\n"
        "    bool applyLenovoRestore(uint8_t mode) {\n"
        "        // Exact Lenovo NT36526E post-boot + restore sequence (linux-zhiyu nt36526e-thp/firmware.c):\n"
        "        // mode 0 = pen decode off, mode 1 = stock Android (0x7b 00 + 0x7b 04 00),\n"
        "        // mode 2 = force support_pen=1 (0x7b 01 + 0x7b 04 00), mode 3 = 0x7b 01 + 0x7b 04 01.\n"
        "        const uint8_t penSup = (mode >= 2) ? 1u : 0u;\n"
        "        const uint8_t penTyp = (mode >= 3) ? 1u : 0u;\n"
        "        const uint8_t post1[2] = {0x7b, 0x00};\n"
        "        const uint8_t post2[1] = {0xbc};\n"
        "        const uint8_t r0[1] = {0xba};\n"
        "        const uint8_t r1[8] = {0x7f, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00};\n"
        "        const uint8_t r2[2] = {0x79, 0x00};\n"
        "        const uint8_t r3[2] = {0x7b, penSup};\n"
        "        const uint8_t r4[2] = {0x7c, 0x00};\n"
        "        const uint8_t r5[3] = {0x7b, 0x04, penTyp};\n"
        "        const uint8_t r6[2] = {0x76, 0x00};\n"
        "        const uint8_t r7[2] = {0x75, 0x00};\n"
        "        const uint8_t r8[3] = {0x7f, 0x02, 0x00};\n"
        "        struct Cmd { const uint8_t *p; unsigned n; };\n"
        "        const Cmd seq[] = {\n"
        "            {post1, 2}, {post2, 1}, {r0, 1}, {r1, 8}, {r2, 2},\n"
        "            {r3, 2}, {r4, 2}, {r5, 3}, {r6, 2}, {r7, 2}, {r8, 3},\n"
        "        };\n"
        "        unsigned okCount = 0;\n"
        "        uint32_t okMask = 0;\n"
        "        for (unsigned idx = 0; idx < sizeof(seq) / sizeof(seq[0]); ++idx) {\n"
        "            const auto &c = seq[idx];\n"
        "            if (sendHostCmd(c.p, c.n, 60)) { ++okCount; okMask |= (1u << idx); }\n"
        '            else IOLog("ZhiyuTouch: Lenovo host cmd 0x%02x (len=%u) timed out\\n", c.p[0], c.n);\n'
        "        }\n"
        '        IOLog("ZhiyuTouch: Lenovo restore cmds %u/%u ok (penMode=%u, support=%u, type=%u)\\n",\n'
        "              okCount, unsigned(sizeof(seq) / sizeof(seq[0])), mode, penSup, penTyp);\n"
        '        setProperty("ZhiyuRestoreCmdMask", uint64_t(okMask), 32);\n'
        "        return okCount == sizeof(seq) / sizeof(seq[0]);\n"
        "    }\n"
        "    bool applyPenScan(){return applyPenScan(uint8_t(__atomic_load_n(&penWanted,__ATOMIC_ACQUIRE)));}\n"
        "    bool applyPenScan(uint8_t wanted){\n"
        "        if(!penKnown)__atomic_store_n(&penApplied,erhaitouch::stylus::kPenTypeOff,__ATOMIC_RELAXED);\n"
        "        const uint8_t current=__atomic_load_n(&penApplied,__ATOMIC_RELAXED);\n"
        "        if(current && current!=wanted)releasePen();\n"
        "        const uint8_t penSup = (wanted >= 2) ? 1u : 0u;\n"
        "        const uint8_t penTyp = (wanted >= 3) ? 1u : 0u;\n"
        "        const uint8_t c1[2] = {0x7b, penSup};\n"
        "        const uint8_t c2[3] = {0x7b, 0x04, penTyp};\n"
        "        const bool ok = sendHostCmd(c1, 2, 60) && sendHostCmd(c2, 3, 60);\n"
        "        penKnown=true;\n"
        "        const uint8_t applied=ok?wanted:current;\n"
        "        if(ok)__atomic_store_n(&penApplied,applied,__ATOMIC_RELAXED);\n"
        '        setProperty("ErhaiPenType",uint64_t(applied),32);\n'
        '        setProperty("ZhiyuPenMode",uint64_t(applied),32);\n'
        '        setProperty("ErhaiPenScanError",!ok);\n'
        "        if(!applied)releasePen();\n"
        "        return ok;\n"
        "    }",
        "Touch Lenovo restore and pen scan commands",
    )
    src = replace_exact(src, "    if (id[0]!=expected[0] || id[1]!=expected[1] || memcmp(id+3,expected+3,3)) {", "    if (id[4]!=0x65 || id[5]!=0x03) {", "Touch NT36526E trim ID")
    src = replace_exact(
        src,
        "    constexpr Part parts[] = {\n"
        "        {0,0x250,0x1fe44,0xa6b863ae}, {0x100000,0x22000,0x159f8,0xdf14ad7e},\n"
        "        {0x1159f8,0,0x100,0}, {0x115af8,0x100,0x100,0}\n"
        "    };",
        "    constexpr Part parts[] = {\n"
        "        {0,0x250,0x1ea1c,0xcb014eec}, {0x100000,0x22000,0x15960,0x7c1ebb2d},\n"
        "        {0x115960,0,0x100,0}, {0x115a60,0x100,0x100,0}\n"
        "    };",
        "Touch Lenovo SRAM partitions",
    )
    src = replace_exact(
        src,
        "    word(0x130960,0); word(0x130950,0xae); word(0x1fb50d,1);",
        "    word(0x1fc825,0xff); { const uint8_t z7[7]{}; write(0x130900, z7, sizeof(z7)); }\n"
        "    word(0x130960,0); word(0x130950,0xae); word(0x1fb50d,1);",
        "Touch post-copy 0x1fc825=0xff",
    )
    src = replace_exact(
        src,
        "    IOSleep(35);\n"
        "    word(0x130950,0x017b,2);\n"
        "    for (unsigned n=0; n<10; ++n) { IOSleep(10); read(0x130950,&state,1); if (!state) {penKnown=false;applyPenScan();return true;} }\n"
        '    return readFailed("pen mailbox", &state, 1);',
        "    IOSleep(35);\n"
        "    const uint8_t wanted = uint8_t(__atomic_load_n(&penWanted, __ATOMIC_ACQUIRE));\n"
        "    const bool restoreOk = applyLenovoRestore(wanted);\n"
        "    penKnown = true;\n"
        "    __atomic_store_n(&penApplied, wanted, __ATOMIC_RELAXED);\n"
        '    setProperty("ErhaiPenType", uint64_t(wanted), 32);\n'
        '    setProperty("ZhiyuPenMode", uint64_t(wanted), 32);\n'
        '    setProperty("ErhaiPenScanError", !restoreOk);\n'
        "    return true;",
        "Touch Lenovo restore after firmware boot",
    )
    src = replace_exact(
        src,
        "    uint8_t frame[120];\n"
        "    // Touch contacts + checksum occupy bytes 0..64; read the 120-byte tail only while pen scan is active.\n"
        "    const bool penActive = __atomic_load_n(&penApplied, __ATOMIC_RELAXED) != 0;\n"
        "    const unsigned frameBytes = penActive ? sizeof(frame) : 65u;",
        "    uint8_t frame[0x6d];\n"
        "    // Touch contacts + checksum occupy bytes 0..64; Lenovo NT36526E report is 0x6d (109) bytes with pen at [65..77].\n"
        "    const bool penActive = __atomic_load_n(&penApplied, __ATOMIC_RELAXED) != 0;\n"
        "    const unsigned frameBytes = penActive ? sizeof(frame) : 65u;",
        "Touch 0x6d Lenovo report frame size",
    )
    src = replace_exact(
        src,
        "    if(penActive){\n"
        "        const uint8_t penId = frame[65];\n"
        "        erhaitouch::stylus::PenSample sample;\n"
        "        const auto kind = penCodec.decodeFrame(frame, sizeof(frame), sample);\n"
        "        if (kind == erhaitouch::stylus::PenDecode::Sample) {\n"
        "            if(!penReport[1]) penAngle=__atomic_load_n(&rotation.requested,__ATOMIC_RELAXED);\n"
        "            __atomic_add_fetch(&penFrames, 1u, __ATOMIC_RELAXED);\n"
        "            sample = erhaitouch::stylus::mapSensorPen(sample, penAngle);\n"
        "            erhaitouch::stylus::packPenReport(sample, 0, penReport, sizeof(penReport));\n"
        "            sendPen();\n"
        "        } else if (kind == erhaitouch::stylus::PenDecode::Release) {\n"
        "            if (releasePen()) __atomic_add_fetch(&penReleases, 1u, __ATOMIC_RELAXED);\n"
        "        } else if (penId == 0xf0) {\n"
        "            __atomic_add_fetch(&penIdFrames, 1u, __ATOMIC_RELAXED);\n"
        "        } else if (penId == 0x01) {\n"
        "            __atomic_add_fetch(&penBadChecksums, 1u, __ATOMIC_RELAXED);\n"
        "        }\n"
        "    }",
        "    if(penActive){\n"
        "        const uint8_t penId = frame[65];\n"
        "        erhaitouch::stylus::PenSample sample;\n"
        "        const auto kind = penCodec.decodeFrame(frame, frameBytes, sample);\n"
        "        if (kind == erhaitouch::stylus::PenDecode::Sample) {\n"
        "            if(!penReport[1]) penAngle=__atomic_load_n(&rotation.requested,__ATOMIC_RELAXED);\n"
        "            __atomic_add_fetch(&penFrames, 1u, __ATOMIC_RELAXED);\n"
        "            if (!penLoggedFirst) {\n"
        "                penLoggedFirst = true;\n"
        '                IOLog("ZhiyuTouch: first pen sample type=%u raw=(%d,%d) p=%d tilt=(%d,%d) bat=%u\\n",\n'
        "                      penCodec.lastType, sample.point.x, sample.point.y, sample.axes.pressure,\n"
        "                      sample.axes.tiltX, sample.axes.tiltY, penCodec.lastBattery);\n"
        "            }\n"
        "            if (penCodec.lastBattery <= 100 && penCodec.lastBattery != penPublishedBattery) {\n"
        "                penPublishedBattery = penCodec.lastBattery;\n"
        '                setProperty("ZhiyuPenBatteryPercent", uint64_t(penPublishedBattery), 32);\n'
        '                if (pen) pen->setProperty("BatteryPercent", uint64_t(penPublishedBattery), 32);\n'
        "            }\n"
        "            sample = erhaitouch::stylus::mapSensorPen(sample, penAngle);\n"
        "            erhaitouch::stylus::packPenReport(sample, 0, penReport, sizeof(penReport));\n"
        "            sendPen();\n"
        "        } else if (kind == erhaitouch::stylus::PenDecode::Release) {\n"
        "            if (releasePen()) __atomic_add_fetch(&penReleases, 1u, __ATOMIC_RELAXED);\n"
        "        } else if (penId == 0xf0 || penId == 0xf1) {\n"
        "            __atomic_add_fetch(&penIdFrames, 1u, __ATOMIC_RELAXED);\n"
        "            if (!penLoggedId) {\n"
        "                penLoggedId = true;\n"
        '                IOLog("ZhiyuTouch: pen identity packet 0x%02x (%02x %02x %02x %02x %02x %02x)\\n",\n'
        "                      penId, frame[66], frame[67], frame[68], frame[69], frame[70], frame[71]);\n"
        "            }\n"
        "        } else if (penId == 0x01 || penId == 0x02) {\n"
        "            __atomic_add_fetch(&penBadChecksums, 1u, __ATOMIC_RELAXED);\n"
        "        }\n"
        "    }",
        "Touch Lenovo pen report dispatch and battery",
    )
    src = replace_exact(
        src,
        "        if(penReport[1]){sm8750_cpu_input_boost();sm8750_gpu_input_boost();}",
        "        if (penReport[1] & (erhaitouch::stylus::kTip | erhaitouch::stylus::kEraser)) {\n"
        "            const uint64_t now = nowMs();\n"
        "            if (now - lastPenBoostMs >= 50) { lastPenBoostMs = now; sm8750_cpu_input_boost(); sm8750_gpu_input_boost(); }\n"
        "        }",
        "Touch boost only on pen tip/eraser contact, throttled to 50ms",
    )
    src = replace_exact(
        src,
        '    injectEnabled = bootArgU32("erhai-touch-inject", 0) != 0;',
        '    injectEnabled = bootArgU32("erhai-touch-inject", 0) != 0;\n'
        '    penWanted = bootArgU32("zhiyu-pen", 1);',
        "Touch zhiyu-pen boot-arg default 1",
    )
    src = replace_exact(
        src,
        'OSString *newManufacturerString() const override { return OSString::withCString("OnePlus"); }\n'
        '    OSString *newProductString() const override { return OSString::withCString("NT36536 Touch Screen"); }\n'
        '    OSString *newSerialNumberString() const override { return OSString::withCString("ErhaiTouchScreen"); }',
        'OSString *newManufacturerString() const override { return OSString::withCString("Lenovo"); }\n'
        '    OSString *newProductString() const override { return OSString::withCString("NT36526E Touch Screen"); }\n'
        '    OSString *newSerialNumberString() const override { return OSString::withCString("ZhiyuTouchScreen"); }',
        "Touch Lenovo strings",
    )
    src = replace_exact(
        src,
        'OSString *newProductString() const override{return OSString::withCString("NT36536 Active Pen");}',
        'OSString *newManufacturerString() const override{return OSString::withCString("Lenovo");}\n'
        '    OSString *newProductString() const override{return OSString::withCString("NT36526E Active Pen");}',
        "Touch Lenovo pen string",
    )
    src = replace_exact(
        src,
        '    pen->registerService();',
        '    pen->setProperty("Built-In", true);\n'
        '    pen->registerService();',
        "Touch pen Built-In property",
    )
    src = replace_exact(
        src,
        '#include "../../../common/tlmm/Sm8750TlmmIrq.h"\n'
        '#include "../../../common/privilege/CallerPrivilege.h"\n',
        '#include "Sm8750TlmmIrq.h"\n'
        '#include "CallerPrivilege.h"\n',
        "Touch common header paths",
    )
    src = (
        src.replace("ErhaiStylusHID", "ZhiyuStylusHID")
        .replace("ErhaiTouchScreenHID", "ZhiyuTouchScreenHID")
        .replace("ErhaiTouchHID", "ZhiyuTouchHID")
        .replace("ErhaiTouch:", "ZhiyuTouch:")
    )
    gen_touch_cpp = write_text_if_changed(gen / "ZhiyuTouch.cpp", src)

    spec = json.loads((touch_dir / "ZhiyuTouch.json").read_text())
    spec["name"] = "ZhiyuTouch"
    spec["bundle"] = "org.zhiyu.driver.Touch"
    p = spec["personalities"].pop("ErhaiTouch")
    p["CFBundleIdentifier"] = "org.zhiyu.driver.Touch"
    p["IOClass"] = "ZhiyuTouchHID"
    p["IOMatchCategory"] = "ZhiyuTouch"
    spec["personalities"]["ZhiyuTouch"] = p
    spec["personalities"]["ZhiyuStylusHIDEventDriver"] = spec["personalities"].pop("ErhaiStylusHIDEventDriver")
    spec["personalities"]["ZhiyuTouchScreenEventDriver"] = spec["personalities"].pop("ErhaiTouchScreenEventDriver")
    spec["vtable"][0]["class"] = "ZhiyuStylusHID"
    spec["vtable"][1]["class"] = "ZhiyuTouchScreenHID"
    return kb.compile_driver(
        "ZhiyuTouch",
        [gen_touch_cpp],
        includes=[gen, DRIVERS / "common/tlmm", DRIVERS / "common/privilege", DRIVERS / "soc/wifi/Sm8750Wifi"],
        defines=["U:TARGET_OS_OSX", "TARGET_OS_OSX=1"],
        descriptor=spec,
        out_root=KEXT_OUT,
    )


def generate_zhiyu_audio_board_h(board: dict, out_h: Path) -> Path:
    lines = ["// SPDX-License-Identifier: BSD-2-Clause-Patent", "#pragma once"]
    for key, value in board["adsp"].items():
        lines.append(f"#define ERHAI_ADSP_{key.upper()} {value:#x}ULL")
    audio = board["audio"]
    for key in ("tlmm", "smmu", "smmu_size", "tdm_slots", "sample_rate", "slot_width"):
        lines.append(f"#define ERHAI_AUDIO_{key.upper()} {audio[key]:#x}U")
    lines.append("static const unsigned erhai_tdm_pins[] = {" + ", ".join(hex(v) for v in audio["tdm_pins"]) + "};")
    lines.append("static const unsigned erhai_i2c_pins[] = {" + ", ".join(hex(v) for v in audio["amp_i2c_pins"]) + "};")
    streams = []
    for sid, mask in audio["pcm_stream_groups"]:
        subset = mask
        while True:
            streams.append(sid | subset)
            if subset == 0:
                break
            subset = (subset - 1) & mask
    lines.append("static const unsigned erhai_audio_sids[] = {" + ", ".join(hex(v) for v in sorted(set(streams))) + "};")
    return write_text_if_changed(out_h, "\n".join(lines) + "\n")


def build_zhiyu_audio_stack(board: dict) -> tuple[Path, Path, Path]:
    gen = GEN_SRC / "audio"
    gen.mkdir(parents=True, exist_ok=True)
    generate_zhiyu_audio_board_h(board, gen / "ZhiyuAudioBoard.h")
    write_text_if_changed(
        gen / "ZhiyuAudioFrontend.h",
        "// SPDX-License-Identifier: BSD-2-Clause-Patent\n"
        "#pragma once\n"
        "namespace erhai_frontend { constexpr unsigned inputChannels = 2; }\n",
    )

    adsp_dir = DRIVERS / "soc/power/Sm8750Power"
    adsp_drv = DRIVERS / "soc/adsp"
    audio_dir = DRIVERS / "soc/audio"
    ar_dir = audio_dir / "Sm8750Audio"
    out_dir = DRIVERS / "soc/audio-output"
    common = DRIVERS / "common"

    # 1. ZhiyuAdsp (org.zhiyu.driver.Adsp): ADSP/SoCCP PAS loader + GLINK/QRTR/RPMh transport
    adsp_entry_src = (adsp_drv / "ZhiyuAdsp.cpp").read_text()
    adsp_entry_src = (
        adsp_entry_src.replace("ErhaiAdspIrq", "ZhiyuAdspIrq")
        .replace("ErhaiChargerServiceState", "ZhiyuChargerServiceState")
        .replace("ErhaiAdsp", "ZhiyuAdsp")
    )
    gen_adsp_entry = write_text_if_changed(gen / "ZhiyuAdsp.cpp", adsp_entry_src)

    sm_adsp_src = (adsp_dir / "Sm8750Adsp.cpp").read_text()
    sm_adsp_src = (
        sm_adsp_src.replace('"ErhaiAdsp: "', '"ZhiyuAdsp: "')
        .replace('"erhai-adsp"', '"zhiyu-adsp"')
    )
    gen_sm_adsp = write_text_if_changed(gen / "Sm8750Adsp.cpp", sm_adsp_src)

    adsp_spec = json.loads((adsp_drv / "ZhiyuAdsp.json").read_text())
    adsp_spec["name"] = "ZhiyuAdsp"
    adsp_spec["bundle"] = "org.zhiyu.driver.Adsp"
    p = adsp_spec["personalities"].pop("ErhaiAdsp")
    p["CFBundleIdentifier"] = "org.zhiyu.driver.Adsp"
    p["IOClass"] = "ZhiyuAdsp"
    p["IOMatchCategory"] = "ZhiyuAdsp"
    adsp_spec["personalities"]["ZhiyuAdsp"] = p

    adsp_c_sources = [
        "Sm8750AdspFirmware.c", "QcomGlink.c", "QcomQmp.c", "QcomRpmh.c",
        "QcomSmem.c", "QcomSmp2p.c", "Sm8750Qrtr.c", "QcomQrtr.c", "QrtrPorts.c",
    ]
    adsp_spec_path = kb.compile_driver(
        "ZhiyuAdsp",
        [
            gen_adsp_entry,
            gen_sm_adsp,
            *(adsp_dir / n for n in adsp_c_sources),
            common / "fat/FatVolume.c",
            common / "mdt/QcomMdt.c",
            common / "scm/Sm8750Scm.c",
        ],
        includes=[gen, adsp_dir, common / "fat", common / "mdt", common / "scm"],
        defines=["U:TARGET_OS_OSX", "TARGET_OS_OSX=1"],
        descriptor=adsp_spec,
        out_root=KEXT_OUT,
    )

    # 2. ZhiyuAudio (org.zhiyu.driver.Audio): AudioReach 4-slot TDM0 + quad AW88480 + WCD939x stereo capture
    audio_in_dir = DRIVERS / "soc/audio-input"
    board_path = ROOT / "boards/zhiyu/board.toml"
    subprocess.run(
        [sys.executable, str(audio_in_dir / "board-header.py"), str(board_path), str(gen / "ZhiyuMicBoard.h")],
        check=True,
    )

    cap_pipe = (audio_dir / "CapturePipeline.cpp").read_text()
    cap_pipe = replace_exact(
        cap_pipe,
        '#include "../audio-input/CaptureHardware.h"\n',
        '#include "CaptureHardware.h"\n',
        "CapturePipeline.cpp flat CaptureHardware.h include",
    )
    cap_pipe = cap_pipe.replace("ErhaiAudio:", "ZhiyuAudio:")
    gen_cap_pipe = write_text_if_changed(gen / "CapturePipeline.cpp", cap_pipe)

    cap_hw = (audio_in_dir / "CaptureHardware.cpp").read_text()
    cap_hw = replace_exact(
        cap_hw,
        '"ADC1/ADC4 and DEC0/DEC1 active"',
        '"ADC1/ADC3 and DEC0/DEC1 active"',
        "CaptureHardware.cpp zhiyu ADC1/ADC3 phase label",
    )
    gen_cap_hw = write_text_if_changed(gen / "CaptureHardware.cpp", cap_hw)
    gen_sdw = write_text_if_changed(gen / "SoundWire.cpp", (audio_in_dir / "SoundWire.cpp").read_text())
    gen_wcd = write_text_if_changed(gen / "Wcd9390.cpp", (audio_in_dir / "Wcd9390.cpp").read_text())

    audio_cpp = (audio_dir / "ZhiyuAudio.cpp").read_text()
    audio_cpp = (
        audio_cpp.replace('"Erhai AudioReach"', '"Zhiyu AudioReach"')
        .replace("ErhaiAudio:", "ZhiyuAudio:")
        .replace("ErhaiAudio", "ZhiyuAudio")
    )
    gen_audio_cpp = write_text_if_changed(gen / "ZhiyuAudio.cpp", audio_cpp)

    pcm_dma_cpp = (audio_dir / "PcmDma.cpp").read_text().replace("ErhaiAudio:", "ZhiyuAudio:")
    gen_pcm_dma = write_text_if_changed(gen / "PcmDma.cpp", pcm_dma_cpp)

    # 4-channel stream -> 4-slot TDM0 needs only MFC output media format (no 8-slot Erhai mixing matrix)
    ar_c = (ar_dir / "Sm8750AudioReach.c").read_text()
    ar_c = replace_exact(
        ar_c,
        "    mfc_output(&w, AR_IID_SPK_MFC, f, 0);\n"
        "    const uint32_t mixing = param_begin(&w, AR_IID_SPK_MFC, 0x0800101fu);\n"
        "    for (unsigned i = 0; i < sizeof(erhai_speaker_mix) / sizeof(*erhai_speaker_mix); ++i)\n"
        "        put32(&w, erhai_speaker_mix[i]);\n"
        "    param_end(&w, mixing);",
        "    mfc_output(&w, AR_IID_SPK_MFC, f, 1);",
        "Sm8750AudioReach.c 4-slot speaker MFC",
    )
    gen_ar_c = write_text_if_changed(gen / "Sm8750AudioReach.c", ar_c)

    audio_spec = json.loads((audio_dir / "ZhiyuAudio.json").read_text())
    audio_spec["name"] = "ZhiyuAudio"
    audio_spec["bundle"] = "org.zhiyu.driver.Audio"
    audio_spec["libraries"].pop("org.erhai.driver.ErhaiAdsp")
    audio_spec["libraries"]["org.zhiyu.driver.Adsp"] = "1.0.0"
    p = audio_spec["personalities"].pop("ErhaiAudio")
    p["CFBundleIdentifier"] = "org.zhiyu.driver.Audio"
    p["IOClass"] = "ZhiyuAudio"
    p["IOProviderClass"] = "ZhiyuAdsp"
    p["IOMatchCategory"] = "ZhiyuAudio"
    audio_spec["personalities"]["ZhiyuAudio"] = p

    audio_spec_path = kb.compile_driver(
        "ZhiyuAudio",
        [
            gen_audio_cpp,
            gen_pcm_dma,
            audio_dir / "HardwareJobs.cpp",
            ROOT / "drivers/audio/ZhiyuAw88480.cpp",
            gen_cap_pipe,
            gen_cap_hw,
            gen_sdw,
            gen_wcd,
            ar_dir / "Sm8750Gpr.c",
            gen_ar_c,
            ar_dir / "AudioSequence.c",
        ],
        includes=[gen, ROOT / "drivers/audio", audio_dir, audio_in_dir, ar_dir, common / "smmu", DRIVERS / "soc/wifi/Sm8750Wifi", adsp_dir],
        defines=["U:TARGET_OS_OSX", "TARGET_OS_OSX=1"],
        descriptor=audio_spec,
        out_root=KEXT_OUT,
    )

    # 3. ZhiyuAudioOutput (org.zhiyu.driver.AudioOutput): CoreAudio IOAudio2 Built-in Speakers
    out_cpp = (out_dir / "ZhiyuAudioOutput.cpp").read_text().replace("ErhaiAudioOutput", "ZhiyuAudioOutput")
    gen_out_cpp = write_text_if_changed(gen / "ZhiyuAudioOutput.cpp", out_cpp)

    dev_cpp = (ar_dir / "Sm8750AudioDevice.cpp").read_text()
    dev_cpp = replace_exact(
        dev_cpp,
        'e->setProperty("device manufacturer", "OnePlus");',
        'e->setProperty("device manufacturer", "Lenovo");',
        "Sm8750AudioDevice.cpp Lenovo manufacturer",
    )
    gen_dev_cpp = write_text_if_changed(gen / "Sm8750AudioDevice.cpp", dev_cpp)

    out_spec = json.loads((out_dir / "ZhiyuAudioOutput.json").read_text())
    out_spec["name"] = "ZhiyuAudioOutput"
    out_spec["bundle"] = "org.zhiyu.driver.AudioOutput"
    out_spec["libraries"].pop("org.erhai.driver.ErhaiAudio")
    out_spec["libraries"]["org.zhiyu.driver.Audio"] = "1.0.0"
    p = out_spec["personalities"].pop("ErhaiAudioOutput")
    p["CFBundleIdentifier"] = "org.zhiyu.driver.AudioOutput"
    p["IOClass"] = "ZhiyuAudioOutput"
    p["IOProviderClass"] = "ZhiyuAudio"
    p["IOMatchCategory"] = "ZhiyuAudioOutput"
    out_spec["personalities"]["ZhiyuAudioOutput"] = p

    out_spec_path = kb.compile_driver(
        "ZhiyuAudioOutput",
        [gen_out_cpp, gen_dev_cpp],
        includes=[gen, audio_dir, ar_dir],
        defines=["U:TARGET_OS_OSX", "TARGET_OS_OSX=1"],
        descriptor=out_spec,
        out_root=KEXT_OUT,
    )
    return adsp_spec_path, audio_spec_path, out_spec_path


def build_zhiyu_power() -> Path:
    power_dir = DRIVERS / "soc/power"
    proto_dir = power_dir / "protocol"
    adsp_dir = power_dir / "Sm8750Power"
    gen = GEN_SRC / "power"
    gen.mkdir(parents=True, exist_ok=True)

    write_text_if_changed(
        gen / "ZhiyuPowerBoard.h",
        "// SPDX-License-Identifier: BSD-2-Clause-Patent\n"
        '#define ERHAI_PMIC_CHANNEL "PMIC_RTR_ADSP_APPS"\n'
        "#define ERHAI_UCSI_CONNECTOR 1\n"
        "#define ERHAI_FIXED_PD_MV 9000\n"
        "#define ERHAI_PD_INPUT_MAX_UA 3000000\n"
        "#define ERHAI_PUMP_SOURCE_5V_UA 2000000\n"
        "#define ERHAI_OTG_BOOST_MA 0\n",
    )

    # Copy all power & protocol headers into gen/ so patched headers shadow cleanly
    for src_dir in (power_dir, proto_dir):
        for hdr in sorted(src_dir.glob("*.h")):
            text = hdr.read_text()
            if hdr.name == "PowerValues.h":
                text = replace_exact(
                    text,
                    'constexpr char kPackSerial[] = "ERHAI-BATTERY-INTERNAL";',
                    'constexpr char kPackSerial[] = "ZHIYU-BATTERY-INTERNAL";',
                    "PowerValues.h Lenovo pack serial",
                )
            elif hdr.name == "PowerSourceMap.h":
                text = replace_exact(
                    text,
                    "    p.valid = p.percent >= 0 && p.percent <= 100 && p.fullMah >= 4000 && p.fullMah <= 20000 &&\n"
                    "        p.designMah >= 4000 && p.designMah <= 20000 && p.rawMah >= 0 &&\n"
                    "        p.rawMah <= p.fullMah + p.fullMah / 20 && p.voltageMv >= 2500 && p.voltageMv <= 5000;",
                    "    p.valid = p.percent >= 0 && p.percent <= 100 && p.fullMah >= 2000 && p.fullMah <= 25000 &&\n"
                    "        p.designMah >= 2000 && p.designMah <= 25000 && p.rawMah >= 0 &&\n"
                    "        p.rawMah <= p.fullMah + p.fullMah / 20 && p.voltageMv >= 2500 && p.voltageMv <= 10500;",
                    "PowerSourceMap.h widen 1S/2S validity bounds",
                )
                text = replace_exact(
                    text,
                    "    p.charging = p.online && !p.full && view.enabled && !view.limitHeld && (view.holding ||\n"
                    "        (-int64_t(v[PbmCurrent]) > 0 && (view.supervised || view.pump || v[PbmStatus] == 1)));",
                    "    p.charging = p.online && !p.full && view.enabled && !view.limitHeld && (view.holding ||\n"
                    "        v[PbmStatus] == 1 || (-int64_t(v[PbmCurrent]) > 0 && (view.supervised || view.pump)));",
                    "PowerSourceMap.h trust Lenovo ADSP CHARGING status",
                )
            write_text_if_changed(gen / hdr.name, text)

    # Read-only battmgr observer for Lenovo standard Qualcomm SM8750 qcom_battmgr firmware:
    # skip OPLUS-only read properties and disallow all vendor charger writes.
    bm_c = (proto_dir / "BatteryBattmgr.c").read_text()
    bm_c = replace_exact(
        bm_c,
        "    [PbmAuth] = {PBM_OP_BATTERY_GET, 30, NA, F_LAYOUT | F_SLOW},\n"
        "    [PbmHmac] = {PBM_OP_BATTERY_GET, 40, NA, F_LAYOUT | F_SLOW},\n"
        "    [PbmUsbCid] = {PBM_OP_USB_GET, 21, NA, F_LAYOUT},\n"
        "    [PbmUsbFastType] = {PBM_OP_USB_GET, 26, NA, F_LAYOUT},\n"
        "    [PbmUsbPpsStatus] = {PBM_OP_USB_GET, 33, NA, F_LAYOUT},\n"
        "    [PbmUsbPpsMax] = {PBM_OP_USB_GET, 36, NA, F_LAYOUT},",
        "    [PbmAuth] = {PBM_OP_BATTERY_GET, NA, NA, F_LAYOUT | F_SLOW},\n"
        "    [PbmHmac] = {PBM_OP_BATTERY_GET, NA, NA, F_LAYOUT | F_SLOW},\n"
        "    [PbmUsbCid] = {PBM_OP_USB_GET, NA, NA, F_LAYOUT},\n"
        "    [PbmUsbFastType] = {PBM_OP_USB_GET, NA, NA, F_LAYOUT},\n"
        "    [PbmUsbPpsStatus] = {PBM_OP_USB_GET, NA, NA, F_LAYOUT},\n"
        "    [PbmUsbPpsMax] = {PBM_OP_USB_GET, NA, NA, F_LAYOUT},",
        "BatteryBattmgr.c skip OPLUS-only read properties",
    )
    bm_c = replace_exact(
        bm_c,
        "static int set_allowed(const PbmState *b, uint32_t opcode, uint32_t property)\n"
        "{\n",
        "static int set_allowed(const PbmState *b, uint32_t opcode, uint32_t property)\n"
        "{\n"
        "    (void)b; (void)opcode; (void)property;\n"
        "    return 0;\n",
        "BatteryBattmgr.c read-only observer (no OPLUS writes)",
    )
    gen_bm_c = write_text_if_changed(gen / "BatteryBattmgr.c", bm_c)

    ps_cpp = (power_dir / "PowerSource.cpp").read_text()
    ps_cpp = replace_exact(
        ps_cpp,
        '        OSString *device = OSString::withCString("oplus-battmgr");\n'
        '        OSString *manufacturer = OSString::withCString("OnePlus");',
        '        OSString *device = OSString::withCString("zhiyu-battmgr");\n'
        '        OSString *manufacturer = OSString::withCString("Lenovo");',
        "PowerSource.cpp Lenovo battery branding",
    )
    gen_ps_cpp = write_text_if_changed(gen / "PowerSource.cpp", ps_cpp)

    gen_smc_cpp = write_text_if_changed(gen / "AppleSMCBridge.cpp", (power_dir / "AppleSMCBridge.cpp").read_text())

    pwr_cpp = (power_dir / "ZhiyuPower.cpp").read_text()
    pwr_cpp = replace_exact(
        pwr_cpp,
        "static void charge(uint64_t now) {\n",
        "static void charge(uint64_t now) {\n"
        "    // Lenovo zhiyu ADSP charger firmware manages charging autonomously; stay read-only observer.\n"
        "    (void)now;\n"
        "    return;\n",
        "ZhiyuPower.cpp disable OPLUS ChargeModel writes",
    )
    pwr_cpp = replace_exact(
        pwr_cpp,
        "    bool verify = c.stage == Sm8750ContractVerify && !c.wire && !c.in_flight && !(c.features & 16u);",
        "    // Lenovo standard Qualcomm UCSI does not implement OnePlus ERHAI_READ_PDOS; never block UCSI/battery pump on verify.\n"
        "    bool verify = false;",
        "ZhiyuPower.cpp skip OPLUS ERHAI_READ_PDOS without deadlocking UCSI/battery pump",
    )
    pwr_cpp = (
        pwr_cpp.replace("org.erhai.driver.ErhaiPower", "org.zhiyu.driver.Power")
        .replace("ErhaiPower:", "ZhiyuPower:")
        .replace("ErhaiPower", "ZhiyuPower")
    )
    gen_pwr_cpp = write_text_if_changed(gen / "ZhiyuPower.cpp", pwr_cpp)

    spec = json.loads((power_dir / "ZhiyuPower.json").read_text())
    spec["name"] = "ZhiyuPower"
    spec["bundle"] = "org.zhiyu.driver.Power"
    spec["libraries"].pop("org.erhai.driver.ErhaiAdsp")
    spec["libraries"]["org.zhiyu.driver.Adsp"] = "1.0.0"
    p = spec["personalities"].pop("ErhaiPower")
    p["CFBundleIdentifier"] = "org.zhiyu.driver.Power"
    p["IOClass"] = "ZhiyuPower"
    p["IOProviderClass"] = "ZhiyuAdsp"
    p["IOMatchCategory"] = "ZhiyuPower"
    spec["personalities"]["ZhiyuPower"] = p

    return kb.compile_driver(
        "ZhiyuPower",
        [gen_pwr_cpp, gen_smc_cpp, gen_ps_cpp, gen_bm_c, adsp_dir / "PortEvents.c"],
        includes=[gen, adsp_dir, DRIVERS / "common/privilege"],
        defines=["U:TARGET_OS_OSX", "TARGET_OS_OSX=1"],
        descriptor=spec,
        out_root=KEXT_OUT,
    )


def build_native_ufs() -> Path:
    ufs_dir = DRIVERS / "soc/ufs"
    gen = GEN_SRC / "ufs"
    gen.mkdir(parents=True, exist_ok=True)

    # Copy all UFS headers into gen/ (ufs_dir excluded from includes to prevent header shadowing).
    for hdr in sorted(ufs_dir.glob("*.h")):
        text = hdr.read_text()
        if hdr.name == "RootPower.h":
            text = replace_exact(
                text,
                "static constexpr uint32_t kAhitDefaultMs = 150;",
                "// Align Auto-Hibern8 idle timer with Android ufs-qcom (10 ms -> AHIT 0xc0a).\n"
                "static constexpr uint32_t kAhitDefaultMs = 10;",
                "RootPower.h 10 ms Android Auto-Hibern8 timer",
            )
            text = replace_exact(
                text,
                'static_assert (ufsAhitEncode (kAhitDefaultMs) == 0xc96U, "Linux ufshcd.c 150 ms default");',
                'static_assert (ufsAhitEncode (kAhitDefaultMs) == 0xc0aU, "Android ufs-qcom 10 ms default");',
                "RootPower.h update default AHIT assert",
            )
            text = replace_exact(
                text,
                '  static_assert (ahit == 0xc96U, "Linux ufshcd.c 150 ms default");',
                '  static_assert (ahit == 0xc0aU, "Android ufs-qcom 10 ms default");',
                "RootPower.h update runtime AHIT assert",
            )
            text = replace_exact(
                text,
                "  gPower.ahitRuntime = ahit;\n"
                "  hostAutoHibern8Notify (true);",
                "  // Linux ufs-qcom.c ufs_qcom_link_startup_post_change(): enable hardware clock auto-gating in Hibern8\n"
                "  // (UFS_AH8_CFG 0xFC |= UFS_HW_CLK_CTRL_EN 0x3C: SYS/ICE/UNIPRO/AUX clock req gating).\n"
                "  const uint32_t ah8Before = read32 (gHost.hc, 0xfc);\n"
                "  hostWrite (0xfc, ah8Before | 0x3cu);\n"
                "  const uint32_t ah8After = read32 (gHost.hc, 0xfc);\n"
                '  hostPowerLog ("auto-hibernate: UFS_AH8_CFG %08x -> %08x (HW_CLK_CTRL_EN)", ah8Before, ah8After);\n'
                "  gPower.ahitRuntime = ahit;\n"
                "  hostAutoHibern8Notify (true);",
                "RootPower.h enable UFS_HW_CLK_CTRL_EN in UFS_AH8_CFG",
            )
        elif hdr.name == "RootLayout.h":
            text = replace_exact(
                text,
                "  PartitionRange nvram;                   // macos_nvram, the boot guard counters (boot_guard.h); zero when absent or duplicated\n",
                "  PartitionRange nvram;                   // macos_nvram, the boot guard counters (boot_guard.h); zero when absent or duplicated\n"
                "  PartitionRange persist;                 // Android persist (ext4, read-only factory Wi-Fi/BT MACs); zero when absent or duplicated\n",
                "RootLayout.h add persist range",
            )
            text = replace_exact(
                text,
                "  unsigned nvrams = 0;\n",
                "  unsigned nvrams = 0;\n"
                "  unsigned persists = 0;\n",
                "RootLayout.h track persist count",
            )
            text = replace_exact(
                text,
                "    if (!memcmp (entry, nvramType, sizeof (nvramType)) && !strcmp (label, BOOT_GUARD_PART_NAME)) {\n"
                "      layout->nvram = { entryFirst, entryLast };\n"
                "      ++nvrams;\n"
                "      continue;\n"
                "    }\n",
                "    if (!memcmp (entry, nvramType, sizeof (nvramType)) && !strcmp (label, BOOT_GUARD_PART_NAME)) {\n"
                "      layout->nvram = { entryFirst, entryLast };\n"
                "      ++nvrams;\n"
                "      continue;\n"
                "    }\n"
                '    if (!strcmp (label, "persist")) {\n'
                "      layout->persist = { entryFirst, entryLast };\n"
                "      ++persists;\n"
                "      continue;\n"
                "    }\n",
                "RootLayout.h capture persist partition",
            )
            text = replace_exact(
                text,
                "  if (nvrams != 1) layout->nvram = {};\n",
                "  if (nvrams != 1) layout->nvram = {};\n"
                "  if (persists != 1) layout->persist = {};\n",
                "RootLayout.h clear duplicate persist",
            )
        write_text_if_changed(gen / hdr.name, text)

    cpp = (ufs_dir / "NativeUfs.cpp").read_text()
    cpp = replace_exact(cpp, "#include <libkern/crypto/sha2.h>\n", "", "NativeUfs.cpp drop unused sha2.h")
    cpp = replace_exact(
        cpp,
        '#include "../../common/block-io/DiskIdentity.h"\n',
        '#include "DiskIdentity.h"\n',
        "NativeUfs.cpp flat DiskIdentity.h include",
    )
    cpp = replace_exact(
        cpp,
        '#include "../../../boot/guard/boot_guard.h"\n',
        '#include "boot_guard.h"\n',
        "NativeUfs.cpp flat boot_guard.h include",
    )
    cpp = replace_exact(
        cpp,
        "#include <IOKit/IOPlatformExpert.h>\n",
        "#include <IOKit/IOPlatformExpert.h>\n"
        "#include <IOKit/IODeviceTreeSupport.h>\n"
        '#include "PersistMac.h"\n'
        '#include "UfsDdrVote.h"\n'
        '#include <Sm8750Bandwidth.h>\n',
        "NativeUfs.cpp include IODeviceTreeSupport, PersistMac, and UfsDdrVote",
    )
    persist_helper = """
// Read-only factory Wi-Fi/BT MAC lookup from Android `persist` (ext4).
// Falls back cleanly to shim's SMEM-derived MACs when disabled, absent, or unreadable.
namespace {
struct PersistReadCtx {
  uint64_t first;
  uint64_t count;
};
static bool persistReadBlock4k (void *raw, uint64_t rel4k, uint8_t dst[4096])
{
  const auto *ctx = static_cast<const PersistReadCtx *> (raw);
  if (!ctx || rel4k >= ctx->count) return false;
  const uint64_t lba = ctx->first + rel4k;
  if (!ufsRangeFitsRead10 (lba, 1U)) return false;
  return hostRead4k (0, lba, 1, dst) == kIOReturnSuccess;
}
}
static void applyPersistMacs (const PartitionRange &persist)
{
  uint32_t enabled = 1U;
  if (PE_parse_boot_argn ("zhiyu-persist-mac", &enabled, sizeof (enabled)) && enabled == 0U) {
    IOLog ("NativeUfs: persist MAC lookup disabled (zhiyu-persist-mac=0)\\n");
    return;
  }
  if (!persist.first || persist.last < persist.first) {
    IOLog ("NativeUfs: persist partition absent or duplicated; keeping shim MACs\\n");
    return;
  }
  const uint64_t count = persist.last - persist.first + 1ULL;
  auto *scratch = static_cast<zhiyu_persist::Scratch *> (IOMallocZero (sizeof (zhiyu_persist::Scratch)));
  if (!scratch) {
    IOLog ("NativeUfs: persist scratch alloc failed; keeping shim MACs\\n");
    return;
  }
  PersistReadCtx ctx = { persist.first, count };
  zhiyu_persist::PersistMacResult res = {};
  const bool found = zhiyu_persist::readPersistMacs (count, persistReadBlock4k, &ctx, scratch, &res);
  IOFree (scratch, sizeof (zhiyu_persist::Scratch));
  IOLog ("NativeUfs: persist scan LUN0 LBA %llu..%llu -> %s (wifi=%d src=%s bt=%d)\\n",
         persist.first, persist.last, res.status ? res.status : "?",
         res.hasWifi ? 1 : 0, res.wifiFromFile ? "file" : "bt+1", res.hasBt ? 1 : 0);
  if (!found) return;

  if (res.hasWifi) {
    bool chosenOk = false;
    if (IORegistryEntry *chosen = IORegistryEntry::fromPath ("/chosen", gIODTPlane)) {
      chosenOk = chosen->setProperty ("mac-address-wifi0", res.wifiMac, 6);
      chosen->release ();
    }
    bool nvramOk = false;
    if (IORegistryEntry *options = IORegistryEntry::fromPath ("/options", gIODTPlane)) {
      if (OSData *rom = OSData::withBytes (res.wifiMac, 6)) {
        nvramOk = options->setProperty ("4D1EDE05-38C7-4A6A-9CC6-4BCCA8B38C14:ROM", rom);
        rom->release ();
      }
      options->release ();
    }
    IOLog ("NativeUfs: persist Wi-Fi MAC applied (%02x:%02x:%02x:%02x:%02x:%02x, src=%s, chosen=%s, nvram-rom=%s)\\n",
           res.wifiMac[0], res.wifiMac[1], res.wifiMac[2], res.wifiMac[3], res.wifiMac[4], res.wifiMac[5],
           res.wifiFromFile ? "file" : "bt+1", chosenOk ? "ok" : "FAILED", nvramOk ? "ok" : "FAILED");
  }

  if (res.hasBt) {
    bool applied = false;
    bool keptOverride = false;
    if (IORegistryEntry *btNode = IORegistryEntry::fromPath ("/arm-io/sm8750-bt", gIODTPlane)) {
      OSData *existing = OSDynamicCast (OSData, btNode->getProperty ("bt-address"));
      if (existing && existing->getLength () == 6) {
        keptOverride = true;
      } else {
        applied = btNode->setProperty ("bt-address", res.btMac, 6);
      }
      btNode->release ();
    }
    if (keptOverride) {
      IOLog ("NativeUfs: persist BT MAC skipped (existing /arm-io/sm8750-bt bt-address kept)\\n");
    } else {
      IOLog ("NativeUfs: persist BT MAC %s (%02x:%02x:%02x:%02x:%02x:%02x)\\n",
             applied ? "applied" : "FAILED (no /arm-io/sm8750-bt node)",
             res.btMac[0], res.btMac[1], res.btMac[2], res.btMac[3], res.btMac[4], res.btMac[5]);
    }
  }
}

"""
    cpp = replace_exact(
        cpp,
        "bool NativeUfs::startRoot (IOService *provider)\n",
        persist_helper + "bool NativeUfs::startRoot (IOService *provider)\n",
        "NativeUfs.cpp add applyPersistMacs helper",
    )
    cpp = replace_exact(
        cpp,
        "  gStoreGeometry = { layout.gptEntriesLba, layout.gptHeaderCrc, layout.gptEntriesCrc, layout.gptEntryCount };\n",
        "  gStoreGeometry = { layout.gptEntriesLba, layout.gptHeaderCrc, layout.gptEntriesCrc, layout.gptEntryCount };\n"
        "  applyPersistMacs (layout.persist);\n",
        "NativeUfs.cpp invoke applyPersistMacs in startRoot",
    )
    perf_ext = r"""static IOReturn hostQueryDeviceDesc (uint8_t *out, uint32_t maxLen, uint32_t *gotLen, uint32_t *rspCode)
{
  *gotLen = 0;
  *rspCode = 0xffff;
  const UfsSlot slot = ufsSlot (0);
  if (!hostClearUcd (slot)) return kIOReturnNotReady;
  uint8_t *ucd = slot.ucd;
  ucd[0] = 0x16; /* QUERY REQUEST */
  ucd[3] = 1;
  ucd[5] = 0x01; /* standard read request */
  ucd[12] = 0x01; /* READ DESCRIPTOR */
  ucd[13] = 0x00; /* Device Descriptor */
  ucd[18] = uint8_t (maxLen >> 8);
  ucd[19] = uint8_t (maxLen & 0xff);
  uint32_t ocs = 0xf;
  IOReturn st = hostSubmit (slot, 0, 0, 200000, &ocs);
  if (st != kIOReturnSuccess) return st;
  st = hostResponseHeader (slot, 0x36, 0, 1);
  if (st != kIOReturnSuccess) return st;
  const uint8_t *rsp = ucd + kRspOffset;
  *rspCode = rsp[6];
  if (rsp[6] != 0) return kIOReturnError;
  const uint32_t segLen = (uint32_t (rsp[10]) << 8) | rsp[11];
  const uint32_t n = segLen < maxLen ? segLen : maxLen;
  if (n) memcpy (out, rsp + 32, n);
  *gotLen = n;
  return kIOReturnSuccess;
}

static void perfLinkLine (void)
{
  static const uint16_t kAttr[] = { 0x1568, 0x1560, 0x1561, 0x1583, 0x1580, 0x1581, 0x1571, 0x156a, 0x1569, 0x1584 };
  uint32_t v[sizeof (kAttr) / sizeof (kAttr[0])];
  for (unsigned i = 0; i < sizeof (kAttr) / sizeof (kAttr[0]); ++i)
    if (!native_ufs_dme_get (kAttr[i], 0, &v[i])) v[i] = 0xffffffffU;
  IOLog ("NativeUfs: perf link: tx gear %u lanes %u of %u, rx gear %u lanes %u of %u, pwrmode %02x (rx<<4|tx: 1 fast, 2 slow, 4 fastauto,"
         " 5 slowauto), hs series %u (1 A, 2 B), termination tx %u rx %u; ahit %08x; slots %u, list mode %u, zero copy %d, dma limit %llx\n",
         v[0], v[1], v[2], v[3], v[4], v[5], v[6], v[7], v[8], v[9], read32 (gHost.hc, 0x18), native_ufs_slots, native_ufs_list_mode,
         gZeroCopy ? 1 : 0, static_cast<unsigned long long> (gDmaLimit));

  static const uint16_t kCapAttr[] = { 0x1587, 0x1520, 0x1540, 0x15d4, 0x155e };
  uint32_t cv[sizeof (kCapAttr) / sizeof (kCapAttr[0])];
  for (unsigned i = 0; i < sizeof (kCapAttr) / sizeof (kCapAttr[0]); ++i)
    if (!native_ufs_dme_get (kCapAttr[i], 0, &cv[i])) cv[i] = 0xffffffffU;
  IOLog ("NativeUfs: perf caps: max_rx_hs_gear=%u avail_tx_lanes=%u avail_rx_lanes=%u adapt=%u tx_lcc=%u hc_sys1clk=%08x unipro_cfg=%08x ah8_cfg=%08x\n",
         cv[0], cv[1], cv[2], cv[3], cv[4], read32 (gHost.hc, 0xc0), read32 (gHost.hc, 0xf8), read32 (gHost.hc, 0xfc));

  {
    OSSharedPtr<IOMemoryMap> gccMap;
    uintptr_t gcc = mapPhys (GCC_BASE + 0x77000, 0x1000, gccMap);
    if (gcc) {
      auto decodeKhz = [] (uint32_t cfg, bool isAux) -> uint32_t {
        const uint32_t sel = (cfg >> 8) & 7u;
        const uint32_t hdiv = cfg & 0x1fu;
        const uint32_t parentKhz = isAux ? 19200u : (sel == 0u ? 19200u : sel == 1u ? 600000u : sel == 5u ? 806000u : sel == 6u ? 300000u : 0u);
        return parentKhz ? (parentKhz * 2u) / (hdiv + 1u) : 0u;
      };
      const uint32_t axiCmd = read32 (gcc, 0x034), axiCfg = read32 (gcc, 0x038);
      const uint32_t iceCmd = read32 (gcc, 0x08c), iceCfg = read32 (gcc, 0x090);
      const uint32_t uniCmd = read32 (gcc, 0x0a4), uniCfg = read32 (gcc, 0x0a8);
      const uint32_t auxCmd = read32 (gcc, 0x0c0), auxCfg = read32 (gcc, 0x0c4);
      IOLog ("NativeUfs: perf gcc: axi=%08x/%08x(%u kHz) ice=%08x/%08x(%u kHz) unipro=%08x/%08x(%u kHz) aux=%08x/%08x(%u kHz)\n",
             axiCmd, axiCfg, decodeKhz (axiCfg, false), iceCmd, iceCfg, decodeKhz (iceCfg, false),
             uniCmd, uniCfg, decodeKhz (uniCfg, false), auxCmd, auxCfg, decodeKhz (auxCfg, true));
    }
  }

  uint8_t desc[0x59] = {};
  uint32_t descLen = 0, rspCode = 0;
  const IOReturn drc = hostQueryDeviceDesc (desc, sizeof (desc), &descLen, &rspCode);
  if (drc == kIOReturnSuccess && descLen >= 0x59) {
    const uint32_t spec = (uint32_t (desc[0x10]) << 8) | desc[0x11];
    const uint32_t extFeat = loadBe32 (desc + 0x4f);
    const uint32_t sharedAlloc = loadBe32 (desc + 0x55);
    IOLog ("NativeUfs: perf devdesc: bLength=0x%02x spec=0x%04x extFeat=0x%08x wb_sup=%u wb_presrv=%u wb_type=%u wb_shared_alloc=%u\n",
           desc[0], spec, extFeat, (extFeat >> 8) & 1u, desc[0x53], desc[0x54], sharedAlloc);
  } else {
    IOLog ("NativeUfs: perf devdesc: rc=%#x rsp=%#x len=%u\n", drc, rspCode, descLen);
  }
  uint32_t wbEn = 0xee, wbFlushEn = 0xee, wbFlushHib = 0xee;
  const IOReturn fe0 = hostQueryRead (0x05, 0x0e, &wbEn);
  const IOReturn fe1 = hostQueryRead (0x05, 0x0f, &wbFlushEn);
  const IOReturn fe2 = hostQueryRead (0x05, 0x10, &wbFlushHib);
  uint32_t wbFlushSt = 0xffffffffu, wbAvail = 0xffffffffu, wbLife = 0xffffffffu, wbCurr = 0xffffffffu;
  const IOReturn ae0 = hostQueryRead (0x03, 0x1c, &wbFlushSt);
  const IOReturn ae1 = hostQueryRead (0x03, 0x1d, &wbAvail);
  const IOReturn ae2 = hostQueryRead (0x03, 0x1e, &wbLife);
  const IOReturn ae3 = hostQueryRead (0x03, 0x1f, &wbCurr);
  IOLog ("NativeUfs: perf wb: en=%u(rc=%#x) flush_en=%u(rc=%#x) flush_hib=%u(rc=%#x) flush_st=%u(rc=%#x) avail=%u(rc=%#x) life=%u(rc=%#x) curr=%u(rc=%#x)\n",
         wbEn, fe0, wbFlushEn, fe1, wbFlushHib, fe2, wbFlushSt, ae0, wbAvail, ae1, wbLife, ae2, wbCurr, ae3);
}"""
    orig_perf = (
        "static void perfLinkLine (void)\n"
        "{\n"
        "  static const uint16_t kAttr[] = { 0x1568, 0x1560, 0x1561, 0x1583, 0x1580, 0x1581, 0x1571, 0x156a, 0x1569, 0x1584 };\n"
        "  uint32_t v[sizeof (kAttr) / sizeof (kAttr[0])];\n"
        "  for (unsigned i = 0; i < sizeof (kAttr) / sizeof (kAttr[0]); ++i)\n"
        "    if (!native_ufs_dme_get (kAttr[i], 0, &v[i])) v[i] = 0xffffffffU;\n"
        '  IOLog ("NativeUfs: perf link: tx gear %u lanes %u of %u, rx gear %u lanes %u of %u, pwrmode %02x (rx<<4|tx: 1 fast, 2 slow, 4 fastauto,"\n'
        '         " 5 slowauto), hs series %u (1 A, 2 B), termination tx %u rx %u; ahit %08x; slots %u, list mode %u, zero copy %d, dma limit %llx\\n",\n'
        "         v[0], v[1], v[2], v[3], v[4], v[5], v[6], v[7], v[8], v[9], read32 (gHost.hc, 0x18), native_ufs_slots, native_ufs_list_mode,\n"
        "         gZeroCopy ? 1 : 0, static_cast<unsigned long long> (gDmaLimit));\n"
        "}"
    )
    cpp = replace_exact(cpp, orig_perf, perf_ext, "NativeUfs.cpp extend perfLinkLine telemetry")
    cpp = replace_exact(
        cpp,
        "static void hostCpuQosTimerFn (thread_call_param_t, thread_call_param_t)\n"
        "{\n"
        "  if (gCpuQosLock) ufsCpuQosTimer (gCpuQosPort, gCpuQos);\n"
        "}\n"
        "static void hostCpuQosBegin (void)\n"
        "{\n"
        "  if (gCpuQosLock) ufsCpuQosBegin (gCpuQosPort, gCpuQos);\n"
        "}\n"
        "static void hostCpuQosEnd (void)\n"
        "{\n"
        "  if (gCpuQosLock) ufsCpuQosEnd (gCpuQosPort, gCpuQos);\n"
        "}\n"
        "static void hostCpuQosQuiesce (void)\n"
        "{\n"
        "  if (gCpuQosLock) ufsCpuQosQuiesce (gCpuQosPort, gCpuQos);\n"
        "}\n"
        "static void hostCpuQosResume (void)\n"
        "{\n"
        "  if (gCpuQosLock) ufsCpuQosResume (gCpuQosPort, gCpuQos);\n"
        "}\n",
        "static void hostCpuQosTimerFn (thread_call_param_t, thread_call_param_t)\n"
        "{\n"
        "  if (gCpuQosLock) ufsCpuQosTimer (gCpuQosPort, gCpuQos);\n"
        "}\n"
        "static UfsDdrVote gUfsDdr;\n"
        "static IOSimpleLock *gUfsDdrLock = nullptr;\n"
        "static thread_call_t gUfsDdrTimerCall = nullptr;\n"
        "static volatile uint32_t gUfsDdrCurrentKbps = 0;\n"
        "static inline uint64_t ufsDdrLingerTicks (void)\n"
        "{\n"
        "  uint64_t abs = 0;\n"
        "  clock_interval_to_absolutetime_interval (gUfsDdr.lingerUs, kMicrosecondScale, &abs);\n"
        "  return abs;\n"
        "}\n"
        "static void ufsDdrApplyAction (const UfsDdrAction &a)\n"
        "{\n"
        "  if (a.cancelTimer && gUfsDdrTimerCall) thread_call_cancel (gUfsDdrTimerCall);\n"
        "  if (a.armTimer && gUfsDdrTimerCall) thread_call_enter_delayed (gUfsDdrTimerCall, mach_absolute_time () + a.delayTicks);\n"
        "  if (a.notify) {\n"
        "    sm8750_bandwidth (SM8750_BANDWIDTH_STORAGE, 0, __atomic_load_n (&gUfsDdrCurrentKbps, __ATOMIC_ACQUIRE));\n"
        "  }\n"
        "}\n"
        "static void hostUfsDdrTimerFn (thread_call_param_t, thread_call_param_t)\n"
        "{\n"
        "  if (!gUfsDdrLock) return;\n"
        "  const uint64_t linger = ufsDdrLingerTicks ();\n"
        "  IOInterruptState st = IOSimpleLockLockDisableInterrupt (gUfsDdrLock);\n"
        "  const UfsDdrAction a = gUfsDdr.timerLocked (mach_absolute_time (), linger);\n"
        "  __atomic_store_n (&gUfsDdrCurrentKbps, gUfsDdr.currentKbps, __ATOMIC_RELEASE);\n"
        "  IOSimpleLockUnlockEnableInterrupt (gUfsDdrLock, st);\n"
        "  ufsDdrApplyAction (a);\n"
        "}\n"
        "static void hostUfsDdrBegin (void)\n"
        "{\n"
        "  if (!gUfsDdrLock) return;\n"
        "  IOInterruptState st = IOSimpleLockLockDisableInterrupt (gUfsDdrLock);\n"
        "  const UfsDdrAction a = gUfsDdr.beginLocked ();\n"
        "  __atomic_store_n (&gUfsDdrCurrentKbps, gUfsDdr.currentKbps, __ATOMIC_RELEASE);\n"
        "  IOSimpleLockUnlockEnableInterrupt (gUfsDdrLock, st);\n"
        "  ufsDdrApplyAction (a);\n"
        "}\n"
        "static void hostUfsDdrEnd (void)\n"
        "{\n"
        "  if (!gUfsDdrLock) return;\n"
        "  const uint64_t linger = ufsDdrLingerTicks ();\n"
        "  IOInterruptState st = IOSimpleLockLockDisableInterrupt (gUfsDdrLock);\n"
        "  const UfsDdrAction a = gUfsDdr.endLocked (mach_absolute_time (), linger);\n"
        "  __atomic_store_n (&gUfsDdrCurrentKbps, gUfsDdr.currentKbps, __ATOMIC_RELEASE);\n"
        "  IOSimpleLockUnlockEnableInterrupt (gUfsDdrLock, st);\n"
        "  ufsDdrApplyAction (a);\n"
        "}\n"
        "static void hostUfsDdrQuiesce (void)\n"
        "{\n"
        "  if (!gUfsDdrLock) return;\n"
        "  IOInterruptState st = IOSimpleLockLockDisableInterrupt (gUfsDdrLock);\n"
        "  const UfsDdrAction a = gUfsDdr.quiesceLocked ();\n"
        "  __atomic_store_n (&gUfsDdrCurrentKbps, gUfsDdr.currentKbps, __ATOMIC_RELEASE);\n"
        "  IOSimpleLockUnlockEnableInterrupt (gUfsDdrLock, st);\n"
        "  ufsDdrApplyAction (a);\n"
        "}\n"
        "static void hostUfsDdrResume (void)\n"
        "{\n"
        "  if (!gUfsDdrLock) return;\n"
        "  IOInterruptState st = IOSimpleLockLockDisableInterrupt (gUfsDdrLock);\n"
        "  const UfsDdrAction a = gUfsDdr.resumeLocked ();\n"
        "  __atomic_store_n (&gUfsDdrCurrentKbps, gUfsDdr.currentKbps, __ATOMIC_RELEASE);\n"
        "  IOSimpleLockUnlockEnableInterrupt (gUfsDdrLock, st);\n"
        "  ufsDdrApplyAction (a);\n"
        "}\n"
        "static void hostCpuQosBegin (void)\n"
        "{\n"
        "  hostUfsDdrBegin ();\n"
        "  if (gCpuQosLock) ufsCpuQosBegin (gCpuQosPort, gCpuQos);\n"
        "}\n"
        "static void hostCpuQosEnd (void)\n"
        "{\n"
        "  if (gCpuQosLock) ufsCpuQosEnd (gCpuQosPort, gCpuQos);\n"
        "  hostUfsDdrEnd ();\n"
        "}\n"
        "static void hostCpuQosQuiesce (void)\n"
        "{\n"
        "  hostUfsDdrQuiesce ();\n"
        "  if (gCpuQosLock) ufsCpuQosQuiesce (gCpuQosPort, gCpuQos);\n"
        "}\n"
        "static void hostCpuQosResume (void)\n"
        "{\n"
        "  if (gCpuQosLock) ufsCpuQosResume (gCpuQosPort, gCpuQos);\n"
        "  hostUfsDdrResume ();\n"
        "}\n",
        "NativeUfs.cpp wire dynamic UFS DDR vote hooks",
    )
    cpp = replace_exact(
        cpp,
        "  if (!gCpuQosLock) gCpuQosLock = IOSimpleLockAlloc ();\n"
        "  if (!gCpuQosCall) gCpuQosCall = thread_call_allocate_with_priority (hostCpuQosTimerFn, nullptr, THREAD_CALL_PRIORITY_KERNEL);\n",
        "  if (!gCpuQosLock) gCpuQosLock = IOSimpleLockAlloc ();\n"
        "  if (!gCpuQosCall) gCpuQosCall = thread_call_allocate_with_priority (hostCpuQosTimerFn, nullptr, THREAD_CALL_PRIORITY_KERNEL);\n"
        "  if (!gUfsDdrLock) {\n"
        "    static constexpr uint32_t kDdrTable[12] = {\n"
        "      0, 781250, 2136718, 5285156, 6074218, 6671875,\n"
        "      8171875, 10687500, 12449218, 14398437, 16500000, 18597656,\n"
        "    };\n"
        "    uint32_t lvl = 11U;\n"
        '    (void) PE_parse_boot_argn ("zhiyu-ufs-ddr-level", &lvl, sizeof (lvl));\n'
        "    if (lvl > 11U) lvl = 11U;\n"
        "    gUfsDdr.voteKbps = kDdrTable[lvl];\n"
        "    gUfsDdrLock = IOSimpleLockAlloc ();\n"
        '    IOLog ("NativeUfs: dynamic DDR vote configured: level %u (%u kB/s, linger %u ms)\\n",\n'
        "           lvl, gUfsDdr.voteKbps, gUfsDdr.lingerUs / 1000U);\n"
        "  }\n"
        "  if (!gUfsDdrTimerCall)\n"
        "    gUfsDdrTimerCall = thread_call_allocate_with_priority (hostUfsDdrTimerFn, nullptr, THREAD_CALL_PRIORITY_KERNEL);\n",
        "NativeUfs.cpp initialize dynamic UFS DDR vote lock and timer",
    )
    cpp = replace_exact(
        cpp,
        '  if (!PE_parse_boot_argn ("native-ufs-suspend", &gPowerArg, sizeof (gPowerArg)) || gPowerArg != 1) gPowerArg = 0;\n',
        '  gPowerArg = 1;\n'
        '  if (PE_parse_boot_argn ("native-ufs-suspend", &gPowerArg, sizeof (gPowerArg)) && gPowerArg != 1) gPowerArg = 0;\n',
        "NativeUfs.cpp default native-ufs-suspend=1",
    )
    gen_cpp = write_text_if_changed(gen / "NativeUfs.cpp", cpp)

    spec = json.loads((ufs_dir / "NativeUfs.json").read_text())
    spec["libraries"]["org.erhai.driver.ARMPlatformStandIn"] = "1.0.0"
    spec["libraries"]["org.erhai.driver.Sm8750Gpu"] = "1.0.0"
    return kb.compile_driver(
        "NativeUfs",
        [gen_cpp],
        includes=[gen, ROOT / "drivers/ufs", DRIVERS / "common/block-io", DRIVERS_V016 / "common/include", ROOT / "boot/guard"],
        defines=["U:TARGET_OS_OSX", "TARGET_OS_OSX=1", "NATIVE_UFS_DATA_WRITES=1"],
        descriptor=spec,
        out_root=KEXT_OUT,
    )


def build_sm8750_thermal(board_path: Path) -> Path:
    therm_dir = DRIVERS / "soc/thermal"
    gen = GEN_SRC / "thermal"
    gen.mkdir(parents=True, exist_ok=True)

    subprocess.run(
        [sys.executable, str(therm_dir / "board-header.py"), str(board_path), str(gen / "ZhiyuThermalConnectors.h")],
        check=True,
    )

    # Copy all thermal headers and .inc files into gen/ (therm_dir excluded from includes).
    for f in sorted(list(therm_dir.glob("*.h")) + list(therm_dir.glob("*.inc"))):
        text = f.read_text()
        if f.name == "ZhiyuThermalBoard.h":
            text = replace_exact(
                text,
                "constexpr Trip tsensHot{120000, 5000}, cpuPassive{118000, 8000}, gpuPassive{105000, 5000};\n"
                "constexpr Trip xoPassive0{88000, 8000}, xoPassive1{90000, 10000}, xoHot{100000, 0};\n"
                "constexpr int criticalMilliC = 125000;\n"
                "// polling-delay-passive: sm8750-erhai.dts cpu-*-*-thermal and xo-thermal, stock vendor_boot DTB gpuss-0..7.\n"
                "constexpr unsigned cpuPollMs = 250, gpuPollMs = 4, xoPollMs = 5000;\n"
                "constexpr unsigned xoGpuLowerState = 5;",
                "// Lenovo TB378FC (zhiyu) thermal envelope (aligned with SM8750 3nm die limits & erhai):\n"
                "//  - cpu/gpu passive: 112/7 C and 105/5 C (below 125 C critical; avoids 92 C mid-benchmark collapse)\n"
                "//  - xo-therm (0x14d): 85/8 C, 88/10 C, hot 98 C\n"
                "//  - skin (pm8550_ap_therm, 0x144): PCB protection 65/5 C & 70/5 C (hot 75 C, lowerState 2)\n"
                "constexpr Trip tsensHot{120000, 5000}, cpuPassive{112000, 7000}, gpuPassive{105000, 5000};\n"
                "constexpr Trip xoPassive0{85000, 8000}, xoPassive1{88000, 10000}, xoHot{98000, 0};\n"
                "constexpr Trip skinPassive0{65000, 5000}, skinPassive1{70000, 5000}, skinHot{75000, 5000};\n"
                "constexpr int criticalMilliC = 125000;\n"
                "constexpr unsigned cpuPollMs = 250, gpuPollMs = 4, xoPollMs = 5000, skinPollMs = 2000;\n"
                "constexpr unsigned xoGpuLowerState = 5, skinLowerState = 2;",
                "ZhiyuThermalBoard.h Lenovo trips and skin zone",
            )
            text = replace_exact(
                text,
                'constexpr ChannelDesc xo={"xo","xo-therm","xo",0x44,Gen::gen3,1360,200,Role::board};',
                'constexpr ChannelDesc xo={"xo","pmk8550_xo_therm_cust","xo",0x14d,Gen::gen3,1360,200,Role::board};',
                "ZhiyuThermalBoard.h Lenovo xo channel 0x14d",
            )
            text = replace_exact(
                text,
                'constexpr ChannelDesc skin={"skin","skin-therm","skin",0x144,Gen::gen3,1360,200,Role::board};',
                'constexpr ChannelDesc skin={"skin","pm8550_ap_therm","skin",0x144,Gen::gen3,1360,200,Role::board};',
                "ZhiyuThermalBoard.h Lenovo ap-therm skin label",
            )
        elif f.name == "ThermalEnvelope.h":
            text = replace_exact(
                text,
                "    Zone tsens[4][kTsensSensors]{};\n"
                "    Zone xo{};",
                "    Zone tsens[4][kTsensSensors]{};\n"
                "    Zone xo{};\n"
                "    Zone skin{};",
                "ThermalEnvelope.h add skin zone",
            )
            text = replace_exact(
                text,
                "        xo.hot = erhai::xoHot;\n"
                "        xo.hasHot = true;\n"
                "        xo.pollMs = erhai::xoPollMs;\n"
                "    }",
                "        xo.hot = erhai::xoHot;\n"
                "        xo.hasHot = true;\n"
                "        xo.pollMs = erhai::xoPollMs;\n"
                "        bindPassive(skin, erhai::skinPassive0, kCpu0, kCpu1, kGpu);\n"
                "        bindPassive(skin, erhai::skinPassive1, kCpu0, kCpu1, kGpu);\n"
                "        skin.instances[1][0].lower = erhai::skinLowerState;\n"
                "        skin.instances[1][1].lower = erhai::skinLowerState;\n"
                "        skin.instances[1][2].lower = erhai::skinLowerState;\n"
                "        skin.hot = erhai::skinHot;\n"
                "        skin.hasHot = true;\n"
                "        skin.pollMs = erhai::skinPollMs;\n"
                "    }",
                "ThermalEnvelope.h bind skin cooling trips",
            )
            text = replace_exact(
                text,
                "        if (xo.hotState.reached) return Stage::Serious;",
                "        if (xo.hotState.reached || skin.hotState.reached) return Stage::Serious;",
                "ThermalEnvelope.h skin hot stage",
            )
            text = replace_exact(
                text,
                "        f(xo);\n"
                "    }",
                "        f(xo);\n"
                "        f(skin);\n"
                "    }",
                "ThermalEnvelope.h iterate skin zone",
            )
        elif f.name == "SchedulerCallbacks.inc":
            text = replace_exact(
                text,
                "bool interactiveFloorEligible(const struct perfcontrol_thread_data *thread) {\n"
                "    return thread &&\n"
                "           thread->perfctl_class != PERFCONTROL_CLASS_IDLE &&\n"
                "           thread->perfctl_class != PERFCONTROL_CLASS_BACKGROUND &&\n"
                "           thread->perfctl_class != PERFCONTROL_CLASS_UTILITY;\n"
                "}",
                "bool interactiveFloorEligible(const struct perfcontrol_thread_data *thread) {\n"
                "    return thread &&\n"
                "           (thread->perfctl_class == PERFCONTROL_CLASS_UI ||\n"
                "            thread->perfctl_class == PERFCONTROL_CLASS_ABOVEUI ||\n"
                "            thread->perfctl_class == PERFCONTROL_CLASS_USER_INITIATED);\n"
                "}",
                "SchedulerCallbacks.inc restrict interactive floor to UI classes",
            )
        elif f.name == "Governor.h":
            text = replace_exact(
                text,
                "constexpr uint32_t kInteractiveFloorKhz = 1689600;",
                "constexpr uint32_t kInteractiveFloorKhz = 0;  // zhiyu: avoid periodic WindowServer OPP0<->1.69/1.79 GHz square wave (matches linux-zhiyu d26fb96); real touch/HID still uses inputBoostFloorKhz",
                "Governor.h disable synthetic interactive floor",
            )
            text = replace_exact(
                text,
                "constexpr uint32_t kInputBoostFloorPerfKhz = 2400000;\n"
                "constexpr uint32_t kInputBoostFloorPrimeKhz = 2438400;",
                "// Efficiency-knee input boost floors (aligned with v0.16.0; real demand still ramps to 3.53/4.32 GHz).\n"
                "constexpr uint32_t kInputBoostFloorPerfKhz = 2400000;\n"
                "constexpr uint32_t kInputBoostFloorPrimeKhz = 2438400;",
                "Governor.h restore 2.40/2.44 GHz input boost floors",
            )
            # Keep upstream erhai kMinUpRateLimitUs (500 us) and kUtilOne / 2 (Linux post_init_entity_util_avg)
            # so burst/benchmark worker threads ramp to peak OPP immediately without 95 ms lag.
        write_text_if_changed(gen / f.name, text)

    write_text_if_changed(
        gen / "ThermalXnuPriv.h",
        "// SPDX-License-Identifier: BSD-2-Clause-Patent\n"
        "// Exact XNU 27.3 private KPI declarations from .sources/xnu/osfmk/{arm/machine_routines.h,arm/cpu_topology.h,kern/kern_types.h}\n"
        "#pragma once\n"
        "#include <stdint.h>\n"
        "#include <mach/vm_types.h>\n"
        "#include <sys/sysctl.h>\n"
        "#ifndef RB_HALT\n"
        "#define RB_HALT 0x08\n"
        "#endif\n"
        "#ifndef SYSCTL_NODE_MANUAL\n"
        "#define SYSCTL_NODE_MANUAL SYSCTL_NODE\n"
        "#endif\n"
        "#ifndef SYSCTL_OID_MANUAL\n"
        "#define SYSCTL_OID_MANUAL SYSCTL_OID\n"
        "#endif\n"
        "extern \"C\" {\n"
        "typedef struct perfcontrol_state *perfcontrol_state_t;\n"
        "typedef enum perfcontrol_event {\n"
        "    QUANTUM_EXPIRY = 1,\n"
        "    THREAD_GROUP_UPDATE = 2,\n"
        "    PERFCONTROL_ATTR_UPDATE = 3,\n"
        "    CONTEXT_SWITCH = 10,\n"
        "    IDLE = 11,\n"
        "} perfcontrol_event;\n"
        "typedef enum perfcontrol_class {\n"
        "    PERFCONTROL_CLASS_IDLE = 1,\n"
        "    PERFCONTROL_CLASS_KERNEL = 2,\n"
        "    PERFCONTROL_CLASS_REALTIME = 3,\n"
        "    PERFCONTROL_CLASS_BACKGROUND = 4,\n"
        "    PERFCONTROL_CLASS_UTILITY = 5,\n"
        "    PERFCONTROL_CLASS_NONUI = 6,\n"
        "    PERFCONTROL_CLASS_UI = 7,\n"
        "    PERFCONTROL_CLASS_ABOVEUI = 8,\n"
        "    PERFCONTROL_CLASS_USER_INITIATED = 9,\n"
        "    PERFCONTROL_CLASS_MAX = 10,\n"
        "} perfcontrol_class_t;\n"
        "struct perfcontrol_cpu_counters { uint64_t instructions; uint64_t cycles; };\n"
        "struct perfcontrol_thread_data {\n"
        "    uint32_t energy_estimate_nj;\n"
        "    perfcontrol_class_t perfctl_class;\n"
        "    uint64_t thread_id;\n"
        "    uint64_t thread_group_id;\n"
        "    uint64_t scheduling_latency_at_same_basepri;\n"
        "    void *thread_group_data;\n"
        "    void *perfctl_state;\n"
        "    uint64_t thread_flags_mask;\n"
        "    uint64_t thread_flags;\n"
        "};\n"
        "typedef void (*sched_perfcontrol_csw_t)(perfcontrol_event, uint32_t, uint64_t, uint32_t,\n"
        "    struct perfcontrol_thread_data *, struct perfcontrol_thread_data *,\n"
        "    struct perfcontrol_cpu_counters *, uint64_t *);\n"
        "typedef void (*sched_perfcontrol_state_update_t)(perfcontrol_event, uint32_t, uint64_t, uint32_t,\n"
        "    struct perfcontrol_thread_data *, uint64_t *);\n"
        "#define SCHED_PERFCONTROL_CALLBACKS_VERSION_5 (5)\n"
        "struct sched_perfcontrol_callbacks {\n"
        "    unsigned long version;\n"
        "    void *offcore;\n"
        "    void *context_switch;\n"
        "    void *oncore;\n"
        "    void *max_runnable_latency;\n"
        "    void *work_interval_notify;\n"
        "    void *thread_group_init;\n"
        "    void *thread_group_deinit;\n"
        "    void *deadline_passed;\n"
        "    sched_perfcontrol_csw_t csw;\n"
        "    sched_perfcontrol_state_update_t state_update;\n"
        "    void *thread_group_flags_update;\n"
        "    void *work_interval_ctl;\n"
        "    void *thread_group_blocked;\n"
        "    void *thread_group_unblocked;\n"
        "    void *running_timer_expire;\n"
        "};\n"
        "typedef struct sched_perfcontrol_callbacks *sched_perfcontrol_callbacks_t;\n"
        "void sched_perfcontrol_register_callbacks(sched_perfcontrol_callbacks_t callbacks, unsigned long size_of_state);\n"
        "void sched_perfcontrol_inherit_recommendation_from_tg(perfcontrol_class_t perfctl_class, boolean_t inherit);\n"
        "typedef void (*broadcastFunc)(void *);\n"
        "unsigned int cpu_broadcast_xcall_simple(boolean_t, broadcastFunc, void *);\n"
        "typedef struct ml_topology_cpu {\n"
        "    unsigned int cpu_id;\n"
        "    uint32_t phys_id;\n"
        "    unsigned int cluster_id;\n"
        "    unsigned int die_id;\n"
        "    int cluster_type;\n"
        "    uint32_t l2_access_penalty;\n"
        "    uint32_t l2_cache_size;\n"
        "    uint32_t l2_cache_id;\n"
        "    uint32_t l3_cache_size;\n"
        "    uint32_t l3_cache_id;\n"
        "    vm_offset_t cpu_IMPL_regs;\n"
        "    uint64_t cpu_IMPL_pa;\n"
        "    uint64_t cpu_IMPL_len;\n"
        "    vm_offset_t cpu_UTTDBG_regs;\n"
        "    uint64_t cpu_UTTDBG_pa;\n"
        "    uint64_t cpu_UTTDBG_len;\n"
        "    vm_offset_t coresight_regs;\n"
        "    uint64_t coresight_pa;\n"
        "    uint64_t coresight_len;\n"
        "    unsigned int die_cluster_id;\n"
        "    unsigned int cluster_core_id;\n"
        "    int cpu_pset_id;\n"
        "} ml_topology_cpu_t;\n"
        "typedef struct ml_topology_cluster ml_topology_cluster_t;\n"
        "typedef struct ml_topology_info {\n"
        "    unsigned int version;\n"
        "    unsigned int num_cpus;\n"
        "    unsigned int max_cpu_id;\n"
        "    unsigned int num_clusters;\n"
        "    unsigned int max_cluster_id;\n"
        "    unsigned int max_die_id;\n"
        "    ml_topology_cpu_t *cpus;\n"
        "    ml_topology_cluster_t *clusters;\n"
        "    ml_topology_cpu_t *boot_cpu;\n"
        "    ml_topology_cluster_t *boot_cluster;\n"
        "    unsigned int chip_revision;\n"
        "    unsigned int cluster_types;\n"
        "    unsigned int cluster_type_num_cpus[4];\n"
        "    unsigned int cluster_type_num_clusters[4];\n"
        "    unsigned int cluster_power_down;\n"
        "} ml_topology_info_t;\n"
        "const ml_topology_info_t *ml_get_topology_info(void);\n"
        "}\n",
    )

    cpp = (therm_dir / "Sm8750Thermal.cpp").read_text()
    cpp = replace_exact(
        cpp,
        "#include <sys/reboot.h>",
        '#include "ThermalXnuPriv.h"\n'
        "#include <pexpert/pexpert.h>\n"
        '#include <Sm8750Bandwidth.h>\n'
        '#include "Sm8750CpuBwmon.h"\n'
        "static inline uint32_t zhiyuCpuMemKbps(unsigned domain, uint32_t khz) {\n"
        "    struct Step { uint32_t khz, mhz; };\n"
        "    static constexpr Step kSteps[2][7] = {\n"
        "        {{748800, 547}, {960000, 1353}, {1363200, 1555}, {1785600, 2092}, {2572800, 3187}, {3072000, 3686}, {UINT32_MAX, 4761}},\n"
        "        {{614400, 547}, {1017600, 1353}, {1689600, 2092}, {2246400, 3187}, {2841600, 3686}, {3513600, 4224}, {UINT32_MAX, 4761}},\n"
        "    };\n"
        "    const Step *s = kSteps[domain ? 1 : 0];\n"
        "    while (s->khz < khz) ++s;\n"
        "    return s->mhz * 4000u;\n"
        "}",
        "Sm8750Thermal.cpp include ThermalXnuPriv, pexpert, DDR arbiter, and BWMON",
    )
    cpp = replace_exact(
        cpp,
        "    Region tm[4], shm, mbox, spmi[4];\n"
        "    MmioMap fcSetChanMap[2], fcSetDbMap[2], fcGetMap[2];\n",
        "    Region tm[4], shm, mbox, spmi[4];\n"
        "    MmioMap fcSetChanMap[2], fcSetDbMap[2], fcGetMap[2];\n"
        "    MmioMap bwmonMap[2];\n"
        "    sm8750bwmon::Monitor bwmon[2]{};\n"
        "    sm8750bwmon::CpuDdrPolicy cpuDdrPolicy{};\n"
        "    uint32_t bwmonEnabled = 1, bwmonReadyMask = 0, lastCpuDdrKbps = 0;\n"
        "    uint32_t bwmonPeakKbps[2]{};\n"
        "    uint64_t fastTicks = 0;\n"
        "    void initBwmon();\n"
        "    void pollCpuDdr();\n",
        "Sm8750Thermal.cpp add BWMON and dynamic CPU DDR members",
    )
    cpp = replace_exact(
        cpp,
        "void Sm8750Thermal::poll() {\n",
        "void Sm8750Thermal::initBwmon() {\n"
        '    bwmonEnabled = 1;\n'
        '    (void)PE_parse_boot_argn("zhiyu-cpu-bwmon", &bwmonEnabled, sizeof(bwmonEnabled));\n'
        "    bwmonReadyMask = 0;\n"
        "    if (bwmonEnabled) {\n"
        "        const uint64_t phys[2] = {sm8750bwmon::kCluster0Phys, sm8750bwmon::kCluster1Phys};\n"
        "        for (unsigned i = 0; i < 2; ++i) {\n"
        "            if (!bwmonMap[i].open(phys[i], sm8750bwmon::kSpanBytes)) continue;\n"
        "            sm8750bwmon::Io io{const_cast<void *>(bwmonMap[i].addr),\n"
        "                [](void *p, uint32_t o) { return *reinterpret_cast<volatile uint32_t *>(uintptr_t(p) + o); },\n"
        "                [](void *p, uint32_t o, uint32_t v) { *reinterpret_cast<volatile uint32_t *>(uintptr_t(p) + o) = v; __builtin_arm_dsb(0xf); }};\n"
        "            if (bwmon[i].init(io)) bwmonReadyMask |= 1u << i;\n"
        "        }\n"
        "    }\n"
        '    setProperty("cpu-bwmon-ready", bwmonReadyMask == 3u);\n'
        '    setProperty("cpu-bwmon-mask", bwmonReadyMask, 32);\n'
        '    IOLog("Sm8750Thermal: CPU BWMON enabled=%u readyMask=%#x (cluster0=%d cluster1=%d)\\n",\n'
        "          bwmonEnabled, bwmonReadyMask, (bwmonReadyMask & 1u) ? 1 : 0, (bwmonReadyMask & 2u) ? 1 : 0);\n"
        "}\n"
        "void Sm8750Thermal::pollCpuDdr() {\n"
        "    uint32_t bw[2] = {0, 0};\n"
        "    for (unsigned i = 0; i < 2; ++i) {\n"
        "        if (!(bwmonReadyMask & (1u << i)) || !bwmonMap[i].addr) continue;\n"
        "        sm8750bwmon::Io io{const_cast<void *>(bwmonMap[i].addr),\n"
        "            [](void *p, uint32_t o) { return *reinterpret_cast<volatile uint32_t *>(uintptr_t(p) + o); },\n"
        "            [](void *p, uint32_t o, uint32_t v) { *reinterpret_cast<volatile uint32_t *>(uintptr_t(p) + o) = v; __builtin_arm_dsb(0xf); }};\n"
        "        bw[i] = bwmon[i].pollKbps(io);\n"
        "        if (bw[i] > bwmonPeakKbps[i]) bwmonPeakKbps[i] = bw[i];\n"
        "    }\n"
        "    const uint32_t c0 = __atomic_load_n(&schedState.curKhz[0], __ATOMIC_RELAXED);\n"
        "    const uint32_t c1 = __atomic_load_n(&schedState.curKhz[1], __ATOMIC_RELAXED);\n"
        "    const uint32_t bwVote = cpuDdrPolicy.update(bw[0], bw[1], c0, c1);\n"
        "    const uint32_t f0 = zhiyuCpuMemKbps(0, c0);\n"
        "    const uint32_t f1 = zhiyuCpuMemKbps(1, c1);\n"
        "    sm8750_bandwidth(SM8750_BANDWIDTH_CPU0, 0, bwVote > f0 ? bwVote : f0);\n"
        "    sm8750_bandwidth(SM8750_BANDWIDTH_CPU1, 0, f1);\n"
        "    const uint32_t want = bwVote > (f0 > f1 ? f0 : f1) ? bwVote : (f0 > f1 ? f0 : f1);\n"
        "    if (want != lastCpuDdrKbps) {\n"
        "        lastCpuDdrKbps = want;\n"
        '        setProperty("cpu-ddr-vote-kbps", want, 32);\n'
        "    }\n"
        "}\n"
        "void Sm8750Thermal::poll() {\n"
        "    pollCpuDdr();\n"
        "    if ((fastTicks++ % 5u) != 0u) {\n"
        "        timer->setTimeoutMS(20);\n"
        "        return;\n"
        "    }\n"
        '    setProperty("cpu-bwmon0-kbps", bwmonPeakKbps[0], 32);\n'
        '    setProperty("cpu-bwmon1-kbps", bwmonPeakKbps[1], 32);\n'
        '    setProperty("cpu-ddr-vote-kbps", lastCpuDdrKbps, 32);\n'
        "    bwmonPeakKbps[0] = bwmonPeakKbps[1] = 0;\n",
        "Sm8750Thermal.cpp add 20 ms BWMON/DDR fast poll",
    )
    cpp = replace_exact(
        cpp,
        "    timer->setTimeoutMS(kThermalPeriodMs);\n"
        "}",
        "    timer->setTimeoutMS(20);\n"
        "}",
        "Sm8750Thermal.cpp schedule 20 ms timer period",
    )
    cpp = replace_exact(
        cpp,
        "    for (auto &r : tm) r.close();\n"
        "    for (auto &r : spmi) r.close();\n",
        "    for (unsigned d = 0; d < 2; ++d) bwmonMap[d].close();\n"
        "    bwmonReadyMask = 0;\n"
        "    for (auto &r : tm) r.close();\n"
        "    for (auto &r : spmi) r.close();\n",
        "Sm8750Thermal.cpp close BWMON maps on cleanup",
    )
    cpp = replace_exact(
        cpp,
        "    initAdc();\n"
        '    IOLog("Sm8750Thermal: XO conversion %s\\n", adcReady ? "available" : "unavailable");\n',
        "    initAdc();\n"
        "    initBwmon();\n"
        '    IOLog("Sm8750Thermal: XO conversion %s\\n", adcReady ? "available" : "unavailable");\n',
        "Sm8750Thermal.cpp call initBwmon in startPolling",
    )
    cpp = replace_exact(
        cpp,
        "    if (gpuVote.acceptedKhz) gpuCeiling(0);\n",
        "    if (gpuVote.acceptedKhz) gpuCeiling(0);\n"
        "    sm8750_bandwidth(SM8750_BANDWIDTH_CPU0, 0, 0);\n"
        "    sm8750_bandwidth(SM8750_BANDWIDTH_CPU1, 0, 0);\n",
        "Sm8750Thermal.cpp release CPU DDR vote on stop",
    )
    cpp = replace_exact(
        cpp,
        "        if (adcReady) {\n"
        "            err = adc.convert(adc::skin, reading);\n"
        '            if (err == adc::Err::none) setProperty("skin-mC", uint64_t(uint32_t(reading.milliC)), 32);\n'
        '            else removeProperty("skin-mC");\n'
        "            if (adc.stopped != adc::Err::none) adcReady = false;\n"
        "        }",
        "        if (adcReady) {\n"
        "            err = adc.convert(adc::skin, reading);\n"
        "            if (err == adc::Err::none) {\n"
        "                zones.sample(zones.skin, reading.milliC, nowMs);\n"
        '                setProperty("skin-mC", uint64_t(uint32_t(reading.milliC)), 32);\n'
        '                if (doLog || zones.skin.hotState.reached) IOLog("Sm8750Thermal: skin(ap-therm) %d mC\\n", reading.milliC);\n'
        "            } else {\n"
        '                removeProperty("skin-mC");\n'
        "            }\n"
        "            if (adc.stopped != adc::Err::none) adcReady = false;\n"
        "        }",
        "Sm8750Thermal.cpp feed skin thermistor into thermal envelope",
    )
    gen_cpp = write_text_if_changed(gen / "Sm8750Thermal.cpp", cpp)

    spec = json.loads((therm_dir / "Sm8750Thermal.json").read_text())
    spec["libraries"]["org.erhai.driver.Sm8750Gpu"] = "1.0.0"
    return kb.compile_driver(
        "Sm8750Thermal",
        [gen_cpp],
        includes=[gen, ROOT / "drivers/thermal", DRIVERS_V016 / "common/include"],
        defines=["U:TARGET_OS_OSX", "TARGET_OS_OSX=1"],
        descriptor=spec,
        out_root=KEXT_OUT,
    )


def build_zhiyu_sensor_pack(out_pack: Path) -> None:
    """Build or reuse SSCPACK1 for Lenovo TB378FC (zhiyu) ADSP sensorspd.

    Prefer an existing pack extracted from the stock ZUXOS 9008 super_7.img by
    tools/extract-zuxos-fw.py (zero external repo dependency).
    """
    if out_pack.is_file() and out_pack.read_bytes()[:8] == b"SSCPACK1":
        print(f"[sensors] Reusing existing SSCPACK1 ({out_pack.stat().st_size} bytes) -> {out_pack}")
        return
    import struct
    from pathlib import PurePosixPath

    fw_sensors = Path("/nosnap/zhiyu-linux-project/linux-zhiyu/.sources/firmware/sensors")
    if not fw_sensors.is_dir():
        raise FileNotFoundError(
            f"Missing {out_pack}; run tools/extract-zuxos-fw.py --images-dir <9008_image_dir> first"
        )
    files: dict[str, bytes] = {
        "/vendor/etc/sensors/sns_reg_config": (fw_sensors / "sns_reg.conf").read_bytes(),
    }
    for path in sorted((fw_sensors / "config").rglob("*")):
        if path.is_file():
            files["/vendor/etc/sensors/config/" + path.relative_to(fw_sensors / "config").as_posix()] = path.read_bytes()
    # SM8750P (soc_id 639, rev 2.0) + stock-runtime-fdt.dts qcom,board-id = <0x2000b 0x00> (QRD)
    soc0 = {
        "hw_platform": b"QRD\n",
        "platform_subtype": b"Unknown\n",
        "platform_subtype_id": b"0\n",
        "platform_version": b"131072\n",
        "soc_id": b"639\n",
        "revision": b"2.0\n",
    }
    for k, v in soc0.items():
        files["/sys/devices/soc0/" + k] = v

    directories = {"/"}
    for p in files:
        parent = PurePosixPath(p).parent
        while str(parent) != "/":
            directories.add(str(parent))
            parent = parent.parent
    names = sorted(directories | set(files), key=lambda s: s.encode())
    area, offsets = bytearray(), {}
    for name in names:
        offsets[name] = len(area)
        area += name.encode() + b"\0"
    at = 32 + 24 * len(names) + len(area)
    table, data = bytearray(), []
    for name in names:
        if name in directories:
            table += struct.pack("<QQII", 0, 0, offsets[name], 1)
        else:
            body = files[name]
            table += struct.pack("<QQII", at, len(body), offsets[name], 0)
            data.append(body)
            at += len(body)
    head = bytes(table) + bytes(area)
    header = b"SSCPACK1" + struct.pack("<IIQII", len(names), len(area), at, sum(head) & 0xffffffff, 0)
    blob = header + head + b"".join(data)
    out_pack.parent.mkdir(parents=True, exist_ok=True)
    if not out_pack.is_file() or out_pack.read_bytes() != blob:
        out_pack.write_bytes(blob)
    print(f"[sensors] Built SSCPACK1 ({len(files)} files, {len(blob)} bytes) -> {out_pack}")


def build_sm8750_sensors(board_path: Path) -> Path:
    folder = DRIVERS / "soc/sensors"
    sensors = folder / "Sm8750Sensors"
    auto = folder / "Sm8750Rotate"
    gen = GEN_SRC / "sensors"
    gen.mkdir(parents=True, exist_ok=True)

    subprocess.run(
        [sys.executable, str(folder / "board-header.py"), str(board_path), str(gen / "ErhaiSensorsBoard.h")],
        check=True,
    )

    # Copy headers and patch SensorsLoad.c to accept /vendor/etc/sensors/config/json.lst
    for hdr in sorted(sensors.glob("*.h")):
        write_text_if_changed(gen / hdr.name, hdr.read_text())

    load_c = (sensors / "SensorsLoad.c").read_text()
    load_c = replace_exact(
        load_c,
        '    if (ssp_find(pack, "/odm/etc/sensor/config/json_list") >= 0) bits |= SL_HAS_JSON_LIST;',
        '    if (ssp_find(pack, "/vendor/etc/sensors/config/json.lst") >= 0 || ssp_find(pack, "/odm/etc/sensor/config/json_list") >= 0) bits |= SL_HAS_JSON_LIST;',
        "SensorsLoad.c accept vendor json.lst",
    )
    gen_load_c = write_text_if_changed(gen / "SensorsLoad.c", load_c)

    sns_cpp = (sensors / "Sm8750Sensors.cpp").read_text()
    sns_cpp = replace_exact(
        sns_cpp,
        "#include <IOKit/hidevent/IOHIDEventService.h>\n",
        "#include <IOKit/hidevent/IOHIDEventService.h>\n#include <IOKit/hid/IOHIDEvent.h>\n",
        "Sm8750Sensors.cpp include IOHIDEvent.h",
    )
    sns_cpp = sns_cpp.replace("ErhaiAdsp", "ZhiyuAdsp")
    gen_sns_cpp = write_text_if_changed(gen / "Sm8750Sensors.cpp", sns_cpp)

    c_sources = [gen_load_c if p.name == "SensorsLoad.c" else p for p in sorted(sensors.glob("*.c"))]
    sources = [gen_sns_cpp, *c_sources, auto / "AutoStream.c", DRIVERS / "common/fat/FatVolume.c"]

    spec = json.loads((folder / "Sm8750Sensors.json").read_text())
    spec["libraries"].pop("org.erhai.driver.ErhaiAdsp")
    spec["libraries"]["org.zhiyu.driver.Adsp"] = "1.0.0"

    return kb.compile_driver(
        "Sm8750Sensors",
        sources,
        includes=[gen, sensors, auto],
        defines=["U:TARGET_OS_OSX", "TARGET_OS_OSX=1"],
        descriptor=spec,
        out_root=KEXT_OUT,
    )


def build_sm8750_video(board_path: Path) -> Path:
    video = DRIVERS / "soc/video"
    vt = video / "vt"
    gen = GEN_SRC / "video"
    gen_vt = gen / "vt"
    gen.mkdir(parents=True, exist_ok=True)
    gen_vt.mkdir(parents=True, exist_ok=True)

    subprocess.run(
        [
            sys.executable,
            str(video / "video-pin.py"),
            str(board_path),
            str(ROOT / "boards/zhiyu/vendor-firmware.toml"),
            str(gen / "ErhaiVideoBoard.h"),
        ],
        check=True,
    )

    write_text_if_changed(
        gen / "WifiSha256.h",
        (DRIVERS / "soc/wifi/Sm8750Wifi/WifiSha256.h").read_text(),
    )

    video_cpp = (video / "Sm8750Video.cpp").read_text()
    video_cpp = replace_exact(
        video_cpp,
        "#include <libkern/crypto/sha2.h>\n",
        '#include "WifiSha256.h"\n'
        "using SHA256_CTX = sm8750wifi::Sha256;\n"
        "static inline void SHA256_Init(SHA256_CTX *c) { *c = sm8750wifi::Sha256{}; }\n"
        "static inline void SHA256_Update(SHA256_CTX *c, const void *p, size_t n) { sm8750wifi::sha256Update(*c, p, n); }\n"
        "static inline void SHA256_Final(uint8_t out[32], SHA256_CTX *c) { sm8750wifi::sha256Final(*c, out); }\n",
        "Sm8750Video.cpp WifiSha256.h shim",
    )
    video_cpp = replace_exact(
        video_cpp,
        '  gArgs.level = bootArg("sm8750-video", 0);',
        '  gArgs.level = bootArg("sm8750-video", 6);',
        "Sm8750Video.cpp default sm8750-video=6",
    )
    video_cpp = replace_exact(
        video_cpp,
        '    if (!bootArg("sm8750-video-vt", 0)) {',
        '    if (!bootArg("sm8750-video-vt", 1)) {',
        "Sm8750Video.cpp default sm8750-video-vt=1 (core dma)",
    )
    video_cpp = replace_exact(
        video_cpp,
        '  if (bootArg("sm8750-video-vt", 0)) {',
        '  if (bootArg("sm8750-video-vt", 1)) {',
        "Sm8750Video.cpp default sm8750-video-vt=1 (vt attach)",
    )
    gen_video_cpp = write_text_if_changed(gen / "Sm8750Video.cpp", video_cpp)

    vt_pv_cpp = (vt / "Sm8750VideoVTParavirt.cpp").read_text()
    vt_pv_cpp = replace_exact(
        vt_pv_cpp,
        "#include <kern/task.h>\n",
        '#include <kern/task.h>\nextern "C" void *get_bsdtask_info(task_t);\n',
        "Sm8750VideoVTParavirt.cpp declare get_bsdtask_info",
    )
    vt_pv_cpp = replace_exact(
        vt_pv_cpp,
        '    uint32_t enabled = 0;\n    PE_parse_boot_argn("sm8750-video-vt", &enabled, sizeof enabled);',
        '    uint32_t enabled = 1;\n    PE_parse_boot_argn("sm8750-video-vt", &enabled, sizeof enabled);',
        "Sm8750VideoVTParavirt.cpp default sm8750-video-vt=1",
    )
    gen_vt_pv_cpp = write_text_if_changed(gen_vt / "Sm8750VideoVTParavirt.cpp", vt_pv_cpp)

    sources = [
        gen_video_cpp,
        gen_vt_pv_cpp,
        vt / "Sm8750VideoVTHost.cpp",
        vt / "Sm8750VideoVTEncHost.cpp",
        DRIVERS / "common/mdt/QcomMdt.c",
        DRIVERS / "common/scm/Sm8750Scm.c",
    ]
    spec = json.loads((video / "Sm8750Video.json").read_text())
    out_spec = kb.compile_driver(
        "Sm8750Video",
        sources,
        includes=[gen, video, vt],
        defines=["U:TARGET_OS_OSX", "TARGET_OS_OSX=1"],
        descriptor=spec,
        out_root=KEXT_OUT,
    )
    print(f"[kext] Built Sm8750Video -> {out_spec}")
    return out_spec


def resolve_kernel_macho(cli_kernel: Path | None) -> Path:
    """Resolve kernel.macho path: CLI --kernel > ZHIYU_KERNEL_MACHO env > default prebuilt."""
    if cli_kernel is not None:
        kernel = cli_kernel.expanduser().resolve()
        if not kernel.is_file():
            raise FileNotFoundError(f"--kernel path not found: {kernel}")
        return kernel
    env_kernel = os.environ.get("ZHIYU_KERNEL_MACHO", "").strip()
    if env_kernel:
        kernel = Path(env_kernel).expanduser().resolve()
        if not kernel.is_file():
            raise FileNotFoundError(f"ZHIYU_KERNEL_MACHO path not found: {kernel}")
        return kernel
    raise FileNotFoundError(
        "No kernel.macho found; pass --kernel <path> or place CI output at out/ci-kernel-26C62/kernel.macho"
    )


def link_collection(base_kc: Path, out_kc: Path, native_overrides: dict[str, Path], kernel_path: Path | None = None) -> None:
    sys.path.insert(0, str(SUPPORT))
    import collection as erhai_col  # noqa: E402

    keep = (ROOT / "kernel/config/desktop-kc-keep.txt").read_text().split()
    kernel = resolve_kernel_macho(kernel_path)
    print(f"Using kernel.macho: {kernel}")
    specs_src: list[Path] = []
    for name in ZHIYU_MODULES:
        if name not in native_overrides:
            raise RuntimeError(f"Missing source-built kext spec for {name} (zero-prebuilt policy)")
        specs_src.append(native_overrides[name])

    erhai_specs = [p for p in specs_src if not json.loads(p.read_text()).get("bundle", "").startswith("org.zhiyu.")]
    copyrights = {}
    for drv_root in (DRIVERS, DRIVERS_V016):
        for spec_p in erhai_specs:
            try:
                copyrights.update(erhai_col.load_copyrights([spec_p], drv_root))
            except ValueError:
                pass
    for p in specs_src:
        s = json.loads(p.read_text())
        if s["bundle"] not in copyrights:
            copyrights[s["bundle"]] = {"copyright": s.get("copyright", "Copyright © 2026 Lenovo TB378FC macOS Port Contributors")}

    def resolve_obj(p_str: str) -> Path:
        p = Path(p_str)
        if not p.is_file():
            raise FileNotFoundError(f"Missing compiled kext object: {p}")
        return p

    with tempfile.TemporaryDirectory(dir=OUT) as td:
        staging = Path(td)
        routed = staging / "desktop_collection.ir0.bin"
        subprocess.run([
            sys.executable,
            str(DRIVERS / "soc/usb/host/tooling/k27/xhci-abi.py"),
            "route-ir0", str(base_kc), str(routed),
        ], check=True)

        normalized = staging / "desktop_collection.normalized.bin"
        subprocess.run([
            sys.executable,
            str(SUPPORT / "normalize-bluetooth-codeless.py"),
            str(routed), str(normalized),
        ], check=True)

        specs = []
        descriptors = []
        for path in specs_src:
            spec = json.loads(path.read_text())
            spec["copyright"] = copyrights[spec["bundle"]]["copyright"]
            spec["version"] = "0.2.0-zhiyu"
            if "objects" in spec:
                obj_list_path = resolve_obj(spec["objects"])
                raw_objs = json.loads(obj_list_path.read_text())
                resolved_objs = [str(resolve_obj(p)) for p in raw_objs]
                listing = staging / f"{spec['name']}.objects.json"
                listing.write_text(json.dumps(resolved_objs))
                spec["objects"] = str(listing)
            out_spec = staging / f"{spec['name']}.json"
            out_spec.write_text(json.dumps(spec))
            specs.append(out_spec)
            descriptors.append(spec)

        native_ids = {s["bundle"] for s in descriptors}
        for spec_path, spec in zip(specs, descriptors):
            for dep in list(spec.get("libraries", {})):
                if dep in native_ids:
                    spec["libraries"][dep] = "0.2.0-zhiyu"
            spec_path.write_text(json.dumps(spec))

        erhai_col.evict(normalized, kernel, keep, descriptors)

        copyrights_file = staging / "copyrights.json"
        copyrights_file.write_text(json.dumps(copyrights))

        segments = tomllib.loads((ROOT / "pins/kernel-build.lock.toml").read_text())["mac17j_segments"]
        layout = staging / "segments.json"
        layout.write_text(json.dumps(dict(
            DATA_CONST_START=segments["__DATA_CONST"],
            DATA_START=segments["__KLDDATA"],
        )))

        candidate = staging / "collection.bin"
        env = dict(os.environ, KC_NATIVE_PLACEMENT="best-fit", KC_SEGADDRS_JSON=str(layout))
        log = OUT / "zhiyu-kc.log"
        with log.open("w") as report:
            subprocess.run([
                sys.executable, str(KC_DIR / "kc-build273.py"),
                str(normalized), str(kernel), str(candidate),
                "--copyrights", str(copyrights_file),
                "--keep", *keep,
                "--native", *[str(s) for s in specs],
            ], env=env, check=True, stdout=report, stderr=subprocess.STDOUT)

        for line in log.read_text().splitlines():
            if "problem slots" in line and not line.endswith(": 0 problem slots"):
                raise RuntimeError(f"Prelink problem slot detected: {line}")

        compacted = staging / "collection.compact.bin"
        subprocess.run([
            sys.executable, str(SUPPORT / "compact-kc-linkedit.py"),
            str(candidate), str(compacted),
        ], check=True)
        compacted.replace(out_kc)

    sys.path.insert(0, str(KC_DIR))
    from fileset_kc import Kernelcache  # noqa: E402
    kc = Kernelcache(out_kc.read_bytes())
    info = next(s for s in kc.segments if s["name"] == "__PRELINK_INFO")["sections"][0]
    plist = plistlib.loads(kc.data[info["fileoff"]:info["fileoff"] + info["size"]].rstrip(b"\0"))
    bundles = plist["_PrelinkInfoDictionary"]
    names = {b["CFBundleIdentifier"] for b in bundles}
    for b in bundles:
        missing = set(b.get("OSBundleLibraries", {})) - names
        if missing:
            raise RuntimeError(f"{b['CFBundleIdentifier']}: missing libraries {missing}")
    print(f"Linked zhiyu kernel collection: {out_kc} ({out_kc.stat().st_size / 1048576:.2f} MiB, {len(kc.entries)} kexts)")


ID_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
ID_TOKEN_RE = re.compile(r"^[0-9A-Z]+$")
ID_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")


def _validate_identity(data: dict) -> dict:
    ecid = str(data.get("ecid", "")).upper()
    if len(ecid) != 16 or not ID_HEX_RE.fullmatch(ecid) or not any(bytes.fromhex(ecid)):
        raise SystemExit(f"Invalid identity ecid: {ecid!r}")
    wifi_mac = str(data.get("wifi_mac", "")).replace(":", "").lower()
    if len(wifi_mac) != 12 or not ID_HEX_RE.fullmatch(wifi_mac):
        raise SystemExit(f"Invalid identity wifi_mac: {wifi_mac!r}")
    wbytes = bytes.fromhex(wifi_mac)
    if not any(wbytes) or (wbytes[0] & 1):
        raise SystemExit(f"Invalid identity wifi_mac (must be non-zero unicast): {wifi_mac!r}")
    serial = str(data.get("serial", ""))
    if len(serial) != 10 or not ID_TOKEN_RE.fullmatch(serial):
        raise SystemExit(f"Invalid identity serial: {serial!r}")
    mlb = str(data.get("mlb", ""))
    if len(mlb) != 17 or not ID_TOKEN_RE.fullmatch(mlb):
        raise SystemExit(f"Invalid identity mlb: {mlb!r}")
    out = {"ecid": ecid, "wifi_mac": wifi_mac, "serial": serial, "mlb": mlb}
    if data.get("bt_mac"):
        bt_mac = str(data["bt_mac"]).replace(":", "").lower()
        if len(bt_mac) != 12 or not ID_HEX_RE.fullmatch(bt_mac):
            raise SystemExit(f"Invalid identity bt_mac: {bt_mac!r}")
        bbytes = bytes.fromhex(bt_mac)
        if not any(bbytes) or (bbytes[0] & 1):
            raise SystemExit(f"Invalid identity bt_mac (must be non-zero unicast): {bt_mac!r}")
        out["bt_mac"] = bt_mac
    return out


def load_or_create_identity(path: Path) -> dict:
    if path.is_file():
        return _validate_identity(json.loads(path.read_text()))
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    ecid_bytes = bytes(8)
    while not any(ecid_bytes):
        ecid_bytes = secrets.token_bytes(8)
    mac = bytearray(secrets.token_bytes(6))
    mac[0] = (mac[0] | 0x02) & ~0x01
    if not any(mac):
        mac[5] = 0x01
    ident = _validate_identity({
        "ecid": ecid_bytes.hex().upper(),
        "wifi_mac": bytes(mac).hex().lower(),
        "serial": "".join(secrets.choice(ID_ALPHABET) for _ in range(10)),
        "mlb": "".join(secrets.choice(ID_ALPHABET) for _ in range(17)),
    })
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(ident, fh, indent=2)
        fh.write("\n")
    tmp.replace(path)
    os.chmod(path, 0o600)
    print(f"[identity] Generated permanent device identity -> {path} (serial={ident['serial']}, ecid={ident['ecid']})")
    return ident


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skip-compile", action="store_true")
    parser.add_argument("--rootfs", type=Path, default=OUT / "rootfs")
    parser.add_argument("--identity", type=Path, default=None,
                        help="Optional persistent identity JSON override (default: universal shim derivation from SMEM socinfo)")
    parser.add_argument("--unique-chip-id", default=None,
                        help="Optional ECID override (defaults to placeholder for SMEM derivation)")
    parser.add_argument(
        "--kernel",
        type=Path,
        default=None,
        help="Path to custom XNU kernel.macho (overrides ZHIYU_KERNEL_MACHO env var)",
    )
    parser.add_argument(
        "--extra-cmdline",
        default="",
        help="Extra space-separated boot args appended only to zero-flash out/zhiyu-v2.img",
    )
    parser.add_argument(
        "--v2-only",
        action="store_true",
        help="Build only zero-flash out/zhiyu-v2.img (skip updating out/zhiyu-boot-v4.img)",
    )
    args = parser.parse_args()

    ident = load_or_create_identity(args.identity) if args.identity else None
    ecid = args.unique_chip_id or (ident["ecid"] if ident else "0011223344556677")

    board_path = ROOT / "boards/zhiyu/board.toml"
    board = tomllib.loads(board_path.read_text())
    base_kc = OUT / "desktop_collection_26C62.bin"

    build_zhiyu_sensor_pack(ROOT / ".sources/vendor-fw-zhiyu/sensors/sm8750-sensors.pack")
    addon = OUT / "zhiyu-fw.addon"
    subprocess.run([sys.executable, str(ROOT / "tools/make-fw-addon.py"), "-o", str(addon)], check=True)

    layout = json.loads((args.rootfs / "disk.json").read_text())
    system_uuid = next(v for v in layout["main"]["volumes"] if v["role"] == 1)["uuid"]
    adt = OUT / "zhiyu.adt"
    adt_cmd = [
        sys.executable, str(ROOT / "tools/make-zhiyu-adt.py"),
        str(adt),
        "--unique-chip-id", ecid,
        "--root-volume-uuid", system_uuid,
        "--persistent-data", "--data", "--trust", "--addon",
    ]
    if ident:
        adt_cmd += ["--serial", ident["serial"], "--mlb", ident["mlb"], "--wifi-mac", ident["wifi_mac"]]
        if ident.get("bt_mac"):
            adt_cmd += ["--bt-mac", ident["bt_mac"]]
    subprocess.run(adt_cmd, check=True)

    wifi_inc = GEN_SRC / "wifi"
    wifi_inc.mkdir(parents=True, exist_ok=True)
    subprocess.run([
        sys.executable, str(DRIVERS / "soc/wifi/board-header.py"),
        str(board_path), str(wifi_inc / "ErhaiWifiBoard.h"),
    ], check=True)

    if args.skip_compile:
        native_overrides = {name: KEXT_OUT / f"{name}.json" for name in ZHIYU_MODULES}
    else:
        disp_spec, dpu_spec = build_zhiyu_display_and_dpu(board_path, board, base_kc)
        adsp_spec, audio_spec, audio_out_spec = build_zhiyu_audio_stack(board)
        wifi_eth_spec, airlink_spec = build_sm8750_wifi_net_and_airlink(wifi_inc, base_kc, resolve_kernel_macho(args.kernel))
        native_overrides = {
            "ARMPlatformStandIn": build_arm_platform_standin(),
            "NativeUfs": build_native_ufs(),
            "NativeRamBlock": build_native_ram_block(),
            "SoftwareAES": build_software_aes(),
            "Sm8750Dwc3": build_sm8750_dwc3(board),
            "Sm8750Policy": build_sm8750_policy(),
            "Sm8750WifiEthernet": wifi_eth_spec,
            "Sm8750AirLink": airlink_spec,
            "ZhiyuButtons": build_zhiyu_buttons(board),
            "Sm8750Bluetooth": build_zhiyu_bluetooth(wifi_inc),
            "ZhiyuDisplay": disp_spec,
            "ZhiyuDpu": dpu_spec,
            "Sm8750Gpu": build_sm8750_gpu(),
            "Sm8750Video": build_sm8750_video(board_path),
            "Sm8750Wifi": build_sm8750_wifi(wifi_inc),
            "ZhiyuBacklight": build_zhiyu_backlight(),
            "ZhiyuTouch": build_zhiyu_touch(board_path),
            "ZhiyuAdsp": adsp_spec,
            "ZhiyuPower": build_zhiyu_power(),
            "Sm8750Sensors": build_sm8750_sensors(board_path),
            "Sm8750Thermal": build_sm8750_thermal(board_path),
            "ZhiyuAudio": audio_spec,
            "ZhiyuAudioOutput": audio_out_spec,
        }

    kc = OUT / "zhiyu-kc.bin"
    link_collection(base_kc, kc, native_overrides, kernel_path=args.kernel)

    combined_seed = args.rootfs / "combined-seed.img"
    combined_seed.write_bytes(
        (args.rootfs / "scratch-disk.img").read_bytes()
        + (args.rootfs / "scratch-project.img").read_bytes()
    )

    subprocess.run(["make", "-C", str(ROOT / "shim"), "all", "test"], check=True)

    cmdline_v2 = " ".join(board["boot"]["m3_kernel_args"])
    if args.extra_cmdline.strip():
        cmdline_v2 = cmdline_v2 + " " + args.extra_cmdline.strip()
    v2_img = OUT / "zhiyu-v2.img"
    subprocess.run([
        sys.executable, str(ROOT / "tools/pack-boot.py"),
        "--shim", str(OUT / "zhiyu-xnu-shim.bin"),
        "--kernel", str(kc),
        "--adt", str(adt),
        "--seed", str(combined_seed),
        "--trust", str(args.rootfs / "final.trustcache"),
        "--addon", str(addon),
        "--cmdline", cmdline_v2,
        "--compress-kernel", "lz4",
        "--mode", "appended",
        "-o", str(v2_img),
    ], check=True)
    print(f"Boot image ready (zero-flash): {v2_img} ({v2_img.stat().st_size / 1048576:.2f} MiB)")

    if not args.v2_only:
        cmdline_standalone = " ".join(
            a for a in board["boot"]["m3_kernel_args"] if a != "zhiyu-reset-to=bootloader"
        )
        boot_v4_img = OUT / "zhiyu-boot-v4.img"
        subprocess.run([
            sys.executable, str(ROOT / "tools/pack-boot.py"),
            "--shim", str(OUT / "zhiyu-xnu-shim.bin"),
            "--kernel", str(kc),
            "--adt", str(adt),
            "--seed", str(combined_seed),
            "--trust", str(args.rootfs / "final.trustcache"),
            "--addon", str(addon),
            "--cmdline", cmdline_standalone,
            "--compress-kernel", "lz4",
            "--mode", "boot-v4",
            "-o", str(boot_v4_img),
        ], check=True)
        print(f"Boot image ready (standalone): {boot_v4_img} ({boot_v4_img.stat().st_size / 1048576:.2f} MiB)")


if __name__ == "__main__":
    main()
