/* SPDX-License-Identifier: BSD-2-Clause-Patent */
#ifndef ZHIYU_FDT_MEM_H
#define ZHIYU_FDT_MEM_H

#include <stdint.h>
#include <stddef.h>

#define EM_PAGE_SIZE    4096ULL
#define EM_MAX_BANKS    16U
#define EM_MAX_MAIN     64U
#define EM_MAX_EXCLUDED 64U
#define EM_MAX_OUTSIDE  128U
#define EM_MAX_FDT_SIZE (16U * 1024U * 1024U)

typedef struct {
    uint64_t start;
    uint64_t end;
} mem_range_t;

typedef struct {
    uint64_t base;
    uint64_t size;
} mem_run_t;

typedef struct {
    mem_range_t banks[EM_MAX_BANKS];
    uint32_t    bank_count;
    mem_range_t main[EM_MAX_MAIN];
    uint32_t    main_count;
    mem_range_t excluded[EM_MAX_EXCLUDED];
    uint32_t    excluded_count;
    mem_range_t outside[EM_MAX_OUTSIDE];
    uint32_t    outside_count;
    uint64_t    dram_base;
    uint64_t    dram_size;
    uint64_t    main_base;
    uint64_t    main_span;
    uint64_t    main_usable;
    uint32_t    fdt_total_size;
    /* Extracted from /chosen and /reserved-memory */
    uint64_t    initrd_start;
    uint64_t    initrd_end;
    uint64_t    splash_base;
    uint64_t    splash_size;
} zhiyu_mem_layout_t;

/* Parse live ABL FDT into XNU physical memory layout + initrd/splash metadata. Returns 1 on success. */
int zhiyu_parse_fdt(
    const void *fdt,
    size_t fdt_cap,
    const mem_range_t *board_reserved,
    uint32_t board_reserved_count,
    zhiyu_mem_layout_t *out);

/* Fixed board-level no-map regions for Lenovo TB378FC (zhiyu, SM8750P). */
extern const mem_range_t kZhiyuBoardReserved[];
extern const uint32_t    kZhiyuBoardReservedCount;

#endif /* ZHIYU_FDT_MEM_H */
