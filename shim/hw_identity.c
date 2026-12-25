/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * Universal, wipe-proof Apple ID hardware identity derived from Qualcomm SM8750
 * SMEM socinfo (item 137, silicon-fused serial_num) inside zhiyu-xnu-shim.
 */
#include "hw_identity.h"
#include "adt.h"

#define SMEM_PHYS_BASE        0x81D00000ULL
#define SMEM_BYTES            0x00200000U
#define SMEM_GLOBAL_START     0x00001000U
#define SMEM_GLOBAL_END       0x0009E000U
#define SMEM_TOC_OFFSET       0x001FF000U

#define SMEM_TOC_MAGIC        0x434F5424U /* "$TOC" */
#define SMEM_TOC_VERSION      1U
#define SMEM_TOC_HEADER       0x20U
#define SMEM_TOC_ENTRY        48U
#define SMEM_TOC_MAX_ENTRIES  ((0x1000U - SMEM_TOC_HEADER) / SMEM_TOC_ENTRY)

#define SMEM_PART_MAGIC       0x54525024U /* "$PRT" */
#define SMEM_PART_HEADER      0x20U
#define SMEM_HOST_GLOBAL      0xFFFEU
#define SMEM_ITEM_HEADER      16U
#define SMEM_ITEM_CANARY      0xA5A5U
#define SMEM_ITEM_SOCINFO     137U
#define SMEM_ITEM_DDR_INFO    603U
#define SMEM_MAX_CACHELINE    0x1000U

#define SOCINFO_OFF_FMT       0x00U
#define SOCINFO_OFF_ID        0x04U
#define SOCINFO_OFF_RAW_ID    0x2CU
#define SOCINFO_OFF_FOUNDRY   0x5CU
#define SOCINFO_OFF_SERIAL    0x60U
#define SOCINFO_MIN_BYTES     0x64U

/* Verified LP64 offsets from linux-kernel-zhiyu-7.4-final drivers/soc/qcom/smem_dramc.c */
#define DDR_INFO_V4_BYTES     224U
#define DDR_INFO_V4_HBB_OFF   200U /* highest_bank_addr_bit[0][0] is byte 201 */
#define DDR_INFO_V5_NCHAN_OFF 208U
#define DDR_INFO_V5_REGNUM_OFF 216U
#define DDR_INFO_V5_HBB_OFF   256U

static zhiyu_hw_socinfo_t g_hw_socinfo;
static zhiyu_smem_ddr_info_t g_smem_ddr_info;

static bool inside_smem_readable(uint32_t off)
{
    if ((off & 3U) != 0U) return false;
    if (off >= SMEM_GLOBAL_START && off <= SMEM_GLOBAL_END - 4U) return true;
    if (off >= SMEM_TOC_OFFSET && off <= SMEM_BYTES - 4U) return true;
    return false;
}

static bool smem_rd32(uint32_t (*read32_fn)(void *ctx, uint32_t off), void *ctx,
                      uint32_t lo, uint32_t hi, uint32_t off, uint32_t *val)
{
    if (off < lo || off > hi || hi - off < 4U || !inside_smem_readable(off))
        return false;
    *val = read32_fn(ctx, off);
    return true;
}

static bool smem_find_global_item(uint32_t (*read32_fn)(void *ctx, uint32_t off),
                                  void *ctx, uint32_t target_item,
                                  uint32_t *out_off, uint32_t *out_bytes)
{
    if (!read32_fn || !out_off || !out_bytes) return false;

    uint32_t magic = 0, version = 0, count = 0;
    if (!smem_rd32(read32_fn, ctx, SMEM_TOC_OFFSET, SMEM_BYTES, SMEM_TOC_OFFSET, &magic) ||
        !smem_rd32(read32_fn, ctx, SMEM_TOC_OFFSET, SMEM_BYTES, SMEM_TOC_OFFSET + 4U, &version) ||
        !smem_rd32(read32_fn, ctx, SMEM_TOC_OFFSET, SMEM_BYTES, SMEM_TOC_OFFSET + 8U, &count))
        return false;
    if (magic != SMEM_TOC_MAGIC || version != SMEM_TOC_VERSION || count == 0U || count > SMEM_TOC_MAX_ENTRIES)
        return false;

    uint32_t found = 0, part_off = 0, part_sz = 0, cacheline = 0;
    for (uint32_t i = 0; i < count; ++i) {
        uint32_t e = SMEM_TOC_OFFSET + SMEM_TOC_HEADER + i * SMEM_TOC_ENTRY;
        uint32_t hosts = 0, off = 0, sz = 0, cl = 0;
        if (!smem_rd32(read32_fn, ctx, SMEM_TOC_OFFSET, SMEM_BYTES, e + 12U, &hosts))
            return false;
        if ((hosts & 0xFFFFU) != SMEM_HOST_GLOBAL || (hosts >> 16) != SMEM_HOST_GLOBAL)
            continue;
        if (!smem_rd32(read32_fn, ctx, SMEM_TOC_OFFSET, SMEM_BYTES, e, &off) ||
            !smem_rd32(read32_fn, ctx, SMEM_TOC_OFFSET, SMEM_BYTES, e + 4U, &sz) ||
            !smem_rd32(read32_fn, ctx, SMEM_TOC_OFFSET, SMEM_BYTES, e + 16U, &cl))
            return false;
        if (off == 0U || sz == 0U) continue;
        if (found++) return false;
        part_off = off;
        part_sz = sz;
        cacheline = cl;
    }
    if (!found) return false;
    if ((part_off & 7U) != 0U || part_sz < SMEM_PART_HEADER ||
        part_off > SMEM_TOC_OFFSET || part_sz > SMEM_TOC_OFFSET - part_off ||
        cacheline == 0U || (cacheline & (cacheline - 1U)) != 0U || cacheline > SMEM_MAX_CACHELINE)
        return false;

    uint32_t part_end = part_off + part_sz;
    uint32_t pmagic = 0, phosts = 0, psize = 0, free_unc = 0, free_cac = 0;
    if (!smem_rd32(read32_fn, ctx, part_off, part_end, part_off, &pmagic) ||
        !smem_rd32(read32_fn, ctx, part_off, part_end, part_off + 4U, &phosts) ||
        !smem_rd32(read32_fn, ctx, part_off, part_end, part_off + 8U, &psize) ||
        !smem_rd32(read32_fn, ctx, part_off, part_end, part_off + 12U, &free_unc) ||
        !smem_rd32(read32_fn, ctx, part_off, part_end, part_off + 16U, &free_cac))
        return false;
    uint32_t global_pair = SMEM_HOST_GLOBAL | ((uint32_t)SMEM_HOST_GLOBAL << 16);
    uint32_t stride = cacheline < SMEM_ITEM_HEADER ? SMEM_ITEM_HEADER : cacheline;
    if (pmagic != SMEM_PART_MAGIC || phosts != global_pair || psize != part_sz ||
        free_unc < SMEM_PART_HEADER || free_unc > free_cac || free_cac > part_sz || part_sz < stride)
        return false;

    /* Uncached items grow up from SMEM_PART_HEADER. */
    for (uint32_t at = SMEM_PART_HEADER; at < free_unc;) {
        if ((at & 3U) != 0U || free_unc - at < SMEM_ITEM_HEADER) return false;
        uint32_t w0 = 0, w1 = 0, w2 = 0;
        if (!smem_rd32(read32_fn, ctx, part_off, part_end, part_off + at, &w0) ||
            !smem_rd32(read32_fn, ctx, part_off, part_end, part_off + at + 4U, &w1) ||
            !smem_rd32(read32_fn, ctx, part_off, part_end, part_off + at + 8U, &w2))
            return false;
        uint32_t pad_hdr = w2 >> 16;
        uint32_t pad_data = w2 & 0xFFFFU;
        if ((w0 & 0xFFFFU) != SMEM_ITEM_CANARY || pad_data > w1) return false;
        if (pad_hdr > free_unc - at - SMEM_ITEM_HEADER) return false;
        uint32_t data = at + SMEM_ITEM_HEADER + pad_hdr;
        if (w1 > free_unc - data) return false;
        if ((w0 >> 16) == target_item) {
            if ((data & 3U) != 0U) return false;
            *out_off = part_off + data;
            *out_bytes = w1 - pad_data;
            return true;
        }
        at = data + w1;
    }

    /* Cached items grow down from the end of the partition. */
    for (uint32_t e = part_sz - stride; e > free_cac;) {
        if ((e & 3U) != 0U) return false;
        uint32_t w0 = 0, w1 = 0, w2 = 0;
        if (!smem_rd32(read32_fn, ctx, part_off, part_end, part_off + e, &w0) ||
            !smem_rd32(read32_fn, ctx, part_off, part_end, part_off + e + 4U, &w1) ||
            !smem_rd32(read32_fn, ctx, part_off, part_end, part_off + e + 8U, &w2))
            return false;
        uint32_t pad_data = w2 & 0xFFFFU;
        if ((w0 & 0xFFFFU) != SMEM_ITEM_CANARY || pad_data > w1 || w1 > e - free_cac)
            return false;
        uint32_t data = e - w1;
        if ((w0 >> 16) == target_item) {
            if ((data & 3U) != 0U) return false;
            *out_off = part_off + data;
            *out_bytes = w1 - pad_data;
            return true;
        }
        if (data <= free_cac + stride) break;
        e = data - stride;
    }

    return false;
}

bool zhiyu_parse_smem_socinfo(uint32_t (*read32_fn)(void *ctx, uint32_t off),
                              void *ctx, zhiyu_hw_socinfo_t *out)
{
    if (!read32_fn || !out) return false;
    out->valid = 0;
    out->fmt = 0;
    out->id = 0;
    out->raw_id = 0;
    out->foundry_id = 0;
    out->serial_num = 0;

    uint32_t item_off = 0, item_bytes = 0;
    if (!smem_find_global_item(read32_fn, ctx, SMEM_ITEM_SOCINFO, &item_off, &item_bytes))
        return false;
    if (item_bytes < SOCINFO_MIN_BYTES) return false;
    uint32_t item_end = item_off + item_bytes;
    uint32_t fmt = 0, id = 0, raw_id = 0, foundry = 0, serial = 0;
    if (!smem_rd32(read32_fn, ctx, item_off, item_end, item_off + SOCINFO_OFF_FMT, &fmt) ||
        !smem_rd32(read32_fn, ctx, item_off, item_end, item_off + SOCINFO_OFF_ID, &id) ||
        !smem_rd32(read32_fn, ctx, item_off, item_end, item_off + SOCINFO_OFF_RAW_ID, &raw_id) ||
        !smem_rd32(read32_fn, ctx, item_off, item_end, item_off + SOCINFO_OFF_FOUNDRY, &foundry) ||
        !smem_rd32(read32_fn, ctx, item_off, item_end, item_off + SOCINFO_OFF_SERIAL, &serial))
        return false;

    if (fmt < 10U || serial == 0U) return false;

    out->valid = 1U;
    out->fmt = fmt;
    out->id = id;
    out->raw_id = raw_id;
    out->foundry_id = foundry;
    out->serial_num = serial;
    return true;
}

bool zhiyu_parse_smem_ddr_info(uint32_t (*read32_fn)(void *ctx, uint32_t off),
                               void *ctx, zhiyu_smem_ddr_info_t *out)
{
    if (!read32_fn || !out) return false;
    out->valid = 0;
    out->item_bytes = 0;
    out->device_type = 0;
    out->num_channels = 0;
    out->region_num = 0;
    out->hbb = 0;

    uint32_t item_off = 0, item_bytes = 0;
    if (!smem_find_global_item(read32_fn, ctx, SMEM_ITEM_DDR_INFO, &item_off, &item_bytes))
        return false;
    if (item_bytes < 4U) return false;
    uint32_t item_end = item_off + item_bytes;
    uint32_t word0 = 0;
    if (!smem_rd32(read32_fn, ctx, item_off, item_end, item_off, &word0))
        return false;

    out->valid = 1U;
    out->item_bytes = item_bytes;
    out->device_type = (word0 >> 8) & 0xFFU;

    if (item_bytes == DDR_INFO_V4_BYTES) {
        uint32_t v4w = 0;
        if (smem_rd32(read32_fn, ctx, item_off, item_end, item_off + DDR_INFO_V4_HBB_OFF, &v4w)) {
            out->hbb = (v4w >> 8) & 0xFFU;
        }
    } else if (item_bytes >= DDR_INFO_V5_HBB_OFF + 4U) {
        uint32_t nchan_w = 0, reg_num = 0, hbb = 0;
        if (smem_rd32(read32_fn, ctx, item_off, item_end, item_off + DDR_INFO_V5_NCHAN_OFF, &nchan_w))
            out->num_channels = nchan_w & 0xFFU;
        if (smem_rd32(read32_fn, ctx, item_off, item_end, item_off + DDR_INFO_V5_REGNUM_OFF, &reg_num))
            out->region_num = reg_num;
        if (smem_rd32(read32_fn, ctx, item_off, item_end, item_off + DDR_INFO_V5_HBB_OFF, &hbb))
            out->hbb = hbb;
    }
    return true;
}

#if defined(__aarch64__)
static uint32_t hw_smem_read32(void *ctx, uint32_t off)
{
    uintptr_t base = (uintptr_t)ctx;
    volatile uint32_t *ptr = (volatile uint32_t *)(base + (uintptr_t)off);
    uint32_t val = *ptr;
    __asm__ volatile("dsb sy" ::: "memory");
    return val;
}
#endif

void shim_early_read_hw_id(void)
{
#if defined(__aarch64__)
    (void)zhiyu_parse_smem_socinfo(hw_smem_read32, (void *)(uintptr_t)SMEM_PHYS_BASE, &g_hw_socinfo);
    (void)zhiyu_parse_smem_ddr_info(hw_smem_read32, (void *)(uintptr_t)SMEM_PHYS_BASE, &g_smem_ddr_info);
#else
    g_hw_socinfo.valid = 0;
    g_smem_ddr_info.valid = 0;
#endif
}

bool zhiyu_get_hw_socinfo(zhiyu_hw_socinfo_t *out)
{
    if (!out || !g_hw_socinfo.valid) return false;
    out->valid = g_hw_socinfo.valid;
    out->fmt = g_hw_socinfo.fmt;
    out->id = g_hw_socinfo.id;
    out->raw_id = g_hw_socinfo.raw_id;
    out->foundry_id = g_hw_socinfo.foundry_id;
    out->serial_num = g_hw_socinfo.serial_num;
    return true;
}

bool zhiyu_get_smem_ddr_info(zhiyu_smem_ddr_info_t *out)
{
    if (!out || !g_smem_ddr_info.valid) return false;
    out->valid = g_smem_ddr_info.valid;
    out->item_bytes = g_smem_ddr_info.item_bytes;
    out->device_type = g_smem_ddr_info.device_type;
    out->num_channels = g_smem_ddr_info.num_channels;
    out->region_num = g_smem_ddr_info.region_num;
    out->hbb = g_smem_ddr_info.hbb;
    return true;
}

/* ---- Byte-safe freestanding helpers ---- */

static uint16_t rd_le16(const uint8_t *p)
{
    return (uint16_t)((uint16_t)p[0] | ((uint16_t)p[1] << 8));
}

static uint32_t rd_le32(const uint8_t *p)
{
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) |
           ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

static uint64_t rd_le64(const uint8_t *p)
{
    return (uint64_t)rd_le32(p) | ((uint64_t)rd_le32(p + 4) << 32);
}

static uint32_t rd_be32(const uint8_t *p)
{
    return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) |
           ((uint32_t)p[2] << 8) | (uint32_t)p[3];
}

static void wr_le16(uint8_t *p, uint16_t v)
{
    p[0] = (uint8_t)v;
    p[1] = (uint8_t)(v >> 8);
}

static void wr_le32(uint8_t *p, uint32_t v)
{
    p[0] = (uint8_t)v;
    p[1] = (uint8_t)(v >> 8);
    p[2] = (uint8_t)(v >> 16);
    p[3] = (uint8_t)(v >> 24);
}

static void wr_be32(uint8_t *p, uint32_t v)
{
    p[0] = (uint8_t)(v >> 24);
    p[1] = (uint8_t)(v >> 16);
    p[2] = (uint8_t)(v >> 8);
    p[3] = (uint8_t)v;
}

static void bytes_zero(uint8_t *p, size_t n)
{
    volatile uint8_t *d = (volatile uint8_t *)p;
    for (size_t i = 0; i < n; ++i) d[i] = 0;
}

static void bytes_fill(uint8_t *p, uint8_t v, size_t n)
{
    volatile uint8_t *d = (volatile uint8_t *)p;
    for (size_t i = 0; i < n; ++i) d[i] = v;
}

static void bytes_move(uint8_t *dst, const uint8_t *src, size_t n)
{
    volatile uint8_t *d = (volatile uint8_t *)dst;
    if (dst == src || n == 0U) return;
    if (dst < src) {
        for (size_t i = 0; i < n; ++i) d[i] = src[i];
    } else {
        for (size_t i = n; i > 0U; --i) d[i - 1U] = src[i - 1U];
    }
}

static bool bytes_eq(const uint8_t *a, const uint8_t *b, size_t n)
{
    for (size_t i = 0; i < n; ++i) {
        if (a[i] != b[i]) return false;
    }
    return true;
}

/* ---- FIPS 180-4 SHA-256 ---- */

static inline uint32_t rotr32(uint32_t x, unsigned n)
{
    return (x >> n) | (x << (32U - n));
}

static const uint32_t kSha256K[64] = {
    0x428a2f98U, 0x71374491U, 0xb5c0fbcfU, 0xe9b5dba5U, 0x3956c25bU, 0x59f111f1U, 0x923f82a4U, 0xab1c5ed5U,
    0xd807aa98U, 0x12835b01U, 0x243185beU, 0x550c7dc3U, 0x72be5d74U, 0x80deb1feU, 0x9bdc06a7U, 0xc19bf174U,
    0xe49b69c1U, 0xefbe4786U, 0x0fc19dc6U, 0x240ca1ccU, 0x2de92c6fU, 0x4a7484aaU, 0x5cb0a9dcU, 0x76f988daU,
    0x983e5152U, 0xa831c66dU, 0xb00327c8U, 0xbf597fc7U, 0xc6e00bf3U, 0xd5a79147U, 0x06ca6351U, 0x14292967U,
    0x27b70a85U, 0x2e1b2138U, 0x4d2c6dfcU, 0x53380d13U, 0x650a7354U, 0x766a0abbU, 0x81c2c92eU, 0x92722c85U,
    0xa2bfe8a1U, 0xa81a664bU, 0xc24b8b70U, 0xc76c51a3U, 0xd192e819U, 0xd6990624U, 0xf40e3585U, 0x106aa070U,
    0x19a4c116U, 0x1e376c08U, 0x2748774cU, 0x34b0bcb5U, 0x391c0cb3U, 0x4ed8aa4aU, 0x5b9cca4fU, 0x682e6ff3U,
    0x748f82eeU, 0x78a5636fU, 0x84c87814U, 0x8cc70208U, 0x90befffaU, 0xa4506cebU, 0xbef9a3f7U, 0xc67178f2U,
};

static void sha256_transform(uint32_t state[8], const uint8_t block[64])
{
    uint32_t w[64];
    for (unsigned i = 0; i < 16U; ++i)
        w[i] = rd_be32(block + i * 4U);
    for (unsigned i = 16U; i < 64U; ++i) {
        uint32_t s0 = rotr32(w[i - 15U], 7U) ^ rotr32(w[i - 15U], 18U) ^ (w[i - 15U] >> 3U);
        uint32_t s1 = rotr32(w[i - 2U], 17U) ^ rotr32(w[i - 2U], 19U) ^ (w[i - 2U] >> 10U);
        w[i] = w[i - 16U] + s0 + w[i - 7U] + s1;
    }

    uint32_t a = state[0], b = state[1], c = state[2], d = state[3];
    uint32_t e = state[4], f = state[5], g = state[6], h = state[7];
    for (unsigned i = 0; i < 64U; ++i) {
        uint32_t S1 = rotr32(e, 6U) ^ rotr32(e, 11U) ^ rotr32(e, 25U);
        uint32_t ch = (e & f) ^ ((~e) & g);
        uint32_t t1 = h + S1 + ch + kSha256K[i] + w[i];
        uint32_t S0 = rotr32(a, 2U) ^ rotr32(a, 13U) ^ rotr32(a, 22U);
        uint32_t maj = (a & b) ^ (a & c) ^ (b & c);
        uint32_t t2 = S0 + maj;
        h = g; g = f; f = e; e = d + t1;
        d = c; c = b; b = a; a = t1 + t2;
    }
    state[0] += a; state[1] += b; state[2] += c; state[3] += d;
    state[4] += e; state[5] += f; state[6] += g; state[7] += h;
}

void zhiyu_sha256(const uint8_t *data, size_t len, uint8_t out[32])
{
    uint32_t state[8];
    state[0] = 0x6a09e667U;
    state[1] = 0xbb67ae85U;
    state[2] = 0x3c6ef372U;
    state[3] = 0xa54ff53aU;
    state[4] = 0x510e527fU;
    state[5] = 0x9b05688cU;
    state[6] = 0x1f83d9abU;
    state[7] = 0x5be0cd19U;
    uint8_t buf[64];
    size_t pos = 0;
    while (len - pos >= 64U) {
        sha256_transform(state, data + pos);
        pos += 64U;
    }
    size_t rem = len - pos;
    bytes_zero(buf, sizeof(buf));
    if (rem) bytes_move(buf, data + pos, rem);
    buf[rem] = 0x80U;
    if (rem > 55U) {
        sha256_transform(state, buf);
        bytes_zero(buf, sizeof(buf));
    }
    uint64_t bits = (uint64_t)len * 8ULL;
    wr_be32(buf + 56U, (uint32_t)(bits >> 32));
    wr_be32(buf + 60U, (uint32_t)bits);
    sha256_transform(state, buf);
    for (unsigned i = 0; i < 8U; ++i)
        wr_be32(out + i * 4U, state[i]);
}

/* ---- IEEE 802.3 CRC-32 ---- */

uint32_t zhiyu_crc32(const uint8_t *data, size_t len)
{
    uint32_t crc = 0xFFFFFFFFU;
    for (size_t i = 0; i < len; ++i) {
        crc ^= (uint32_t)data[i];
        for (unsigned b = 0; b < 8U; ++b) {
            uint32_t mask = -(crc & 1U);
            crc = (crc >> 1U) ^ (0xEDB88320U & mask);
        }
    }
    return ~crc;
}

/* ---- Hardware-derived Apple identity ---- */

void zhiyu_derive_identity(const zhiyu_hw_socinfo_t *soc, zhiyu_identity_t *out)
{
    static const char kTag1[] = "zhiyu-sm8750-apple-id-v1";
    static const char kTag2[] = "zhiyu-sm8750-apple-id-v1-ext";
    static const char kAlpha[] = "0123456789ABCDEFGHJKMNPQRSTVWXYZ";

    uint8_t msg1[40];
    bytes_move(msg1, (const uint8_t *)kTag1, 24U);
    wr_le32(msg1 + 24U, soc->id);
    wr_le32(msg1 + 28U, soc->raw_id);
    wr_le32(msg1 + 32U, soc->foundry_id);
    wr_le32(msg1 + 36U, soc->serial_num);

    uint8_t d1[32];
    zhiyu_sha256(msg1, sizeof(msg1), d1);

    uint8_t msg2[60];
    bytes_move(msg2, (const uint8_t *)kTag2, 28U);
    bytes_move(msg2 + 28U, d1, 32U);

    uint8_t d2[32];
    zhiyu_sha256(msg2, sizeof(msg2), d2);

    bool ecid_nonzero = false;
    for (size_t i = 0; i < 8U; ++i) {
        out->ecid[i] = d1[i];
        if (d1[i] != 0U) ecid_nonzero = true;
    }
    if (!ecid_nonzero) out->ecid[0] = 1U;

    bool mac_nonzero = false;
    for (size_t i = 0; i < 6U; ++i) {
        out->wifi_mac[i] = d1[8U + i];
    }
    out->wifi_mac[0] = (uint8_t)((out->wifi_mac[0] | 0x02U) & ~0x01U);
    for (size_t i = 0; i < 6U; ++i) {
        if (out->wifi_mac[i] != 0U) mac_nonzero = true;
    }
    if (!mac_nonzero) out->wifi_mac[5] = 1U;

    for (size_t i = 0; i < 10U; ++i)
        out->serial[i] = kAlpha[d1[14U + i] & 31U];
    out->serial[10] = '\0';

    for (size_t i = 0; i < 17U; ++i)
        out->mlb[i] = kAlpha[d2[i] & 31U];
    out->mlb[17] = '\0';
}

/* ---- Apple Silicon V3 NVRAM vendor variable writer ---- */

bool zhiyu_nvram_set_vendor_var(uint8_t *nv, size_t sz, const char *name,
                                const uint8_t *val, size_t vlen)
{
    enum {
        V3_STORE_HDR_BYTES = 24U,
        V3_VAR_HDR_BYTES   = 36U,
        V3_STORE_SIG       = 0x4E565633U, /* 'NVV3' */
        V3_STORE_VER       = 1U,
        V3_VAR_DATA        = 0x55AAU,
        V3_VAR_ADDED       = 0x7FU,
    };
    /* 4D1EDE05-38C7-4A6A-9CC6-4BCCA8B38C14 (RFC 4122 big-endian bytes) */
    static const uint8_t kVendorGuid[16] = {
        0x4D, 0x1E, 0xDE, 0x05, 0x38, 0xC7, 0x4A, 0x6A,
        0x9C, 0xC6, 0x4B, 0xCC, 0xA8, 0xB3, 0x8C, 0x14,
    };
    /* 40A0DDD2-77F8-4392-B4A3-1E7304206516 */
    static const uint8_t kSystemGuid[16] = {
        0x40, 0xA0, 0xDD, 0xD2, 0x77, 0xF8, 0x43, 0x92,
        0xB4, 0xA3, 0x1E, 0x73, 0x04, 0x20, 0x65, 0x16,
    };

    if (!nv || !name || !name[0] || (!val && vlen) || sz < V3_STORE_HDR_BYTES || vlen > sz)
        return false;

    size_t nlen = 0;
    while (name[nlen]) {
        if (name[nlen] == '=' || nlen >= sz) return false;
        ++nlen;
    }

    if (rd_le32(nv) != V3_STORE_SIG || rd_le32(nv + 4U) != (uint32_t)sz || nv[14] != V3_STORE_VER)
        return false;
    size_t system_cap = (size_t)rd_le32(nv + 16U);
    size_t common_raw = (size_t)rd_le32(nv + 20U);
    if (common_raw < V3_STORE_HDR_BYTES || system_cap > sz || common_raw > sz - system_cap ||
        system_cap + common_raw != sz)
        return false;
    size_t common_cap = common_raw - V3_STORE_HDR_BYTES;

    size_t off = V3_STORE_HDR_BYTES, match_off = 0, match_len = 0;
    size_t sys_used = 0, com_used = 0;
    bool found = false;
    while (off < sz) {
        if (nv[off] == 0xFFU) {
            for (size_t i = off; i < sz; ++i) {
                if (nv[i] != 0xFFU) return false;
            }
            break;
        }
        if (sz - off <= V3_VAR_HDR_BYTES) return false;
        const uint8_t *vh = nv + off;
        if (rd_le16(vh) != V3_VAR_DATA || vh[2] != V3_VAR_ADDED) return false;
        size_t enlen = (size_t)rd_le32(vh + 8U);
        size_t edlen = (size_t)rd_le32(vh + 12U);
        if (enlen < 2U || enlen > sz - off - V3_VAR_HDR_BYTES ||
            edlen > sz - off - V3_VAR_HDR_BYTES - enlen)
            return false;
        const uint8_t *ename = vh + V3_VAR_HDR_BYTES;
        if (ename[enlen - 1U] != 0U) return false;
        for (size_t i = 0; i < enlen - 1U; ++i) {
            if (!ename[i] || ename[i] == '=') return false;
        }
        const uint8_t *edata = ename + enlen;
        if (zhiyu_crc32(edata, edlen) != rd_le32(vh + 32U)) return false;

        size_t elen = V3_VAR_HDR_BYTES + enlen + edlen;
        bool is_sys = (system_cap != 0U) && bytes_eq(vh + 16U, kSystemGuid, 16U);
        if (is_sys) {
            if (elen > system_cap - sys_used) return false;
            sys_used += elen;
        } else {
            if (elen > common_cap - com_used) return false;
            com_used += elen;
        }

        if (bytes_eq(vh + 16U, kVendorGuid, 16U) && enlen == nlen + 1U &&
            bytes_eq(ename, (const uint8_t *)name, nlen)) {
            if (found) return false;
            found = true;
            match_off = off;
            match_len = elen;
        }
        off += elen;
    }
    size_t used_end = off;

    if (nlen + 1U > sz - V3_VAR_HDR_BYTES || vlen > sz - V3_VAR_HDR_BYTES - (nlen + 1U))
        return false;
    size_t new_len = V3_VAR_HDR_BYTES + nlen + 1U + vlen;
    if (new_len > common_cap - (com_used - match_len)) return false;

    size_t write_at = found ? match_off : used_end;
    if (found && new_len != match_len)
        bytes_move(nv + match_off + new_len, nv + match_off + match_len, used_end - (match_off + match_len));

    uint8_t *vh = nv + write_at;
    bytes_zero(vh, V3_VAR_HDR_BYTES);
    wr_le16(vh, V3_VAR_DATA);
    vh[2] = V3_VAR_ADDED;
    wr_le32(vh + 8U, (uint32_t)(nlen + 1U));
    wr_le32(vh + 12U, (uint32_t)vlen);
    bytes_move(vh + 16U, kVendorGuid, 16U);
    wr_le32(vh + 32U, zhiyu_crc32(val, vlen));
    bytes_move(vh + V3_VAR_HDR_BYTES, (const uint8_t *)name, nlen + 1U);
    if (vlen) bytes_move(vh + V3_VAR_HDR_BYTES + nlen + 1U, val, vlen);

    size_t new_used_end = used_end - match_len + new_len;
    bytes_fill(nv + new_used_end, 0xFFU, sz - new_used_end);
    return true;
}

bool zhiyu_apply_hw_identity_to_adt(uint8_t *tree, size_t *tree_bytes, size_t tree_cap,
                                    const zhiyu_hw_socinfo_t *soc,
                                    zhiyu_identity_t *applied_out)
{
    if (!tree || !tree_bytes || !soc || !soc->valid) return false;

    size_t ecid_len = 0;
    uint8_t *ecid_prop = adt_find_chosen_property(tree, *tree_bytes, "unique-chip-id", &ecid_len);
    if (!ecid_prop || ecid_len != 8U || rd_le64(ecid_prop) != ZHIYU_PLACEHOLDER_ECID)
        return false;

    zhiyu_identity_t id;
    zhiyu_derive_identity(soc, &id);

    if (!adt_set_chosen_property(tree, tree_bytes, tree_cap, "unique-chip-id", id.ecid, 8U))
        return false;
    if (!adt_set_chosen_property(tree, tree_bytes, tree_cap, "mac-address-wifi0", id.wifi_mac, 6U))
        return false;

    size_t nv_len = 0;
    uint8_t *nv = adt_find_chosen_property(tree, *tree_bytes, "nvram-proxy-data", &nv_len);
    if (!nv ||
        !zhiyu_nvram_set_vendor_var(nv, nv_len, "MLB", (const uint8_t *)id.mlb, 17U) ||
        !zhiyu_nvram_set_vendor_var(nv, nv_len, "ROM", id.wifi_mac, 6U))
        return false;

    if (!adt_set_root_property(tree, tree_bytes, tree_cap, "serial-number",
                               (const uint8_t *)id.serial, 11U) ||
        !adt_set_root_property(tree, tree_bytes, tree_cap, "mlb-serial-number",
                               (const uint8_t *)id.mlb, 18U))
        return false;

    if (applied_out) {
        bytes_move(applied_out->ecid, id.ecid, sizeof(id.ecid));
        bytes_move(applied_out->wifi_mac, id.wifi_mac, sizeof(id.wifi_mac));
        bytes_move((uint8_t *)applied_out->serial, (const uint8_t *)id.serial, sizeof(id.serial));
        bytes_move((uint8_t *)applied_out->mlb, (const uint8_t *)id.mlb, sizeof(id.mlb));
    }
    return true;
}
