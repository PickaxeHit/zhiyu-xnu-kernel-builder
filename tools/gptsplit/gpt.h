/* SPDX-License-Identifier: BSD-2-Clause-Patent */
#ifndef ZHIYU_GPT_H
#define ZHIYU_GPT_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define GPT_SECTOR_SIZE     4096U
#define GPT_MAX_ENTRIES     128U
#define GPT_ENTRY_SIZE      128U
#define GPT_SIGNATURE       0x5452415020494645ULL /* "EFI PART" */

/* Apple APFS GPT Partition Type GUID: 7C3457EF-0000-11AA-AA11-00306543ECAC (mixed-endian) */
extern const uint8_t kGuidAppleApfs[16];
/* Linux filesystem data GUID: 0FC63DAF-8483-4772-8E79-3D69D8477DE4 */
extern const uint8_t kGuidLinuxData[16];

typedef struct __attribute__((packed)) {
    uint64_t signature;
    uint32_t revision;
    uint32_t header_size;
    uint32_t header_crc32;
    uint32_t reserved;
    uint64_t my_lba;
    uint64_t alternate_lba;
    uint64_t first_usable_lba;
    uint64_t last_usable_lba;
    uint8_t  disk_guid[16];
    uint64_t entries_lba;
    uint32_t num_entries;
    uint32_t entry_size;
    uint32_t entries_crc32;
} gpt_header_t;

_Static_assert(sizeof(gpt_header_t) == 92, "gpt_header_t size");

typedef struct __attribute__((packed)) {
    uint8_t  type_guid[16];
    uint8_t  part_guid[16];
    uint64_t first_lba;
    uint64_t last_lba;
    uint64_t attributes;
    uint16_t name[36]; /* UTF-16LE */
} gpt_entry_t;

_Static_assert(sizeof(gpt_entry_t) == 128, "gpt_entry_t size");

typedef struct {
    uint32_t     sector_size;
    uint64_t     total_sectors;
    gpt_header_t primary_hdr;
    gpt_header_t backup_hdr;
    gpt_entry_t  entries[GPT_MAX_ENTRIES];
    uint32_t     num_entries;
} gpt_table_t;

/* Exact F2FS online shrink plan (accounts for kernel update_sb_metadata truncation). */
typedef struct {
    uint64_t old_f2fs_blocks;
    uint64_t blks_per_sec;
    uint64_t target_ioctl_blocks;    /* argument passed to F2FS_IOC_RESIZE_FS (aligned to blks_per_sec) */
    uint64_t expected_final_blocks;  /* actual raw_sb->block_count after kernel update_sb_metadata */
    uint64_t new_ud_first_lba;
    uint64_t new_ud_last_lba;
    uint64_t new_part_first_lba;
    uint64_t new_part_last_lba;
    uint64_t new_part_sectors;
} split_plan_t;

uint32_t gpt_crc32(const void *data, size_t len);
void     gpt_entry_name_ascii(const gpt_entry_t *e, char out[37]);
void     gpt_set_entry_name_ascii(gpt_entry_t *e, const char *ascii);
bool     gpt_entry_is_unused(const gpt_entry_t *e);
bool     gpt_parse_guid(const char *str, uint8_t out[16]);

int  gpt_read_and_verify(int fd, uint32_t sector_size, uint64_t total_sectors, gpt_table_t *out);
int  gpt_find_by_name(const gpt_table_t *t, const char *name);
int  gpt_find_free_slot(const gpt_table_t *t);

/* Compute F2FS shrink + GPT split plan cleanly. Returns 0 on success, <0 on invalid geometry. */
int  gpt_plan_userdata_split(uint64_t ud_first_lba, uint64_t ud_last_lba,
                             uint64_t old_f2fs_blocks, uint64_t blks_per_sec,
                             uint64_t new_part_sectors, uint64_t align_sectors,
                             uint64_t safety_margin_blocks, split_plan_t *plan);

/* Apply split to in-memory GPT table (only touches userdata last_lba and adds new_name). */
int  gpt_apply_split(gpt_table_t *t, int ud_idx, const split_plan_t *plan,
                     const char *new_name, const uint8_t type_guid[16], const uint8_t part_guid[16]);

/* Write backup GPT first (fsync), then primary GPT (fsync), then re-read & verify both CRCs. */
int  gpt_write_and_verify(int fd, const gpt_table_t *t);

/* Save/restore exact raw Primary + Backup GPT sectors (LBA 1..entries + backup entries..last LBA). */
int  gpt_backup_save(int disk_fd, const gpt_table_t *t, const char *backup_path);
int  gpt_backup_restore(int disk_fd, uint32_t sector_size, uint64_t total_sectors, const char *backup_path);

#endif /* ZHIYU_GPT_H */
