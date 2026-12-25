/* SPDX-License-Identifier: BSD-2-Clause-Patent */
#define _GNU_SOURCE
#include "gpt.h"

#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

/* 7C3457EF-0000-11AA-AA11-00306543ECAC (mixed-endian GPT format) */
const uint8_t kGuidAppleApfs[16] = {
    0xef, 0x57, 0x34, 0x7c, 0x00, 0x00, 0xaa, 0x11,
    0xaa, 0x11, 0x00, 0x30, 0x65, 0x43, 0xec, 0xac,
};

/* 0FC63DAF-8483-4772-8E79-3D69D8477DE4 */
const uint8_t kGuidLinuxData[16] = {
    0xaf, 0x3d, 0xc6, 0x0f, 0x83, 0x84, 0x72, 0x47,
    0x8e, 0x79, 0x3d, 0x69, 0xd8, 0x47, 0x7d, 0xe4,
};

uint32_t gpt_crc32(const void *data, size_t len)
{
    const uint8_t *p = (const uint8_t *)data;
    uint32_t crc = 0xffffffffU;
    for (size_t i = 0; i < len; ++i) {
        crc ^= p[i];
        for (int b = 0; b < 8; ++b) {
            uint32_t mask = -(crc & 1U);
            crc = (crc >> 1) ^ (0xedb88320U & mask);
        }
    }
    return ~crc;
}

static int pread_full(int fd, void *buf, size_t len, uint64_t off)
{
    uint8_t *p = (uint8_t *)buf;
    size_t done = 0;
    while (done < len) {
        ssize_t n = pread(fd, p + done, len - done, (off_t)(off + done));
        if (n < 0) {
            if (errno == EINTR) continue;
            return -errno;
        }
        if (n == 0) return -EIO;
        done += (size_t)n;
    }
    return 0;
}

static int pwrite_full(int fd, const void *buf, size_t len, uint64_t off)
{
    const uint8_t *p = (const uint8_t *)buf;
    size_t done = 0;
    while (done < len) {
        ssize_t n = pwrite(fd, p + done, len - done, (off_t)(off + done));
        if (n < 0) {
            if (errno == EINTR) continue;
            return -errno;
        }
        done += (size_t)n;
    }
    return 0;
}

void gpt_entry_name_ascii(const gpt_entry_t *e, char out[37])
{
    size_t i;
    for (i = 0; i < 36; ++i) {
        uint16_t ch = e->name[i];
        if (ch == 0) break;
        out[i] = (ch < 128) ? (char)ch : '?';
    }
    out[i] = '\0';
}

void gpt_set_entry_name_ascii(gpt_entry_t *e, const char *ascii)
{
    memset(e->name, 0, sizeof(e->name));
    size_t len = strlen(ascii);
    if (len > 36) len = 36;
    for (size_t i = 0; i < len; ++i) {
        e->name[i] = (uint16_t)(uint8_t)ascii[i];
    }
}

bool gpt_entry_is_unused(const gpt_entry_t *e)
{
    for (size_t i = 0; i < 16; ++i) {
        if (e->type_guid[i] != 0) return false;
    }
    return true;
}

static int hex_val(char c)
{
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}

bool gpt_parse_guid(const char *s, uint8_t out[16])
{
    /* Standard 36-char GUID: XXXXXXXX-XXXX-XXXX-XXXX-XXXXXXXXXXXX */
    if (!s || strlen(s) != 36) return false;
    if (s[8] != '-' || s[13] != '-' || s[18] != '-' || s[23] != '-') return false;
    uint8_t raw[16];
    static const int pos[16] = {
        0, 2, 4, 6, 9, 11, 14, 16, 19, 21, 24, 26, 28, 30, 32, 34
    };
    for (int i = 0; i < 16; ++i) {
        int hi = hex_val(s[pos[i]]);
        int lo = hex_val(s[pos[i] + 1]);
        if (hi < 0 || lo < 0) return false;
        raw[i] = (uint8_t)((hi << 4) | lo);
    }
    /* GPT mixed-endian layout */
    out[0] = raw[3]; out[1] = raw[2]; out[2] = raw[1]; out[3] = raw[0];
    out[4] = raw[5]; out[5] = raw[4];
    out[6] = raw[7]; out[7] = raw[6];
    memcpy(out + 8, raw + 8, 8);
    return true;
}

static bool verify_header_crc(const gpt_header_t *h)
{
    if (h->signature != GPT_SIGNATURE) return false;
    if (h->header_size != sizeof(gpt_header_t)) return false;
    if (h->entry_size != GPT_ENTRY_SIZE) return false;
    if (h->num_entries == 0 || h->num_entries > GPT_MAX_ENTRIES) return false;
    gpt_header_t tmp = *h;
    tmp.header_crc32 = 0;
    return gpt_crc32(&tmp, sizeof(tmp)) == h->header_crc32;
}

int gpt_read_and_verify(int fd, uint32_t sector_size, uint64_t total_sectors, gpt_table_t *out)
{
    if (sector_size != 4096U && sector_size != 512U) return -EINVAL;
    if (total_sectors < 64) return -EINVAL;

    memset(out, 0, sizeof(*out));
    out->sector_size = sector_size;
    out->total_sectors = total_sectors;

    uint8_t sec[4096];
    int rc = pread_full(fd, sec, sector_size, (uint64_t)sector_size * 1ULL);
    if (rc) return rc;
    memcpy(&out->primary_hdr, sec, sizeof(gpt_header_t));
    if (!verify_header_crc(&out->primary_hdr) || out->primary_hdr.my_lba != 1ULL) {
        fprintf(stderr, "gpt: invalid primary GPT header or CRC\n");
        return -EINVAL;
    }

    uint64_t backup_lba = out->primary_hdr.alternate_lba;
    if (backup_lba != total_sectors - 1ULL) {
        fprintf(stderr, "gpt: alternate_lba=%llu != total_sectors-1 (%llu)\n",
                (unsigned long long)backup_lba, (unsigned long long)(total_sectors - 1ULL));
        return -EINVAL;
    }

    rc = pread_full(fd, sec, sector_size, backup_lba * sector_size);
    if (rc) return rc;
    memcpy(&out->backup_hdr, sec, sizeof(gpt_header_t));
    if (!verify_header_crc(&out->backup_hdr) || out->backup_hdr.my_lba != backup_lba ||
        out->backup_hdr.alternate_lba != 1ULL) {
        fprintf(stderr, "gpt: invalid backup GPT header or CRC\n");
        return -EINVAL;
    }

    out->num_entries = out->primary_hdr.num_entries;
    size_t array_bytes = (size_t)out->num_entries * GPT_ENTRY_SIZE;
    rc = pread_full(fd, out->entries, array_bytes, out->primary_hdr.entries_lba * sector_size);
    if (rc) return rc;
    uint32_t pcrc = gpt_crc32(out->entries, array_bytes);
    if (pcrc != out->primary_hdr.entries_crc32) {
        fprintf(stderr, "gpt: primary entries CRC mismatch\n");
        return -EINVAL;
    }

    gpt_entry_t backup_entries[GPT_MAX_ENTRIES];
    rc = pread_full(fd, backup_entries, array_bytes, out->backup_hdr.entries_lba * sector_size);
    if (rc) return rc;
    if (gpt_crc32(backup_entries, array_bytes) != out->backup_hdr.entries_crc32 ||
        memcmp(backup_entries, out->entries, array_bytes) != 0) {
        fprintf(stderr, "gpt: backup entries mismatch primary entries\n");
        return -EINVAL;
    }

    return 0;
}

int gpt_find_by_name(const gpt_table_t *t, const char *name)
{
    char buf[37];
    for (uint32_t i = 0; i < t->num_entries; ++i) {
        if (gpt_entry_is_unused(&t->entries[i])) continue;
        gpt_entry_name_ascii(&t->entries[i], buf);
        if (strcmp(buf, name) == 0) return (int)i;
    }
    return -1;
}

int gpt_find_free_slot(const gpt_table_t *t)
{
    for (uint32_t i = 0; i < t->num_entries; ++i) {
        if (gpt_entry_is_unused(&t->entries[i])) return (int)i;
    }
    return -1;
}

int gpt_plan_userdata_split(uint64_t ud_first_lba, uint64_t ud_last_lba,
                            uint64_t old_f2fs_blocks, uint64_t blks_per_sec,
                            uint64_t new_part_sectors, uint64_t align_sectors,
                            uint64_t safety_margin_blocks, split_plan_t *plan)
{
    if (!plan || ud_last_lba <= ud_first_lba || blks_per_sec == 0 || new_part_sectors == 0) {
        return -EINVAL;
    }
    if (align_sectors == 0) align_sectors = 1;

    uint64_t ud_sectors = ud_last_lba - ud_first_lba + 1ULL;
    if (old_f2fs_blocks > ud_sectors) {
        fprintf(stderr, "plan: F2FS block_count (%llu) exceeds userdata sectors (%llu)\n",
                (unsigned long long)old_f2fs_blocks, (unsigned long long)ud_sectors);
        return -EINVAL;
    }
    if (new_part_sectors + blks_per_sec * 64ULL >= ud_sectors) {
        fprintf(stderr, "plan: requested new partition size (%llu sectors) too large for userdata (%llu)\n",
                (unsigned long long)new_part_sectors, (unsigned long long)ud_sectors);
        return -ENOSPC;
    }

    /* Place new partition at tail of userdata, start aligned down to align_sectors (so size >= requested). */
    uint64_t raw_new_first = ud_last_lba + 1ULL - new_part_sectors;
    uint64_t new_part_first = (raw_new_first / align_sectors) * align_sectors;
    if (new_part_first <= ud_first_lba + blks_per_sec * 64ULL) {
        return -ENOSPC;
    }
    uint64_t new_ud_last = new_part_first - 1ULL;
    uint64_t new_ud_sectors = new_ud_last - ud_first_lba + 1ULL;
    if (new_ud_sectors <= safety_margin_blocks + blks_per_sec) {
        return -ENOSPC;
    }

    /*
     * Exact kernel update_sb_metadata() math (fs/f2fs/gc.c):
     *   ioctl target must satisfy: target % blks_per_sec == 0.
     *   kernel computes: secs = (old_f2fs_blocks - target) / blks_per_sec
     *   kernel writes:   expected_final = old_f2fs_blocks - secs * blks_per_sec
     * Notice that if old_f2fs_blocks % blks_per_sec == rem != 0, expected_final = target + rem!
     * Therefore we choose target so that expected_final <= new_ud_sectors - safety_margin_blocks.
     */
    uint64_t max_allowed_final = new_ud_sectors - safety_margin_blocks;
    uint64_t rem = old_f2fs_blocks % blks_per_sec;
    if (max_allowed_final <= rem) return -ENOSPC;
    uint64_t target = ((max_allowed_final - rem) / blks_per_sec) * blks_per_sec;
    if (target == 0 || target >= old_f2fs_blocks) {
        return -EINVAL;
    }
    uint64_t secs_shrunk = (old_f2fs_blocks - target) / blks_per_sec;
    uint64_t expected_final = old_f2fs_blocks - secs_shrunk * blks_per_sec;
    if (expected_final > new_ud_sectors) {
        return -EINVAL;
    }

    memset(plan, 0, sizeof(*plan));
    plan->old_f2fs_blocks = old_f2fs_blocks;
    plan->blks_per_sec = blks_per_sec;
    plan->target_ioctl_blocks = target;
    plan->expected_final_blocks = expected_final;
    plan->new_ud_first_lba = ud_first_lba;
    plan->new_ud_last_lba = new_ud_last;
    plan->new_part_first_lba = new_part_first;
    plan->new_part_last_lba = ud_last_lba;
    plan->new_part_sectors = ud_last_lba - new_part_first + 1ULL;
    return 0;
}

int gpt_apply_split(gpt_table_t *t, int ud_idx, const split_plan_t *plan,
                    const char *new_name, const uint8_t type_guid[16], const uint8_t part_guid[16])
{
    if (!t || !plan || ud_idx < 0 || (uint32_t)ud_idx >= t->num_entries) return -EINVAL;
    if (gpt_find_by_name(t, new_name) >= 0) {
        fprintf(stderr, "gpt: partition '%s' already exists\n", new_name);
        return -EEXIST;
    }

    gpt_entry_t *ud = &t->entries[ud_idx];
    if (ud->first_lba != plan->new_ud_first_lba || ud->last_lba != plan->new_part_last_lba) {
        return -EINVAL;
    }

    /* Safety invariant: userdata must not be followed by any overlapping partition */
    for (uint32_t i = 0; i < t->num_entries; ++i) {
        if ((int)i == ud_idx || gpt_entry_is_unused(&t->entries[i])) continue;
        if (t->entries[i].last_lba >= ud->first_lba) {
            char nm[37];
            gpt_entry_name_ascii(&t->entries[i], nm);
            fprintf(stderr, "gpt: refusing split because partition '%s' lies at/after userdata\n", nm);
            return -EINVAL;
        }
    }

    int slot = gpt_find_free_slot(t);
    if (slot < 0) return -ENOSPC;

    ud->last_lba = plan->new_ud_last_lba;

    gpt_entry_t *np = &t->entries[slot];
    memset(np, 0, sizeof(*np));
    memcpy(np->type_guid, type_guid, 16);
    memcpy(np->part_guid, part_guid, 16);
    np->first_lba = plan->new_part_first_lba;
    np->last_lba = plan->new_part_last_lba;
    np->attributes = 0;
    gpt_set_entry_name_ascii(np, new_name);

    size_t array_bytes = (size_t)t->num_entries * GPT_ENTRY_SIZE;
    uint32_t entries_crc = gpt_crc32(t->entries, array_bytes);

    t->primary_hdr.entries_crc32 = entries_crc;
    t->primary_hdr.header_crc32 = 0;
    t->primary_hdr.header_crc32 = gpt_crc32(&t->primary_hdr, sizeof(gpt_header_t));

    t->backup_hdr.entries_crc32 = entries_crc;
    t->backup_hdr.header_crc32 = 0;
    t->backup_hdr.header_crc32 = gpt_crc32(&t->backup_hdr, sizeof(gpt_header_t));
    return 0;
}

int gpt_write_and_verify(int fd, const gpt_table_t *t)
{
    uint32_t ssz = t->sector_size;
    size_t array_bytes = (size_t)t->num_entries * GPT_ENTRY_SIZE;
    uint8_t sec[4096];

    /* 1. Write Backup GPT entries + header first */
    int rc = pwrite_full(fd, t->entries, array_bytes, t->backup_hdr.entries_lba * ssz);
    if (rc) return rc;
    memset(sec, 0, ssz);
    memcpy(sec, &t->backup_hdr, sizeof(gpt_header_t));
    rc = pwrite_full(fd, sec, ssz, t->backup_hdr.my_lba * ssz);
    if (rc) return rc;
    if (fsync(fd) != 0) return -errno;

    /* 2. Write Primary GPT entries + header */
    rc = pwrite_full(fd, t->entries, array_bytes, t->primary_hdr.entries_lba * ssz);
    if (rc) return rc;
    memset(sec, 0, ssz);
    memcpy(sec, &t->primary_hdr, sizeof(gpt_header_t));
    rc = pwrite_full(fd, sec, ssz, t->primary_hdr.my_lba * ssz);
    if (rc) return rc;
    if (fsync(fd) != 0) return -errno;

    /* 3. Read back and verify CRCs */
    gpt_table_t check;
    rc = gpt_read_and_verify(fd, ssz, t->total_sectors, &check);
    if (rc) return rc;
    if (check.primary_hdr.entries_crc32 != t->primary_hdr.entries_crc32) return -EIO;
    return 0;
}

/* Binary GPT backup format ("ZGPT") storing exact raw primary & backup regions. */
#define ZGPT_MAGIC 0x5450475AU

typedef struct __attribute__((packed)) {
    uint32_t magic;
    uint32_t sector_size;
    uint64_t total_sectors;
    uint64_t primary_entries_lba;
    uint64_t backup_entries_lba;
    uint32_t entries_bytes;
    uint32_t reserved;
} zgpt_backup_hdr_t;

int gpt_backup_save(int disk_fd, const gpt_table_t *t, const char *backup_path)
{
    uint32_t ssz = t->sector_size;
    uint32_t entries_bytes = t->num_entries * GPT_ENTRY_SIZE;
    uint8_t p_hdr_sec[4096], b_hdr_sec[4096];
    uint8_t p_arr[GPT_MAX_ENTRIES * GPT_ENTRY_SIZE];
    uint8_t b_arr[GPT_MAX_ENTRIES * GPT_ENTRY_SIZE];

    int rc = pread_full(disk_fd, p_hdr_sec, ssz, (uint64_t)ssz * 1ULL);
    if (rc) return rc;
    rc = pread_full(disk_fd, p_arr, entries_bytes, t->primary_hdr.entries_lba * ssz);
    if (rc) return rc;
    rc = pread_full(disk_fd, b_arr, entries_bytes, t->backup_hdr.entries_lba * ssz);
    if (rc) return rc;
    rc = pread_full(disk_fd, b_hdr_sec, ssz, t->backup_hdr.my_lba * ssz);
    if (rc) return rc;

    int bfd = open(backup_path, O_WRONLY | O_CREAT | O_TRUNC, 0600);
    if (bfd < 0) return -errno;

    zgpt_backup_hdr_t bh = {
        .magic = ZGPT_MAGIC,
        .sector_size = ssz,
        .total_sectors = t->total_sectors,
        .primary_entries_lba = t->primary_hdr.entries_lba,
        .backup_entries_lba = t->backup_hdr.entries_lba,
        .entries_bytes = entries_bytes,
        .reserved = 0,
    };

    uint64_t off = 0;
    rc = pwrite_full(bfd, &bh, sizeof(bh), off); off += sizeof(bh);
    if (!rc) { rc = pwrite_full(bfd, p_hdr_sec, ssz, off); off += ssz; }
    if (!rc) { rc = pwrite_full(bfd, p_arr, entries_bytes, off); off += entries_bytes; }
    if (!rc) { rc = pwrite_full(bfd, b_arr, entries_bytes, off); off += entries_bytes; }
    if (!rc) { rc = pwrite_full(bfd, b_hdr_sec, ssz, off); off += ssz; }
    if (!rc && fsync(bfd) != 0) rc = -errno;
    close(bfd);
    return rc;
}

int gpt_backup_restore(int disk_fd, uint32_t sector_size, uint64_t total_sectors, const char *backup_path)
{
    int bfd = open(backup_path, O_RDONLY);
    if (bfd < 0) return -errno;

    zgpt_backup_hdr_t bh;
    uint64_t off = 0;
    int rc = pread_full(bfd, &bh, sizeof(bh), off); off += sizeof(bh);
    if (rc) { close(bfd); return rc; }

    if (bh.magic != ZGPT_MAGIC || bh.sector_size != sector_size ||
        bh.total_sectors != total_sectors || bh.entries_bytes > GPT_MAX_ENTRIES * GPT_ENTRY_SIZE) {
        fprintf(stderr, "restore: backup metadata does not match target disk geometry\n");
        close(bfd);
        return -EINVAL;
    }

    uint8_t p_hdr_sec[4096], b_hdr_sec[4096];
    uint8_t p_arr[GPT_MAX_ENTRIES * GPT_ENTRY_SIZE];
    uint8_t b_arr[GPT_MAX_ENTRIES * GPT_ENTRY_SIZE];

    rc = pread_full(bfd, p_hdr_sec, sector_size, off); off += sector_size;
    if (!rc) { rc = pread_full(bfd, p_arr, bh.entries_bytes, off); off += bh.entries_bytes; }
    if (!rc) { rc = pread_full(bfd, b_arr, bh.entries_bytes, off); off += bh.entries_bytes; }
    if (!rc) { rc = pread_full(bfd, b_hdr_sec, sector_size, off); off += sector_size; }
    close(bfd);
    if (rc) return rc;

    /* Write backup first, then primary, then verify */
    rc = pwrite_full(disk_fd, b_arr, bh.entries_bytes, bh.backup_entries_lba * sector_size);
    if (!rc) rc = pwrite_full(disk_fd, b_hdr_sec, sector_size, (total_sectors - 1ULL) * sector_size);
    if (!rc && fsync(disk_fd) != 0) rc = -errno;
    if (!rc) rc = pwrite_full(disk_fd, p_arr, bh.entries_bytes, bh.primary_entries_lba * sector_size);
    if (!rc) rc = pwrite_full(disk_fd, p_hdr_sec, sector_size, (uint64_t)sector_size * 1ULL);
    if (!rc && fsync(disk_fd) != 0) rc = -errno;
    if (rc) return rc;

    gpt_table_t verify;
    return gpt_read_and_verify(disk_fd, sector_size, total_sectors, &verify);
}
