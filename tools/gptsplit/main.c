/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * zhiyu-split-userdata: Online non-destructive F2FS shrink + GPT tail split tool.
 *
 * Works cleanly with dm-default-key metadata encryption + FBE on BOTH:
 *   - Android (root adb shell, --mount /data)
 *   - linux-zhiyu (unlocked dm-default-key F2FS mount, --mount /mnt/data or /)
 *
 * Sequence (modeled on Xiaomi libgptresize):
 *   1. Resolve logical F2FS block device (/dev/block/dm-XX or /dev/sda18) & physical disk (/dev/sda)
 *   2. Read decrypted F2FS superblock (magic 0xF2F52010, block_count, BLKS_PER_SEC)
 *   3. Verify GPT Primary+Backup CRCs, check userdata is last partition, compute exact split plan
 *   4. Default mode is read-only DRY-RUN; pass --execute --backup <path> to apply:
 *      a. Save & fsync full Primary+Backup GPT backup
 *      b. Temporarily raise /sys/fs/f2fs/<dev>/reserved_blocks by shrink_blocks
 *      c. Call ioctl(F2FS_IOC_RESIZE_FS, &target_blocks) & restore reserved_blocks
 *      d. Re-read F2FS superblock to verify actual_blocks <= new_userdata_sectors
 *      e. Atomically write Backup GPT then Primary GPT & verify CRCs on readback
 *      f. Print dmsetup linear command to access the new partition immediately without reboot
 */
#define _GNU_SOURCE
#include "gpt.h"

#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/fs.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/stat.h>
#include <sys/statvfs.h>
#include <sys/sysmacros.h>
#include <unistd.h>

#define F2FS_SUPER_MAGIC    0xF2F52010U
#define F2FS_IOCTL_MAGIC    0xf5
#define F2FS_IOC_RESIZE_FS  _IOW(F2FS_IOCTL_MAGIC, 16, uint64_t)

typedef struct __attribute__((packed)) {
    uint32_t magic;
    uint16_t major_ver;
    uint16_t minor_ver;
    uint32_t log_sectorsize;
    uint32_t log_sectors_per_block;
    uint32_t log_blocksize;
    uint32_t log_blocks_per_seg;
    uint32_t segs_per_sec;
    uint32_t secs_per_zone;
    uint32_t checksum_offset;
    uint64_t block_count;
    uint32_t section_count;
    uint32_t segment_count;
    uint32_t segment_count_ckpt;
    uint32_t segment_count_sit;
    uint32_t segment_count_nat;
    uint32_t segment_count_ssa;
    uint32_t segment_count_main;
} f2fs_sb_head_t;

_Static_assert(__builtin_offsetof(f2fs_sb_head_t, block_count) == 0x24, "f2fs block_count offset");

static int read_text_file(const char *path, char *buf, size_t cap)
{
    int fd = open(path, O_RDONLY);
    if (fd < 0) return -errno;
    ssize_t n = read(fd, buf, cap - 1);
    close(fd);
    if (n < 0) return -errno;
    buf[n] = '\0';
    while (n > 0 && (buf[n - 1] == '\n' || buf[n - 1] == '\r')) buf[--n] = '\0';
    return 0;
}

static int write_u64_file(const char *path, uint64_t val)
{
    int fd = open(path, O_WRONLY);
    if (fd < 0) return -errno;
    char buf[64];
    int len = snprintf(buf, sizeof(buf), "%llu\n", (unsigned long long)val);
    ssize_t n = write(fd, buf, (size_t)len);
    int err = (n == len) ? 0 : (n < 0 ? -errno : -EIO);
    close(fd);
    return err;
}

static int resolve_sysfs_name(dev_t dev, char out[64])
{
    char linkpath[128], target[256];
    snprintf(linkpath, sizeof(linkpath), "/sys/dev/block/%u:%u", major(dev), minor(dev));
    ssize_t n = readlink(linkpath, target, sizeof(target) - 1);
    if (n <= 0) return -errno;
    target[n] = '\0';
    const char *base = strrchr(target, '/');
    const char *name = base ? base + 1 : target;
    if (strlen(name) >= 64) return -ENAMETOOLONG;
    memcpy(out, name, strlen(name) + 1);
    return 0;
}

/* Walk /sys/class/block/<name>/slaves recursively to find underlying physical partition (e.g. sda18). */
static int find_physical_partition(const char *dev_name, char out_part[64], char out_disk[64])
{
    char cur[64];
    snprintf(cur, sizeof(cur), "%s", dev_name);

    for (int depth = 0; depth < 8; ++depth) {
        char slaves_dir[128];
        snprintf(slaves_dir, sizeof(slaves_dir), "/sys/class/block/%s/slaves", cur);
        DIR *d = opendir(slaves_dir);
        char next[64] = "";
        if (d) {
            struct dirent *de;
            while ((de = readdir(d)) != NULL) {
                if (de->d_name[0] == '.') continue;
                size_t nlen = strlen(de->d_name);
                if (nlen >= sizeof(next)) continue;
                memcpy(next, de->d_name, nlen + 1);
                break;
            }
            closedir(d);
        }
        if (next[0] == '\0') break;
        snprintf(cur, sizeof(cur), "%s", next);
    }

    snprintf(out_part, 64, "%s", cur);

    /* Resolve parent whole disk from /sys/class/block/<part>/.. */
    char path[160], resolved[256];
    snprintf(path, sizeof(path), "/sys/class/block/%s", cur);
    if (!realpath(path, resolved)) return -errno;
    char *slash = strrchr(resolved, '/');
    if (!slash) return -EINVAL;
    *slash = '\0';
    const char *disk = strrchr(resolved, '/');
    if (!disk || strlen(disk + 1) >= 64) return -EINVAL;
    memcpy(out_disk, disk + 1, strlen(disk + 1) + 1);
    return 0;
}

static int open_block_by_name(const char *name, int flags, char out_path[128])
{
    const char *prefixes[] = {"/dev/block/", "/dev/"};
    for (size_t i = 0; i < 2; ++i) {
        snprintf(out_path, 128, "%s%s", prefixes[i], name);
        int fd = open(out_path, flags);
        if (fd >= 0) return fd;
    }
    return -errno;
}

static int read_f2fs_superblock(const char *dev_name, f2fs_sb_head_t *sb)
{
    char path[128];
    int fd = open_block_by_name(dev_name, O_RDONLY, path);
    if (fd < 0) {
        fprintf(stderr, "f2fs: cannot open logical device '%s': %s\n", dev_name, strerror(-fd));
        return fd;
    }
    /* F2FS superblock lives at byte offset 1024 inside the decrypted logical device. */
    ssize_t n = pread(fd, sb, sizeof(*sb), 1024);
    close(fd);
    if (n != (ssize_t)sizeof(*sb)) return -EIO;
    if (sb->magic != F2FS_SUPER_MAGIC) {
        fprintf(stderr, "f2fs: bad magic 0x%08x on %s (is dm-default-key unlocked?)\n", sb->magic, path);
        return -EINVAL;
    }
    if (sb->log_blocksize != 12) {
        fprintf(stderr, "f2fs: unsupported block size 2^%u (expected 4096)\n", sb->log_blocksize);
        return -EINVAL;
    }
    return 0;
}

static bool has_active_file_swap(void)
{
    FILE *f = fopen("/proc/swaps", "r");
    if (!f) return false;
    char line[256];
    bool found = false;
    int idx = 0;
    while (fgets(line, sizeof(line), f)) {
        if (idx++ == 0) continue;
        if (strstr(line, "file") || strstr(line, "swapfile") || strstr(line, "extm")) {
            fprintf(stderr, "WARNING: active swap entry detected: %s", line);
            found = true;
        }
    }
    fclose(f);
    return found;
}

static void random_uuid_v4(uint8_t guid[16])
{
    int fd = open("/dev/urandom", O_RDONLY);
    if (fd >= 0) {
        ssize_t r = read(fd, guid, 16);
        (void)r;
        close(fd);
    } else {
        for (int i = 0; i < 16; ++i) guid[i] = (uint8_t)(i * 37 + 19);
    }
    guid[6] = (uint8_t)((guid[6] & 0x0fU) | 0x40U);
    guid[8] = (uint8_t)((guid[8] & 0x3fU) | 0x80U);
}

static void usage(const char *prog)
{
    fprintf(stderr,
            "Usage:\n"
            "  Split userdata online (dry-run by default):\n"
            "    %s --mount <f2fs_dir> --size-mib <MiB> [--name macos] [--disk /dev/sda]\n"
            "       [--align-mib 8] [--margin-mib 2] [--type-guid GUID] [--ignore-swap]\n"
            "       [--backup <path> --execute]\n\n"
            "  Restore original GPT from backup:\n"
            "    %s --restore <backup_path> --disk <disk_dev> --execute\n\n"
            "Examples:\n"
            "  Android root:  %s --mount /data --size-mib 65536 --name macos\n"
            "  linux-zhiyu:   %s --mount / --size-mib 65536 --name macos\n"
            "  Execute split: %s --mount /data --size-mib 65536 --name macos --backup /metadata/zhiyu_gpt.bak --execute\n",
            prog, prog, prog, prog, prog);
}

int main(int argc, char **argv)
{
    const char *mount_dir = NULL;
    const char *new_name = "macos";
    const char *disk_override = NULL;
    const char *backup_path = NULL;
    const char *restore_path = NULL;
    const char *type_guid_str = NULL;
    uint64_t size_mib = 65536; /* 64 GiB default for macOS 27.3 APFS disk.img */
    uint64_t align_mib = 8;
    uint64_t margin_mib = 2;
    bool execute = false;
    bool ignore_swap = false;

    for (int i = 1; i < argc; ++i) {
        if (strcmp(argv[i], "--mount") == 0 && i + 1 < argc) mount_dir = argv[++i];
        else if (strcmp(argv[i], "--name") == 0 && i + 1 < argc) new_name = argv[++i];
        else if (strcmp(argv[i], "--disk") == 0 && i + 1 < argc) disk_override = argv[++i];
        else if (strcmp(argv[i], "--backup") == 0 && i + 1 < argc) backup_path = argv[++i];
        else if (strcmp(argv[i], "--restore") == 0 && i + 1 < argc) restore_path = argv[++i];
        else if (strcmp(argv[i], "--type-guid") == 0 && i + 1 < argc) type_guid_str = argv[++i];
        else if (strcmp(argv[i], "--size-mib") == 0 && i + 1 < argc) size_mib = strtoull(argv[++i], NULL, 0);
        else if (strcmp(argv[i], "--align-mib") == 0 && i + 1 < argc) align_mib = strtoull(argv[++i], NULL, 0);
        else if (strcmp(argv[i], "--margin-mib") == 0 && i + 1 < argc) margin_mib = strtoull(argv[++i], NULL, 0);
        else if (strcmp(argv[i], "--execute") == 0) execute = true;
        else if (strcmp(argv[i], "--ignore-swap") == 0) ignore_swap = true;
        else { usage(argv[0]); return 2; }
    }

    /* Mode 1: Restore GPT from backup */
    if (restore_path) {
        if (!disk_override || !execute) {
            fprintf(stderr, "ERROR: --restore requires --disk <disk_dev> and --execute\n");
            return 2;
        }
        int dfd = open(disk_override, O_RDWR);
        if (dfd < 0) { perror("open disk"); return 1; }
        int ssz = 0;
        uint64_t bytes = 0;
        if (ioctl(dfd, BLKSSZGET, &ssz) != 0 || ioctl(dfd, BLKGETSIZE64, &bytes) != 0) {
            perror("disk geometry ioctl");
            close(dfd);
            return 1;
        }
        int rc = gpt_backup_restore(dfd, (uint32_t)ssz, bytes / (uint32_t)ssz, restore_path);
        close(dfd);
        if (rc != 0) {
            fprintf(stderr, "ERROR: GPT restore failed: %s\n", strerror(-rc));
            return 1;
        }
        printf("GPT restored and verified cleanly from %s\n", restore_path);
        return 0;
    }

    if (!mount_dir || size_mib < 64) {
        usage(argv[0]);
        return 2;
    }
    if (execute && !backup_path) {
        fprintf(stderr, "ERROR: --execute requires --backup <path> (save original GPT first!)\n");
        return 2;
    }

    uint8_t type_guid[16];
    if (type_guid_str) {
        if (!gpt_parse_guid(type_guid_str, type_guid)) {
            fprintf(stderr, "ERROR: invalid --type-guid '%s'\n", type_guid_str);
            return 2;
        }
    } else {
        memcpy(type_guid, kGuidAppleApfs, 16);
    }

    /* 1. Stat mountpoint and resolve logical & physical block devices */
    struct stat st;
    if (stat(mount_dir, &st) != 0) { perror("stat mount"); return 1; }
    char logical_name[64], phys_part[64], phys_disk[64];
    if (resolve_sysfs_name(st.st_dev, logical_name) != 0) {
        fprintf(stderr, "ERROR: cannot resolve sysfs block name for %s\n", mount_dir);
        return 1;
    }
    if (find_physical_partition(logical_name, phys_part, phys_disk) != 0) {
        fprintf(stderr, "ERROR: cannot trace physical partition for %s\n", logical_name);
        return 1;
    }

    printf("[1] Mount: %s -> logical=/dev/%s, physical_part=%s, disk=%s\n",
           mount_dir, logical_name, phys_part, disk_override ? disk_override : phys_disk);

    if (has_active_file_swap() && !ignore_swap) {
        fprintf(stderr, "ERROR: disable swapfile/extm first (or pass --ignore-swap if swap is not on userdata)\n");
        return 1;
    }

    /* 2. Read decrypted F2FS superblock */
    f2fs_sb_head_t sb;
    if (read_f2fs_superblock(logical_name, &sb) != 0) return 1;
    uint64_t blks_per_sec = (1ULL << sb.log_blocks_per_seg) * (uint64_t)sb.segs_per_sec;
    struct statvfs sv;
    if (statvfs(mount_dir, &sv) != 0) { perror("statvfs"); return 1; }
    uint64_t free_mib = ((uint64_t)sv.f_bavail * sv.f_frsize) >> 20;

    printf("[2] F2FS: block_count=%llu (%llu MiB), blks_per_sec=%llu (%llu MiB), free=%llu MiB\n",
           (unsigned long long)sb.block_count,
           (unsigned long long)((sb.block_count * 4096ULL) >> 20),
           (unsigned long long)blks_per_sec,
           (unsigned long long)((blks_per_sec * 4096ULL) >> 20),
           (unsigned long long)free_mib);

    if (free_mib < size_mib + 1024ULL) {
        fprintf(stderr, "ERROR: not enough free space (%llu MiB free < %llu MiB requested + 1024 MiB headroom)\n",
                (unsigned long long)free_mib, (unsigned long long)size_mib);
        return 1;
    }

    /* 3. Open physical disk & verify GPT */
    char disk_path[128];
    int disk_fd;
    if (disk_override) {
        snprintf(disk_path, sizeof(disk_path), "%s", disk_override);
        disk_fd = open(disk_path, execute ? O_RDWR : O_RDONLY);
    } else {
        disk_fd = open_block_by_name(phys_disk, execute ? O_RDWR : O_RDONLY, disk_path);
    }
    if (disk_fd < 0) {
        fprintf(stderr, "ERROR: cannot open physical disk '%s': %s\n", disk_path, strerror(errno));
        return 1;
    }

    int ssz = 0;
    uint64_t disk_bytes = 0;
    if (ioctl(disk_fd, BLKSSZGET, &ssz) != 0 || ioctl(disk_fd, BLKGETSIZE64, &disk_bytes) != 0) {
        perror("disk ioctl");
        close(disk_fd);
        return 1;
    }
    if (ssz != 4096) {
        fprintf(stderr, "ERROR: expected 4096-byte UFS logical sector size, got %d\n", ssz);
        close(disk_fd);
        return 1;
    }
    uint64_t total_sectors = disk_bytes / 4096ULL;

    gpt_table_t gpt;
    if (gpt_read_and_verify(disk_fd, 4096U, total_sectors, &gpt) != 0) {
        close(disk_fd);
        return 1;
    }
    int ud_idx = gpt_find_by_name(&gpt, "userdata");
    if (ud_idx < 0) {
        fprintf(stderr, "ERROR: 'userdata' partition not found in GPT\n");
        close(disk_fd);
        return 1;
    }

    uint64_t ud_first = gpt.entries[ud_idx].first_lba;
    uint64_t ud_last = gpt.entries[ud_idx].last_lba;
    uint64_t req_sectors = (size_mib << 20) / 4096ULL;
    uint64_t align_sectors = (align_mib << 20) / 4096ULL;
    uint64_t margin_blocks = (margin_mib << 20) / 4096ULL;

    split_plan_t plan;
    if (gpt_plan_userdata_split(ud_first, ud_last, sb.block_count, blks_per_sec,
                                req_sectors, align_sectors, margin_blocks, &plan) != 0) {
        close(disk_fd);
        return 1;
    }

    printf("[3] Split plan on %s (%llu sectors, 4 KiB/sector):\n", disk_path, (unsigned long long)total_sectors);
    printf("    OLD userdata[%d]:  LBA %llu .. %llu (%llu MiB)\n",
           ud_idx + 1, (unsigned long long)ud_first, (unsigned long long)ud_last,
           (unsigned long long)(((ud_last - ud_first + 1ULL) * 4096ULL) >> 20));
    printf("    F2FS_IOC_RESIZE_FS target: %llu blocks -> expected actual block_count: %llu\n",
           (unsigned long long)plan.target_ioctl_blocks, (unsigned long long)plan.expected_final_blocks);
    printf("    NEW userdata[%d]:  LBA %llu .. %llu (%llu MiB, +%llu blocks safety margin)\n",
           ud_idx + 1, (unsigned long long)plan.new_ud_first_lba, (unsigned long long)plan.new_ud_last_lba,
           (unsigned long long)(((plan.new_ud_last_lba - plan.new_ud_first_lba + 1ULL) * 4096ULL) >> 20),
           (unsigned long long)((plan.new_ud_last_lba - plan.new_ud_first_lba + 1ULL) - plan.expected_final_blocks));
    printf("    NEW %-12s:  LBA %llu .. %llu (%llu MiB)\n",
           new_name, (unsigned long long)plan.new_part_first_lba, (unsigned long long)plan.new_part_last_lba,
           (unsigned long long)((plan.new_part_sectors * 4096ULL) >> 20));

    uint64_t dm_offset_512 = (plan.new_part_first_lba - ud_first) * 8ULL;
    uint64_t dm_len_512 = plan.new_part_sectors * 8ULL;
    printf("    Immediate dm-linear (before reboot):\n");
    printf("      dmsetup create %s --table \"0 %llu linear /dev/%s %llu\"\n",
           new_name, (unsigned long long)dm_len_512, phys_part, (unsigned long long)dm_offset_512);

    if (!execute) {
        printf("\nDRY-RUN complete. No data was modified.\n");
        printf("Re-run with --backup <path> --execute to apply.\n");
        close(disk_fd);
        return 0;
    }

    /* 4. Execute: Save GPT backup FIRST */
    printf("\n[4] Saving GPT backup to %s...\n", backup_path);
    int rc = gpt_backup_save(disk_fd, &gpt, backup_path);
    if (rc != 0) {
        fprintf(stderr, "ERROR: GPT backup failed: %s\n", strerror(-rc));
        close(disk_fd);
        return 1;
    }

    /* 5. Temporarily raise F2FS reserved_blocks by a modest cushion (<= 256 MiB) without
     * double-counting shrink_blocks against f2fs_resize_fs()'s ENOSPC check. */
    char rsv_path[160], rsv_buf[64];
    snprintf(rsv_path, sizeof(rsv_path), "/sys/fs/f2fs/%s/reserved_blocks", logical_name);
    uint64_t old_rsv = 0;
    bool have_rsv = (read_text_file(rsv_path, rsv_buf, sizeof(rsv_buf)) == 0);
    if (have_rsv) {
        old_rsv = strtoull(rsv_buf, NULL, 10);
        uint64_t shrink_blocks = sb.block_count - plan.target_ioctl_blocks;
        uint64_t free_blks = free_mib * 256ULL;
        uint64_t headroom = (free_blks > shrink_blocks) ? (free_blks - shrink_blocks) : 0;
        uint64_t cushion = headroom / 4ULL;
        if (cushion > 65536ULL) cushion = 65536ULL;
        if (cushion > 0 && write_u64_file(rsv_path, old_rsv + cushion) == 0) {
            printf("[5] reserved_blocks: %llu -> %llu\n",
                   (unsigned long long)old_rsv, (unsigned long long)(old_rsv + cushion));
        } else {
            have_rsv = false;
        }
    }

    /* 6. Online F2FS shrink via F2FS_IOC_RESIZE_FS */
    int mfd = open(mount_dir, O_RDONLY | O_DIRECTORY);
    if (mfd < 0) {
        perror("open mount_dir");
        if (have_rsv) (void)write_u64_file(rsv_path, old_rsv);
        close(disk_fd);
        return 1;
    }
    printf("[6] Calling F2FS_IOC_RESIZE_FS(%llu blocks)...\n", (unsigned long long)plan.target_ioctl_blocks);
    uint64_t arg = plan.target_ioctl_blocks;
    int ioctl_rc = ioctl(mfd, F2FS_IOC_RESIZE_FS, &arg);
    int ioctl_err = errno;
    close(mfd);

    if (have_rsv) {
        (void)write_u64_file(rsv_path, old_rsv);
        printf("    reserved_blocks restored -> %llu\n", (unsigned long long)old_rsv);
    }

    if (ioctl_rc != 0) {
        fprintf(stderr, "ERROR: F2FS_IOC_RESIZE_FS failed: %s (GPT untouched!)\n", strerror(ioctl_err));
        close(disk_fd);
        return 1;
    }

    /* 7. Re-read F2FS superblock to confirm actual post-shrink block_count */
    f2fs_sb_head_t sb_after;
    if (read_f2fs_superblock(logical_name, &sb_after) != 0) {
        fprintf(stderr, "ERROR: cannot re-read F2FS superblock after shrink (GPT untouched!)\n");
        close(disk_fd);
        return 1;
    }
    uint64_t new_ud_sectors = plan.new_ud_last_lba - plan.new_ud_first_lba + 1ULL;
    printf("[7] Verified post-shrink F2FS block_count = %llu (new userdata GPT = %llu sectors)\n",
           (unsigned long long)sb_after.block_count, (unsigned long long)new_ud_sectors);
    if (sb_after.block_count > new_ud_sectors) {
        fprintf(stderr, "FATAL: post-shrink F2FS block_count (%llu) > new userdata sectors (%llu); aborting GPT write!\n",
                (unsigned long long)sb_after.block_count, (unsigned long long)new_ud_sectors);
        close(disk_fd);
        return 1;
    }

    /* 8. Apply GPT split & write atomically */
    uint8_t part_guid[16];
    random_uuid_v4(part_guid);
    rc = gpt_apply_split(&gpt, ud_idx, &plan, new_name, type_guid, part_guid);
    if (rc != 0) {
        fprintf(stderr, "ERROR: gpt_apply_split failed: %s\n", strerror(-rc));
        close(disk_fd);
        return 1;
    }

    printf("[8] Writing Backup + Primary GPT and verifying CRCs...\n");
    rc = gpt_write_and_verify(disk_fd, &gpt);
    close(disk_fd);
    if (rc != 0) {
        fprintf(stderr, "ERROR: GPT write/verify failed (%s)! Restore immediately with --restore %s\n",
                strerror(-rc), backup_path);
        return 1;
    }

    printf("\nSUCCESS: userdata shrunk online and '%s' created (%llu MiB)!\n",
           new_name, (unsigned long long)((plan.new_part_sectors * 4096ULL) >> 20));
    printf("To write disk.img immediately before rebooting:\n");
    printf("  dmsetup create %s --table \"0 %llu linear /dev/%s %llu\"\n",
           new_name, (unsigned long long)dm_len_512, phys_part, (unsigned long long)dm_offset_512);
    printf("Or reboot so the kernel exposes the new '%s' GPT partition directly.\n", new_name);
    return 0;
}
