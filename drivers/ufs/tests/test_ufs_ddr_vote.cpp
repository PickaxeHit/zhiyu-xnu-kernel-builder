// SPDX-License-Identifier: BSD-2-Clause-Patent
#include "../UfsDdrVote.h"
#include <cassert>
#include <cstdio>

int main()
{
  UfsDdrVote v{};
  const uint64_t linger = 150000;

  // 1. First I/O raises vote immediately; overlapping second I/O does not re-notify.
  auto a = v.beginLocked();
  assert(a.notify && a.kbps == kUfsDdrDefaultKbps && v.currentKbps == kUfsDdrDefaultKbps);
  a = v.beginLocked();
  assert(!a.notify && !a.armTimer);

  // 2. First completion leaves inflight=1 -> no timer armed.
  a = v.endLocked(1000, linger);
  assert(!a.notify && !a.armTimer);

  // 3. Second completion arms 150 ms linger timer.
  a = v.endLocked(5000, linger);
  assert(!a.notify && a.armTimer && a.delayTicks == linger);

  // 4. New I/O arrives before timer fires; timer wakes and sees inflight=1 -> keeps boost!
  a = v.beginLocked();
  assert(!a.notify && v.active);
  a = v.timerLocked(160000, linger);
  assert(!a.notify && !a.armTimer && v.active);

  // 5. Complete again; timer fires early -> re-arms for remaining window.
  a = v.endLocked(200000, linger);
  assert(a.armTimer && a.delayTicks == linger);
  a = v.timerLocked(250000, linger);
  assert(!a.notify && a.armTimer && a.delayTicks == 100000);

  // 6. Timer fires after full linger -> drops vote back to 0.
  a = v.timerLocked(350000, linger);
  assert(a.notify && a.kbps == 0 && !v.active && v.currentKbps == 0);

  // 7. Quiesce drops active vote and suppresses new boosts until resume.
  a = v.beginLocked();
  assert(a.notify && a.kbps == kUfsDdrDefaultKbps);
  a = v.quiesceLocked();
  assert(a.cancelTimer && a.notify && a.kbps == 0 && !v.active);
  a = v.beginLocked();
  assert(!a.notify && !v.active);
  a = v.resumeLocked();
  assert(a.notify && a.kbps == kUfsDdrDefaultKbps && v.active);

  // 8. Disabled (voteKbps == 0) never notifies.
  UfsDdrVote off{};
  off.voteKbps = 0;
  assert(!off.beginLocked().notify);
  assert(!off.endLocked(10, linger).armTimer);

  std::printf("ALL UFS DDR VOTE TESTS PASSED (boosts=%llu, releases=%llu)\n",
              static_cast<unsigned long long>(v.boosts), static_cast<unsigned long long>(v.releases));
  return 0;
}
