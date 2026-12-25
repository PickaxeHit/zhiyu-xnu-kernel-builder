// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include <IOKit/IOLib.h>
#include <stdint.h>

extern "C" volatile uint32_t sm8750_apps_smmu_owner;

inline bool sm8750AppsSmmuAcquire(uint32_t tag, uint32_t stepUs = 5, uint32_t maxSteps = 500000)
{
    if (!tag) return false;
    for (uint32_t i = 0; i < maxSteps; ++i) {
        uint32_t expected = 0;
        if (__atomic_compare_exchange_n(&sm8750_apps_smmu_owner, &expected, tag, false,
                                          __ATOMIC_ACQUIRE, __ATOMIC_RELAXED)) {
            return true;
        }
        IODelay(stepUs);
    }
    return false;
}

inline void sm8750AppsSmmuRelease()
{
    __atomic_store_n(&sm8750_apps_smmu_owner, 0u, __ATOMIC_RELEASE);
}

struct Sm8750AppsSmmuGuard {
    bool held = false;
    explicit Sm8750AppsSmmuGuard(uint32_t tag, uint32_t stepUs = 5, uint32_t maxSteps = 500000)
        : held(sm8750AppsSmmuAcquire(tag, stepUs, maxSteps)) {}
    ~Sm8750AppsSmmuGuard() { release(); }
    void release() {
        if (held) {
            sm8750AppsSmmuRelease();
            held = false;
        }
    }
    Sm8750AppsSmmuGuard(const Sm8750AppsSmmuGuard &) = delete;
    Sm8750AppsSmmuGuard &operator=(const Sm8750AppsSmmuGuard &) = delete;
};
