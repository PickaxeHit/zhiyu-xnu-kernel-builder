/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/*
 * Bare-metal ARM64 Linux-Image-header entry for Lenovo TB378FC (zhiyu, SM8750P).
 * Jumps straight from Qualcomm ABL (EL1, MMU off, x0 = live FDT) -> XNU, zero UEFI.
 */
.section .text.head, "ax"
.global _start
_start:
    /* Standard 64-byte ARM64 Linux Image header (Documentation/arch/arm64/booting.rst) */
    b       _entry                      /* code0 */
    .word   0                           /* code1 */
    .quad   0                           /* text_offset = 0 */
    .quad   __image_size                /* image_size (patched by pack-boot.py if bundle appended) */
    .quad   0x000000000000000a          /* flags: LE, 4 KiB pages, load anywhere */
    .quad   0                           /* res2 */
    .quad   0                           /* res3 */
    .quad   0                           /* res4 */
    .word   0x644d5241                  /* magic: "ARM\x64" */
    .word   0                           /* res5 */

.section .text, "ax"
_entry:
    msr     daifset, #15
    mov     x19, x0                     /* save ABL live FDT physical address */
    adrp    x20, _start                 /* runtime image base (4 KiB aligned) */
    add     x20, x20, :lo12:_start

    /* Zero .bss */
    adrp    x0, __bss_start
    add     x0, x0, :lo12:__bss_start
    adrp    x1, __bss_end
    add     x1, x1, :lo12:__bss_end
1:
    cmp     x0, x1
    b.hs    2f
    str     xzr, [x0], #8
    b       1b
2:
    /* Set up stack */
    adrp    x0, __stack_top
    add     x0, x0, :lo12:__stack_top
    mov     sp, x0

    /* Read SMEM socinfo BEFORE MMU enable (Device-nGnRnE, zero speculative prefetch across XPU holes). */
    bl      shim_early_read_hw_id

    /*
     * Build a minimal 1:1 identity-mapped EL1 page table (39-bit VA, 4 KiB granule)
     * so copying ~150 MiB of Mach-O segments into high DDR runs at full cached speed,
     * while 0xfc800000..0xff400000 (ABL splash framebuffer) is Normal-NC.
     *
     * MAIR_EL1:
     *   Attr0 = 0x00 (Device-nGnRnE)
     *   Attr1 = 0xFF (Normal WB-WA)
     *   Attr2 = 0x44 (Normal Non-Cacheable)
     */
    adrp    x2, __pt_l1
    add     x2, x2, :lo12:__pt_l1       /* x2 = L1 table PA (512 entries, 1 GiB each) */
    adrp    x3, __pt_l2
    add     x3, x3, :lo12:__pt_l2       /* x3 = L2 table PA for L1[3] (0xC0000000..0x100000000) */

    /* Block descriptor flags:
     *   Device Attr0: AF(1<<10) | AttrIdx=0 | ValidBlock(1) = 0x401 | PXN(1<<53) | UXN(1<<54)
     *   Normal Attr1: AF(1<<10) | SH=Inner(3<<8) | AttrIdx=1(1<<2) | ValidBlock(1) = 0x705
     *   NormalNC Attr2: AF(1<<10) | SH=Inner(3<<8) | AttrIdx=2(2<<2) | ValidBlock(1) = 0x709
     */
    mov     x4, #0x0401                 /* Device-nGnRnE 1 GiB block flags */
    orr     x4, x4, #(1 << 53)          /* PXN */
    orr     x4, x4, #(1 << 54)          /* UXN */

    /* L1[0] = 0x00000000 (Device), L1[1] = 0x40000000 (Device) */
    str     x4, [x2, #0]
    mov     x5, #0x40000000
    orr     x5, x5, x4
    str     x5, [x2, #8]

    /* L1[2] = 0x80000000 (Normal WB-WA, 1 GiB low DDR) */
    mov     x6, #0x0705
    mov     x5, #0x80000000
    orr     x5, x5, x6
    str     x5, [x2, #16]

    /* L1[3] = table descriptor -> __pt_l2 (type = 3) */
    orr     x5, x3, #3
    str     x5, [x2, #24]

    /* Fill L2[0..511] for 0xC0000000..0x100000000 (2 MiB blocks) */
    mov     x7, #0                      /* index 0..511 */
    mov     x8, #0x0709                 /* Normal-NC flags for ramoops + splash framebuffer */
    mov     x9, #0xC0000000
3:
    lsl     x10, x7, #21                /* offset = idx * 2 MiB */
    add     x10, x9, x10                /* PA */
    cmp     x7, #16                     /* 0xC2000000 = 0xC0000000 + 16 * 2 MiB (ramoops) */
    b.lo    31f
    cmp     x7, #18                     /* 0xC2400000 = 0xC0000000 + 18 * 2 MiB */
    b.lo    32f
31:
    cmp     x7, #484                    /* 0xFC800000 = 0xC0000000 + 484 * 2 MiB */
    b.lo    4f
    cmp     x7, #506                    /* 0xFF400000 = 0xC0000000 + 506 * 2 MiB */
    b.hs    4f
32:
    orr     x10, x10, x8                /* Normal-NC for ramoops / framebuffer */
    b       5f
4:
    orr     x10, x10, x6                /* Normal WB-WA */
5:
    str     x10, [x3, x7, lsl #3]
    add     x7, x7, #1
    cmp     x7, #512
    b.lo    3b

    /* Fill L1[32..47] = 0x8_0000_0000..0xC_0000_0000 (16 GiB high DDR, Normal WB-WA) */
    mov     x7, #32
6:
    lsl     x10, x7, #30                /* idx * 1 GiB */
    orr     x10, x10, x6
    str     x10, [x2, x7, lsl #3]
    add     x7, x7, #1
    cmp     x7, #48
    b.lo    6b

    /* Program MAIR_EL1, TCR_EL1, TTBR0_EL1 and enable MMU + D/I caches */
    mov     x0, #0xFF00                 /* Attr0=0x00, Attr1=0xFF */
    movk    x0, #0x0044, lsl #16        /* Attr2=0x44 */
    msr     mair_el1, x0

    mrs     x1, id_aa64mmfr0_el1
    and     x1, x1, #0x7                /* PARange (0..5) */
    cmp     x1, #5
    b.ls    7f
    mov     x1, #5
7:
    mov     x0, #25                     /* T0SZ = 25 (39-bit VA) */
    orr     x0, x0, #(1 << 8)           /* IRGN0 = WB-WA */
    orr     x0, x0, #(1 << 10)          /* ORGN0 = WB-WA */
    orr     x0, x0, #(3 << 12)          /* SH0 = Inner Shareable */
    orr     x0, x0, #(1 << 23)          /* EPD1 = 1 (disable TTBR1) */
    orr     x0, x0, x1, lsl #32         /* IPS = PARange */
    msr     tcr_el1, x0
    msr     ttbr0_el1, x2
    isb
    tlbi    vmalle1
    dsb     sy
    isb

    mrs     x0, sctlr_el1
    orr     x0, x0, #(1 << 0)           /* M: MMU enable */
    orr     x0, x0, #(1 << 2)           /* C: Data cache enable */
    orr     x0, x0, #(1 << 12)          /* I: Instruction cache enable */
    bic     x0, x0, #(1 << 1)           /* A: disable strict alignment check */
    msr     sctlr_el1, x0
    isb

    /* Call C entry: shim_main(fdt_pa, image_base) */
    mov     x0, x19
    mov     x1, x20
    bl      shim_main

    /* Should never return; reset via PSCI */
    b       psci_system_reset

/*
 * void darwin_enter(uint64_t args_pa, uint64_t entry_pa, uint64_t owned_pa, uint64_t owned_size)
 * Exact XNU EL1 handoff matching UniXNU/DarwinBoot Entry.S.
 */
.global darwin_enter
darwin_enter:
    msr     daifset, #15
    add     x5, x2, x3
    mrs     x6, ctr_el0
    ubfx    x6, x6, #16, #4
    mov     x7, #4
    lsl     x6, x7, x6
    sub     x7, x6, #1
    bic     x4, x2, x7
    dsb     sy
1:
    dc      civac, x4
    add     x4, x4, x6
    cmp     x4, x5
    b.lo    1b
    dsb     sy
    ic      iallu
    dsb     sy
    isb
    mrs     x4, sctlr_el1
    bic     x4, x4, #1                  /* M = 0 */
    bic     x4, x4, #4                  /* C = 0 */
    bic     x4, x4, #0x1000             /* I = 0 */
    msr     sctlr_el1, x4
    isb
    tlbi    vmalle1
    dsb     sy
    isb
    br      x1

/* uint32_t gunyah_watchdog_ping(void) */
.global gunyah_watchdog_ping
gunyah_watchdog_ping:
    mov     w0, #0x0007
    movk    w0, #0x8600, lsl #16        /* 0x86000007: Gunyah WDT ping */
    mov     x1, xzr
    mov     x2, xzr
    mov     x3, xzr
    smc     #0
    ret

/* void psci_system_reset(void) __attribute__((noreturn)) */
.global psci_system_reset
psci_system_reset:
    mov     w0, #0x0009
    movk    w0, #0x8400, lsl #16        /* 0x84000009: PSCI SYSTEM_RESET */
    mov     x1, xzr
    mov     x2, xzr
    mov     x3, xzr
    smc     #0
1:
    wfe
    b       1b
