// SPDX-License-Identifier: GPL-2.0-only
// Capture events adapted from sound/soc/codecs/wcd939x.c and wcd939x.h,
// yzddmr6/linux-sm8750 658c139dd9f3f51acd019545febb65f7a7956be2.
// Copyright (c) 2018-2021, The Linux Foundation. All rights reserved.
// Copyright (c) 2022-2023 Qualcomm Innovation Center, Inc. All rights reserved.
// Copyright (c) 2023, Linaro Limited.
#include "Wcd9390.h"
#include "ErhaiMicBoard.h"

namespace erhai {
namespace {
constexpr unsigned anaBias=0x3001, anaClock=0x3408, digitalClock=0x3409, txBiasClock=0x3417;
constexpr unsigned req=0x3457, swrRate=0x3405;
constexpr unsigned biasControl[]={0x3022,0x3023,0x3025,0x3026};
constexpr unsigned gainRegister[]={0x300e,0x300f,0x3010,0x3011};
struct Channel {
    unsigned mux, muxShift, mode, modeShift, init, initBit;
    // ADC4's mux omits AMIC2 in the hardware encoding.
    uint8_t select[6];
};
constexpr Channel channels[]={
    {0x3127,0,0x3410,0,0x300f,6,{0,1,2,3,4,5}},
    {0x3127,3,0x3410,4,0x300f,5,{0,1,2,3,4,5}},
    {0x3128,0,0x3411,0,0x3011,6,{0,1,0,2,3,4}},
    {0x3128,3,0x3411,4,0x3011,5,{0,1,0,2,3,4}}
};
}
bool prepareWcd(SoundWire &bus) {
    if (!bus.update(anaBias,0xc0,0xc0)) return false;
    IOSleep(10); // WCD9390 analog bias precharge
    if (!bus.update(anaBias,0x40,0) || !bus.update(0x31e1,0xff,0x14) ||
        !bus.update(0x31df,0x1f,8) || !bus.update(0x308f,1,0)) return false;
    for (unsigned i=0;i<4;++i) {
        const unsigned test1=0x306b+3*i;
        if (!bus.update(test1,0xe0,0xe0) ||
            !bus.update(biasControl[i],0x3f,(micboard::micbias_mv-1000)/50)) return false;
    }
    return true;
}
bool setWcdCapture(SoundWire &bus, bool enable) {
    bool ok=true;
    if (enable) {
        if (!bus.update(digitalClock,0xf0,0xf0) || !bus.update(anaClock,0x18,0x18) ||
            !bus.update(txBiasClock,1,1) || !bus.update(req,3,2)) return false;
        for (unsigned i=0;i<4;++i)
            if (!bus.update(0x306c+3*i,7,1)) return false;
    }
    for (auto path:micboard::paths) {
        const unsigned n=path.adc-1;
        const Channel &c=channels[n];
        const unsigned muxMask=7u<<c.muxShift, modeMask=15u<<c.modeShift;
        const unsigned clock=1u<<(n+4);
        if (enable) {
            if (!bus.update(biasControl[path.bias-1],0xc0,0x40) ||
                !bus.update(c.mux,muxMask,c.select[path.amic]<<c.muxShift) ||
                !bus.update(c.init,1u<<c.initBit,1u<<c.initBit) ||
                !bus.update(c.mode,modeMask,1u<<c.modeShift) ||
                !bus.update(digitalClock,clock,clock) ||
                !bus.update(c.init,1u<<c.initBit,0) ||
                !bus.update(gainRegister[n],31,micboard::adc_gain)) return false;
            if (!bus.verify(c.mux,muxMask,c.select[path.amic]<<c.muxShift) ||
                !bus.verify(c.mode,modeMask,1u<<c.modeShift) ||
                !bus.verify(biasControl[path.bias-1],0xff,0x40|((micboard::micbias_mv-1000)/50))) return false;
        } else {
            ok = bus.update(c.mode,modeMask,0) && ok;
            ok = bus.update(c.mux,muxMask,0) && ok;
            ok = bus.update(biasControl[path.bias-1],0xc0,0) && ok;
        }
    }
    if (enable) {
        IODelay(1000); // MICBIAS POST_PMU settling time
        return bus.update(swrRate,0xff,0) && bus.verify(swrRate,0xff,0);
    }
    ok = bus.update(digitalClock,0xf0,0) && ok;
    ok = bus.update(anaClock,0x18,0) && ok;
    ok = bus.update(txBiasClock,1,0) && ok;
    return bus.verify(anaClock,0x18,0) && ok;
}
}
