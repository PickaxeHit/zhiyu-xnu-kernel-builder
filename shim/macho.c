/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * Freestanding 64-bit Mach-O / MH_FILESET kernel parser.
 * Mirrors DarwinBoot.c ParseKernel() checks without any UEFI dependencies.
 */
#include "macho.h"

#define MH_MAGIC_64       0xfeedfacfU
#define CPU_TYPE_ARM64    0x0100000cU
#define MH_EXECUTE        2U
#define MH_FILESET        12U
#define LC_UNIXTHREAD     5U
#define LC_SEGMENT_64     0x19U
#define LC_FILESET_ENTRY  0x80000035U
#define MACHO_MAX_SPAN    (512ULL << 20)

static uint32_t le32(const uint8_t *p)
{
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) |
           ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

static uint64_t le64(const uint8_t *p)
{
    return (uint64_t)le32(p) | ((uint64_t)le32(p + 4) << 32);
}

static int mem_eq(const void *a, const void *b, size_t n)
{
    const uint8_t *x = (const uint8_t *)a;
    const uint8_t *y = (const uint8_t *)b;
    for (size_t i = 0; i < n; ++i) {
        if (x[i] != y[i]) return 0;
    }
    return 1;
}

static int parse_header(const uint8_t *data, size_t size, size_t header_off, macho_kernel_t *k)
{
    if (!data || header_off > size || size - header_off < 32U) return 0;
    const uint8_t *h = data + header_off;
    uint32_t magic = le32(h);
    uint32_t cputype = le32(h + 4);
    uint32_t filetype = le32(h + 12);
    uint32_t ncmds = le32(h + 16);
    uint32_t sizeofcmds = le32(h + 20);

    if (magic != MH_MAGIC_64 || cputype != CPU_TYPE_ARM64) return 0;
    if (filetype != MH_EXECUTE && filetype != MH_FILESET) return 0;
    if (sizeofcmds > size - header_off - 32U) return 0;

    k->count = 0;
    k->base = ~0ULL;
    k->end = 0;
    k->entry = 0;
    int has_entry = 0;

    size_t off = header_off + 32U;
    size_t end = off + sizeofcmds;
    for (uint32_t i = 0; i < ncmds; ++i) {
        if (end - off < 8U) return 0;
        uint32_t cmd = le32(data + off);
        uint32_t len = le32(data + off + 4);
        if (len < 8U || (len & 7U) != 0U || len > end - off) return 0;

        if (cmd == LC_SEGMENT_64) {
            if (len < 72U || le32(data + off + 64) > (len - 72U) / 80U || k->count >= MACHO_MAX_SEGMENTS)
                return 0;
            uint64_t vmsize = le64(data + off + 32);
            if (vmsize != 0U) {
                macho_segment_t *seg = &k->segments[k->count++];
                seg->address     = le64(data + off + 24);
                seg->size        = vmsize;
                seg->file_offset = le64(data + off + 40);
                seg->file_size   = le64(data + off + 48);
                seg->protection  = le32(data + off + 60);
                if (seg->size > MACHO_MAX_SPAN || seg->address > ~0ULL - seg->size ||
                    seg->file_size > seg->size || seg->file_offset > size ||
                    seg->file_size > size - seg->file_offset)
                    return 0;
            }
        } else if (cmd == LC_UNIXTHREAD) {
            if (has_entry || len != 288U || le32(data + off + 8) != 6U || le32(data + off + 12) != 68U)
                return 0;
            k->entry = le64(data + off + 272);
            has_entry = 1;
        }
        off += len;
    }
    if (off != end || !has_entry || k->count == 0U) return 0;

    int executable = 0;
    for (size_t i = 0; i < k->count; ++i) {
        const macho_segment_t *s = &k->segments[i];
        if (s->address < k->base) k->base = s->address;
        if (s->address + s->size > k->end) k->end = s->address + s->size;
        if (k->entry >= s->address && (k->entry - s->address) < s->file_size && (s->protection & 4U))
            executable = 1;
        for (size_t j = 0; j < i; ++j) {
            if (s->address < k->segments[j].address + k->segments[j].size &&
                k->segments[j].address < s->address + s->size)
                return 0;
        }
    }
    if (!executable || (k->entry & 3U) || (k->base & 0xfffULL) || (k->end - k->base > MACHO_MAX_SPAN))
        return 0;
    return 1;
}

int macho_parse_kernel(const uint8_t *data, size_t size, macho_kernel_t *out)
{
    if (!parse_header(data, size, 0, out)) return 0;
    if (le32(data + 12) != MH_FILESET) return 1;

    size_t off = 32U;
    size_t end = 32U + le32(data + 20);
    int found = 0;

    while (off < end) {
        uint32_t cmd = le32(data + off);
        uint32_t len = le32(data + off + 4);
        if (cmd == LC_FILESET_ENTRY) {
            if (len < 40U) return 0;
            uint32_t name_off = le32(data + off + 24);
            if (name_off < 32U || name_off >= len) return 0;
            uint32_t idx = name_off;
            while (idx < len && data[off + idx] != 0U) ++idx;
            if (idx == len) return 0;

            uint64_t hdr = le64(data + off + 16);
            uint64_t vmaddr = le64(data + off + 8);
            if (hdr > size || size - hdr < 32U || (hdr & 7U)) return 0;

            int covered = 0;
            for (size_t i = 0; i < out->count; ++i) {
                const macho_segment_t *p = &out->segments[i];
                if (hdr >= p->file_offset &&
                    (hdr - p->file_offset) <= p->file_size &&
                    32U <= p->file_size - (hdr - p->file_offset) &&
                    vmaddr == p->address + (hdr - p->file_offset)) {
                    covered = 1;
                }
            }
            if (!covered) return 0;

            static const char kKernelName[] = "com.apple.kernel";
            if ((idx - name_off) == sizeof(kKernelName) - 1U &&
                mem_eq(data + off + name_off, kKernelName, sizeof(kKernelName))) {
                if (found || le32(data + hdr + 12) != MH_EXECUTE ||
                    (le32(data + hdr + 8) & 0xffU) != (le32(data + 8) & 0xffU) ||
                    (le32(data + hdr + 24) & 0x80000000U) == 0U)
                    return 0;
                found = 1;
                macho_kernel_t member;
                if (!parse_header(data, size, (size_t)hdr, &member) || member.entry != out->entry)
                    return 0;
                for (size_t i = 0; i < member.count; ++i) {
                    const macho_segment_t *c = &member.segments[i];
                    int seg_cov = 0;
                    for (size_t j = 0; j < out->count; ++j) {
                        const macho_segment_t *p = &out->segments[j];
                        if (c->address >= p->address &&
                            (c->address - p->address) <= p->size &&
                            c->size <= p->size - (c->address - p->address) &&
                            (c->protection & ~p->protection) == 0U &&
                            (c->file_size == 0U ||
                             ((c->address - p->address) <= p->file_size &&
                              c->file_size <= p->file_size - (c->address - p->address) &&
                              c->file_offset == p->file_offset + (c->address - p->address)))) {
                            seg_cov = 1;
                        }
                    }
                    if (!seg_cov) return 0;
                }
            }
        }
        off += len;
    }
    return found;
}
