/* SPDX-License-Identifier: BSD-2-Clause-Patent */
#include "bundle.h"

static void copy_bytes(void *dst, const void *src, size_t n)
{
    volatile uint8_t *d = (volatile uint8_t *)dst;
    const uint8_t *s = (const uint8_t *)src;
    while (n--) *d++ = *s++;
}

bool zhiyu_validate_bundle(const void *ptr, uint64_t max_bytes,
                           zhiyu_bundle_t *hdr_out, const uint8_t **data_out)
{
    if (!ptr || !hdr_out || !data_out || max_bytes < sizeof(zhiyu_bundle_t))
        return false;

    const uint8_t *p = (const uint8_t *)ptr;
    if (p[0] != 'Z' || p[1] != 'H' || p[2] != 'Y' || p[3] != 'B')
        return false;

    zhiyu_bundle_t hdr;
    copy_bytes(&hdr, p, sizeof(hdr));

    if (hdr.magic != ZHIYU_BUNDLE_MAGIC || hdr.version != ZHIYU_BUNDLE_VER)
        return false;
    if (hdr.header_bytes != sizeof(zhiyu_bundle_t) ||
        (hdr.flags & ~ZHIYU_BUNDLE_FLAG_KC_LZ4) != 0U)
        return false;
    if (hdr.flags & ZHIYU_BUNDLE_FLAG_KC_LZ4) {
        if (hdr.reserved[0] == 0U || hdr.reserved[0] > (256U << 20))
            return false;
    } else if (hdr.reserved[0] != 0U) {
        return false;
    }
    if (!hdr.kernel_bytes || !hdr.tree_bytes)
        return false;

    uint64_t total = (uint64_t)hdr.header_bytes + hdr.kernel_bytes + hdr.tree_bytes +
                     hdr.seed_bytes + hdr.trust_bytes + hdr.addon_bytes + hdr.policy_bytes;
    if (total > max_bytes)
        return false;

    int has_nul = 0;
    for (size_t i = 0; i < sizeof(hdr.command_line); ++i) {
        if (hdr.command_line[i] == '\0') {
            has_nul = 1;
            break;
        }
    }
    if (!has_nul)
        return false;

    copy_bytes(hdr_out, &hdr, sizeof(hdr));
    *data_out = p + sizeof(zhiyu_bundle_t);
    return true;
}

bool zhiyu_find_bundle_in_range(const void *base, uint64_t len,
                                zhiyu_bundle_t *hdr_out, const uint8_t **data_out,
                                uint64_t *found_offset_out)
{
    if (!base || len < sizeof(zhiyu_bundle_t))
        return false;

    const uint8_t *p = (const uint8_t *)base;
    uint64_t limit = len - sizeof(zhiyu_bundle_t);

    /* Fast path: offset 0 */
    if (zhiyu_validate_bundle(p, len, hdr_out, data_out)) {
        if (found_offset_out) *found_offset_out = 0;
        return true;
    }

    /* Pass 1: 4-byte aligned scan (standard Android v4 vendor_ramdisk + ramdisk boundary) */
    for (uint64_t off = 4ULL; off <= limit; off += 4ULL) {
        if (p[off] == 'Z' && p[off + 1] == 'H' && p[off + 2] == 'Y' && p[off + 3] == 'B') {
            if (zhiyu_validate_bundle(p + off, len - off, hdr_out, data_out)) {
                if (found_offset_out) *found_offset_out = off;
                return true;
            }
        }
    }

    /* Pass 2: arbitrary byte offset fallback (in case vendor_ramdisk size isn't 4-byte aligned) */
    for (uint64_t off = 1ULL; off <= limit; ++off) {
        if ((off & 3ULL) == 0ULL) continue;
        if (p[off] == 'Z' && p[off + 1] == 'H' && p[off + 2] == 'Y' && p[off + 3] == 'B') {
            if (zhiyu_validate_bundle(p + off, len - off, hdr_out, data_out)) {
                if (found_offset_out) *found_offset_out = off;
                return true;
            }
        }
    }

    return false;
}
