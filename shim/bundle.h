/* SPDX-License-Identifier: BSD-2-Clause-Patent */
#ifndef ZHIYU_BUNDLE_H
#define ZHIYU_BUNDLE_H

#include "boot_abi.h"

/*
 * Validate a ZHYB bundle header at an arbitrary (possibly unaligned) address.
 * On success, copies the header into *hdr_out, sets *data_out to the payload
 * immediately following the header, and returns true.
 */
bool zhiyu_validate_bundle(const void *ptr, uint64_t max_bytes,
                           zhiyu_bundle_t *hdr_out, const uint8_t **data_out);

/*
 * Scan [base, base + len) for a valid ZHYB bundle.
 * Needed for Android boot header v4 where ABL concatenates vendor_boot's
 * vendor_ramdisk before boot.img's ramdisk inside /chosen/linux,initrd-*.
 * Checks offset 0 first, then 4-byte aligned offsets, then 1-byte offsets.
 */
bool zhiyu_find_bundle_in_range(const void *base, uint64_t len,
                                zhiyu_bundle_t *hdr_out, const uint8_t **data_out,
                                uint64_t *found_offset_out);

#endif /* ZHIYU_BUNDLE_H */
