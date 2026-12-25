// SPDX-License-Identifier: BSD-2-Clause-Patent
#include "../Sm8750DdrArbiter.h"
#include <cassert>
#include <cstdio>
#include <vector>

namespace {
const uint32_t kTable[12] = {
    0, 781250, 2136718, 5285156, 6074218, 6671875,
    8171875, 10687500, 12449218, 14398437, 16500000, 18597656,
};

struct FakeRpmh {
  std::vector<uint32_t> log;
  int failNext = 0;
  static int send(void *ctx, uint32_t kbps)
  {
    auto *f = static_cast<FakeRpmh *>(ctx);
    if (f->failNext) {
      f->failNext = 0;
      return -5;
    }
    f->log.push_back(kbps);
    return 0;
  }
};
}  // namespace

int main()
{
  Sm8750DdrArbiter a;
  FakeRpmh r;

  // 1. Display Lv3 baseline; GPU drops its boot vote -> settles to Lv3.
  a.init(kTable, 12, kTable[11], kTable[3]);
  assert(a.effectiveKbps() == kTable[3]);
  assert(a.applyIfNeeded(FakeRpmh::send, &r) == 0);
  assert(r.log.size() == 1 && r.log.back() == kTable[3]);

  // 2. Duplicate vote sends 0 transactions.
  assert(!a.setClient(Sm8750DdrClientDisplay, kTable[3]));
  assert(a.applyIfNeeded(FakeRpmh::send, &r) == 0);
  assert(r.log.size() == 1);

  // 3. UFS raises Lv11 -> GPU slumber down (client GPU = 0) does NOT drop Lv11 -> UFS release drops to Lv3.
  assert(a.setClient(Sm8750DdrClientUfs, kTable[11]));
  assert(a.applyIfNeeded(FakeRpmh::send, &r) == 0);
  assert(r.log.size() == 2 && r.log.back() == kTable[11]);

  assert(!a.setClient(Sm8750DdrClientGpu, 0));
  assert(a.applyIfNeeded(FakeRpmh::send, &r) == 0);
  assert(r.log.size() == 2);

  assert(a.setClient(Sm8750DdrClientUfs, 0));
  assert(a.applyIfNeeded(FakeRpmh::send, &r) == 0);
  assert(r.log.size() == 3 && r.log.back() == kTable[3]);

  // 4. CPU + UFS overlap -> releasing UFS keeps CPU Lv9 -> releasing CPU drops to Lv3.
  assert(a.setClient(Sm8750DdrClientCpu, 13000000));  // quantizes to Lv9 = 14398437
  assert(a.applyIfNeeded(FakeRpmh::send, &r) == 0);
  assert(r.log.back() == kTable[9]);
  assert(a.setClient(Sm8750DdrClientUfs, kTable[11]));
  assert(a.applyIfNeeded(FakeRpmh::send, &r) == 0);
  assert(r.log.back() == kTable[11]);
  assert(a.setClient(Sm8750DdrClientUfs, 0));
  assert(a.applyIfNeeded(FakeRpmh::send, &r) == 0);
  assert(r.log.back() == kTable[9]);

  // 5. GPU underrun raise Lv6 + release never clobbers CPU Lv9 or UFS Lv11.
  assert(!a.setClient(Sm8750DdrClientGpu, kTable[6]));
  assert(a.applyIfNeeded(FakeRpmh::send, &r) == 0);
  assert(a.appliedKbps == kTable[9]);
  assert(!a.setClient(Sm8750DdrClientGpu, 0));
  assert(a.setClient(Sm8750DdrClientUfs, kTable[11]));
  assert(a.applyIfNeeded(FakeRpmh::send, &r) == 0);
  assert(a.appliedKbps == kTable[11]);
  assert(!a.setClient(Sm8750DdrClientCpu, 0));
  assert(a.applyIfNeeded(FakeRpmh::send, &r) == 0);
  assert(a.appliedKbps == kTable[11]);
  assert(a.setClient(Sm8750DdrClientUfs, 0));
  assert(a.applyIfNeeded(FakeRpmh::send, &r) == 0);
  assert(a.appliedKbps == kTable[3]);

  // 6. Suspend suppresses dynamic sends; resume restores active max.
  const size_t beforeSusp = r.log.size();
  a.setSuspended(true);
  a.recordHardwareKbps(0);
  assert(a.setClient(Sm8750DdrClientCpu, kTable[10]));
  assert(a.applyIfNeeded(FakeRpmh::send, &r) == 0);
  assert(r.log.size() == beforeSusp);
  a.setSuspended(false);
  assert(a.applyIfNeeded(FakeRpmh::send, &r) == 0);
  assert(r.log.size() == beforeSusp + 1 && r.log.back() == kTable[10]);

  // 7. RPMh send failure does not overwrite appliedKbps; retry succeeds.
  assert(a.setClient(Sm8750DdrClientCpu, 0));
  r.failNext = 1;
  assert(a.applyIfNeeded(FakeRpmh::send, &r) == -5);
  assert(a.appliedKbps == kTable[10] && a.rpmhFails == 1);
  assert(a.applyIfNeeded(FakeRpmh::send, &r) == 0);
  assert(a.appliedKbps == kTable[3]);

  // 8. Above-max clamps to top table level; snapshot reflects current state.
  assert(a.quantize(99999999) == kTable[11]);
  Sm8750DdrSnapshot s{};
  a.snapshot(&s);
  assert(s.curKbps == kTable[3] && s.curLevel == 3 && s.rpmhFails == 1 && s.clientKbps[Sm8750DdrClientDisplay] == kTable[3]);

  std::printf("ALL DDR ARBITER TESTS PASSED (tx=%llu, updates=%llu)\n",
              static_cast<unsigned long long>(s.rpmhTx), static_cast<unsigned long long>(s.updates));
  return 0;
}
