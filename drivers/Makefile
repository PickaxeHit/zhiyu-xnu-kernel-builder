# SPDX-License-Identifier: BSD-2-Clause-Patent
CXX      ?= clang++
CXXFLAGS ?= -std=c++20 -O2 -Wall -Wextra -Werror
BUILD    ?= ../out/driver-tests

TESTS := \
	$(BUILD)/test_aw99706 \
	$(BUILD)/test_nt36526e \
	$(BUILD)/test_lenovo_pogo \
	$(BUILD)/test_board_tables

.PHONY: all test clean acf

all: $(TESTS)

acf:
	python3 audio/extract-aw88480-acf.py

$(BUILD):
	mkdir -p $(BUILD)

$(BUILD)/test_aw99706: backlight/tests/test_aw99706.cpp backlight/Aw99706Logic.h | $(BUILD)
	$(CXX) $(CXXFLAGS) -o $@ $<

$(BUILD)/test_nt36526e: touch/tests/test_nt36526e.cpp touch/Nt36526eProtocol.h | $(BUILD)
	$(CXX) $(CXXFLAGS) -o $@ $<

$(BUILD)/test_lenovo_pogo: keyboard/tests/test_lenovo_pogo.cpp keyboard/LenovoPogoProtocol.h | $(BUILD)
	$(CXX) $(CXXFLAGS) -o $@ $<

$(BUILD)/test_board_tables: display/tests/test_board_tables.cpp display/Nt36526Panel.h gpu/ZhiyuStockFirmware.h audio/Aw88480Tables.h | $(BUILD)
	$(CXX) $(CXXFLAGS) -o $@ $<

test: all
	@for t in $(TESTS); do $$t || exit 1; done

clean:
	rm -rf $(BUILD)
