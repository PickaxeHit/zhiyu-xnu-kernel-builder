/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * Host unit tests for zhiyu bare-metal ABL->XNU shim modules:
 *   1. Real Lenovo TB378FC (zhiyu) stock-runtime-fdt.dtb memory layout + initrd + splash parsing
 *   2. Real ADT scanning & dynamic /chosen memory property patching
 *   3. Real Mach-O kernel parsing (when prebuilt kernel.macho is present)
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <assert.h>

#include "boot_abi.h"
#include "bundle.h"
#include "fdt_mem.h"
#include "macho.h"
#include "adt.h"
#include "lz4.h"
#include "hw_identity.h"

static uint8_t *read_file(const char *path, size_t *out_len)
{
    FILE *f = fopen(path, "rb");
    if (!f) return NULL;
    fseek(f, 0, SEEK_END);
    long sz = ftell(f);
    fseek(f, 0, SEEK_SET);
    if (sz <= 0) { fclose(f); return NULL; }
    uint8_t *buf = (uint8_t *)malloc((size_t)sz);
    assert(buf != NULL);
    assert(fread(buf, 1, (size_t)sz, f) == (size_t)sz);
    fclose(f);
    *out_len = (size_t)sz;
    return buf;
}

static void put_le32(uint8_t *p, uint32_t v)
{
    p[0] = (uint8_t)v; p[1] = (uint8_t)(v >> 8);
    p[2] = (uint8_t)(v >> 16); p[3] = (uint8_t)(v >> 24);
}

/* Construct a minimal valid ADT with root + /chosen + /chosen/memory-map for unit testing. */
static size_t build_test_adt(uint8_t *buf, size_t cap)
{
    memset(buf, 0, cap);
    size_t pos = 0;

    /* Root node: 1 prop ("name"="device-tree"), 1 child ("chosen") */
    put_le32(buf + pos, 1); put_le32(buf + pos + 4, 1); pos += 8;
    strcpy((char *)(buf + pos), "name"); put_le32(buf + pos + 32, 12);
    memcpy(buf + pos + 36, "device-tree", 12); pos += 36 + 12;

    /* /chosen node: 2 props ("name"="chosen", "random-seed"=16B), 1 child ("memory-map") */
    put_le32(buf + pos, 2); put_le32(buf + pos + 4, 1); pos += 8;
    strcpy((char *)(buf + pos), "name"); put_le32(buf + pos + 32, 7);
    memcpy(buf + pos + 36, "chosen", 7); pos += 36 + 8;
    strcpy((char *)(buf + pos), "random-seed"); put_le32(buf + pos + 32, 16);
    pos += 36 + 16;

    /* /chosen/memory-map: 3 props ("name", "PackedRAMDisk", "TrustCache"), 0 children */
    put_le32(buf + pos, 3); put_le32(buf + pos + 4, 0); pos += 8;
    strcpy((char *)(buf + pos), "name"); put_le32(buf + pos + 32, 11);
    memcpy(buf + pos + 36, "memory-map", 11); pos += 36 + 12;
    strcpy((char *)(buf + pos), "PackedRAMDisk"); put_le32(buf + pos + 32, 16);
    pos += 36 + 16;
    strcpy((char *)(buf + pos), "TrustCache"); put_le32(buf + pos + 32, 16);
    pos += 36 + 16;

    assert(pos < cap);
    return pos;
}

static uint32_t test_smem_read32(void *ctx, uint32_t off)
{
    const uint8_t *buf = (const uint8_t *)ctx;
    /* Trap any access outside SM8750 readable pages [0x1000, 0x9E000) and [0x1FF000, 0x200000) */
    assert((off & 3U) == 0U);
    assert((off >= 0x1000U && off + 4U <= 0x9E000U) ||
           (off >= 0x1FF000U && off + 4U <= 0x200000U));
    uint32_t v;
    memcpy(&v, buf + off, 4);
    return v;
}

static const uint8_t *find_root_prop(const uint8_t *t, size_t tlen, const char *key, size_t *out_len)
{
    uint32_t props;
    memcpy(&props, t, 4);
    size_t pos = 8;
    for (uint32_t i = 0; i < props; ++i) {
        uint32_t vl;
        memcpy(&vl, t + pos + 32, 4);
        if (strcmp((const char *)(t + pos), key) == 0) {
            if (out_len) *out_len = vl;
            return t + pos + 36;
        }
        pos += 36 + ((vl + 3U) & ~3U);
        assert(pos <= tlen);
    }
    return NULL;
}

int main(void)
{
    /* Test 1: Optional real stock-runtime-fdt.dtb via TEST_FDT */
    size_t fdt_len = 0;
    const char *fdt_env = getenv("TEST_FDT");
    uint8_t *fdt = fdt_env ? read_file(fdt_env, &fdt_len) : NULL;
    zhiyu_mem_layout_t mem;
    memset(&mem, 0, sizeof(mem));
    if (fdt) {
        assert(zhiyu_parse_fdt(fdt, fdt_len, kZhiyuBoardReserved, kZhiyuBoardReservedCount, &mem) == 1);
        printf("[PASS] FDT parsed: dram=%llu MiB, main_base=0x%llx, main_span=0x%llx, usable=%llu MiB, excl=%u, out=%u\n",
               (unsigned long long)(mem.dram_size >> 20),
               (unsigned long long)mem.main_base,
               (unsigned long long)mem.main_span,
               (unsigned long long)(mem.main_usable >> 20),
               mem.excluded_count, mem.outside_count);
        printf("       initrd=0x%llx..0x%llx, splash=0x%llx (0x%llx)\n",
               (unsigned long long)mem.initrd_start, (unsigned long long)mem.initrd_end,
               (unsigned long long)mem.splash_base, (unsigned long long)mem.splash_size);

        assert(mem.dram_size == (12ULL << 30));
        assert(mem.main_base == 0x880000000ULL);
        assert(mem.main_span == 0x27ff00000ULL);
        assert(mem.splash_base == 0xfc800000ULL);
        assert(mem.splash_size == 0x2b00000ULL);
        assert(mem.initrd_start == 0xb712f000ULL);
        assert(mem.initrd_end == 0xb7fff2ecULL);
        /* Verify low ramoops 0xc2000000..0xc2400000 is excluded from outside[] */
        for (uint32_t i = 0; i < mem.outside_count; ++i) {
            assert(mem.outside[i].end <= 0xc2000000ULL || mem.outside[i].start >= 0xc2400000ULL);
        }
        free(fdt);
    } else {
        printf("[SKIP] Test 1: TEST_FDT not set (synthetic memory layout used for ADT test)\n");
        mem.dram_base = 0x80000000ULL;
        mem.dram_size = 12ULL << 30;
        mem.main_base = 0x880000000ULL;
        mem.main_span = 0x27ff00000ULL;
        mem.main_usable = mem.main_span;
        mem.bank_count = 1;
        mem.banks[0].start = mem.main_base;
        mem.banks[0].end = mem.main_base + mem.main_span;
        mem.main[0] = mem.banks[0];
    }

    /* Test 2: ADT dynamic patching + scan */
    uint8_t adt_buf[32768];
    size_t adt_len = build_test_adt(adt_buf, sizeof(adt_buf));
    mem_run_t banks[EM_MAX_BANKS], excl[EM_MAX_EXCLUDED], outside[EM_MAX_OUTSIDE];
    memset(outside, 0, sizeof(outside));
    for (uint32_t i = 0; i < mem.bank_count; ++i) {
        banks[i].base = mem.banks[i].start; banks[i].size = mem.banks[i].end - mem.banks[i].start;
    }
    for (uint32_t i = 0; i < mem.excluded_count; ++i) {
        excl[i].base = mem.excluded[i].start; excl[i].size = mem.excluded[i].end - mem.excluded[i].start;
    }
    for (uint32_t i = 0; i < mem.outside_count; ++i) {
        outside[i].base = mem.outside[i].start; outside[i].size = mem.outside[i].end - mem.outside[i].start;
    }

    assert(adt_set_chosen_property(adt_buf, &adt_len, sizeof(adt_buf), "dram-base",
                                   (const uint8_t *)&mem.dram_base, sizeof(mem.dram_base)));
    assert(adt_set_chosen_property(adt_buf, &adt_len, sizeof(adt_buf), "dram-size",
                                   (const uint8_t *)&mem.dram_size, sizeof(mem.dram_size)));
    assert(adt_set_chosen_property(adt_buf, &adt_len, sizeof(adt_buf), "darwinboot-dram-banks",
                                   (const uint8_t *)banks, mem.bank_count * sizeof(mem_run_t)));
    assert(adt_set_chosen_property(adt_buf, &adt_len, sizeof(adt_buf), "darwinboot-memory-size",
                                   (const uint8_t *)&mem.main_span, sizeof(mem.main_span)));
    assert(adt_set_chosen_property(adt_buf, &adt_len, sizeof(adt_buf), "darwinboot-memory-excluded",
                                   (const uint8_t *)excl, mem.excluded_count * sizeof(mem_run_t)));
    assert(adt_set_chosen_property(adt_buf, &adt_len, sizeof(adt_buf), "darwinboot-memory-outside",
                                   (const uint8_t *)outside, sizeof(outside)));

    adt_slots_t slots;
    assert(adt_scan(adt_buf, adt_len, &slots));
    assert(slots.window_size == mem.main_span);
    assert(slots.keep_packed == true);
    assert(slots.ramdisk_off != ADT_OFFSET_NONE);
    assert(slots.trust_off != ADT_OFFSET_NONE);
    printf("[PASS] ADT patched (%zu bytes) & validated: window=0x%llx, ramdisk_off=%zu, trust_off=%zu\n",
           adt_len, (unsigned long long)slots.window_size, slots.ramdisk_off, slots.trust_off);

    /* Test 3: Real XNU Mach-O (if present via TEST_KERNEL_MACHO or out/ci-kernel-26C62/kernel.macho) */
    const char *k_env = getenv("TEST_KERNEL_MACHO");
    const char *kpaths[] = {
        k_env ? k_env : "/nosnap/zhiyu-xnu-projects/out/ci-kernel-26C62/kernel.macho",
        "/nosnap/zhiyu-xnu-projects/out/zhiyu-kc.bin",
    };
    for (size_t i = 0; i < 2; ++i) {
        size_t klen = 0;
        uint8_t *kbuf = read_file(kpaths[i], &klen);
        if (kbuf) {
            macho_kernel_t k;
            assert(macho_parse_kernel(kbuf, klen, &k) == 1);
            uint64_t span = k.end - k.base;
            uint64_t ram_len = mem.main[0].end - mem.main[0].start;
            assert(span + (mem.main_span / 64ULL) + (16ULL << 20) < ram_len);
            printf("[PASS] Mach-O parsed (%s, %zu bytes): %zu segs, base=0x%llx, span=0x%llx (%.1f MiB), entry=0x%llx\n",
                   kpaths[i], klen, k.count, (unsigned long long)k.base, (unsigned long long)span,
                   (double)span / 1048576.0, (unsigned long long)k.entry);
            free(kbuf);
        }
    }

    /* Test 4: Real generated zhiyu-m1.adt end-to-end dynamic patching */
    size_t real_adt_len = 0;
    uint8_t *real_adt = read_file("/nosnap/zhiyu-xnu-projects/out/zhiyu-m1.adt", &real_adt_len);
    if (real_adt) {
        size_t cap = real_adt_len + ZHIYU_ADT_EXTRA_BYTES;
        uint8_t *work = (uint8_t *)malloc(cap);
        assert(work != NULL);
        memcpy(work, real_adt, real_adt_len);
        size_t len = real_adt_len;
        assert(adt_set_chosen_property(work, &len, cap, "dram-base",
                                       (const uint8_t *)&mem.dram_base, sizeof(mem.dram_base)));
        assert(adt_set_chosen_property(work, &len, cap, "dram-size",
                                       (const uint8_t *)&mem.dram_size, sizeof(mem.dram_size)));
        assert(adt_set_chosen_property(work, &len, cap, "darwinboot-dram-banks",
                                       (const uint8_t *)banks, mem.bank_count * sizeof(mem_run_t)));
        assert(adt_set_chosen_property(work, &len, cap, "darwinboot-memory-size",
                                       (const uint8_t *)&mem.main_span, sizeof(mem.main_span)));
        assert(adt_set_chosen_property(work, &len, cap, "darwinboot-memory-excluded",
                                       (const uint8_t *)excl, mem.excluded_count * sizeof(mem_run_t)));
        assert(adt_set_chosen_property(work, &len, cap, "darwinboot-memory-outside",
                                       (const uint8_t *)outside, sizeof(outside)));
        adt_slots_t real_slots;
        assert(adt_scan(work, len, &real_slots));
        assert(real_slots.window_size == mem.main_span);
        assert(real_slots.trust_off != ADT_OFFSET_NONE);
        printf("[PASS] Real zhiyu-m1.adt patched (%zu -> %zu bytes): window=0x%llx, trust_off=%zu\n",
               real_adt_len, len, (unsigned long long)real_slots.window_size, real_slots.trust_off);
        free(work);
        free(real_adt);
    }

    /* Test 5: Real generated zhiyu-m2.adt (PackedRAMDisk + TrustCache + GpuAddon + root-matching) */
    size_t m2_adt_len = 0;
    uint8_t *m2_adt = read_file("/nosnap/zhiyu-xnu-projects/out/zhiyu-m2.adt", &m2_adt_len);
    if (m2_adt) {
        size_t cap = m2_adt_len + ZHIYU_ADT_EXTRA_BYTES;
        uint8_t *work = (uint8_t *)malloc(cap);
        assert(work != NULL);
        memcpy(work, m2_adt, m2_adt_len);
        size_t len = m2_adt_len;
        assert(adt_set_chosen_property(work, &len, cap, "dram-base",
                                       (const uint8_t *)&mem.dram_base, sizeof(mem.dram_base)));
        assert(adt_set_chosen_property(work, &len, cap, "dram-size",
                                       (const uint8_t *)&mem.dram_size, sizeof(mem.dram_size)));
        assert(adt_set_chosen_property(work, &len, cap, "darwinboot-dram-banks",
                                       (const uint8_t *)banks, mem.bank_count * sizeof(mem_run_t)));
        assert(adt_set_chosen_property(work, &len, cap, "darwinboot-memory-size",
                                       (const uint8_t *)&mem.main_span, sizeof(mem.main_span)));
        assert(adt_set_chosen_property(work, &len, cap, "darwinboot-memory-excluded",
                                       (const uint8_t *)excl, mem.excluded_count * sizeof(mem_run_t)));
        assert(adt_set_chosen_property(work, &len, cap, "darwinboot-memory-outside",
                                       (const uint8_t *)outside, sizeof(outside)));
        adt_slots_t m2_slots;
        assert(adt_scan(work, len, &m2_slots));
        assert(m2_slots.window_size == mem.main_span);
        assert(m2_slots.keep_packed == true);
        assert(m2_slots.ramdisk_off != ADT_OFFSET_NONE);
        assert(m2_slots.trust_off != ADT_OFFSET_NONE);
        size_t rm_len = 0;
        assert(adt_find_chosen_property(work, len, "root-matching", &rm_len) != NULL && rm_len > 20);
        printf("[PASS] Real zhiyu-m2.adt patched (%zu -> %zu bytes): ramdisk=%zu, trust=%zu, root-matching=%zuB\n",
               m2_adt_len, len, m2_slots.ramdisk_off, m2_slots.trust_off, rm_len);
        free(work);
        free(m2_adt);
    }

    /* Test 6: ZHYB bundle discovery after prepended vendor_ramdisk (aligned & unaligned + decoy magic) */
    {
        uint8_t fake_initrd[8192];
        memset(fake_initrd, 0xA5, sizeof(fake_initrd));
        /* Decoy "ZHYB" bytes inside vendor_ramdisk that should be rejected */
        memcpy(fake_initrd + 64, "ZHYB", 4);
        /* Place real bundle at an unaligned offset 4099 (simulating odd-sized vendor_ramdisk) */
        const size_t real_off = 4099;
        zhiyu_bundle_t b;
        memset(&b, 0, sizeof(b));
        b.magic = ZHIYU_BUNDLE_MAGIC;
        b.version = ZHIYU_BUNDLE_VER;
        b.header_bytes = sizeof(zhiyu_bundle_t);
        b.kernel_bytes = 256;
        b.tree_bytes = 128;
        strcpy(b.command_line, "debug=0x8 serial=3 -v");
        memcpy(fake_initrd + real_off, &b, sizeof(b));

        zhiyu_bundle_t parsed;
        const uint8_t *payload = NULL;
        uint64_t found_off = 0;
        assert(zhiyu_find_bundle_in_range(fake_initrd, sizeof(fake_initrd), &parsed, &payload, &found_off));
        assert(found_off == real_off);
        assert(payload == fake_initrd + real_off + sizeof(zhiyu_bundle_t));
        assert(parsed.kernel_bytes == 256 && parsed.tree_bytes == 128);
        assert(strcmp(parsed.command_line, "debug=0x8 serial=3 -v") == 0);
        printf("[PASS] ZHYB bundle discovered after vendor_ramdisk + decoy magic (offset=%llu)\n",
               (unsigned long long)found_off);
    }

    /* Test 7: ZHYB bundle validation with ZHIYU_BUNDLE_FLAG_KC_LZ4 */
    {
        uint8_t buf[sizeof(zhiyu_bundle_t) + 64];
        memset(buf, 0, sizeof(buf));
        zhiyu_bundle_t *b = (zhiyu_bundle_t *)buf;
        b->magic = ZHIYU_BUNDLE_MAGIC;
        b->version = ZHIYU_BUNDLE_VER;
        b->flags = ZHIYU_BUNDLE_FLAG_KC_LZ4;
        b->header_bytes = sizeof(zhiyu_bundle_t);
        b->kernel_bytes = 32;
        b->tree_bytes = 16;
        b->reserved[0] = 4096;
        strcpy(b->command_line, "native-ufs-root=1");
        zhiyu_bundle_t out;
        const uint8_t *payload = NULL;
        assert(zhiyu_validate_bundle(buf, sizeof(buf), &out, &payload));
        assert(out.flags == ZHIYU_BUNDLE_FLAG_KC_LZ4 && out.reserved[0] == 4096);
        /* Reject missing raw length when LZ4 flag is set */
        b->reserved[0] = 0;
        assert(!zhiyu_validate_bundle(buf, sizeof(buf), &out, &payload));
        /* Reject non-zero reserved[0] when LZ4 flag is clear */
        b->flags = 0;
        b->reserved[0] = 4096;
        assert(!zhiyu_validate_bundle(buf, sizeof(buf), &out, &payload));
        /* Reject unknown flag bits */
        b->flags = 0x2;
        b->reserved[0] = 0;
        assert(!zhiyu_validate_bundle(buf, sizeof(buf), &out, &payload));
        /* Reject raw length above 256 MiB */
        b->flags = ZHIYU_BUNDLE_FLAG_KC_LZ4;
        b->reserved[0] = (256U << 20) + 1U;
        assert(!zhiyu_validate_bundle(buf, sizeof(buf), &out, &payload));
        printf("[PASS] ZHYB bundle LZ4 flag validation passed\n");
    }

    /* Test 8: Synthetic LZ4 frame decompression (literals, RLE overlap, long len, uncompressed block, errors) */
    {
        /* Frame 1: content_size=290, no block checksum, no content checksum.
         * Block 1 (compressed):
         *   - 4 literals "ABCD" (token 0x40)
         *   - 1 literal 'X' + match offset=1, match_len=4+15+240+1 = 260 (token 0x1F, lit 'X', off 0x01 0x00, ext 255, 1 -> wait: 4+15+255+1 = 275!)
         *   Wait: let's make total = 4 + 1 + 275 + 10 = 290:
         *     seq1: token=0x40, "ABCD" -> 4 bytes, offset=4, match_len=4 ("ABCD") -> 8 bytes
         *     seq2: token=0x1F, 'X' -> 9 bytes, offset=1, ext={255, 1} -> match_len = 4+15+255+1 = 275 'X's -> 284 bytes
         *     seq3: token=0x60, "123456" -> 290 bytes (end of block)
         */
        uint8_t expected[290];
        memcpy(expected, "ABCDABCD", 8);
        memset(expected + 8, 'X', 276);
        memcpy(expected + 284, "123456", 6);

        uint8_t frame1[64];
        size_t pos = 0;
        /* Magic 0x184D2204 LE */
        frame1[pos++] = 0x04; frame1[pos++] = 0x22; frame1[pos++] = 0x4D; frame1[pos++] = 0x18;
        /* FLG: ver=01, B.Indep=1, C.Size=1 => 0x68; BD: 4MB => 0x70 */
        frame1[pos++] = 0x68; frame1[pos++] = 0x70;
        /* ContentSize = 290 LE64 */
        put_le32(frame1 + pos, 290); put_le32(frame1 + pos + 4, 0); pos += 8;
        /* HC byte (not verified by decoder) */
        frame1[pos++] = 0x00;

        /* Block 1 compressed payload length placeholder */
        size_t blen_pos = pos; pos += 4;
        size_t bstart = pos;
        /* seq1: lit=4 ("ABCD"), match=4 (offset=4) */
        frame1[pos++] = 0x40;
        memcpy(frame1 + pos, "ABCD", 4); pos += 4;
        frame1[pos++] = 0x04; frame1[pos++] = 0x00;
        /* seq2: lit=1 ('X'), match=4+15+255+1=275 (offset=1) */
        frame1[pos++] = 0x1F;
        frame1[pos++] = 'X';
        frame1[pos++] = 0x01; frame1[pos++] = 0x00;
        frame1[pos++] = 255; frame1[pos++] = 1;
        /* seq3: lit=6 ("123456"), end of block */
        frame1[pos++] = 0x60;
        memcpy(frame1 + pos, "123456", 6); pos += 6;
        put_le32(frame1 + blen_pos, (uint32_t)(pos - bstart));

        /* EndMark */
        put_le32(frame1 + pos, 0); pos += 4;

        uint8_t out[290];
        memset(out, 0, sizeof(out));
        assert(zhiyu_lz4_decompress_frame(frame1, pos, out, sizeof(out)));
        assert(memcmp(out, expected, sizeof(expected)) == 0);
        /* Content size mismatch rejected */
        assert(!zhiyu_lz4_decompress_frame(frame1, pos, out, sizeof(out) - 1));
        /* Truncated input rejected */
        assert(!zhiyu_lz4_decompress_frame(frame1, pos - 2, out, sizeof(out)));

        /* Frame 2: uncompressed block (bit 31 set) + long literal length (20 bytes) */
        uint8_t frame2[64];
        size_t p2 = 0;
        frame2[p2++] = 0x04; frame2[p2++] = 0x22; frame2[p2++] = 0x4D; frame2[p2++] = 0x18;
        frame2[p2++] = 0x60; frame2[p2++] = 0x70; frame2[p2++] = 0x00; /* ver=01, B.Indep=1, no C.Size */
        /* Block 1: uncompressed 10 bytes */
        put_le32(frame2 + p2, 0x80000000U | 10U); p2 += 4;
        memcpy(frame2 + p2, "0123456789", 10); p2 += 10;
        /* Block 2: compressed long literal (20 bytes: token=0xF0, ext=5) */
        put_le32(frame2 + p2, 22U); p2 += 4;
        frame2[p2++] = 0xF0; frame2[p2++] = 5;
        memcpy(frame2 + p2, "ABCDEFGHIJKLMNOPQRST", 20); p2 += 20;
        /* EndMark */
        put_le32(frame2 + p2, 0); p2 += 4;

        uint8_t out2[30];
        assert(zhiyu_lz4_decompress_frame(frame2, p2, out2, sizeof(out2)));
        assert(memcmp(out2, "0123456789ABCDEFGHIJKLMNOPQRST", 30) == 0);
        printf("[PASS] Synthetic LZ4 frame tests passed (RLE overlap, long len, uncompressed block, errors)\n");
    }

    /* Test 9: Real zhiyu-kc.bin LZ4 round-trip + Mach-O parse */
    {
        const char *kc_path = "/nosnap/zhiyu-xnu-projects/out/zhiyu-kc.bin";
        const char *lz4_path = "/nosnap/zhiyu-xnu-projects/out/tmp/test_kc.lz4";
        size_t raw_len = 0;
        uint8_t *raw = read_file(kc_path, &raw_len);
        if (raw) {
            char cmd[512];
            snprintf(cmd, sizeof(cmd),
                     "/usr/bin/lz4 -f -9 -BI --no-frame-crc --content-size -q %s %s",
                     kc_path, lz4_path);
            assert(system(cmd) == 0);
            size_t comp_len = 0;
            uint8_t *comp = read_file(lz4_path, &comp_len);
            assert(comp != NULL && comp_len > 0 && comp_len < raw_len);
            uint8_t *decomp = (uint8_t *)malloc(raw_len);
            assert(decomp != NULL);
            assert(zhiyu_lz4_decompress_frame(comp, comp_len, decomp, raw_len));
            assert(memcmp(decomp, raw, raw_len) == 0);
            macho_kernel_t k;
            assert(macho_parse_kernel(decomp, raw_len, &k));
            printf("[PASS] Real zhiyu-kc.bin LZ4 round-trip: %.2f MiB -> %.2f MiB, bit-exact, Mach-O entry=0x%llx\n",
                   (double)raw_len / 1048576.0, (double)comp_len / 1048576.0,
                   (unsigned long long)k.entry);
            free(decomp);
            free(comp);
            free(raw);
            remove(lz4_path);
        }
    }

    /* Test 10: SHA-256 & CRC-32 known test vectors */
    {
        uint8_t digest[32];
        zhiyu_sha256((const uint8_t *)"abc", 3, digest);
        static const uint8_t exp_abc[32] = {
            0xba, 0x78, 0x16, 0xbf, 0x8f, 0x01, 0xcf, 0xea,
            0x41, 0x41, 0x40, 0xde, 0x5d, 0xae, 0x22, 0x23,
            0xb0, 0x03, 0x61, 0xa3, 0x96, 0x17, 0x7a, 0x9c,
            0xb4, 0x10, 0xff, 0x61, 0xf2, 0x00, 0x15, 0xad,
        };
        assert(memcmp(digest, exp_abc, 32) == 0);
        assert(zhiyu_crc32((const uint8_t *)"123456789", 9) == 0xCBF43926U);
        printf("[PASS] SHA-256 and CRC-32 standard vectors verified\n");
    }

    /* Test 11: Synthetic 2 MiB SMEM socinfo parse with XPU trap bounds */
    {
        uint8_t *smem = (uint8_t *)calloc(1, 0x200000U);
        assert(smem != NULL);
        /* $TOC at 0x1FF000 */
        put_le32(smem + 0x1FF000, 0x434F5424U);
        put_le32(smem + 0x1FF004, 1U);
        put_le32(smem + 0x1FF008, 2U);
        /* Entry 0: non-global dummy */
        put_le32(smem + 0x1FF020 + 12, 0x00010002U);
        /* Entry 1: global partition at 0x1000, size 0x9D000, cacheline 0x20 */
        put_le32(smem + 0x1FF020 + 48 + 0, 0x1000U);
        put_le32(smem + 0x1FF020 + 48 + 4, 0x9D000U);
        put_le32(smem + 0x1FF020 + 48 + 12, 0xFFFEFFFEU);
        put_le32(smem + 0x1FF020 + 48 + 16, 0x20U);
        /* $PRT at 0x1000 */
        put_le32(smem + 0x1000, 0x54525024U);
        put_le32(smem + 0x1004, 0xFFFEFFFEU);
        put_le32(smem + 0x1008, 0x9D000U);
        put_le32(smem + 0x100C, 0x20U + 16U + 16U + 16U + 0x80U + 16U + 536U);
        put_le32(smem + 0x1010, 0x9C000U);
        /* Item 99 (skipped) */
        put_le32(smem + 0x1020, 0xA5A5U | (99U << 16));
        put_le32(smem + 0x1024, 16U);
        put_le32(smem + 0x1028, 0U);
        /* Item 137 (socinfo) */
        uint32_t soc_hdr = 0x1040U;
        uint32_t soc_data = soc_hdr + 16U;
        put_le32(smem + soc_hdr, 0xA5A5U | (137U << 16));
        put_le32(smem + soc_hdr + 4, 0x80U);
        put_le32(smem + soc_hdr + 8, 0U);
        put_le32(smem + soc_data + 0x00, 0x16U);
        put_le32(smem + soc_data + 0x04, 639U);
        put_le32(smem + soc_data + 0x2C, 0x28DU);
        put_le32(smem + soc_data + 0x5C, 1U);
        put_le32(smem + soc_data + 0x60, 0xE74DBEABU);
        /* Item 603 (SMEM_DDR_INFO_ID, V7+4+m+s = 536 bytes) */
        uint32_t ddr_hdr = soc_data + 0x80U;
        uint32_t ddr_data = ddr_hdr + 16U;
        put_le32(smem + ddr_hdr, 0xA5A5U | (603U << 16));
        put_le32(smem + ddr_hdr + 4, 536U);
        put_le32(smem + ddr_hdr + 8, 0U);
        put_le32(smem + ddr_data + 0, 0x0901U); /* device_type=9 (LPDDR5X) */
        put_le32(smem + ddr_data + 208, 4U);     /* num_channels=4 */
        put_le32(smem + ddr_data + 216, 4U);     /* region_num=4 */
        put_le32(smem + ddr_data + 256, 15U);    /* hbb=15 */

        zhiyu_hw_socinfo_t soc;
        assert(zhiyu_parse_smem_socinfo(test_smem_read32, smem, &soc));
        assert(soc.valid == 1U && soc.fmt == 0x16U && soc.id == 639U &&
               soc.raw_id == 0x28DU && soc.foundry_id == 1U && soc.serial_num == 0xE74DBEABU);

        zhiyu_smem_ddr_info_t ddr;
        assert(zhiyu_parse_smem_ddr_info(test_smem_read32, smem, &ddr));
        assert(ddr.valid == 1U && ddr.item_bytes == 536U && ddr.device_type == 9U &&
               ddr.num_channels == 4U && ddr.region_num == 4U && ddr.hbb == 15U);

        /* Test 12: Apply derived identity onto real out/zhiyu.adt (placeholder ECID) */
        size_t z_len = 0;
        uint8_t *z_adt = read_file("/nosnap/zhiyu-xnu-projects/out/zhiyu.adt", &z_len);
        if (z_adt) {
            size_t cap = z_len + ZHIYU_ADT_EXTRA_BYTES;
            uint8_t *work = (uint8_t *)malloc(cap);
            assert(work != NULL);
            memcpy(work, z_adt, z_len);
            size_t len = z_len;

            size_t elen = 0;
            uint8_t *ecid_p = adt_find_chosen_property(work, len, "unique-chip-id", &elen);
            assert(ecid_p && elen == 8);
            uint64_t cur_ecid = 0;
            memcpy(&cur_ecid, ecid_p, 8);
            if (cur_ecid == ZHIYU_PLACEHOLDER_ECID) {
                zhiyu_identity_t id;
                assert(zhiyu_apply_hw_identity_to_adt(work, &len, cap, &soc, &id));
                adt_slots_t sl;
                assert(adt_scan(work, len, &sl));
                assert(sl.ramdisk_off != ADT_OFFSET_NONE && sl.trust_off != ADT_OFFSET_NONE);

                size_t slen = 0, mlen = 0, wlen = 0, nlen = 0;
                const uint8_t *sp = find_root_prop(work, len, "serial-number", &slen);
                const uint8_t *mp = find_root_prop(work, len, "mlb-serial-number", &mlen);
                assert(sp && slen == 11 && memcmp(sp, id.serial, 11) == 0);
                assert(mp && mlen == 18 && memcmp(mp, id.mlb, 18) == 0);
                ecid_p = adt_find_chosen_property(work, len, "unique-chip-id", &elen);
                assert(ecid_p && elen == 8 && memcmp(ecid_p, id.ecid, 8) == 0);
                uint8_t *wp = adt_find_chosen_property(work, len, "mac-address-wifi0", &wlen);
                assert(wp && wlen == 6 && memcmp(wp, id.wifi_mac, 6) == 0);

                uint8_t *nv = adt_find_chosen_property(work, len, "nvram-proxy-data", &nlen);
                assert(nv && nlen == 0x10000);
                static const uint8_t kVendorGuid[16] = {
                    0x4D, 0x1E, 0xDE, 0x05, 0x38, 0xC7, 0x4A, 0x6A,
                    0x9C, 0xC6, 0x4B, 0xCC, 0xA8, 0xB3, 0x8C, 0x14,
                };
                /* Verify MLB & ROM entries inside NVV3 */
                size_t npos = 24;
                int saw_mlb = 0, saw_rom = 0;
                while (npos < nlen && nv[npos] != 0xFF) {
                    uint32_t vnlen, vdlen, vcrc;
                    memcpy(&vnlen, nv + npos + 8, 4);
                    memcpy(&vdlen, nv + npos + 12, 4);
                    assert(memcmp(nv + npos + 16, kVendorGuid, 16) == 0);
                    memcpy(&vcrc, nv + npos + 32, 4);
                    const char *vname = (const char *)(nv + npos + 36);
                    const uint8_t *vdata = nv + npos + 36 + vnlen;
                    assert(zhiyu_crc32(vdata, vdlen) == vcrc);
                    if (strcmp(vname, "MLB") == 0) {
                        assert(vdlen == 17 && memcmp(vdata, id.mlb, 17) == 0);
                        saw_mlb = 1;
                    } else if (strcmp(vname, "ROM") == 0) {
                        assert(vdlen == 6 && memcmp(vdata, id.wifi_mac, 6) == 0);
                        saw_rom = 1;
                    }
                    npos += 36 + vnlen + vdlen;
                }
                assert(saw_mlb && saw_rom);
                for (size_t i = npos; i < nlen; ++i) assert(nv[i] == 0xFF);

                /* Second call must be a no-op because ECID is no longer placeholder */
                assert(!zhiyu_apply_hw_identity_to_adt(work, &len, cap, &soc, NULL));

                uint64_t ecid_u64 = 0;
                memcpy(&ecid_u64, id.ecid, 8);
                printf("[PASS] SMEM socinfo + hw_identity ADT patch verified (serial_num=0x%08x)\n", soc.serial_num);
                printf("       DERIVED ECID=%016llX SERIAL=%s MLB=%s WIFI_MAC=%02x:%02x:%02x:%02x:%02x:%02x\n",
                       (unsigned long long)ecid_u64, id.serial, id.mlb,
                       id.wifi_mac[0], id.wifi_mac[1], id.wifi_mac[2],
                       id.wifi_mac[3], id.wifi_mac[4], id.wifi_mac[5]);
            } else {
                printf("[SKIP] out/zhiyu.adt already has non-placeholder ECID\n");
            }
            free(work);
            free(z_adt);
        }
        free(smem);
    }

    printf("ALL SHIM TESTS PASSED!\n");
    return 0;
}
