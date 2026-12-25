// SPDX-License-Identifier: BSD-2-Clause-Patent
#include "../Sm8750CpuBwmon.h"
#include <cassert>
#include <cstdio>

namespace {
struct FakeBwmon {
  uint32_t regs[0x600 / 4]{};
  bool readbackFail = false;

  static uint32_t rd(void *ctx, uint32_t off)
  {
    auto *f = static_cast<FakeBwmon *>(ctx);
    if (f->readbackFail && off == sm8750bwmon::kSampleWindow) return 0xdeadbeefU;
    return f->regs[off / 4];
  }
  static void wr(void *ctx, uint32_t off, uint32_t val)
  {
    auto *f = static_cast<FakeBwmon *>(ctx);
    f->regs[off / 4] = val;
    if (off == sm8750bwmon::kClear && val == sm8750bwmon::kClearAll) {
      for (unsigned z = 0; z < 4; ++z) f->regs[(sm8750bwmon::kZoneMax0 + 4 * z) / 4] = 0;
    }
    if (off == sm8750bwmon::kIrqClear) f->regs[sm8750bwmon::kIrqStatus / 4] &= ~val;
  }
};
}  // namespace

int main()
{
  using namespace sm8750bwmon;
  FakeBwmon f{};
  Io io{&f, FakeBwmon::rd, FakeBwmon::wr};

  // 1. Verify init disables IRQs and checks sample window readback.
  f.readbackFail = true;
  Monitor bad;
  assert(!bad.init(io));
  f.readbackFail = false;

  Monitor m;
  assert(m.init(io));
  assert(f.regs[kGlobalIrqEnable / 4] == 0);
  assert(f.regs[kIrqEnable / 4] == 0);
  assert(f.regs[kEnable / 4] == 1);
  assert(f.regs[kSampleWindow / 4] == 76800U);
  assert(f.regs[kZoneActions / 4] == 0x95250901U);
  assert(f.regs[kThresholdCount / 4] == 0x01ff10ffU);

  // 2. Idle returns 0.
  assert(m.pollKbps(io) == 0);

  // 3. Moderate bandwidth measurement: count=500 -> (501)*64*1000/4 = 8,016,000 kB/s.
  f.regs[(kZoneMax0 + 12) / 4] = 500;
  f.regs[kIrqStatus / 4] = 0x80;
  assert(m.pollKbps(io) == 8016000U);
  assert(f.regs[(kZoneMax0 + 12) / 4] == 0 && f.regs[kIrqStatus / 4] == 0);

  // 4. Peak > Lv11 doesn't saturate 12-bit ZONE_MAX (count=1200 -> 19,216,000 kB/s).
  f.regs[(kZoneMax0 + 12) / 4] = 1200;
  assert(m.pollKbps(io) == 19216000U);

  // 5. Policy: idle stays 0, OPP burst jumps immediately, holds 5 polls (100 ms), drops to 0.
  CpuDdrPolicy p;
  assert(p.update(0, 0, 748800, 1017600) == 0);
  assert(p.update(1000000, 0, 3532800, 1017600) == kDdrLv10Kbps);
  assert(p.update(9000000, 0, 3532800, 1017600) == kDdrLv11Kbps);
  for (int i = 0; i < 4; ++i) assert(p.update(0, 0, 748800, 1017600) == kDdrLv11Kbps);
  assert(p.update(0, 0, 748800, 1017600) == 0);

  // 6. BWMON-only load at low CPU frequency still boosts DDR dynamically.
  assert(p.update(6000000, 7000000, 1400000, 1400000) == 13000000U);
  assert(p.update(10000000, 10000000, 1400000, 1400000) == kDdrLv11Kbps);

  // 7. Mid-cluster OPP boost hits Lv8.
  CpuDdrPolicy p2;
  assert(p2.update(0, 0, 2745600, 1017600) == kDdrLv8Kbps);

  std::printf("ALL CPU BWMON TESTS PASSED\n");
  return 0;
}
