/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * Minimal freestanding LZ4 frame + block decoder for zhiyu-xnu-shim.
 * Safe under -mstrict-align (no unaligned multi-byte casts) and handles
 * overlapping RLE matches via byte-by-byte forward copy.
 */
#include "lz4.h"

#define LZ4_FRAME_MAGIC 0x184D2204U

static uint16_t rd_le16(const uint8_t *p)
{
    return (uint16_t)((uint16_t)p[0] | ((uint16_t)p[1] << 8));
}

static uint32_t rd_le32(const uint8_t *p)
{
    return (uint32_t)p[0] |
           ((uint32_t)p[1] << 8) |
           ((uint32_t)p[2] << 16) |
           ((uint32_t)p[3] << 24);
}

static uint64_t rd_le64(const uint8_t *p)
{
    return (uint64_t)rd_le32(p) | ((uint64_t)rd_le32(p + 4) << 32);
}

static bool decode_block(const uint8_t *ip, const uint8_t *iend,
                         uint8_t *dst_base, uint8_t **op_io, uint8_t *oend)
{
    uint8_t *op = *op_io;

    while (ip < iend) {
        uint8_t token = *ip++;
        size_t lit_len = (size_t)(token >> 4);

        if (lit_len == 15U) {
            uint8_t s;
            do {
                if (ip >= iend) return false;
                s = *ip++;
                if (s > (size_t)(oend - op) || lit_len > (size_t)(oend - op) - s)
                    return false;
                lit_len += s;
            } while (s == 255U);
        }

        if (lit_len > (size_t)(iend - ip) || lit_len > (size_t)(oend - op))
            return false;

        for (size_t i = 0; i < lit_len; ++i)
            *op++ = *ip++;

        /* Last sequence of a block ends immediately after literals. */
        if (ip == iend)
            break;

        if ((size_t)(iend - ip) < 2U)
            return false;

        size_t offset = (size_t)rd_le16(ip);
        ip += 2;
        if (offset == 0U || offset > (size_t)(op - dst_base))
            return false;

        size_t match_len = (size_t)(token & 0x0FU) + 4U;
        if ((token & 0x0FU) == 15U) {
            uint8_t s;
            do {
                if (ip >= iend) return false;
                s = *ip++;
                if (s > (size_t)(oend - op) || match_len > (size_t)(oend - op) - s)
                    return false;
                match_len += s;
            } while (s == 255U);
        }

        if (match_len > (size_t)(oend - op))
            return false;

        /* Byte-by-byte forward copy is required for overlapping RLE matches. */
        const uint8_t *ref = op - offset;
        while (match_len--)
            *op++ = *ref++;
    }

    *op_io = op;
    return true;
}

bool zhiyu_lz4_decompress_frame(const uint8_t *src, size_t src_len,
                                uint8_t *dst, size_t dst_len)
{
    if (!src || !dst || src_len < 7U)
        return false;

    const uint8_t *ip = src;
    const uint8_t *iend = src + src_len;
    uint8_t *op = dst;
    uint8_t *oend = dst + dst_len;

    if (rd_le32(ip) != LZ4_FRAME_MAGIC)
        return false;
    ip += 4;

    uint8_t flg = *ip++;
    uint8_t bd = *ip++;
    (void)bd;

    /* Frame version must be 01 and reserved bit 1 must be 0. */
    if ((flg >> 6) != 1U || (flg & 0x02U) != 0U)
        return false;

    bool has_block_csum = (flg & 0x10U) != 0U;
    bool has_content_size = (flg & 0x08U) != 0U;
    bool has_content_csum = (flg & 0x04U) != 0U;
    bool has_dict_id = (flg & 0x01U) != 0U;

    if (has_content_size) {
        if ((size_t)(iend - ip) < 8U)
            return false;
        uint64_t content_size = rd_le64(ip);
        ip += 8;
        if (content_size != (uint64_t)dst_len)
            return false;
    }

    if (has_dict_id) {
        if ((size_t)(iend - ip) < 4U)
            return false;
        ip += 4;
    }

    /* Skip header checksum byte (HC). */
    if (ip >= iend)
        return false;
    ip += 1;

    /* Decode blocks until EndMark (0x00000000). */
    bool saw_end = false;
    while ((size_t)(iend - ip) >= 4U) {
        uint32_t block_hdr = rd_le32(ip);
        ip += 4;
        if (block_hdr == 0U) {
            saw_end = true;
            break;
        }

        bool uncompressed = (block_hdr & 0x80000000U) != 0U;
        size_t blen = (size_t)(block_hdr & 0x7FFFFFFFU);
        if (blen > (size_t)(iend - ip))
            return false;

        if (uncompressed) {
            if (blen > (size_t)(oend - op))
                return false;
            for (size_t i = 0; i < blen; ++i)
                *op++ = *ip++;
        } else {
            if (!decode_block(ip, ip + blen, dst, &op, oend))
                return false;
            ip += blen;
        }

        if (has_block_csum) {
            if ((size_t)(iend - ip) < 4U)
                return false;
            ip += 4;
        }
    }

    if (!saw_end)
        return false;

    if (has_content_csum) {
        if ((size_t)(iend - ip) < 4U)
            return false;
        ip += 4;
    }

    return op == oend;
}
