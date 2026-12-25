// SPDX-License-Identifier: BSD-2-Clause-Patent
#include <assert.h>
#include <stdio.h>
#include <string.h>
#include "../Aw99706Logic.h"

using namespace zhiyubacklight;

struct MockIo {
    uint8_t regs[2][32];
    bool hwen = false;
    bool failSlave = false;
    unsigned writes = 0;

    MockIo() {
        memset(regs, 0, sizeof(regs));
        regs[0][kRegChipId] = kChipId;
        regs[1][kRegChipId] = kChipId;
        // Simulate real hardware quirk: slave boots with MTP CFG2 = 0x2d (27.5 mA)
        regs[0][kRegCfg2] = 0x2du;
        regs[1][kRegCfg2] = 0x2du;
    }

    void setHwen(bool high) { hwen = high; }

    bool read(unsigned chip, uint8_t reg, uint8_t &val) {
        if (chip > 1u || reg >= 32u) return false;
        if (chip == 1u && failSlave) return false;
        val = regs[chip][reg];
        return true;
    }

    bool write(unsigned chip, uint8_t reg, uint8_t val) {
        if (chip > 1u || reg >= 32u) return false;
        if (chip == 1u && failSlave) return false;
        regs[chip][reg] = val;
        ++writes;
        return true;
    }
};

static void test_init_and_cfg2_sync() {
    MockIo io;
    assert(initDual(io, true));
    assert(io.hwen);
    // Master CFG2 must be 0x1e (20 mA, UVLO=2.2V) and slave MUST match it (not 0x2d!).
    assert(io.regs[0][kRegCfg2] == 0x1eu);
    assert(io.regs[1][kRegCfg2] == 0x1eu);
    assert(io.regs[0][kRegCfgC] == 0x48u);
    assert(io.regs[1][kRegCfgC] == 0x48u);
    assert(io.regs[0][kRegCfgD] == 0xfeu);
    assert(io.regs[1][kRegCfgD] == 0xfeu);
}

static void test_wrong_chip_id_fails() {
    MockIo io;
    io.regs[0][kRegChipId] = 0x00u;
    assert(!initDual(io, true));
}

static void test_brightness_and_policy() {
    MockIo io;
    assert(initDual(io, true));

    PolicyState p;
    p.ready = true;
    assert(p.updateRequest(true, 0, true));
    // With display ON and initial target 0, wantOn is true and wantCode floors at 41 (~1%).
    assert(p.wantOn());
    assert(p.wantCode() == 41u);
    LampState out[2]{};
    assert(applyBrightness(io, p.wantCode(), p.wantOn(), true, out));
    for (int i = 0; i < 2; ++i) {
        assert(out[i].on());
        assert(out[i].code == 41u);
        assert((out[i].cfgD & kBacklightEnBit) != 0u);
    }

    // Explicit 0, 10, 20 requests coalesce at 41 once applied.
    p.appliedSeq = p.seq;
    p.appliedOk = true;
    assert(!p.updateRequest(false, 0, true));
    assert(!p.updateRequest(false, 10, true));
    assert(p.wantOn());
    assert(p.wantCode() == 41u);
    assert(!p.updateRequest(false, 20, true));

    // Apply 12-bit code 0x0abc (2748)
    assert(p.updateRequest(false, 0x0abcu, true));
    assert(applyBrightness(io, p.wantCode(), p.wantOn(), true, out));
    for (int i = 0; i < 2; ++i) {
        assert(out[i].on());
        assert(out[i].code == 0x0abcu);
        assert(out[i].cfg2 == 0x1eu);
        assert((out[i].cfgD & kBacklightEnBit) != 0u);
    }

    // Dropping brightness from 0x0abc down to 0 while display is ON clamps to 41 and stays enabled.
    p.appliedSeq = p.seq;
    p.appliedOk = true;
    assert(p.updateRequest(false, 0, true));
    assert(p.wantOn());
    assert(p.wantCode() == 41u);
    assert(applyBrightness(io, p.wantCode(), p.wantOn(), true, out));
    for (int i = 0; i < 2; ++i) {
        assert(out[i].on());
        assert(out[i].code == 41u);
        assert((out[i].cfgD & kBacklightEnBit) != 0u);
    }

    // Restore 0x0abc before testing suspend/display sleep.
    assert(p.updateRequest(false, 0x0abcu, true));

    // System suspend (s2idle) turns backlight off even while displayPower is true, and wake restores target.
    p.systemAwake = false;
    assert(!p.wantOn());
    assert(p.wantCode() == 0u);
    p.systemAwake = true;
    assert(p.wantOn());
    assert(p.wantCode() == 0x0abcu);

    // Display power off turns both lamps off cleanly
    assert(p.updateRequest(true, 0, false));
    assert(!p.wantOn());
    assert(p.wantCode() == 0u);
    assert(applyBrightness(io, p.wantCode(), p.wantOn(), true, out));
    for (int i = 0; i < 2; ++i) {
        assert(!out[i].enabled());
        assert(out[i].code == 0u);
    }
}

int main() {
    test_init_and_cfg2_sync();
    test_wrong_chip_id_fails();
    test_brightness_and_policy();
    printf("PASS: test_aw99706\n");
    return 0;
}
