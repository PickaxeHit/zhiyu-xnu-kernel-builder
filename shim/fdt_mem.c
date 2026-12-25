/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * Freestanding live ABL FDT parser for Lenovo TB378FC (zhiyu, SM8750P).
 * Algorithm follows onepluspad-2pro-macos/boot/darwin/ErhaiMemoryFdt.c with
 * additional extraction of /chosen/linux,initrd-{start,end} and splash_region.
 */
#include "fdt_mem.h"

#define EM_MAX_TEMP       256U
#define EM_MAX_DEPTH      16U
#define EM_MAX_WALK_DEPTH 256U
#define EM_FDT_MAGIC      0xd00dfeedU
#define EM_FDT_BEGIN      1U
#define EM_FDT_END_NODE   2U
#define EM_FDT_PROP       3U
#define EM_FDT_NOP        4U
#define EM_FDT_END        9U
#define EM_LOW_LIMIT      0x100000000ULL
#define EM_MAIN_ALIGN     (2ULL << 20)

/*
 * Verified against /nosnap/zhiyu-linux-project/linux-zhiyu-7.4-final/dts/{lenovo-zhiyu,stock-runtime-fdt}.dts.
 * Including these ensures firmware carveouts stay protected even if a minimal DTB omits them.
 */
const mem_range_t kZhiyuBoardReserved[] = {
    { 0x0080000000ULL, 0x0081200000ULL }, /* gunyah-hyp */
    { 0x009b09c000ULL, 0x009b0a0000ULL }, /* lost-reg-mem */
    { 0x009eb80000ULL, 0x009ec00000ULL }, /* lost-reg-mem2 */
    { 0x00a3500000ULL, 0x00a3900000ULL }, /* ramoops (linux-zhiyu / pstore-console) */
    { 0x00c2000000ULL, 0x00c2400000ULL }, /* ramoops (Android stock-runtime-fdt) */
    { 0x00fc800000ULL, 0x00ff300000ULL }, /* cont_splash_region (framebuffer) */
    { 0x0afff00000ULL, 0x0b00000000ULL }, /* ramoops (high DDR tail) */
};
const uint32_t kZhiyuBoardReservedCount =
    (uint32_t)(sizeof(kZhiyuBoardReserved) / sizeof(kZhiyuBoardReserved[0]));

static uint32_t be32(const uint8_t *p)
{
    return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) |
           ((uint32_t)p[2] << 8)  | (uint32_t)p[3];
}

static uint64_t be64(const uint8_t *p)
{
    return ((uint64_t)be32(p) << 32) | (uint64_t)be32(p + 4);
}

static void zero_bytes(void *dst, size_t n)
{
    volatile uint8_t *p = (volatile uint8_t *)dst;
    for (size_t i = 0; i < n; ++i) p[i] = 0;
}

static int streq(const char *a, const char *b)
{
    while (*a && *a == *b) { ++a; ++b; }
    return *a == *b;
}

static int starts_with(const char *s, const char *prefix)
{
    while (*prefix) {
        if (*s++ != *prefix++) return 0;
    }
    return 1;
}

static int is_region_prop(const char *name)
{
    if (!starts_with(name, "region")) return 0;
    if (name[6] < '0' || name[6] > '9') return 0;
    for (uint32_t i = 7U; name[i] != '\0'; ++i) {
        if (name[i] < '0' || name[i] > '9') return 0;
    }
    return 1;
}

static int status_is_okay(const uint8_t *data, uint32_t len)
{
    while (len > 0U && data[len - 1U] == 0U) --len;
    if (len == 2U && data[0] == 'o' && data[1] == 'k') return 1;
    if (len == 4U && data[0] == 'o' && data[1] == 'k' && data[2] == 'a' && data[3] == 'y') return 1;
    return 0;
}

static int is_memory_device_type(const uint8_t *data, uint32_t len)
{
    return len == 7U && data[0] == 'm' && data[1] == 'e' && data[2] == 'm' &&
           data[3] == 'o' && data[4] == 'r' && data[5] == 'y' && data[6] == '\0';
}

static void sort_ranges(mem_range_t *arr, uint32_t n)
{
    for (uint32_t i = 1U; i < n; ++i) {
        mem_range_t key = arr[i];
        uint32_t j = i;
        while (j > 0U && (arr[j - 1U].start > key.start ||
                          (arr[j - 1U].start == key.start && arr[j - 1U].end > key.end))) {
            arr[j] = arr[j - 1U];
            --j;
        }
        arr[j] = key;
    }
}

static uint32_t merge_ranges(mem_range_t *arr, uint32_t n)
{
    sort_ranges(arr, n);
    uint32_t out = 0U;
    for (uint32_t i = 0U; i < n; ++i) {
        if (arr[i].start >= arr[i].end) continue;
        if (out > 0U && arr[i].start <= arr[out - 1U].end) {
            if (arr[i].end > arr[out - 1U].end) arr[out - 1U].end = arr[i].end;
        } else {
            arr[out++] = arr[i];
        }
    }
    return out;
}

static uint32_t subtract_sorted(
    const mem_range_t *ranges, uint32_t r_count,
    const mem_range_t *holes, uint32_t h_count,
    mem_range_t *out, uint32_t out_cap)
{
    uint32_t out_n = 0U;
    for (uint32_t i = 0U; i < r_count; ++i) {
        uint64_t a = ranges[i].start;
        uint64_t b = ranges[i].end;
        for (uint32_t j = 0U; j < h_count && a < b; ++j) {
            uint64_t c = holes[j].start;
            uint64_t d = holes[j].end;
            if (d <= a) continue;
            if (c >= b) break;
            if (a < c) {
                if (out_n >= out_cap) return ~0U;
                out[out_n].start = a;
                out[out_n].end = c;
                ++out_n;
            }
            if (d > a) a = d;
        }
        if (a < b) {
            if (out_n >= out_cap) return ~0U;
            out[out_n].start = a;
            out[out_n].end = b;
            ++out_n;
        }
    }
    return out_n;
}

static int append_pairs(
    const uint8_t *data, uint32_t len,
    mem_range_t *dst, uint32_t *count, uint32_t cap)
{
    if (len % 16U != 0U) return 0;
    for (uint32_t off = 0U; off + 16U <= len; off += 16U) {
        uint64_t a = be64(data + off);
        uint64_t n = be64(data + off + 8U);
        if (n == 0U) continue;
        if (a > ~0ULL - n) return 0;
        if (*count >= cap) return 0;
        dst[*count].start = a;
        dst[*count].end = a + n;
        ++(*count);
    }
    return 1;
}

enum node_role {
    NODE_OTHER      = 0,
    NODE_ROOT       = 1,
    NODE_DDR        = 2,
    NODE_RESV_DIR   = 3,
    NODE_RESV_CHILD = 4,
    NODE_TOP_CHILD  = 5,
    NODE_CHOSEN     = 6,
};

struct node_frame {
    uint32_t role;
    uint32_t reg_off;
    uint32_t reg_len;
    uint8_t  has_reg;
    uint8_t  status_ok;
    uint8_t  is_memory;
    uint8_t  is_splash;
    uint8_t  addr_cells_ok;
    uint8_t  size_cells_ok;
};

int zhiyu_parse_fdt(
    const void *fdt,
    size_t fdt_cap,
    const mem_range_t *board_reserved,
    uint32_t board_reserved_count,
    zhiyu_mem_layout_t *out)
{
    if (!fdt || fdt_cap < 40U || !out || (board_reserved_count > 0U && !board_reserved)) return 0;
    zero_bytes(out, sizeof(*out));

    const uint8_t *blob = (const uint8_t *)fdt;
    if (be32(blob) != EM_FDT_MAGIC) return 0;
    uint32_t totalsize       = be32(blob + 4U);
    uint32_t off_dt_struct   = be32(blob + 8U);
    uint32_t off_dt_strings  = be32(blob + 12U);
    uint32_t off_mem_rsvmap  = be32(blob + 16U);
    uint32_t size_dt_strings = be32(blob + 32U);
    uint32_t size_dt_struct  = be32(blob + 36U);

    if (totalsize < 40U || totalsize > EM_MAX_FDT_SIZE || totalsize > fdt_cap) return 0;
    if ((off_dt_struct & 3U) != 0U || (off_mem_rsvmap & 7U) != 0U) return 0;
    if (off_dt_struct > totalsize || size_dt_struct > totalsize - off_dt_struct) return 0;
    if (off_dt_strings > totalsize || size_dt_strings > totalsize - off_dt_strings) return 0;
    if (off_mem_rsvmap > totalsize) return 0;

    mem_range_t banks[EM_MAX_BANKS];
    mem_range_t hlos[EM_MAX_TEMP];
    mem_range_t retained[EM_MAX_TEMP];
    uint32_t bank_n = 0U, hlos_n = 0U, ret_n = 0U;

    /* 1. FDT /memreserve/ block */
    uint32_t rsv = off_mem_rsvmap;
    for (;;) {
        if (rsv > totalsize || totalsize - rsv < 16U) return 0;
        uint64_t a = be64(blob + rsv);
        uint64_t n = be64(blob + rsv + 8U);
        rsv += 16U;
        if (a == 0U && n == 0U) break;
        if (n == 0U || a > ~0ULL - n) return 0;
        if (ret_n >= EM_MAX_TEMP) return 0;
        retained[ret_n].start = a;
        retained[ret_n].end = a + n;
        ++ret_n;
    }

    /* 2. Walk FDT structure block */
    uint32_t pos = off_dt_struct;
    uint32_t struct_end = off_dt_struct + size_dt_struct;
    struct node_frame stack[EM_MAX_DEPTH];
    uint32_t depth = 0U;
    int seen_root = 0, seen_ddr = 0, seen_resv = 0, saw_end = 0;

    while (pos < struct_end) {
        if (struct_end - pos < 4U) return 0;
        uint32_t tag = be32(blob + pos);
        pos += 4U;

        if (tag == EM_FDT_BEGIN) {
            if (depth >= EM_MAX_WALK_DEPTH) return 0;
            uint32_t name_start = pos;
            while (pos < struct_end && blob[pos] != 0U) ++pos;
            if (pos >= struct_end) return 0;
            const char *name = (const char *)(blob + name_start);
            uint32_t name_len = pos - name_start;
            uint32_t padded = (name_len + 4U) & ~3U;
            if (padded > struct_end - name_start) return 0;
            pos = name_start + padded;

            if (depth < EM_MAX_DEPTH) {
                struct node_frame *f = &stack[depth];
                zero_bytes(f, sizeof(*f));
                f->status_ok = 1U;
                if (depth == 0U) {
                    if (name[0] != '\0') return 0;
                    f->role = NODE_ROOT;
                } else if (depth == 1U && stack[0].role == NODE_ROOT) {
                    if (streq(name, "ddr-regions")) {
                        f->role = NODE_DDR;
                        seen_ddr = 1;
                    } else if (streq(name, "reserved-memory")) {
                        f->role = NODE_RESV_DIR;
                    } else if (streq(name, "chosen")) {
                        f->role = NODE_CHOSEN;
                    } else {
                        f->role = NODE_TOP_CHILD;
                    }
                } else if (depth == 2U && stack[1].role == NODE_RESV_DIR) {
                    f->role = NODE_RESV_CHILD;
                    if (starts_with(name, "splash_region") || starts_with(name, "cont_splash")) {
                        f->is_splash = 1U;
                    }
                } else {
                    f->role = NODE_OTHER;
                }
            }
            ++depth;
        } else if (tag == EM_FDT_END_NODE) {
            if (depth == 0U) return 0;
            --depth;
            if (depth >= EM_MAX_DEPTH) continue;
            const struct node_frame *f = &stack[depth];
            if (f->role == NODE_ROOT) {
                if (!f->addr_cells_ok || !f->size_cells_ok) return 0;
                seen_root = 1;
            } else if (f->role == NODE_RESV_DIR) {
                if (!f->addr_cells_ok || !f->size_cells_ok) return 0;
                seen_resv = 1;
            } else if (f->role == NODE_TOP_CHILD && f->status_ok && f->is_memory) {
                if (!f->has_reg || !append_pairs(blob + f->reg_off, f->reg_len, hlos, &hlos_n, EM_MAX_TEMP))
                    return 0;
            } else if (f->role == NODE_RESV_CHILD && f->status_ok && f->has_reg) {
                if (f->is_splash && f->reg_len >= 16U) {
                    uint64_t sb = be64(blob + f->reg_off);
                    uint64_t ss = be64(blob + f->reg_off + 8U);
                    if (sb && ss) {
                        out->splash_base = sb;
                        out->splash_size = ss;
                    }
                }
                if (!append_pairs(blob + f->reg_off, f->reg_len, retained, &ret_n, EM_MAX_TEMP))
                    return 0;
            }
        } else if (tag == EM_FDT_PROP) {
            if (depth == 0U || struct_end - pos < 8U) return 0;
            uint32_t plen = be32(blob + pos);
            uint32_t nameoff = be32(blob + pos + 4U);
            pos += 8U;
            if (nameoff >= size_dt_strings) return 0;
            uint32_t s_scan = nameoff;
            while (s_scan < size_dt_strings && blob[off_dt_strings + s_scan] != 0U) ++s_scan;
            if (s_scan >= size_dt_strings) return 0;
            const char *key = (const char *)(blob + off_dt_strings + nameoff);
            if (plen > struct_end - pos) return 0;
            uint32_t padded = (plen + 3U) & ~3U;
            if (padded < plen || padded > struct_end - pos) return 0;
            uint32_t data_off = pos;
            pos += padded;

            if (depth > EM_MAX_DEPTH) continue;
            struct node_frame *f = &stack[depth - 1U];
            if (f->role == NODE_ROOT || f->role == NODE_RESV_DIR) {
                if (streq(key, "#address-cells")) {
                    if (plen != 4U || be32(blob + data_off) != 2U) return 0;
                    f->addr_cells_ok = 1U;
                } else if (streq(key, "#size-cells")) {
                    if (plen != 4U || be32(blob + data_off) != 2U) return 0;
                    f->size_cells_ok = 1U;
                }
            } else if (f->role == NODE_DDR) {
                if (is_region_prop(key)) {
                    if (plen < 16U) return 0;
                    if (!append_pairs(blob + data_off, 16U, banks, &bank_n, EM_MAX_BANKS)) return 0;
                }
            } else if (f->role == NODE_CHOSEN) {
                if (streq(key, "linux,initrd-start")) {
                    if (plen == 8U) out->initrd_start = be64(blob + data_off);
                    else if (plen == 4U) out->initrd_start = be32(blob + data_off);
                } else if (streq(key, "linux,initrd-end")) {
                    if (plen == 8U) out->initrd_end = be64(blob + data_off);
                    else if (plen == 4U) out->initrd_end = be32(blob + data_off);
                }
            } else if (f->role == NODE_TOP_CHILD || f->role == NODE_RESV_CHILD) {
                if (streq(key, "status")) {
                    f->status_ok = (uint8_t)status_is_okay(blob + data_off, plen);
                } else if (streq(key, "device_type")) {
                    f->is_memory = (uint8_t)is_memory_device_type(blob + data_off, plen);
                } else if (streq(key, "reg")) {
                    f->has_reg = 1U;
                    f->reg_off = data_off;
                    f->reg_len = plen;
                } else if (f->role == NODE_RESV_CHILD && streq(key, "label")) {
                    if (plen >= 18U && starts_with((const char *)(blob + data_off), "cont_splash_region"))
                        f->is_splash = 1U;
                }
            }
        } else if (tag == EM_FDT_END) {
            if (depth != 0U) return 0;
            saw_end = 1;
            break;
        } else if (tag != EM_FDT_NOP) {
            return 0;
        }
    }
    if (!saw_end || !seen_root || !seen_ddr || !seen_resv) return 0;

    /* 3. Append board-fixed reservations */
    for (uint32_t i = 0U; i < board_reserved_count; ++i) {
        if (board_reserved[i].start >= board_reserved[i].end) return 0;
        if (ret_n >= EM_MAX_TEMP) return 0;
        retained[ret_n++] = board_reserved[i];
    }

    /* 4. Validate DDR banks and HLOS grants */
    if (bank_n == 0U || hlos_n == 0U) return 0;
    sort_ranges(banks, bank_n);
    for (uint32_t i = 0U; i + 1U < bank_n; ++i) {
        if (banks[i].end > banks[i + 1U].start) return 0;
    }
    hlos_n = merge_ranges(hlos, hlos_n);
    if (hlos_n == 0U) return 0;

    mem_range_t banks_merged[EM_MAX_BANKS];
    for (uint32_t i = 0U; i < bank_n; ++i) banks_merged[i] = banks[i];
    uint32_t bm_n = merge_ranges(banks_merged, bank_n);
    mem_range_t leftover[EM_MAX_TEMP];
    if (subtract_sorted(hlos, hlos_n, banks_merged, bm_n, leftover, EM_MAX_TEMP) != 0U) return 0;

    /* 5. Expand retained reservations to 4 KiB pages, subtract from HLOS, shrink free to full pages */
    mem_range_t held[EM_MAX_TEMP];
    for (uint32_t i = 0U; i < ret_n; ++i) {
        if (retained[i].end > ~0ULL - (EM_PAGE_SIZE - 1U)) return 0;
        held[i].start = retained[i].start & ~(EM_PAGE_SIZE - 1U);
        held[i].end = (retained[i].end + (EM_PAGE_SIZE - 1U)) & ~(EM_PAGE_SIZE - 1U);
    }
    uint32_t held_n = merge_ranges(held, ret_n);

    mem_range_t free_raw[EM_MAX_TEMP];
    uint32_t raw_n = subtract_sorted(hlos, hlos_n, held, held_n, free_raw, EM_MAX_TEMP);
    if (raw_n == ~0U) return 0;

    mem_range_t free_runs[EM_MAX_TEMP];
    uint32_t free_n = 0U;
    for (uint32_t i = 0U; i < raw_n; ++i) {
        if (free_raw[i].start > ~0ULL - (EM_PAGE_SIZE - 1U)) return 0;
        uint64_t a = (free_raw[i].start + (EM_PAGE_SIZE - 1U)) & ~(EM_PAGE_SIZE - 1U);
        uint64_t b = free_raw[i].end & ~(EM_PAGE_SIZE - 1U);
        if (a < b) {
            free_runs[free_n].start = a;
            free_runs[free_n].end = b;
            ++free_n;
        }
    }
    free_n = merge_ranges(free_runs, free_n);

    /* 6. Split into low (<= 4 GiB, outside) and high (>= 4 GiB, main) */
    uint32_t low_n = 0U, high_n = 0U;
    for (uint32_t i = 0U; i < free_n; ++i) {
        if (free_runs[i].end <= EM_LOW_LIMIT) {
            if (low_n >= EM_MAX_OUTSIDE) return 0;
            out->outside[low_n++] = free_runs[i];
        } else if (free_runs[i].start >= EM_LOW_LIMIT) {
            if (high_n >= EM_MAX_MAIN) return 0;
            out->main[high_n++] = free_runs[i];
        } else {
            return 0;
        }
    }
    if (high_n == 0U) return 0;
    if ((out->main[0].start % EM_MAIN_ALIGN) != 0U) return 0;

    mem_range_t span = { out->main[0].start, out->main[high_n - 1U].end };
    uint32_t excl_n = subtract_sorted(&span, 1U, out->main, high_n, out->excluded, EM_MAX_EXCLUDED);
    if (excl_n == ~0U) return 0;

    for (uint32_t i = 0U; i < bank_n; ++i) {
        out->banks[i] = banks[i];
        out->dram_size += banks[i].end - banks[i].start;
    }
    out->bank_count = bank_n;
    out->dram_base = banks[0].start;
    out->main_count = high_n;
    out->excluded_count = excl_n;
    out->outside_count = low_n;
    out->main_base = span.start;
    out->main_span = span.end - span.start;
    for (uint32_t i = 0U; i < high_n; ++i) {
        out->main_usable += out->main[i].end - out->main[i].start;
    }
    out->fdt_total_size = totalsize;
    return 1;
}
