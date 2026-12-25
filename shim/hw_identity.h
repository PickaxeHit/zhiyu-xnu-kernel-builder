/* SPDX-License-Identifier: BSD-2-Clause-Patent */
#ifndef ZHIYU_HW_IDENTITY_H
#define ZHIYU_HW_IDENTITY_H

#include "boot_abi.h"

#define ZHIYU_PLACEHOLDER_ECID 0x0011223344556677ULL

typedef struct {
    uint32_t valid;
    uint32_t fmt;
    uint32_t id;
    uint32_t raw_id;
    uint32_t foundry_id;
    uint32_t serial_num;
} zhiyu_hw_socinfo_t;

typedef struct {
    uint8_t ecid[8];      /* /chosen/unique-chip-id (LE u64, non-zero) */
    uint8_t wifi_mac[6];  /* /chosen/mac-address-wifi0 & NVRAM ROM (locally-admin unicast) */
    char    serial[11];   /* ADT root /serial-number (10 uppercase alnum + NUL) */
    char    mlb[18];      /* ADT root /mlb-serial-number (+NUL) & NVRAM MLB (17 raw bytes) */
} zhiyu_identity_t;

typedef struct {
    uint32_t valid;
    uint32_t item_bytes;
    uint32_t device_type;
    uint32_t num_channels;
    uint32_t region_num;
    uint32_t hbb;
} zhiyu_smem_ddr_info_t;

/*
 * Parse Qualcomm partitioned SMEM (v12) item 137 (struct socinfo) using read32_fn.
 * Strictly enforces SM8750 readable windows [0x1000, 0x9E000) and [0x1FF000, 0x200000).
 */
bool zhiyu_parse_smem_socinfo(uint32_t (*read32_fn)(void *ctx, uint32_t off),
                              void *ctx, zhiyu_hw_socinfo_t *out);

/*
 * Parse Qualcomm partitioned SMEM (v12) item 603 (SMEM_DDR_INFO_ID) using read32_fn
 * to inspect DRAM geometry and highest_bank_addr_bit (HBB).
 */
bool zhiyu_parse_smem_ddr_info(uint32_t (*read32_fn)(void *ctx, uint32_t off),
                               void *ctx, zhiyu_smem_ddr_info_t *out);

/* Called from start.S BEFORE MMU enable (Device-nGnRnE, zero speculative prefetch). */
void shim_early_read_hw_id(void);

bool zhiyu_get_hw_socinfo(zhiyu_hw_socinfo_t *out);
bool zhiyu_get_smem_ddr_info(zhiyu_smem_ddr_info_t *out);

void zhiyu_sha256(const uint8_t *data, size_t len, uint8_t out[32]);
uint32_t zhiyu_crc32(const uint8_t *data, size_t len);

void zhiyu_derive_identity(const zhiyu_hw_socinfo_t *soc, zhiyu_identity_t *out);

bool zhiyu_nvram_set_vendor_var(uint8_t *nv, size_t sz, const char *name,
                                const uint8_t *val, size_t vlen);

/*
 * If /chosen/unique-chip-id is still ZHIYU_PLACEHOLDER_ECID, derive permanent identity
 * from *soc and patch ADT /chosen, root (/serial-number, /mlb-serial-number), and
 * /chosen/nvram-proxy-data (MLB + ROM). Must be called BEFORE adt_scan().
 */
bool zhiyu_apply_hw_identity_to_adt(uint8_t *tree, size_t *tree_bytes, size_t tree_cap,
                                    const zhiyu_hw_socinfo_t *soc,
                                    zhiyu_identity_t *applied_out);

#endif /* ZHIYU_HW_IDENTITY_H */
