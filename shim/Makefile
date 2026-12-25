# SPDX-License-Identifier: BSD-2-Clause-Patent
CC       := clang
LD       := ld.lld
OBJCOPY  := llvm-objcopy

TARGET   := zhiyu-xnu-shim.bin
ELF      := zhiyu-xnu-shim.elf
OUT      ?= ../out

AARCH64_CFLAGS := --target=aarch64-none-elf -ffreestanding -fno-builtin \
                  -fno-stack-protector -fno-pic -fno-pie -fvisibility=hidden \
                  -mgeneral-regs-only -mstrict-align \
                  -Wall -Wextra -Werror -O2
AARCH64_LDFLAGS := -T link.ld -nostdlib --gc-sections -z max-page-size=4096

SRCS_S := start.S
SRCS_C := main.c bundle.c fdt_mem.c macho.c adt.c fb_log.c lz4.c hw_identity.c
OBJS   := $(SRCS_S:%.S=$(OUT)/shim/%.o) $(SRCS_C:%.c=$(OUT)/shim/%.o)

.PHONY: all clean test

all: $(OUT)/$(TARGET)

$(OUT)/shim:
	@mkdir -p $@

$(OUT)/shim/%.o: %.S | $(OUT)/shim
	$(CC) $(AARCH64_CFLAGS) -c $< -o $@

$(OUT)/shim/%.o: %.c boot_abi.h bundle.h fdt_mem.h macho.h adt.h fb_log.h lz4.h hw_identity.h | $(OUT)/shim
	$(CC) $(AARCH64_CFLAGS) -c $< -o $@

$(OUT)/$(ELF): $(OBJS) link.ld
	$(LD) $(AARCH64_LDFLAGS) $(OBJS) -o $@

$(OUT)/$(TARGET): $(OUT)/$(ELF)
	$(OBJCOPY) -O binary $< $@
	@ls -lh $@

test: | $(OUT)/shim
	$(CC) -O2 -Wall -Wextra -Werror -I. tests/test_shim.c bundle.c fdt_mem.c macho.c adt.c lz4.c hw_identity.c -o $(OUT)/shim/test_shim
	$(OUT)/shim/test_shim

clean:
	rm -rf $(OUT)/shim $(OUT)/$(ELF) $(OUT)/$(TARGET)
