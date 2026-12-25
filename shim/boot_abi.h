/* SPDX-License-Identifier: BSD-2-Clause-Patent */
#ifndef ZHIYU_BOOT_ABI_H
#define ZHIYU_BOOT_ABI_H

#include <stdint.h>
#include <stddef.h>
#include <stdbool.h>

/*
 * XNU ARM64 boot_args ABI (Darwin 23+ / macOS 27 / iPadOS 27, pexpert/pexpert/arm64/boot.h).
 * All fields are little-endian.
 */
typedef struct {
    uint16_t Revision;
    uint16_t Version;
    uint32_t Padding;
    uint64_t VirtualBase;
    uint64_t PhysicalBase;
    uint64_t MemorySize;
    uint64_t TopOfKernelData;
    uint64_t Video[6];      /* [0]=base, [1]=display, [2]=rowBytes, [3]=width, [4]=height, [5]=depth */
    uint32_t MachineType;
    uint32_t TreePadding;
    uint64_t DeviceTree;    /* Kernel virtual address of ADT */
    uint32_t DeviceTreeLength;
    char     CommandLine[1024];
    uint32_t FlagsPadding;
    uint64_t BootFlags;
    uint64_t MemorySizeActual;
} darwin_boot_args_t;

_Static_assert(__builtin_offsetof(darwin_boot_args_t, Video) == 0x28, "Video offset");
_Static_assert(__builtin_offsetof(darwin_boot_args_t, DeviceTree) == 0x60, "DeviceTree offset");
_Static_assert(__builtin_offsetof(darwin_boot_args_t, CommandLine) == 0x6c, "CommandLine offset");
_Static_assert(__builtin_offsetof(darwin_boot_args_t, MemorySizeActual) == 0x478, "MemorySizeActual offset");
_Static_assert(sizeof(darwin_boot_args_t) == 0x480, "darwin_boot_args_t size");

/*
 * Bundle format packed into ramdisk (initrd) or appended right after the shim binary.
 * Starts with a 16-byte magic envelope followed by the payload header compatible with
 * erhai's boot_bundle layout.
 */
#define ZHIYU_BUNDLE_MAGIC       0x4259485AU /* "ZHYB" */
#define ZHIYU_BUNDLE_VER         1U
#define ZHIYU_BUNDLE_FLAG_KC_LZ4 (1U << 0)   /* kernel is an LZ4 frame; kernel_bytes = compressed len, reserved[0] = raw len */

typedef struct {
    uint32_t magic;         /* ZHIYU_BUNDLE_MAGIC */
    uint32_t version;       /* ZHIYU_BUNDLE_VER */
    uint32_t flags;         /* 0 = raw, ZHIYU_BUNDLE_FLAG_KC_LZ4 = LZ4-compressed kernel */
    uint32_t header_bytes;  /* sizeof(zhiyu_bundle_t) */
    uint32_t kernel_bytes;  /* byte length of kernel payload in data[] (compressed if ZHIYU_BUNDLE_FLAG_KC_LZ4) */
    uint32_t tree_bytes;
    uint32_t seed_bytes;
    uint32_t trust_bytes;
    uint32_t addon_bytes;
    uint32_t policy_bytes;
    uint32_t reserved[2];   /* reserved[0]: uncompressed kernel byte length when ZHIYU_BUNDLE_FLAG_KC_LZ4 is set */
    char     command_line[1024];
    uint8_t  data[];
} zhiyu_bundle_t;

_Static_assert(sizeof(zhiyu_bundle_t) == 48 + 1024, "zhiyu_bundle_t header size");

/* Lenovo TB378FC ("zhiyu") ABL splash framebuffer defaults */
#define ZHIYU_FB_DEFAULT_BASE   0xfc800000ULL
#define ZHIYU_FB_DEFAULT_SIZE   0x02b00000ULL
#define ZHIYU_FB_WIDTH          3504U
#define ZHIYU_FB_HEIGHT         2190U
#define ZHIYU_FB_DEPTH          32U
#define ZHIYU_FB_STRIDE         (ZHIYU_FB_WIDTH * 4U)

#define ZHIYU_ADT_EXTRA_BYTES   16384U

#endif /* ZHIYU_BOOT_ABI_H */
