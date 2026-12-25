/* SPDX-License-Identifier: BSD-2-Clause-Patent */
ENTRY(_start)

SECTIONS
{
    . = 0x0;

    .text.head : {
        KEEP(*(.text.head))
    }

    .text : ALIGN(16) {
        *(.text .text.*)
    }

    .rodata : ALIGN(16) {
        *(.rodata .rodata.*)
    }

    .data : ALIGN(16) {
        *(.data .data.*)
    }

    . = ALIGN(4096);
    __shim_end = .;

    /* BSS lives past __shim_end in RAM; when a bundle is appended to the binary,
     * pack-boot.py places the bundle after __image_size (past BSS) so BSS zeroing
     * never overwrites an appended bundle! */
    .bss (NOLOAD) : ALIGN(4096) {
        __bss_start = .;
        *(.bss .bss.* COMMON)
        . = ALIGN(4096);
        __pt_l1 = .;
        . += 4096;
        __pt_l2 = .;
        . += 4096;
        . = ALIGN(16);
        __stack_bottom = .;
        . += 65536;
        __stack_top = .;
        . = ALIGN(4096);
        __bss_end = .;
    }

    __image_size = __bss_end - _start;

    /DISCARD/ : {
        *(.comment)
        *(.note*)
        *(.eh_frame*)
    }
}

ASSERT(!DEFINED(_GLOBAL_OFFSET_TABLE_) || SIZEOF(.got) == 0, "Bare-metal shim must not emit .got")
