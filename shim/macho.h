/* SPDX-License-Identifier: BSD-2-Clause-Patent */
#ifndef ZHIYU_MACHO_H
#define ZHIYU_MACHO_H

#include <stdint.h>
#include <stddef.h>

#define MACHO_MAX_SEGMENTS 64U

typedef struct {
    uint64_t address;
    uint64_t size;
    uint64_t file_offset;
    uint64_t file_size;
    uint32_t protection;
} macho_segment_t;

typedef struct {
    macho_segment_t segments[MACHO_MAX_SEGMENTS];
    size_t          count;
    uint64_t        base;
    uint64_t        end;
    uint64_t        entry;
} macho_kernel_t;

/* Parse an arm64/arm64e MH_EXECUTE or MH_FILESET (com.apple.kernel) image. Returns 1 on success. */
int macho_parse_kernel(const uint8_t *data, size_t size, macho_kernel_t *out);

#endif /* ZHIYU_MACHO_H */
