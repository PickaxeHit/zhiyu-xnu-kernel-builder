// SPDX-License-Identifier: BSD-2-Clause-Patent
// Pure host-testable SM8750 CPU BWMON v4 (qcom,sdm845-bwmon) polling driver + CPU DDR demand policy.
// Register map and encoding verified from Linux sm8750.dtsi (pmu@240b3400, pmu@240b7400) and
// drivers/soc/qcom/icc-bwmon.c (sdm845_cpu_bwmon_data).
#pragma once

#include <stdint.h>

namespace sm8750bwmon {

static constexpr uint64_t kCluster0Phys = 0x240b3400ULL;
static constexpr uint64_t kCluster1Phys = 0x240b7400ULL;
static constexpr uint32_t kSpanBytes = 0x600U;

// BWMON v4 unified register offsets (icc-bwmon.c sdm845_cpu_bwmon_reg_fields).
static constexpr uint32_t kGlobalIrqClear = 0x008U;
static constexpr uint32_t kGlobalIrqEnable = 0x00cU;
static constexpr uint32_t kIrqStatus = 0x100U;
static constexpr uint32_t kIrqClear = 0x108U;
static constexpr uint32_t kIrqEnable = 0x10cU;
static constexpr uint32_t kEnable = 0x2a0U;
static constexpr uint32_t kClear = 0x2a4U;
static constexpr uint32_t kSampleWindow = 0x2a8U;
static constexpr uint32_t kThresholdHigh = 0x2acU;
static constexpr uint32_t kThresholdMed = 0x2b0U;
static constexpr uint32_t kThresholdLow = 0x2b4U;
static constexpr uint32_t kZoneActions = 0x2b8U;
static constexpr uint32_t kThresholdCount = 0x2bcU;
static constexpr uint32_t kZoneMax0 = 0x2e0U;

// ZONE0: CLEAR(0)=0x01; ZONE1: INC(1)|CLEAR(0)=0x09; ZONE2: INC(2)|CLEAR(1)|CLEAR(0)=0x25; ZONE3: INC(3)|CLEAR(2..0)=0x95.
static constexpr uint32_t kZoneActionsDefault = 0x95250901U;
// zone0=0xff, zone1=16, zone2=0xff, zone3=1.
static constexpr uint32_t kThresholdCountDefault = 0x01ff10ffU;
static constexpr uint32_t kHwTimerHz = 19200000U;
static constexpr uint32_t kCountUnitKb = 64U;
// 4 ms matches Linux sdm845_cpu_bwmon_data.sample_ms and prevents 12-bit ZONE_MAX saturation below 65 GB/s.
static constexpr uint32_t kDefaultSampleMs = 4U;
static constexpr uint32_t kIrqEnableMask = 0xf0U;
static constexpr uint32_t kClearAll = 0x3U;
static constexpr uint32_t kEnableBit = 0x1U;

static constexpr uint32_t kDdrLv8Kbps = 12449218U;
static constexpr uint32_t kDdrLv10Kbps = 16500000U;
static constexpr uint32_t kDdrLv11Kbps = 18597656U;

struct Io {
  void *ctx;
  uint32_t (*read32)(void *ctx, uint32_t offset);
  void (*write32)(void *ctx, uint32_t offset, uint32_t value);
};

struct Monitor {
  uint32_t sampleMs = kDefaultSampleMs;
  bool ready = false;
  uint32_t lastPeakCount = 0;
  uint32_t lastKbps = 0;

  bool init(const Io &io, uint32_t winMs = kDefaultSampleMs)
  {
    ready = false;
    lastPeakCount = 0;
    lastKbps = 0;
    if (!io.read32 || !io.write32 || !winMs) return false;
    sampleMs = winMs;
    const uint32_t window = uint32_t(uint64_t(sampleMs) * kHwTimerHz / 1000ULL);
    if (!window || window > 0xffffffU) return false;

    // Disable IRQs and monitor first (pure-polling mode: zero IRQ storms).
    io.write32(io.ctx, kGlobalIrqEnable, 0U);
    io.write32(io.ctx, kIrqEnable, 0U);
    io.write32(io.ctx, kEnable, 0U);
    io.write32(io.ctx, kClear, kClearAll);
    io.write32(io.ctx, kSampleWindow, window);
    const uint32_t rb = io.read32(io.ctx, kSampleWindow) & 0xffffffU;
    if (rb != window) return false;

    // With thresholds at 0, any non-zero count enters Zone 3 and records the peak 4 ms window in ZONE3_MAX.
    io.write32(io.ctx, kThresholdHigh, 0U);
    io.write32(io.ctx, kThresholdMed, 0U);
    io.write32(io.ctx, kThresholdLow, 0U);
    io.write32(io.ctx, kThresholdCount, kThresholdCountDefault);
    io.write32(io.ctx, kZoneActions, kZoneActionsDefault);
    io.write32(io.ctx, kIrqClear, kIrqEnableMask);
    io.write32(io.ctx, kGlobalIrqClear, 1U);
    io.write32(io.ctx, kEnable, kEnableBit);
    ready = true;
    return true;
  }

  uint32_t pollKbps(const Io &io)
  {
    if (!ready || !io.read32 || !io.write32) return 0;
    const uint32_t status = io.read32(io.ctx, kIrqStatus) & kIrqEnableMask;
    uint32_t peak = 0;
    for (unsigned z = 0; z < 4; ++z) {
      const uint32_t v = io.read32(io.ctx, kZoneMax0 + 4U * z) & 0xfffU;
      if (v > peak) peak = v;
    }
    io.write32(io.ctx, kClear, kClearAll);
    io.write32(io.ctx, kIrqClear, kIrqEnableMask);
    io.write32(io.ctx, kGlobalIrqClear, 1U);

    lastPeakCount = peak;
    if (!peak && !status) {
      lastKbps = 0;
      return 0;
    }
    const uint64_t kbps = uint64_t(peak + 1U) * kCountUnitKb * 1000ULL / sampleMs;
    lastKbps = kbps > 0xffffffffULL ? 0xffffffffU : uint32_t(kbps);
    return lastKbps;
  }
};

struct CpuDdrPolicy {
  static constexpr unsigned kDefaultHoldPolls = 5U;  // 5 x 20 ms = 100 ms down hysteresis
  uint32_t heldKbps = 0;
  unsigned lowPolls = 0;
  unsigned holdPolls = kDefaultHoldPolls;

  uint32_t update(uint32_t bw0Kbps, uint32_t bw1Kbps, uint32_t cpu0CurKhz, uint32_t cpu1CurKhz)
  {
    const uint64_t bwSum = uint64_t(bw0Kbps) + uint64_t(bw1Kbps);
    const uint32_t bwTotal = bwSum > 0xffffffffULL ? 0xffffffffU : uint32_t(bwSum);

    uint32_t raw = bwTotal >= 5000000U ? bwTotal : 0U;
    if (cpu0CurKhz >= 3321600U || cpu1CurKhz >= 3801600U) {
      const uint32_t oppFloor = bwTotal >= 8000000U ? kDdrLv11Kbps : kDdrLv10Kbps;
      if (raw < oppFloor) raw = oppFloor;
    } else if (cpu0CurKhz >= 2726400U || cpu1CurKhz >= 3072000U) {
      if (raw < kDdrLv8Kbps) raw = kDdrLv8Kbps;
    }
    if (raw > kDdrLv11Kbps) raw = kDdrLv11Kbps;

    if (raw >= heldKbps) {
      heldKbps = raw;
      lowPolls = 0;
    } else if (++lowPolls >= holdPolls) {
      heldKbps = raw;
      lowPolls = 0;
    }
    return heldKbps;
  }
};

}  // namespace sm8750bwmon
