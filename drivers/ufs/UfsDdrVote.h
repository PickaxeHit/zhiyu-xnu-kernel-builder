// SPDX-License-Identifier: BSD-2-Clause-Patent
// Pure host-testable dynamic DDR vote tracker for NativeUfs.
// Mirrors UfsCpuQos.h semantics with a 150 ms idle linger; never invokes the voter callback under spinlock.
#pragma once

#include <stdint.h>

static constexpr uint32_t kUfsDdrLingerUs = 150000U;
static constexpr uint32_t kUfsDdrDefaultKbps = 18597656U;  // SM8750 DDR level 11

struct UfsDdrAction {
  bool notify = false;
  uint32_t kbps = 0;
  bool armTimer = false;
  uint64_t delayTicks = 0;
  bool cancelTimer = false;
};

struct UfsDdrVote {
  uint32_t voteKbps = kUfsDdrDefaultKbps;
  uint32_t lingerUs = kUfsDdrLingerUs;
  uint32_t inflight = 0;
  uint64_t lastIdle = 0;
  uint32_t currentKbps = 0;
  bool active = false;
  bool armed = false;
  bool quiesced = false;
  uint64_t boosts = 0;
  uint64_t releases = 0;

  UfsDdrAction beginLocked()
  {
    UfsDdrAction a{};
    __atomic_add_fetch(&inflight, 1U, __ATOMIC_SEQ_CST);
    if (!quiesced && voteKbps && !active) {
      active = true;
      currentKbps = voteKbps;
      ++boosts;
      a.notify = true;
      a.kbps = voteKbps;
    }
    return a;
  }

  UfsDdrAction endLocked(uint64_t now, uint64_t lingerTicks)
  {
    UfsDdrAction a{};
    if (__atomic_sub_fetch(&inflight, 1U, __ATOMIC_SEQ_CST)) return a;
    lastIdle = now;
    if (active && !armed) {
      armed = true;
      a.armTimer = true;
      a.delayTicks = lingerTicks;
    }
    return a;
  }

  UfsDdrAction timerLocked(uint64_t now, uint64_t lingerTicks)
  {
    UfsDdrAction a{};
    armed = false;
    if (!active || inflight) return a;
    if (now >= lastIdle && now - lastIdle >= lingerTicks) {
      active = false;
      currentKbps = 0;
      ++releases;
      a.notify = true;
      a.kbps = 0;
    } else {
      armed = true;
      a.armTimer = true;
      a.delayTicks = (lastIdle > now) ? lingerTicks : (lastIdle + lingerTicks - now);
    }
    return a;
  }

  UfsDdrAction quiesceLocked()
  {
    UfsDdrAction a{};
    quiesced = true;
    armed = false;
    a.cancelTimer = true;
    if (active) {
      active = false;
      currentKbps = 0;
      ++releases;
      a.notify = true;
      a.kbps = 0;
    }
    return a;
  }

  UfsDdrAction resumeLocked()
  {
    UfsDdrAction a{};
    quiesced = false;
    if (inflight && voteKbps && !active) {
      active = true;
      currentKbps = voteKbps;
      ++boosts;
      a.notify = true;
      a.kbps = voteKbps;
    }
    return a;
  }
};
