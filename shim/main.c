/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * Bare-metal ABL -> XNU shim for Lenovo TB378FC (zhiyu, SM8750P).
 * No UEFI, no EDK2, no Qualcomm DXE blobs:
 *   1. Parse ABL live FDT (memory banks, reserved carveouts, initrd, splash)
 *   2. Locate ZHYB bundle (from ABL initrd or appended after shim binary)
 *   3. Parse & copy XNU Mach-O / Fileset segments into high DDR
 *   4. Patch Apple Device Tree (/chosen memory maps, random-seed, slots)
 *   5. Populate DARWIN_BOOT_ARGS & hand off cleanly at EL1
 */
#include "boot_abi.h"
#include "bundle.h"
#include "fdt_mem.h"
#include "macho.h"
#include "adt.h"
#include "fb_log.h"
#include "lz4.h"
#include "hw_identity.h"

extern uint8_t __bss_end[];
extern void darwin_enter(uint64_t args_pa, uint64_t entry_pa, uint64_t owned_pa, uint64_t owned_size)
    __attribute__((noreturn));
extern uint32_t gunyah_watchdog_ping(void);
extern void psci_system_reset(void) __attribute__((noreturn));

static uint64_t align_up(uint64_t v, uint64_t a)
{
    return (v + (a - 1ULL)) & ~(a - 1ULL);
}

static void mem_zero(void *dst, size_t n)
{
    uint64_t *d64 = (uint64_t *)dst;
    while (n >= 8U) { *d64++ = 0; n -= 8U; }
    uint8_t *d8 = (uint8_t *)d64;
    while (n--) *d8++ = 0;
}

static void mem_copy(void *dst, const void *src, size_t n)
{
    uint8_t *d = (uint8_t *)dst;
    const uint8_t *s = (const uint8_t *)src;
    if ((((uintptr_t)d | (uintptr_t)s) & 7U) == 0U) {
        uint64_t *d64 = (uint64_t *)d;
        const uint64_t *s64 = (const uint64_t *)s;
        while (n >= 8U) { *d64++ = *s64++; n -= 8U; }
        d = (uint8_t *)d64;
        s = (const uint8_t *)s64;
    }
    while (n--) *d++ = *s++;
}

static uint64_t read_cntvct(void)
{
    uint64_t v;
    __asm__ volatile("isb\n\tmrs %0, cntvct_el0" : "=r"(v));
    return v;
}

static uint64_t read_cntfrq(void)
{
    uint64_t v;
    __asm__ volatile("mrs %0, cntfrq_el0" : "=r"(v));
    return v;
}

static void delay_ms(uint32_t ms)
{
    uint64_t freq = read_cntfrq();
    if (!freq) freq = 19200000ULL;
    uint64_t ticks = (freq / 1000ULL) * (uint64_t)ms;
    uint64_t start = read_cntvct();
    while ((read_cntvct() - start) < ticks) { }
}

static int sm8750_set_restart_reason(uint8_t reason);

static bool cstr_contains(const char *hay, const char *needle)
{
    if (!hay || !needle || !needle[0]) return false;
    for (size_t i = 0; hay[i]; ++i) {
        size_t j = 0;
        while (needle[j] && hay[i + j] == needle[j]) ++j;
        if (!needle[j]) return true;
    }
    return false;
}

static void fatal(const char *msg) __attribute__((noreturn));
static void fatal(const char *msg)
{
    (void)sm8750_set_restart_reason(2U); /* ensure any fatal lands back in fastboot */
    fb_banner(0xFFCC2222U); /* red error bar */
    fb_log_line("FATAL ERROR:");
    fb_log_line(msg);
    fb_log_line("Rebooting in 4 seconds...");
    delay_ms(4000U);
    psci_system_reset();
}

/*
 * Program SM8750 SPMI PMIC arbiter v7 SID 0 SDAM (PPID 0x071) byte 0x48 bits[7:1] = reason
 * (2 = bootloader). Ensures any shim fatal() or early XNU crash/reset lands straight back in
 * ABL fastboot so pstore@0xa3500000 survives untouched for logreader inspection.
 */
#define SPMI_CORE_PA  0x0C400000ULL
#define SPMI_CNFG_PA  0x0C42D000ULL
#define SPMI_OBSV_PA  0x0C440000ULL
#define SPMI_CHNL_PA  0x0C500000ULL
#define SDAM_PPID     0x071U
#define SDAM_REASON   0x48U

static bool spmi_wait(volatile uint32_t *status)
{
    for (uint32_t i = 0; i < 100000U; ++i) {
        uint32_t st = status[0];
        if (st & 1U) return (st & 0xEU) == 0U;
    }
    return false;
}

static int sm8750_set_restart_reason(uint8_t reason)
{
    volatile uint32_t *core = (volatile uint32_t *)(uintptr_t)SPMI_CORE_PA;
    volatile uint32_t *cnfg = (volatile uint32_t *)(uintptr_t)SPMI_CNFG_PA;
    uint32_t version = core[0];
    uint32_t count = core[1] & 0x7FFU;
    if ((version >> 28) != 7U || count == 0U || count > 1024U) return -2;

    uint32_t apid = count;
    for (uint32_t i = 0; i < count; ++i) {
        uint32_t map = core[(0x2000U >> 2) + i];
        if (map != 0U && ((map >> 8) & 0xFFFU) == SDAM_PPID && (cnfg[i] & 7U) == 0U) {
            apid = i;
            break;
        }
    }
    if (apid == count) return -3;

    volatile uint32_t *obsv = (volatile uint32_t *)(uintptr_t)(SPMI_OBSV_PA + 0x20ULL * apid);
    volatile uint32_t *chnl = (volatile uint32_t *)(uintptr_t)(SPMI_CHNL_PA + 0x1000ULL * apid);
    obsv[0] = (1U << 27) | (SDAM_REASON << 4);
    if (!spmi_wait(&obsv[2])) return -5;
    uint8_t old = (uint8_t)obsv[6];
    chnl[4] = (uint32_t)((old & 1U) | (uint8_t)(reason << 1));
    chnl[0] = (0U << 27) | (SDAM_REASON << 4);
    if (!spmi_wait(&chnl[2])) return -6;
    return 0;
}

static bool hw_random(uint64_t *out)
{
    uint64_t features = 0, valid = 0;
    __asm__ volatile("mrs %0, id_aa64isar0_el1" : "=r"(features));
    if (!(features >> 60)) return false;
    __asm__ volatile("mrs %0, s3_3_c2_c4_0\n\tcset %1, ne" : "=r"(*out), "=r"(valid) :: "cc");
    return valid != 0;
}

static void refresh_random_seed(uint8_t *tree, size_t tree_bytes)
{
    size_t slen = 0;
    uint8_t *seed = adt_find_chosen_property(tree, tree_bytes, "random-seed", &slen);
    if (!seed) return;
    for (size_t off = 0; off + 8U <= slen; off += 8U) {
        uint64_t cur = 0, mix = read_cntvct(), rnd = 0;
        mem_copy(&cur, seed + off, 8U);
        if (hw_random(&rnd)) mix ^= rnd;
        cur ^= mix;
        mem_copy(seed + off, &cur, 8U);
    }
}

static bool locate_bundle(const zhiyu_mem_layout_t *mem, uint64_t image_base,
                          zhiyu_bundle_t *hdr_out, const uint8_t **data_out)
{
    uint64_t image_size = 0;
    mem_copy(&image_size, (const uint8_t *)(uintptr_t)(image_base + 16ULL), 8U);
    uint64_t shim_size = (uint64_t)(uintptr_t)__bss_end - image_base;

    fb_log_kv("initrd_start", mem->initrd_start);
    fb_log_kv("initrd_end", mem->initrd_end);
    fb_log_kv("image_size", image_size);
    fb_log_kv("shim_size", shim_size);

    /* Priority 1: Appended directly after __bss_end inside the ARM64 Image.
     * Checked first so standalone boot_a finds ZHYB in O(1) without scanning
     * vendor_boot_a's Linux initramfs. */
    if (image_size > shim_size) {
        uint64_t found_off = 0;
        if (zhiyu_find_bundle_in_range(__bss_end, image_size - shim_size,
                                       hdr_out, data_out, &found_off)) {
            fb_log_kv("bundle(appended)", (uint64_t)(uintptr_t)__bss_end + found_off);
            return true;
        }
    }

    /* Priority 2: ABL initrd (/chosen/linux,initrd-start..end).
     * Android boot header v4 prepends vendor_boot's vendor_ramdisk before boot.img's ramdisk,
     * so scan the full initrd span for our ZHYB bundle.
     */
    if (mem->initrd_start && mem->initrd_end > mem->initrd_start) {
        uint64_t initrd_len = mem->initrd_end - mem->initrd_start;
        uint64_t found_off = 0;
        if (zhiyu_find_bundle_in_range((const void *)(uintptr_t)mem->initrd_start, initrd_len,
                                       hdr_out, data_out, &found_off)) {
            fb_log_kv("bundle(initrd)", mem->initrd_start + found_off);
            fb_log_kv("initrd_off", found_off);
            return true;
        }
    }

    return false;
}

void shim_main(uint64_t fdt_pa, uint64_t image_base)
{
    /* Bring up early framebuffer console on default splash address immediately. */
    fb_init(ZHIYU_FB_DEFAULT_BASE, ZHIYU_FB_WIDTH, ZHIYU_FB_HEIGHT, ZHIYU_FB_STRIDE);
    fb_banner(0xFF1F6FEB); /* blue active bar */
    fb_log_line("Lenovo TB378FC (zhiyu / SM8750P) bare-metal ABL->XNU shim");
    fb_log_kv("image_base", image_base);
    fb_log_kv("fdt_pa", fdt_pa);

    int sdam_rc = sm8750_set_restart_reason(2U);
    fb_log_kv("sdam_bootloader_rc", (uint64_t)(int64_t)sdam_rc);

    (void)gunyah_watchdog_ping();

    /* 1. Parse ABL live FDT */
    static zhiyu_mem_layout_t mem;
    if (!zhiyu_parse_fdt((const void *)(uintptr_t)fdt_pa, EM_MAX_FDT_SIZE,
                         kZhiyuBoardReserved, kZhiyuBoardReservedCount, &mem)) {
        fatal("ABL live FDT parse failed");
    }
    uint64_t fb_base = mem.splash_base ? mem.splash_base : ZHIYU_FB_DEFAULT_BASE;
    if (fb_base != ZHIYU_FB_DEFAULT_BASE) {
        fb_init(fb_base, ZHIYU_FB_WIDTH, ZHIYU_FB_HEIGHT, ZHIYU_FB_STRIDE);
        fb_banner(0xFF1F6FEB);
    }
    fb_log_kv("dram_size", mem.dram_size);
    fb_log_kv("main_base", mem.main_base);
    fb_log_kv("main_span", mem.main_span);
    fb_log_kv("main_usable", mem.main_usable);
    fb_log_kv("outside_runs", mem.outside_count);

    /* 2. Locate ZHYB bundle */
    static zhiyu_bundle_t bundle_hdr;
    const uint8_t *bundle_data = NULL;
    if (!locate_bundle(&mem, image_base, &bundle_hdr, &bundle_data)) {
        fatal("No valid ZHYB bundle found in initrd or appended Image");
    }
    const zhiyu_bundle_t *bundle = &bundle_hdr;
    fb_log_kv("kernel_bytes", bundle->kernel_bytes);
    fb_log_kv("tree_bytes", bundle->tree_bytes);

    /* 3. Optionally decompress LZ4 kernel into top of mem.main[0], then parse Mach-O / Fileset */
    const uint8_t *kc_ptr = bundle_data;
    uint32_t kc_len = bundle->kernel_bytes;
    uint64_t scratch_pa = 0;
    bool use_lz4 = (bundle->flags & ZHIYU_BUNDLE_FLAG_KC_LZ4) != 0U;
    if (use_lz4) {
        kc_len = bundle->reserved[0];
        uint64_t scratch_size = align_up((uint64_t)kc_len, 65536ULL);
        if (mem.main[0].end <= mem.main[0].start + scratch_size) {
            fatal("High-DDR first run too small for LZ4 scratch buffer");
        }
        scratch_pa = (mem.main[0].end - scratch_size) & ~65535ULL;
        fb_log_kv("kc_lz4_src", bundle->kernel_bytes);
        fb_log_kv("kc_lz4_raw", kc_len);
        fb_log_kv("kc_scratch_pa", scratch_pa);
        (void)gunyah_watchdog_ping();
        if (!zhiyu_lz4_decompress_frame(bundle_data, (size_t)bundle->kernel_bytes,
                                        (uint8_t *)(uintptr_t)scratch_pa, (size_t)kc_len)) {
            fatal("LZ4 kernel decompression failed");
        }
        (void)gunyah_watchdog_ping();
        kc_ptr = (const uint8_t *)(uintptr_t)scratch_pa;
    }

    static macho_kernel_t kernel;
    if (!macho_parse_kernel(kc_ptr, kc_len, &kernel)) {
        fatal("Mach-O / Fileset kernel parse failed");
    }
    fb_log_kv("kernel_vbase", kernel.base);
    fb_log_kv("kernel_entry", kernel.entry);

    /* 4. Compute physical layout in high DDR (mem.main[0]) */
    uint64_t ram_base       = mem.main[0].start;
    uint64_t ram_len        = mem.main[0].end - mem.main[0].start;
    uint64_t slide_in_block = kernel.base & ((2ULL << 20) - 1ULL);
    uint64_t load_pa        = ram_base + slide_in_block;
    uint64_t kernel_span    = kernel.end - kernel.base;
    uint64_t args_pa        = align_up(load_pa + kernel_span, 16384ULL);
    uint64_t tree_pa        = args_pa + 4096ULL;
    size_t   tree_bytes     = bundle->tree_bytes;
    size_t   tree_cap       = tree_bytes + ZHIYU_ADT_EXTRA_BYTES;
    uint64_t cursor         = align_up(tree_pa + tree_cap, 4096ULL);
    uint64_t seed_pa        = cursor;
    cursor                  = align_up(cursor + bundle->seed_bytes, 4096ULL);
    uint64_t trust_pa       = cursor;
    cursor                  = align_up(cursor + bundle->trust_bytes, 4096ULL);
    uint64_t addon_pa       = cursor;
    cursor                  = align_up(cursor + bundle->addon_bytes, 4096ULL);
    uint64_t policy_pa      = cursor;
    uint64_t top_pa         = align_up(cursor + bundle->policy_bytes, 16384ULL);

    if (ram_base != mem.main_base || top_pa <= load_pa ||
        top_pa + mem.main_span / 64ULL > ram_base + ram_len ||
        (use_lz4 && top_pa + mem.main_span / 64ULL > scratch_pa)) {
        fatal("High-DDR first run too small for kernel + payloads");
    }

    fb_log_kv("load_pa", load_pa);
    fb_log_kv("top_pa", top_pa);

    /* 5. Zero target span and copy Mach-O segments */
    mem_zero((void *)(uintptr_t)load_pa, (size_t)(top_pa - load_pa));
    for (size_t i = 0; i < kernel.count; ++i) {
        const macho_segment_t *seg = &kernel.segments[i];
        if (seg->file_size) {
            mem_copy((void *)(uintptr_t)(load_pa + seg->address - kernel.base),
                     kc_ptr + seg->file_offset,
                     (size_t)seg->file_size);
        }
    }
    fb_log_line("Mach-O segments loaded");

    /* 6. Copy & patch Apple Device Tree */
    uint8_t *tree = (uint8_t *)(uintptr_t)tree_pa;
    const uint8_t *src_adt = bundle_data + bundle->kernel_bytes;
    mem_copy(tree, src_adt, tree_bytes);

    static mem_run_t banks_runs[EM_MAX_BANKS];
    static mem_run_t excl_runs[EM_MAX_EXCLUDED];
    static mem_run_t outside_runs[EM_MAX_OUTSIDE];
    mem_zero(outside_runs, sizeof(outside_runs));

    for (uint32_t i = 0; i < mem.bank_count; ++i) {
        banks_runs[i].base = mem.banks[i].start;
        banks_runs[i].size = mem.banks[i].end - mem.banks[i].start;
    }
    for (uint32_t i = 0; i < mem.excluded_count; ++i) {
        excl_runs[i].base = mem.excluded[i].start;
        excl_runs[i].size = mem.excluded[i].end - mem.excluded[i].start;
    }
    for (uint32_t i = 0; i < mem.outside_count; ++i) {
        outside_runs[i].base = mem.outside[i].start;
        outside_runs[i].size = mem.outside[i].end - mem.outside[i].start;
    }

    if (!adt_set_chosen_property(tree, &tree_bytes, tree_cap, "dram-base",
                                 (const uint8_t *)&mem.dram_base, sizeof(mem.dram_base)) ||
        !adt_set_chosen_property(tree, &tree_bytes, tree_cap, "dram-size",
                                 (const uint8_t *)&mem.dram_size, sizeof(mem.dram_size)) ||
        !adt_set_chosen_property(tree, &tree_bytes, tree_cap, "darwinboot-dram-banks",
                                 (const uint8_t *)banks_runs, mem.bank_count * sizeof(mem_run_t)) ||
        !adt_set_chosen_property(tree, &tree_bytes, tree_cap, "darwinboot-memory-size",
                                 (const uint8_t *)&mem.main_span, sizeof(mem.main_span)) ||
        !adt_set_chosen_property(tree, &tree_bytes, tree_cap, "darwinboot-memory-excluded",
                                 (const uint8_t *)excl_runs, mem.excluded_count * sizeof(mem_run_t)) ||
        !adt_set_chosen_property(tree, &tree_bytes, tree_cap, "darwinboot-memory-outside",
                                 (const uint8_t *)outside_runs, sizeof(outside_runs))) {
        fatal("ADT dynamic memory property update failed");
    }

    /* Derive silicon-backed Apple ID identity when ADT carries placeholder ECID.
     * Must run BEFORE adt_scan() so root insertions never invalidate slots.*_off. */
    zhiyu_hw_socinfo_t hw_soc;
    if (zhiyu_get_hw_socinfo(&hw_soc)) {
        zhiyu_identity_t hw_id;
        bool id_applied = zhiyu_apply_hw_identity_to_adt(tree, &tree_bytes, tree_cap, &hw_soc, &hw_id);
        fb_log_kv("hw_serial_num", hw_soc.serial_num);
        fb_log_kv("hw_id_applied", id_applied ? 1ULL : 0ULL);
    } else {
        fb_log_kv("hw_id_applied", 0ULL);
    }

    zhiyu_smem_ddr_info_t ddr_info;
    if (zhiyu_get_smem_ddr_info(&ddr_info)) {
        uint32_t ddr_tuple[6] = {
            ddr_info.valid, ddr_info.item_bytes, ddr_info.device_type,
            ddr_info.num_channels, ddr_info.region_num, ddr_info.hbb,
        };
        (void)adt_set_chosen_property(tree, &tree_bytes, tree_cap, "zhiyu-smem-ddr-info",
                                      (const uint8_t *)ddr_tuple, sizeof(ddr_tuple));
        fb_log_kv("ddr_info_bytes", ddr_info.item_bytes);
        fb_log_kv("ddr_hbb", ddr_info.hbb);
    } else {
        fb_log_kv("ddr_info_bytes", 0ULL);
    }

    adt_slots_t slots;
    if (!adt_scan(tree, tree_bytes, &slots) || slots.window_size != mem.main_span) {
        fatal("ADT validation failed after memory patch");
    }

    refresh_random_seed(tree, tree_bytes);

    /* 7. Copy optional payloads & write /chosen/memory-map slots */
    const uint8_t *p = src_adt + bundle->tree_bytes;
    if (bundle->seed_bytes) {
        if (slots.ramdisk_off == ADT_OFFSET_NONE) fatal("ADT missing RAMDisk/PackedRAMDisk slot");
        mem_copy((void *)(uintptr_t)seed_pa, p, bundle->seed_bytes);
        adt_write_range(tree, slots.ramdisk_off, seed_pa, bundle->seed_bytes);
        p += bundle->seed_bytes;
    }
    if (bundle->trust_bytes) {
        if (slots.trust_off == ADT_OFFSET_NONE) fatal("ADT missing TrustCache slot");
        mem_copy((void *)(uintptr_t)trust_pa, p, bundle->trust_bytes);
        adt_write_range(tree, slots.trust_off, trust_pa, bundle->trust_bytes);
        p += bundle->trust_bytes;
    }
    if (bundle->addon_bytes) {
        if (slots.addon_off == ADT_OFFSET_NONE) fatal("ADT missing GpuAddon slot");
        mem_copy((void *)(uintptr_t)addon_pa, p, bundle->addon_bytes);
        adt_write_range(tree, slots.addon_off, addon_pa, bundle->addon_bytes);
        p += bundle->addon_bytes;
    }
    if (bundle->policy_bytes) {
        if (slots.policy_off == ADT_OFFSET_NONE) fatal("ADT missing RootPolicies slot");
        mem_copy((void *)(uintptr_t)policy_pa, p, bundle->policy_bytes);
        adt_write_range(tree, slots.policy_off, policy_pa, bundle->policy_bytes);
    }

    /* 8. Fill DARWIN_BOOT_ARGS */
    darwin_boot_args_t *args = (darwin_boot_args_t *)(uintptr_t)args_pa;
    args->Revision         = 2;
    args->Version          = 2;
    args->PhysicalBase     = ram_base;
    args->VirtualBase      = kernel.base - slide_in_block;
    args->MemorySize       = mem.main_span;
    args->MemorySizeActual = mem.main_usable;
    args->TopOfKernelData  = top_pa;
    args->DeviceTree       = args->VirtualBase + (tree_pa - ram_base);
    args->DeviceTreeLength = (uint32_t)tree_bytes;
    mem_copy(args->CommandLine, bundle->command_line, sizeof(args->CommandLine));
    args->Video[0]         = fb_base;
    args->Video[1]         = 1;
    args->Video[2]         = ZHIYU_FB_STRIDE;
    args->Video[3]         = ZHIYU_FB_WIDTH;
    args->Video[4]         = ZHIYU_FB_HEIGHT;
    args->Video[5]         = ZHIYU_FB_DEPTH;

    uint64_t entry_pa = load_pa + (kernel.entry - kernel.base);
    fb_log_kv("args_pa", args_pa);
    fb_log_kv("entry_pa", entry_pa);
    fb_log_line("Entering XNU at EL1...");
    fb_banner(0xFF2EA043); /* green handoff bar */

    /* Clear bootloader restart reason on standalone boots (no erhai-reset-to=bootloader)
     * so normal macOS restarts boot back into macOS instead of dropping to fastboot. */
    if (!cstr_contains(bundle->command_line, "erhai-reset-to=bootloader")) {
        int clr_rc = sm8750_set_restart_reason(0U);
        fb_log_kv("sdam_clear_rc", (uint64_t)(int64_t)clr_rc);
    }

    (void)gunyah_watchdog_ping();
    darwin_enter(args_pa, entry_pa, load_pa, top_pa - load_pa);
}
