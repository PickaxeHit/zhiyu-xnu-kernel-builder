// SPDX-License-Identifier: BSD-2-Clause-Patent
// Portable dual-AW99706 backlight control logic for Lenovo TB378FC (zhiyu).
// Hardware facts verified from /nosnap/zhiyu-linux-project/linux-kernel-zhiyu-7.4-final/drivers/video/backlight/aw99706.c
// and lenovo-zhiyu.dts:
//   - Master IC: i2c@888000 (QUP2 SE2), addr 0x76, HWEN GPIO 88
//   - Slave  IC: i2c@880000 (QUP2 SE0), addr 0x76, shares master HWEN
//   - Chip ID:   reg 0x11 == 0x07
//   - 12-bit brightness (0..4095): CFG4 (0x04) bits[3:0] = MSB, CFG5 (0x05) = LSB
//   - Backlight enable: CFGD (0x0d) bit 7
//   - CRITICAL: Master CFG2 (ILED_MAX) must be copied to Slave CFG2 before slave init,
//     otherwise the slave retains its 27.5 mA MTP value (0x2d) and one half of the panel
//     is 37.5% brighter than the other.
#pragma once

#include <stddef.h>
#include <stdint.h>

namespace zhiyubacklight {

static constexpr uint8_t kChipId = 0x07u;
static constexpr uint16_t kMaxBrightness = 4095u;
static constexpr uint16_t kDefaultMinBrightness = 41u; // 0x29 in lenovo-zhiyu.dts

static constexpr uint8_t kRegCfg0 = 0x00u;
static constexpr uint8_t kRegCfg1 = 0x01u;
static constexpr uint8_t kRegCfg2 = 0x02u;
static constexpr uint8_t kRegCfg4 = 0x04u;
static constexpr uint8_t kRegCfg5 = 0x05u;
static constexpr uint8_t kRegCfg6 = 0x06u;
static constexpr uint8_t kRegCfg7 = 0x07u;
static constexpr uint8_t kRegCfg8 = 0x08u;
static constexpr uint8_t kRegCfgC = 0x0cu;
static constexpr uint8_t kRegCfgD = 0x0du;
static constexpr uint8_t kRegChipId = 0x11u;

static constexpr uint8_t kDimModeMask = 0x03u;
static constexpr uint8_t kSwFreqMask = 0x0fu;
static constexpr uint8_t kSwIlmtMask = 0x30u;
static constexpr uint8_t kIledMaxMask = 0x7fu;
static constexpr uint8_t kUvloSelMask = 0x80u;
static constexpr uint8_t kBrtMsbMask = 0x0fu;
static constexpr uint8_t kRampCtlMask = 0xc0u;
static constexpr uint8_t kBacklightEnBit = 0x80u;

// Default master init mask/value pairs matching aw99706_dt_props defaults:
// dim_mode=1, sw_freq=750kHz (9), sw_ilmt=3000mA (3<<4), iled_max=20000uA (30=0x1e),
// uvlo=2200mV (0<<7), ramp_ctl=2 (2<<6).
struct RegUpdate {
    uint8_t reg;
    uint8_t mask;
    uint8_t val;
};

static constexpr RegUpdate kMasterDefaults[] = {
    {kRegCfg0, kDimModeMask, 0x01u},
    {kRegCfg1, kSwFreqMask,  0x09u},
    {kRegCfg1, kSwIlmtMask,  0x30u},
    {kRegCfg2, kIledMaxMask, 0x1eu},
    {kRegCfg2, kUvloSelMask, 0x00u},
    {kRegCfg6, kRampCtlMask, 0x80u},
};

// Vendor msm_drm aw99706b_init_table (written to both master and slave).
static constexpr uint8_t kVendorInit[][2] = {
    {0x0du, 0x00u},
    {0x0cu, 0x48u},
    {0x06u, 0xd9u},
    {0x07u, 0x05u},
    {0x04u, 0x00u},
    {0x05u, 0x00u},
    {0x08u, 0x01u},
    {0x0du, 0xfeu},
};

struct LampState {
    uint16_t code = 0;
    uint8_t cfg2 = 0;
    uint8_t cfgD = 0;

    bool enabled() const { return (cfgD & kBacklightEnBit) != 0u; }
    bool on() const { return enabled() && code != 0u; }
};

struct PolicyState {
    bool ready = false;
    bool displayPower = false;
    bool systemAwake = true;
    uint16_t minBrightness = kDefaultMinBrightness;
    uint16_t target = 0;
    uint64_t seq = 0;
    uint64_t appliedSeq = 0;
    bool appliedOk = false;

    uint16_t clampCode(uint32_t raw) const {
        if (raw > kMaxBrightness) raw = kMaxBrightness;
        if (raw < minBrightness) raw = minBrightness;
        return static_cast<uint16_t>(raw);
    }

    bool wantOn() const { return ready && systemAwake && displayPower; }
    uint16_t wantCode() const { return wantOn() ? clampCode(target) : 0u; }

    bool updateRequest(bool powerRequest, uint32_t code, bool powerOn, bool forceSync = false) {
        const bool prevOn = wantOn();
        const uint16_t prevCode = wantCode();
        if (powerRequest) displayPower = powerOn;
        else target = clampCode(code);
        const bool nextOn = wantOn();
        const uint16_t nextCode = wantCode();
        if (!forceSync && nextOn == prevOn && nextCode == prevCode && (seq != appliedSeq || appliedOk)) {
            return false;
        }
        ++seq;
        return true;
    }
};

// Io concept:
//   bool read(unsigned chip /* 0=master, 1=slave */, uint8_t reg, uint8_t &val);
//   bool write(unsigned chip, uint8_t reg, uint8_t val);
//   void setHwen(bool high);
template <class Io>
inline bool updateBits(Io &io, unsigned chip, uint8_t reg, uint8_t mask, uint8_t val) {
    uint8_t cur = 0;
    if (!io.read(chip, reg, cur)) return false;
    const uint8_t next = static_cast<uint8_t>((cur & ~mask) | (val & mask));
    return io.write(chip, reg, next);
}

template <class Io>
inline bool readLampState(Io &io, unsigned chip, LampState &s) {
    uint8_t hi = 0, lo = 0;
    if (!io.read(chip, kRegCfg2, s.cfg2) ||
        !io.read(chip, kRegCfgD, s.cfgD) ||
        !io.read(chip, kRegCfg4, hi) ||
        !io.read(chip, kRegCfg5, lo)) {
        return false;
    }
    s.code = static_cast<uint16_t>(((unsigned(hi) & kBrtMsbMask) << 8) | lo);
    return true;
}

template <class Io>
inline bool initDual(Io &io, bool hasSlave = true) {
    io.setHwen(true);

    uint8_t id = 0;
    if (!io.read(0u, kRegChipId, id) || id != kChipId) return false;

    for (const auto &u : kMasterDefaults) {
        if (!updateBits(io, 0u, u.reg, u.mask, u.val)) return false;
    }
    for (const auto &pair : kVendorInit) {
        if (!io.write(0u, pair[0], pair[1])) return false;
    }

    if (hasSlave) {
        uint8_t masterCfg2 = 0;
        if (!io.read(0u, kRegCfg2, masterCfg2)) return false;
        // Copy master ILED_MAX / UVLO to slave so left/right halves match brightness.
        if (!io.write(1u, kRegCfg2, masterCfg2)) return false;
        for (const auto &pair : kVendorInit) {
            if (!io.write(1u, pair[0], pair[1])) return false;
        }
    }
    return true;
}

template <class Io>
inline bool applyBrightness(Io &io, uint16_t code, bool enable, bool hasSlave, LampState out[2]) {
    const uint16_t actual = enable ? (code > kMaxBrightness ? kMaxBrightness : code) : 0u;
    const uint8_t msb = static_cast<uint8_t>((actual >> 8) & kBrtMsbMask);
    const uint8_t lsb = static_cast<uint8_t>(actual & 0xffu);
    const uint8_t enVal = enable ? kBacklightEnBit : 0u;

    const unsigned chips = hasSlave ? 2u : 1u;
    for (unsigned c = 0; c < chips; ++c) {
        if (!io.write(c, kRegCfg4, msb)) return false;
        if (!io.write(c, kRegCfg5, lsb)) return false;
        if (!updateBits(io, c, kRegCfgD, kBacklightEnBit, enVal)) return false;
    }
    bool ok = true;
    for (unsigned c = 0; c < chips; ++c) {
        if (!readLampState(io, c, out[c])) ok = false;
    }
    return ok;
}

} // namespace zhiyubacklight
