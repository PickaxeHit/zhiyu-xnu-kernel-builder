/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * Host unit tests for zhiyu-split-userdata:
 *   1. Exact Xiaomi shennong log math verification (126366203 -> 125840896 -> 125841403)
 *   2. Lenovo TB378FC (zhiyu) 256 GiB LUN0 synthetic disk with all 17 protected partitions
 *      (proinfo..dataext_b, userdata @ LBA 6365608):
 *      - GPT build, parse, CRC32 verify
 *      - Backup -> Split (64 GiB macos, 8 MiB aligned, APFS GUID) -> Readback verify
 *      - Verify all 17 protected partitions untouched bit-for-bit
 *      - Restore from backup -> Verify bit-for-bit restoration
 */
#define _GNU_SOURCE
#include "../gpt.h"

#include <assert.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

typedef struct {
    const char *name;
    uint64_t first;
    uint64_t sectors;
} part_spec_t;

static const part_spec_t kZhiyuProtected[17] = {
    {"proinfo",         6,       768},
    {"lenovolock",      774,     128},
    {"lenovocust",      902,     76800},
    {"lenovoraw",       77702,   4096},
    {"ssd",             81798,   2},
    {"persist",         81800,   8192},
    {"misc",            89992,   256},
    {"keystore",        90248,   128},
    {"frp",             90376,   128},
    {"super",           90504,   5898240},
    {"vbmeta_system_a", 5988744, 16},
    {"vbmeta_system_b", 5988760, 16},
    {"metadata",        5988776, 16384},
    {"rawdump",         6005160, 65536},
    {"pstoredump",      6070696, 32768},
    {"dataext_a",       6103464, 131072},
    {"dataext_b",       6234536, 131072},
};

static void test_xiaomi_log_math(void)
{
    /* Exact numbers from Xiaomi shennong update_engine log:
     * userdata: start=2260480, end=128626682 (126366203 sectors), F2FS block_count=126366203
     * shrink 2 GiB (524288 sectors), align 1 sector, margin 512 blocks:
     * target=125840896, expected_final=125841403, new_ud=[2260480..128102394], super_ext=[128102395..128626682] */
    split_plan_t plan;
    assert(gpt_plan_userdata_split(2260480ULL, 128626682ULL, 126366203ULL, 512ULL,
                                   524288ULL, 1ULL, 512ULL, &plan) == 0);
    assert(plan.target_ioctl_blocks == 125840896ULL);
    assert(plan.expected_final_blocks == 125841403ULL);
    assert(plan.new_ud_first_lba == 2260480ULL);
    assert(plan.new_ud_last_lba == 128102394ULL);
    assert(plan.new_part_first_lba == 128102395ULL);
    assert(plan.new_part_last_lba == 128626682ULL);
    assert(plan.new_part_sectors == 524288ULL);
    printf("[PASS] test_xiaomi_log_math (126366203 -> ioctl 125840896 -> actual 125841403)\n");
}

static void test_zhiyu_gpt_split_and_restore(void)
{
    const uint32_t ssz = 4096U;
    /* 256 GiB sparse synthetic LUN0 disk: 67108864 4 KiB sectors */
    const uint64_t total_sectors = 67108864ULL;
    const char *disk_file = "/tmp/zhiyu_test_lun0.img";
    const char *bak_file = "/tmp/zhiyu_test_gpt.bak";
    unlink(disk_file);
    unlink(bak_file);

    int fd = open(disk_file, O_RDWR | O_CREAT | O_TRUNC, 0600);
    assert(fd >= 0);
    assert(ftruncate(fd, (off_t)(total_sectors * ssz)) == 0);

    /* Construct stock Lenovo TB378FC GPT with 17 protected partitions + userdata */
    gpt_table_t t;
    memset(&t, 0, sizeof(t));
    t.sector_size = ssz;
    t.total_sectors = total_sectors;
    t.num_entries = 128;

    t.primary_hdr.signature = GPT_SIGNATURE;
    t.primary_hdr.revision = 0x00010000U;
    t.primary_hdr.header_size = sizeof(gpt_header_t);
    t.primary_hdr.my_lba = 1;
    t.primary_hdr.alternate_lba = total_sectors - 1ULL;
    t.primary_hdr.first_usable_lba = 6;
    t.primary_hdr.last_usable_lba = total_sectors - 6ULL;
    t.primary_hdr.entries_lba = 2;
    t.primary_hdr.num_entries = 128;
    t.primary_hdr.entry_size = 128;

    t.backup_hdr = t.primary_hdr;
    t.backup_hdr.my_lba = total_sectors - 1ULL;
    t.backup_hdr.alternate_lba = 1;
    t.backup_hdr.entries_lba = total_sectors - 5ULL;

    for (size_t i = 0; i < 17; ++i) {
        memcpy(t.entries[i].type_guid, kGuidLinuxData, 16);
        t.entries[i].part_guid[0] = (uint8_t)(i + 1);
        t.entries[i].first_lba = kZhiyuProtected[i].first;
        t.entries[i].last_lba = kZhiyuProtected[i].first + kZhiyuProtected[i].sectors - 1ULL;
        gpt_set_entry_name_ascii(&t.entries[i], kZhiyuProtected[i].name);
    }
    /* Partition 18 (index 17): userdata starting at 6365608 to last_usable_lba */
    memcpy(t.entries[17].type_guid, kGuidLinuxData, 16);
    t.entries[17].part_guid[0] = 0xAA;
    t.entries[17].first_lba = 6365608ULL;
    t.entries[17].last_lba = t.primary_hdr.last_usable_lba;
    gpt_set_entry_name_ascii(&t.entries[17], "userdata");

    size_t arr_bytes = 128U * 128U;
    uint32_t ecrc = gpt_crc32(t.entries, arr_bytes);
    t.primary_hdr.entries_crc32 = ecrc;
    t.primary_hdr.header_crc32 = gpt_crc32(&t.primary_hdr, sizeof(gpt_header_t));
    t.backup_hdr.entries_crc32 = ecrc;
    t.backup_hdr.header_crc32 = gpt_crc32(&t.backup_hdr, sizeof(gpt_header_t));

    assert(gpt_write_and_verify(fd, &t) == 0);

    /* Read back, backup, plan 64 GiB macos split (8 MiB aligned), apply & verify */
    gpt_table_t live;
    assert(gpt_read_and_verify(fd, ssz, total_sectors, &live) == 0);
    int ud_idx = gpt_find_by_name(&live, "userdata");
    assert(ud_idx == 17);
    assert(gpt_backup_save(fd, &live, bak_file) == 0);

    uint64_t ud_sectors = live.entries[ud_idx].last_lba - live.entries[ud_idx].first_lba + 1ULL;
    split_plan_t plan;
    assert(gpt_plan_userdata_split(live.entries[ud_idx].first_lba, live.entries[ud_idx].last_lba,
                                   ud_sectors, 512ULL,
                                   (65536ULL << 20) / 4096ULL, /* 64 GiB */
                                   (8ULL << 20) / 4096ULL,     /* 8 MiB align */
                                   512ULL,                     /* 2 MiB margin */
                                   &plan) == 0);
    assert(plan.target_ioctl_blocks % 512ULL == 0);
    assert(plan.expected_final_blocks <= (plan.new_ud_last_lba - plan.new_ud_first_lba + 1ULL) - 512ULL);
    assert(plan.new_part_first_lba % 2048ULL == 0);
    assert(plan.new_part_sectors >= (65536ULL << 20) / 4096ULL);

    uint8_t pguid[16] = {1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16};
    assert(gpt_apply_split(&live, ud_idx, &plan, "macos", kGuidAppleApfs, pguid) == 0);
    assert(gpt_write_and_verify(fd, &live) == 0);

    /* Verify split on disk */
    gpt_table_t after;
    assert(gpt_read_and_verify(fd, ssz, total_sectors, &after) == 0);
    for (size_t i = 0; i < 17; ++i) {
        assert(memcmp(&after.entries[i], &t.entries[i], sizeof(gpt_entry_t)) == 0);
    }
    int m_idx = gpt_find_by_name(&after, "macos");
    assert(m_idx == 18);
    assert(memcmp(after.entries[m_idx].type_guid, kGuidAppleApfs, 16) == 0);
    assert(after.entries[17].first_lba == 6365608ULL);
    assert(after.entries[17].last_lba + 1ULL == after.entries[m_idx].first_lba);
    assert(after.entries[m_idx].last_lba == t.entries[17].last_lba);

    /* Duplicate split must be rejected */
    assert(gpt_apply_split(&after, 17, &plan, "macos", kGuidAppleApfs, pguid) == -17 /* -EEXIST */);

    /* Restore from backup and verify exact bit-for-bit equality */
    assert(gpt_backup_restore(fd, ssz, total_sectors, bak_file) == 0);
    gpt_table_t restored;
    assert(gpt_read_and_verify(fd, ssz, total_sectors, &restored) == 0);
    assert(restored.primary_hdr.entries_crc32 == t.primary_hdr.entries_crc32);
    assert(gpt_find_by_name(&restored, "macos") < 0);
    assert(restored.entries[17].last_lba == t.entries[17].last_lba);

    close(fd);
    unlink(disk_file);
    unlink(bak_file);
    printf("[PASS] test_zhiyu_gpt_split_and_restore (17 protected intact, macos=%llu MiB, rollback verified)\n",
           (unsigned long long)((plan.new_part_sectors * 4096ULL) >> 20));
}

int main(void)
{
    test_xiaomi_log_math();
    test_zhiyu_gpt_split_and_restore();
    printf("ALL GPTSPLIT TESTS PASSED!\n");
    return 0;
}
