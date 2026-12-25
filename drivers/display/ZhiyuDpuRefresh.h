// SPDX-License-Identifier: BSD-2-Clause-Patent
// Lenovo TB378FC ("zhiyu") seamless DFPS refresh-rate switching (60 / 90 / 120 / 144 Hz)
// at the fixed boot DSI pixel clock (~183 MHz, 1.3758 Gbps/lane, CSOT NT36526 10bpc DSC 1.2).
//
// All four modes in stock qcom,dfps-timings share the exact same DSI PLL / pixel clock and
// differ only in per-link porches (HFP/HBP/VBP/VFP). Switching updates DSI0/1 via the
// timing double-buffer (0x1e8 DB_MODE -> timing regs -> 0x1e4 TIMING_FLUSH) and INTF1/2
// via bonded CTL_INTF_FLUSH + CTL_FLUSH, without touching the DSI PLL, PHY, or panel power.
#pragma once

#include <stdint.h>
#include <stddef.h>
#include "DpuSlices.h"

namespace sm8750dpu {
namespace zhiyurefresh {

using namespace slices;

struct BootTiming {
  bool valid = false;
  uint32_t dsiActiveH[2] = {};
  uint32_t dsiActiveV[2] = {};
  uint32_t dsiTotal[2] = {};
  uint32_t dsiHsync[2] = {};
  uint32_t dsiVsync[2] = {};
  uint32_t dsiShadow[2][3] = {};
  uint32_t intfHsync[2] = {};
  uint32_t intfPeriod[2] = {};
  uint32_t intfVwidth[2] = {};
  uint32_t intfVstart[2] = {};
  uint32_t intfVend[2] = {};
  uint32_t intfHctl[2] = {};
  uint32_t intfDataHctl[2] = {};
  uint32_t intfSkew[2] = {};
  uint32_t intfConfig[2] = {};
  uint32_t intfProgFetch[2] = {};

  uint32_t hactive = 0;
  uint32_t vactive = 0;
  uint32_t dataWidth = 0;
  uint32_t skew = 0;
  bool progFetchEn = false;
  uint32_t progFetchLines = 0;
};

template <class Io>
BootTiming captureBootTiming(Io &io)
{
  BootTiming b{};
  for (unsigned l = 0; l < 2; ++l) {
    b.dsiActiveH[l] = io.rd(dsiReg(l, kDsiActiveH));
    b.dsiActiveV[l] = io.rd(dsiReg(l, kDsiActiveV));
    b.dsiTotal[l] = io.rd(dsiReg(l, kDsiTotal));
    b.dsiHsync[l] = io.rd(dsiReg(l, kDsiActiveHsync));
    b.dsiVsync[l] = io.rd(dsiReg(l, kDsiVsyncVpos));
    for (unsigned k = 0; k < 3; ++k)
      b.dsiShadow[l][k] = io.rd(dsiReg(l, kDsiShadow[k]));

    const unsigned intf = l + 1;
    b.intfHsync[l] = io.rd(intfReg(intf, kIntfHsyncCtl));
    b.intfPeriod[l] = io.rd(intfReg(intf, kIntfVsyncPeriod));
    b.intfVwidth[l] = io.rd(intfReg(intf, kIntfVsyncWidth));
    b.intfVstart[l] = io.rd(intfReg(intf, kIntfDispVStart));
    b.intfVend[l] = io.rd(intfReg(intf, kIntfDispVEnd));
    b.intfHctl[l] = io.rd(intfReg(intf, kIntfDispHctl));
    b.intfDataHctl[l] = io.rd(intfReg(intf, kIntfDataHctl));
    b.intfSkew[l] = io.rd(intfReg(intf, kIntfHsyncSkew));
    b.intfConfig[l] = io.rd(intfReg(intf, kIntfConfig));
    b.intfProgFetch[l] = io.rd(intfReg(intf, kIntfProgFetch));
  }

  const uint32_t hs = b.dsiActiveH[0] & 0xffffu, he = b.dsiActiveH[0] >> 16;
  const uint32_t vs = b.dsiActiveV[0] & 0xffffu, ve = b.dsiActiveV[0] >> 16;
  const uint32_t ds = b.intfDataHctl[0] & 0xffffu, de = b.intfDataHctl[0] >> 16;
  const uint32_t dsiHt = (b.dsiTotal[0] & 0xffffu) + 1u;
  const uint32_t ht = b.intfHsync[0] >> 16;
  const uint32_t vt = ht ? (b.intfPeriod[0] / ht) : 0;

  if (he > hs && ve > vs && de >= ds && ht > 0 && ht == dsiHt && vt > (ve - vs) &&
      b.dsiActiveH[0] == b.dsiActiveH[1] && b.dsiActiveV[0] == b.dsiActiveV[1] &&
      b.intfHsync[0] == b.intfHsync[1] && b.intfPeriod[0] == b.intfPeriod[1]) {
    b.hactive = he - hs;
    b.vactive = ve - vs;
    b.dataWidth = de - ds + 1;
    b.skew = b.intfSkew[0];
    b.progFetchEn = (b.intfConfig[0] & kIntfConfigProgFetch) != 0;
    if (b.progFetchEn && b.intfProgFetch[0] > 1 && b.intfProgFetch[0] <= b.intfPeriod[0]) {
      const uint32_t startLine = (b.intfProgFetch[0] - 1) / ht;
      b.progFetchLines = vt > startLine ? (vt - startLine) : 0;
    }
    b.valid = (b.vactive == kPanelHeight);
  }
  return b;
}

inline void formatBootTiming(const BootTiming &b, char *buf, size_t cap)
{
  const uint32_t ht = (b.dsiTotal[0] & 0xffffu) + 1;
  const uint32_t vt = (b.dsiTotal[0] >> 16) + 1;
  const uint32_t hs = b.dsiActiveH[0] & 0xffffu, he = b.dsiActiveH[0] >> 16;
  const uint32_t vs = b.dsiActiveV[0] & 0xffffu, ve = b.dsiActiveV[0] >> 16;
  const uint32_t hsync = b.dsiHsync[0] >> 16, vsync = b.dsiVsync[0] >> 16;
  snprintf(buf, cap,
           "valid=%u dsi0[ht=%u vt=%u h=%u/%u/%u/%u v=%u/%u/%u/%u sh=%02x,%02x,%02x] "
           "intf1[hs=%08x per=%08x dh=%08x data=%08x dw=%u skew=%u pf=%u:%u(%uL)]",
           unsigned(b.valid), ht, vt,
           hsync, hs >= hsync ? hs - hsync : 0u, he >= hs ? he - hs : 0u, ht >= he ? ht - he : 0u,
           vsync, vs >= vsync ? vs - vsync : 0u, ve >= vs ? ve - vs : 0u, vt >= ve ? vt - ve : 0u,
           b.dsiShadow[0][0], b.dsiShadow[0][1], b.dsiShadow[0][2],
           b.intfHsync[0], b.intfPeriod[0], b.intfHctl[0], b.intfDataHctl[0],
           b.dataWidth, b.skew, unsigned(b.progFetchEn), b.intfProgFetch[0], b.progFetchLines);
}

inline const Mode *findMode(uint32_t hz)
{
  for (unsigned i = 0; i < sizeof(kModes) / sizeof(kModes[0]); ++i)
    if (kModes[i].hz == hz) return &kModes[i];
  return nullptr;
}

struct SwitchResult {
  bool ok = false;
  const char *why = "";
  uint32_t hz = 0;
  uint64_t milliHz = 0;
  bool lockstep = false;
  uint32_t underruns = 0;
  int32_t latchUs = -1;
};

template <class Io>
SwitchResult applyRefreshLocked(Io &io, const LivePath &p, const BootTiming &b, uint32_t targetHz)
{
  SwitchResult r{};
  r.hz = targetHz;
  if (!p.ok || p.ctl < 0 || !b.valid) {
    r.why = "display path or boot timing invalid";
    return r;
  }
  const Mode *m = findMode(targetHz);
  if (!m) {
    r.why = "unsupported refresh rate";
    return r;
  }

  // Per-link porches (kModes stores full-panel horizontal porches = 2x per-link).
  const uint32_t hfp = m->hfp / 2u;
  const uint32_t hsync = m->hsync / 2u;
  const uint32_t hbp = m->hbp / 2u;
  const uint32_t vfp = m->vfp;
  const uint32_t vsync = m->vsync;
  const uint32_t vbp = m->vbp;
  const uint32_t hactive = b.hactive;
  const uint32_t vactive = b.vactive;
  const uint32_t htotal = hactive + hfp + hsync + hbp;
  const uint32_t vtotal = vactive + vfp + vsync + vbp;
  if (!hactive || !vactive || vfp < 4 || vbp < 4 || htotal <= hactive || vtotal <= vactive) {
    r.why = "invalid target geometry";
    return r;
  }

  const uint32_t haStart = hsync + hbp;
  const uint32_t haEnd = haStart + hactive;
  const uint32_t vaStart = vsync + vbp;
  const uint32_t vaEnd = vaStart + vactive;

  const uint32_t dsiActiveH = (haEnd << 16) | haStart;
  const uint32_t dsiActiveV = (vaEnd << 16) | vaStart;
  const uint32_t dsiTotal = ((vtotal - 1u) << 16) | (htotal - 1u);
  const uint32_t dsiHsync = hsync << 16;
  const uint32_t dsiVsync = vsync << 16;

  const uint32_t intfHsync = (htotal << 16) | hsync;
  const uint32_t intfPeriod = vtotal * htotal;
  const uint32_t intfVwidth = vsync * htotal;
  const uint32_t intfVstart = (vsync + vbp) * htotal + b.skew;
  const uint32_t intfVend = (vtotal - vfp) * htotal + b.skew - 1u;
  const uint32_t intfHctl = ((htotal - hfp - 1u) << 16) | haStart;
  const uint32_t intfDataHctl = ((haStart + b.dataWidth - 1u) << 16) | haStart;

  uint32_t intfProgFetch = 0;
  if (b.progFetchEn && b.progFetchLines > 0) {
    uint32_t fl = b.progFetchLines;
    if (fl >= vfp) fl = vfp - 1u;
    if (fl < 1u) fl = 1u;
    intfProgFetch = (vtotal - fl) * htotal + 1u;
  }

  const unsigned ctl = unsigned(p.ctl);
  // Wait for any in-flight CTL flush to finish, then align right after a VSYNC frame edge
  // so both DSI double-buffer and INTF CTL flush are armed well before the next VSYNC.
  if (waitFlush(io, ctl, UINT32_MAX, 40000) < 0) {
    r.why = "pending CTL flush did not clear";
    return r;
  }
  Frames edge{};
  if (!waitFrameEdge(io, 40000, &edge)) {
    r.why = "INTF1 frame counter did not advance";
    return r;
  }
  io.clearModeUnderruns();

  bool wrote = true;
  const uintptr_t irq = io.irqOff();
  for (unsigned l = 0; l < 2; ++l) {
    wrote &= io.wr(dsiReg(l, kDsiShadow[1]), 1u);   // DSI_TIMING_DB_MODE = 1
    wrote &= io.wr(dsiReg(l, kDsiActiveH), dsiActiveH);
    wrote &= io.wr(dsiReg(l, kDsiActiveV), dsiActiveV);
    wrote &= io.wr(dsiReg(l, kDsiTotal), dsiTotal);
    wrote &= io.wr(dsiReg(l, kDsiActiveHsync), dsiHsync);
    wrote &= io.wr(dsiReg(l, kDsiVsyncVpos), dsiVsync);
    wrote &= io.wr(dsiReg(l, kDsiShadow[0]), 1u);   // DSI_TIMING_FLUSH = 1
  }
  for (unsigned i = 1; i <= 2; ++i) {
    wrote &= io.wr(intfReg(i, kIntfHsyncCtl), intfHsync);
    wrote &= io.wr(intfReg(i, kIntfVsyncPeriod), intfPeriod);
    wrote &= io.wr(intfReg(i, kIntfVsyncWidth), intfVwidth);
    wrote &= io.wr(intfReg(i, kIntfDispVStart), intfVstart);
    wrote &= io.wr(intfReg(i, kIntfDispVEnd), intfVend);
    wrote &= io.wr(intfReg(i, kIntfDispHctl), intfHctl);
    wrote &= io.wr(intfReg(i, kIntfDataHctl), intfDataHctl);
    if (b.progFetchEn && intfProgFetch)
      wrote &= io.wr(intfReg(i, kIntfProgFetch), intfProgFetch);
  }
  wrote &= io.wr(ctlReg(ctl, kCtlIntfFlush), kIntfFlushDsi);
  wrote &= io.wr(ctlReg(ctl, kCtlFlush), kFlushIntf);
  io.irqRestore(irq);

  if (!wrote) {
    for (unsigned l = 0; l < 2; ++l) (void)io.wr(dsiReg(l, kDsiShadow[1]), 0u);
    r.why = "store guard refused a timing register";
    return r;
  }

  r.latchUs = waitFlush(io, ctl, kFlushIntf, 60000);
  // Wait one extra frame edge after CTL_FLUSH clears before clearing DB_MODE.
  Frames after{};
  (void)waitFrameEdge(io, 40000, &after);
  for (unsigned l = 0; l < 2; ++l)
    (void)io.wr(dsiReg(l, kDsiShadow[1]), 0u);   // DSI_TIMING_DB_MODE = 0

  if (r.latchUs < 0) {
    r.why = "CTL_INTF_FLUSH did not latch within 60 ms";
    return r;
  }
  r.ok = true;
  r.why = "latched";
  return r;
}

template <class Io>
void verifyRefresh(Io &io, SwitchResult &r)
{
  if (!r.ok) return;
  const Rate rate = measureRate(io, 120);
  r.milliHz = rate.milliHz;
  r.lockstep = rate.lockstep;
  r.underruns = io.modeUnderruns();
  if (!rate.milliHz || !rate.lockstep) {
    r.ok = false;
    r.why = !rate.milliHz ? "frame counter stopped after switch" : "INTF1/INTF2 lost lockstep";
    return;
  }
  r.why = "ok";
}

}  // namespace zhiyurefresh
}  // namespace sm8750dpu
