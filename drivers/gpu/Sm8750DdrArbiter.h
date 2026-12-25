// SPDX-License-Identifier: BSD-2-Clause-Patent
// Pure host-testable multi-client arbiter for SM8750 apps DRV-2 host DDR bandwidth voting.
// Ensures Display floor, GPU underrun raises, UFS active I/O bursts, and CPU BWMON/demand bursts
// never clobber one another; idle always falls back to the Display floor (e.g. Lv3 = 5,285 MB/s).
#pragma once

#include <stdint.h>

enum Sm8750DdrClient : unsigned {
  Sm8750DdrClientDisplay = 0,
  Sm8750DdrClientGpu = 1,
  Sm8750DdrClientUfs = 2,
  Sm8750DdrClientCpu = 3,
  Sm8750DdrClientCount = 4,
};

struct Sm8750DdrSnapshot {
  uint32_t curKbps;
  uint32_t clientKbps[Sm8750DdrClientCount];
  uint8_t curLevel;
  uint8_t suspended;
  uint64_t updates;
  uint64_t rpmhTx;
  uint64_t rpmhFails;
};

struct Sm8750DdrArbiter {
  static constexpr unsigned kMaxLevels = 32;

  uint32_t table[kMaxLevels]{};
  uint8_t levelCount = 0;
  uint32_t clientKbps[Sm8750DdrClientCount]{};
  uint32_t appliedKbps = 0;
  uint8_t appliedLevel = 0;
  uint8_t suspended = 0;
  uint64_t updates = 0;
  uint64_t rpmhTx = 0;
  uint64_t rpmhFails = 0;

  void init(const uint32_t *tableKbps, uint8_t levels, uint32_t initialAppliedKbps, uint32_t displayFloorKbps)
  {
    levelCount = levels <= kMaxLevels ? levels : uint8_t(kMaxLevels);
    for (unsigned i = 0; i < kMaxLevels; ++i)
      table[i] = (tableKbps && i < levelCount) ? tableKbps[i] : 0u;
    for (unsigned c = 0; c < Sm8750DdrClientCount; ++c)
      __atomic_store_n(&clientKbps[c], 0u, __ATOMIC_RELAXED);
    __atomic_store_n(&clientKbps[Sm8750DdrClientDisplay], displayFloorKbps, __ATOMIC_RELEASE);
    __atomic_store_n(&appliedKbps, initialAppliedKbps, __ATOMIC_RELEASE);
    __atomic_store_n(&appliedLevel, levelOf(initialAppliedKbps), __ATOMIC_RELEASE);
    __atomic_store_n(&suspended, 0u, __ATOMIC_RELEASE);
    __atomic_store_n(&updates, 0ull, __ATOMIC_RELAXED);
    __atomic_store_n(&rpmhTx, 0ull, __ATOMIC_RELAXED);
    __atomic_store_n(&rpmhFails, 0ull, __ATOMIC_RELAXED);
  }

  uint8_t levelOf(uint32_t kbps) const
  {
    if (!levelCount) return 0;
    for (uint8_t i = 0; i < levelCount; ++i)
      if (table[i] == kbps) return i;
    return uint8_t(levelCount - 1);
  }

  uint32_t quantize(uint32_t wantKbps, uint8_t *outLevel = nullptr) const
  {
    if (!wantKbps || !levelCount) {
      if (outLevel) *outLevel = 0;
      return 0;
    }
    for (uint8_t i = 0; i < levelCount; ++i) {
      if (table[i] >= wantKbps) {
        if (outLevel) *outLevel = i;
        return table[i];
      }
    }
    if (outLevel) *outLevel = uint8_t(levelCount - 1);
    return table[levelCount - 1];
  }

  uint32_t effectiveKbps(uint8_t *outLevel = nullptr) const
  {
    uint32_t peak = 0;
    for (unsigned c = 0; c < Sm8750DdrClientCount; ++c) {
      const uint32_t v = __atomic_load_n(&clientKbps[c], __ATOMIC_ACQUIRE);
      if (v > peak) peak = v;
    }
    return quantize(peak, outLevel);
  }

  // Lock-free: safe from any thread context. Returns true iff the quantized target differs from applied.
  bool setClient(unsigned client, uint32_t kbps)
  {
    if (client >= Sm8750DdrClientCount) return false;
    const uint32_t prev = __atomic_exchange_n(&clientKbps[client], kbps, __ATOMIC_ACQ_REL);
    if (prev != kbps) __atomic_fetch_add(&updates, 1ull, __ATOMIC_RELAXED);
    const uint32_t want = effectiveKbps(nullptr);
    return want != __atomic_load_n(&appliedKbps, __ATOMIC_ACQUIRE);
  }

  void setSuspended(bool on)
  {
    __atomic_store_n(&suspended, on ? 1u : 0u, __ATOMIC_RELEASE);
  }

  // Called under host vote mutex after system suspend/resume directly updated hardware DDR.
  void recordHardwareKbps(uint32_t hwKbps)
  {
    __atomic_store_n(&appliedKbps, hwKbps, __ATOMIC_RELEASE);
    __atomic_store_n(&appliedLevel, levelOf(hwKbps), __ATOMIC_RELEASE);
  }

  // Called under host vote mutex. Loops briefly so concurrent lock-free client updates are not lost.
  int applyIfNeeded(int (*sendFn)(void *ctx, uint32_t kbps), void *ctx)
  {
    if (!sendFn) return 0;
    for (unsigned iter = 0; iter < 4; ++iter) {
      if (__atomic_load_n(&suspended, __ATOMIC_ACQUIRE)) return 0;
      uint8_t wantLevel = 0;
      const uint32_t want = effectiveKbps(&wantLevel);
      const uint32_t cur = __atomic_load_n(&appliedKbps, __ATOMIC_ACQUIRE);
      if (want == cur) return 0;
      const int rc = sendFn(ctx, want);
      if (rc != 0) {
        __atomic_fetch_add(&rpmhFails, 1ull, __ATOMIC_RELAXED);
        return rc;
      }
      __atomic_store_n(&appliedKbps, want, __ATOMIC_RELEASE);
      __atomic_store_n(&appliedLevel, wantLevel, __ATOMIC_RELEASE);
      __atomic_fetch_add(&rpmhTx, 1ull, __ATOMIC_RELAXED);
    }
    return 0;
  }

  void snapshot(Sm8750DdrSnapshot *out) const
  {
    if (!out) return;
    out->curKbps = __atomic_load_n(&appliedKbps, __ATOMIC_ACQUIRE);
    out->curLevel = __atomic_load_n(&appliedLevel, __ATOMIC_ACQUIRE);
    out->suspended = __atomic_load_n(&suspended, __ATOMIC_ACQUIRE);
    for (unsigned c = 0; c < Sm8750DdrClientCount; ++c)
      out->clientKbps[c] = __atomic_load_n(&clientKbps[c], __ATOMIC_ACQUIRE);
    out->updates = __atomic_load_n(&updates, __ATOMIC_RELAXED);
    out->rpmhTx = __atomic_load_n(&rpmhTx, __ATOMIC_RELAXED);
    out->rpmhFails = __atomic_load_n(&rpmhFails, __ATOMIC_RELAXED);
  }
};
