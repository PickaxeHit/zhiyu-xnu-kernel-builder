# SPDX-License-Identifier: BSD-2-Clause-Patent
HOST_CC    ?= clang
ARM64_CC   ?= /nix/store/83i09kcfh8d0xzxi3rcbbp4zsqgmj0d9-aarch64-unknown-linux-musl-gcc-wrapper-16.2.0/bin/aarch64-unknown-linux-musl-gcc
CFLAGS     := -std=c11 -O2 -Wall -Wextra -Werror
OUT_DIR    := ../../out
TARGET_BIN := $(OUT_DIR)/zhiyu-split-userdata
TEST_BIN   := $(OUT_DIR)/gptsplit/test_gptsplit

.PHONY: all test clean

all: $(TARGET_BIN)

$(OUT_DIR)/gptsplit:
	mkdir -p $@

$(TARGET_BIN): main.c gpt.c gpt.h
	mkdir -p $(OUT_DIR)
	$(ARM64_CC) $(CFLAGS) -static -o $@ main.c gpt.c
	file $@
	ls -lh $@

$(TEST_BIN): tests/test_gptsplit.c gpt.c gpt.h | $(OUT_DIR)/gptsplit
	$(HOST_CC) $(CFLAGS) -I. -o $@ tests/test_gptsplit.c gpt.c

test: $(TEST_BIN)
	$(TEST_BIN)

clean:
	rm -rf $(OUT_DIR)/gptsplit $(TARGET_BIN)
