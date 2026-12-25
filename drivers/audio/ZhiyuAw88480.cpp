// SPDX-License-Identifier: GPL-2.0-only
// Quad Awinic AW88480 (PID 0x2418) Smart PA driver for Lenovo Xiaoxin Pad Pro GT 13 (TB378FC / zhiyu).
// Hardware layout verified from lenovo-zhiyu.dts & linux-kernel-zhiyu-7.4-final/sound/soc/codecs/aw882xx/:
//   - Single I2C bus (i2c@a94000 / qup1_se5): TLMM GPIO 52 (SDA), GPIO 53 (SCL)
//   - Four AW88480 amps: ch0=0x35 (rst GPIO 128), ch1=0x34 (rst GPIO 106),
//                        ch2=0x36 (rst GPIO 120), ch3=0x37 (rst GPIO 108)
//   - Secondary TDM0 pins (i2s1): GPIO 121 (SCK), 122 (DATA0), 123 (WS), 124 (DATA1)
//   - Stock 106-register Music profiles from aw882xx_acf.bin (Aw88480Tables.h) already configure
//     4-slot 32-bit 48 kHz MSB-justified TDM (0x06=0x25e8, 0x07=0xb000/0xb111/0xb222/0xb333).
#include "Hardware.h"
#include "ZhiyuAudioBoard.h"
#include "Aw88480Tables.h"
#include "Sm8750BitI2c.h"

namespace erhai {
namespace {

constexpr uint16_t kPid2418 = 0x2418u;
constexpr uint16_t kSoftResetVal = 0x55aau;

constexpr uint8_t kRegId = 0x00u;
constexpr uint8_t kRegSysst = 0x01u;
constexpr uint8_t kRegSysint = 0x02u;
constexpr uint8_t kRegSysintm = 0x03u;
constexpr uint8_t kRegSysctrl = 0x04u;
constexpr uint8_t kRegI2sctrl3 = 0x08u;
constexpr uint8_t kRegDbgctrl = 0x25u;
constexpr uint8_t kRegLpc = 0x3au;
constexpr uint8_t kRegNgctrl3 = 0x52u;

// SYSCTRL (0x04) bits (aw882xx_init.h common + PID_2418)
constexpr uint16_t kBitPwdn = 1u << 0;
constexpr uint16_t kBitAmppd = 1u << 1;
constexpr uint16_t kBitHmute = 1u << 8;
constexpr uint16_t kBitUlsHmute = 1u << 15;

// I2SCTRL3 (0x08) PID_2418: I2STXEN = bit 5
constexpr uint16_t kBitI2sTxEn = 1u << 5;

// DBGCTRL (0x25) PID_2418: DITHER_EN = bit 15, CCO_MUX = bit 13 (0=divided, 1=bypass)
constexpr uint16_t kBitDitherEn = 1u << 15;
constexpr uint16_t kBitCcoMux = 1u << 13;

// POT_LPC1 (0x3A) PID_2418: LPC_DET_EN = bit 8
constexpr uint16_t kBitLpcDetEn = 1u << 8;

// NGCTRL3 (0x52) PID_2418: NOISE_GATE_EN = bit 0
constexpr uint16_t kBitNoiseGateEn = 1u << 0;

// SYSST (0x01) bits (aw882xx_init.h)
constexpr uint16_t kSysstPlls = 1u << 0;
constexpr uint16_t kSysstOths = 1u << 1;
constexpr uint16_t kSysstOcds = 1u << 3;
constexpr uint16_t kSysstClks = 1u << 4;
constexpr uint16_t kSysstNoclks = 1u << 5;
constexpr uint16_t kSysstSws = 1u << 8;
constexpr uint16_t kSysstBsts = 1u << 9;
constexpr uint16_t kSysstBstocs = 1u << 11;
constexpr uint16_t kSysstUvls = 1u << 14;
constexpr uint16_t kSysstIisCheck = kSysstClks | kSysstPlls;
constexpr uint16_t kSysstFaults = kSysstUvls | kSysstBstocs | kSysstNoclks | kSysstOcds | kSysstOths;
constexpr uint16_t kSysstNoSwsCheck = kSysstBsts | kSysstClks | kSysstPlls;
constexpr uint16_t kSysstSwsCheck = kSysstBsts | kSysstSws | kSysstClks | kSysstPlls;

struct Pin { Mmio reg; uint32_t ctl, io; };
struct Bus { Pin sda, scl; sm8750i2c::BitI2c io; };
struct AmpState {
    Pin reset;
    uint16_t txenCfg;
    uint16_t ditherSt;
    uint16_t lpcSt;
    bool noiseGateEn;
};

constexpr unsigned kAmpCount = 4;
Bus gBus;
Pin gTdm[4];
AmpState gAmps[kAmpCount];
bool gBusMuxed;
unsigned gIdentified;

bool foreign(uint32_t ctl) {
    return (ctl & (1u << 11)) && !(ctl & (1u << 12));
}

uint32_t i2cCtl(uint32_t found, bool low) {
    return (found & ~0x23fu) | 3u | (low ? 0x200u : 0u);
}

void delayUs(void *, unsigned us) {
    uint64_t interval = 0;
    nanoseconds_to_absolutetime(uint64_t(us) * 1000ULL, &interval);
    const uint64_t start = mach_absolute_time();
    while (mach_absolute_time() - start < interval) asm volatile("yield");
}

bool mapPin(Pin &pin, unsigned number, bool allowClaimEgpio = false) {
    if (pin.reg.map) return true;
    if (!pin.reg.open(ERHAI_AUDIO_TLMM + number * 0x1000ULL, 4096)) return false;
    pin.ctl = pin.reg.read(0);
    pin.io = pin.reg.read(4);
    if (!allowClaimEgpio && foreign(pin.ctl)) {
        IOLog("ZhiyuAudio: gpio%u is routed to island TLMM (ctl %#x), refusing\n", number, pin.ctl);
        pin.reg.close();
        return false;
    }
    return true;
}

void restore(Pin &pin) {
    if (!pin.reg.map) return;
    pin.reg.write(4, pin.io & 2u);
    pin.reg.write(0, pin.ctl);
    pin.reg.close();
}

void line(Pin &pin, bool high) {
    pin.reg.write(0, i2cCtl(pin.ctl, !high));
}

void setGpioOut(Pin &pin, bool high) {
    // Function 0 (GPIO), output-enable (bit 9), 2 mA drive, no pull.
    // Claim HLOS ownership if EGPIO_PRESENT (bit 11) is set (matches Linux pinctrl-msm.c).
    uint32_t ctl = (pin.ctl & ~0x3ffu) | (1u << 9);
    if (pin.ctl & (1u << 11)) ctl |= (1u << 12);
    pin.reg.write(4, high ? 2u : 0u);
    pin.reg.write(0, ctl);
}

void ensureMuxed() {
    if (gBusMuxed) return;
    gBus.sda.reg.write(4, 0);
    gBus.scl.reg.write(4, 0);
    line(gBus.sda, true);
    line(gBus.scl, true);
    gBusMuxed = true;
    delayUs(nullptr, 12);
}

void finishBurst() {
    if (!gBusMuxed) return;
    gBus.sda.reg.write(4, gBus.sda.io & 2u);
    gBus.sda.reg.write(0, gBus.sda.ctl);
    gBus.scl.reg.write(4, gBus.scl.io & 2u);
    gBus.scl.reg.write(0, gBus.scl.ctl);
    gBusMuxed = false;
}

bool readReg(unsigned n, uint8_t reg, uint16_t &value) {
    ensureMuxed();
    const uint8_t addr = zhiyuaudio::kMusicChannels[n].i2cAddr;
    uint8_t bytes[2] = {};
    if (gBus.io.writeRead(addr, &reg, 1, bytes, 2) != sm8750i2c::I2c::ok) return false;
    value = uint16_t((uint16_t(bytes[0]) << 8) | bytes[1]);
    return true;
}

bool writeReg(unsigned n, uint8_t reg, uint16_t value) {
    ensureMuxed();
    const uint8_t addr = zhiyuaudio::kMusicChannels[n].i2cAddr;
    uint8_t bytes[3] = {reg, uint8_t(value >> 8), uint8_t(value & 0xffu)};
    return gBus.io.write(addr, bytes, 3) == sm8750i2c::I2c::ok;
}

bool updateReg(unsigned n, uint8_t reg, uint16_t clearMask, uint16_t setBits) {
    uint16_t cur = 0;
    return readReg(n, reg, cur) && writeReg(n, reg, uint16_t((cur & ~clearMask) | (setBits & clearMask)));
}

bool hwResetAll() {
    for (unsigned n = 0; n < kAmpCount; ++n) {
        if (!mapPin(gAmps[n].reset, zhiyuaudio::kMusicChannels[n].resetGpio, true)) return false;
        setGpioOut(gAmps[n].reset, false);
    }
    IOSleep(2);
    for (unsigned n = 0; n < kAmpCount; ++n) {
        setGpioOut(gAmps[n].reset, true);
    }
    IOSleep(4);
    return true;
}

bool loadMusicProfile(unsigned n) {
    const auto &cfg = zhiyuaudio::kMusicChannels[n];
    auto &st = gAmps[n];
    st.txenCfg = 0;
    st.ditherSt = 0;
    st.lpcSt = 0;
    st.noiseGateEn = false;

    for (size_t i = 0; i < cfg.regCount; ++i) {
        const uint8_t reg = cfg.regs[i].reg;
        uint16_t val = cfg.regs[i].val;
        switch (reg) {
        case kRegSysintm:
            val = 0xffffu;
            break;
        case kRegSysctrl:
            // Keep powered down & hard-muted until ampsOn() runs after TDM clocks start.
            val |= (kBitPwdn | kBitAmppd | kBitHmute | kBitUlsHmute);
            break;
        case kRegI2sctrl3:
            st.txenCfg = val & kBitI2sTxEn;
            val &= uint16_t(~kBitI2sTxEn);
            break;
        case kRegDbgctrl:
            st.ditherSt = val & kBitDitherEn;
            break;
        case kRegLpc:
            st.lpcSt = val & kBitLpcDetEn;
            break;
        case kRegNgctrl3:
            st.noiseGateEn = (val & kBitNoiseGateEn) != 0;
            break;
        default:
            break;
        }
        if (!writeReg(n, reg, val)) {
            IOLog("ZhiyuAudio: ch%u (%#x) write reg %#x=%#x failed\n", cfg.channel, cfg.i2cAddr, reg, val);
            return false;
        }
    }
    return true;
}

bool checkPllMode1(unsigned n) {
    uint16_t val = 0;
    for (unsigned i = 0; i < 10; ++i) {
        if (!readReg(n, kRegSysst, val)) return false;
        if ((val & kSysstIisCheck) == kSysstIisCheck) return true;
        IOSleep(2);
    }
    return false;
}

bool checkPll(unsigned n) {
    if (checkPllMode1(n)) return true;
    // aw_dev_mode2_pll_check fallback: toggle CCO_MUX (DBGCTRL bit 13) divided -> bypass
    uint16_t dbg = 0;
    if (!readReg(n, kRegDbgctrl, dbg)) return false;
    if ((dbg & kBitCcoMux) == 0) return false;
    if (!updateReg(n, kRegDbgctrl, kBitCcoMux, 0)) return false;
    const bool locked = checkPllMode1(n);
    if (!updateReg(n, kRegDbgctrl, kBitCcoMux, kBitCcoMux)) return false;
    if (!locked) return false;
    IOSleep(2);
    return checkPllMode1(n);
}

bool checkSysst(unsigned n) {
    const uint16_t want = gAmps[n].noiseGateEn ? kSysstNoSwsCheck : kSysstSwsCheck;
    uint16_t val = 0;
    for (unsigned i = 0; i < 10; ++i) {
        if (!readReg(n, kRegSysst, val)) return false;
        if ((val & want) == want && (val & kSysstFaults) == 0) return true;
        IOSleep(2);
    }
    IOLog("ZhiyuAudio: ch%u (%#x) SYSST %#x (want %#x, faults %#x)\n",
          zhiyuaudio::kMusicChannels[n].channel, zhiyuaudio::kMusicChannels[n].i2cAddr,
          val, want, val & kSysstFaults);
    return false;
}

} // namespace

bool tdmPins(bool enable) {
    if (!enable) {
        for (auto &pin : gTdm) restore(pin);
        return true;
    }
    for (unsigned i = 0; i < 4; ++i) {
        Pin &pin = gTdm[i];
        if (!mapPin(pin, erhai_tdm_pins[i])) {
            tdmPins(false);
            return false;
        }
        // lenovo-zhiyu.dts main_tdm_active_state: function i2s1 (1), drive-strength 8 mA (3), bias-disable (0)
        const uint32_t cfg = (pin.ctl & ~0x3ffu) | (3u << 6) | (1u << 2);
        pin.reg.write(0, cfg);
        if (pin.reg.read(0) != cfg) {
            IOLog("ZhiyuAudio: TDM gpio%u readback mismatch (wrote %#x read %#x)\n",
                  erhai_tdm_pins[i], cfg, pin.reg.read(0));
            tdmPins(false);
            return false;
        }
    }
    return true;
}

bool ampsProbe() {
    bool programmed = false;
    if (!mapPin(gBus.sda, erhai_i2c_pins[0]) || !mapPin(gBus.scl, erhai_i2c_pins[1])) goto failed;
    gBus.io.configure({
        &gBus,
        [](void *p, bool h) { line(static_cast<Bus *>(p)->sda, h); },
        [](void *p, bool h) { line(static_cast<Bus *>(p)->scl, h); },
        [](void *p) { return bool(static_cast<Bus *>(p)->sda.reg.read(4) & 1u); },
        [](void *p) { return bool(static_cast<Bus *>(p)->scl.reg.read(4) & 1u); },
        delayUs,
    }, 3, 2000);

    if (!hwResetAll()) goto failed;

    gIdentified = 0;
    for (unsigned n = 0; n < kAmpCount; ++n) {
        uint16_t id = 0;
        bool ok = false;
        for (unsigned tries = 0; tries < 5; ++tries) {
            if (readReg(n, kRegId, id) && id == kPid2418) { ok = true; break; }
            IOSleep(2);
        }
        if (!ok) {
            IOLog("ZhiyuAudio: AW88480 ch%u addr %#x probe failed (id=%#x, expect %#x)\n",
                  zhiyuaudio::kMusicChannels[n].channel, zhiyuaudio::kMusicChannels[n].i2cAddr, id, kPid2418);
            goto failed;
        }
        ++gIdentified;
    }

    programmed = true;
    for (unsigned n = 0; n < kAmpCount; ++n) {
        if (!writeReg(n, kRegId, kSoftResetVal)) goto failed;
        IOSleep(2);
        if (!loadMusicProfile(n)) goto failed;
    }

    finishBurst();
    IOLog("ZhiyuAudio: all 4 AW88480 (PID %#x) probed on GPIO %u/%u, Music profiles loaded\n",
          kPid2418, erhai_i2c_pins[0], erhai_i2c_pins[1]);
    return true;

failed:
    if (programmed) ampsOff(nullptr);
    finishBurst();
    restore(gBus.sda);
    restore(gBus.scl);
    for (unsigned n = 0; n < kAmpCount; ++n) restore(gAmps[n].reset);
    gIdentified = 0;
    return false;
}

int ampsOff(void *) {
    bool ok = true;
    for (unsigned n = 0; n < gIdentified; ++n) {
        uint16_t irq = 0;
        (void)readReg(n, kRegSysint, irq);
        ok = writeReg(n, kRegSysintm, 0xffffu) && ok;
        ok = updateReg(n, kRegSysctrl, kBitUlsHmute | kBitHmute, kBitUlsHmute | kBitHmute) && ok;
    }
    IOSleep(5);
    for (unsigned n = 0; n < gIdentified; ++n) {
        ok = updateReg(n, kRegI2sctrl3, kBitI2sTxEn, 0) && ok;
    }
    IOSleep(1);
    for (unsigned n = 0; n < gIdentified; ++n) {
        ok = updateReg(n, kRegSysctrl, kBitAmppd | kBitPwdn, kBitAmppd | kBitPwdn) && ok;
    }
    finishBurst();
    return ok ? 0 : -1;
}

int ampsOn(void *) {
    if (gIdentified != kAmpCount) return -1;
    for (unsigned n = 0; n < kAmpCount; ++n) {
        if (!updateReg(n, kRegDbgctrl, kBitDitherEn, 0)) goto failure;
        if (!updateReg(n, kRegLpc, kBitLpcDetEn, 0)) goto failure;
        if (!updateReg(n, kRegSysctrl, kBitPwdn, 0)) goto failure;
        IOSleep(2);
        if (!checkPll(n)) {
            uint16_t st = 0;
            (void)readReg(n, kRegSysst, st);
            IOLog("ZhiyuAudio: ch%u (%#x) PLL lock failed (SYSST=%#x)\n",
                  zhiyuaudio::kMusicChannels[n].channel, zhiyuaudio::kMusicChannels[n].i2cAddr, st);
            goto failure;
        }
        if (!updateReg(n, kRegSysctrl, kBitAmppd, 0)) goto failure;
        IOSleep(1);
        if (!checkSysst(n)) goto failure;
        if (gAmps[n].txenCfg && !updateReg(n, kRegI2sctrl3, kBitI2sTxEn, gAmps[n].txenCfg)) goto failure;
        if (!updateReg(n, kRegSysctrl, kBitUlsHmute, 0)) goto failure;
        if (gAmps[n].ditherSt && !updateReg(n, kRegDbgctrl, kBitDitherEn, gAmps[n].ditherSt)) goto failure;
    }
    for (unsigned n = 0; n < kAmpCount; ++n) {
        if (!updateReg(n, kRegSysctrl, kBitHmute, 0)) goto failure;
        if (gAmps[n].lpcSt && !updateReg(n, kRegLpc, kBitLpcDetEn, gAmps[n].lpcSt)) goto failure;
        uint16_t irq = 0;
        (void)readReg(n, kRegSysint, irq);
    }
    finishBurst();
    return 0;

failure:
    ampsOff(nullptr);
    return -1;
}

} // namespace erhai
