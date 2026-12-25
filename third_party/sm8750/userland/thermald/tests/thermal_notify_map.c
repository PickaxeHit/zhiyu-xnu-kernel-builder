// SPDX-License-Identifier: BSD-2-Clause-Patent
#include "ThermalNotifyMap.h"

#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

#define CHECK(cond)                                                                                    \
    do {                                                                                               \
        if (!(cond)) {                                                                                 \
            fprintf(stderr, "FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond);                            \
            abort();                                                                                   \
        }                                                                                              \
    } while (0)

int main(void)
{
    // An unknown state (no service, or none reported yet) is not Nominal and is never posted.
    CHECK(zhiyu_thermal_pressure_from_state(-1) == ZHIYU_THERMAL_PRESSURE_UNKNOWN);
    CHECK(!zhiyu_thermal_pressure_should_post(ZHIYU_OSX_THERMAL_PRESSURE_TRAPPING, zhiyu_thermal_pressure_from_state(-1)));
    CHECK(!zhiyu_thermal_pressure_should_post(ZHIYU_THERMAL_PRESSURE_UNKNOWN, ZHIYU_THERMAL_PRESSURE_UNKNOWN));
    // A service back after being unknown posts its level, Nominal included.
    CHECK(zhiyu_thermal_pressure_should_post(ZHIYU_THERMAL_PRESSURE_UNKNOWN, ZHIYU_OSX_THERMAL_PRESSURE_NOMINAL));
    CHECK(!zhiyu_thermal_pressure_should_post(ZHIYU_OSX_THERMAL_PRESSURE_MODERATE, ZHIYU_OSX_THERMAL_PRESSURE_MODERATE));
    CHECK(zhiyu_thermal_pressure_from_state(0) == 0ULL);
    CHECK(zhiyu_thermal_pressure_from_state(1) == 1ULL);
    // Serious needs Trapping: Foundation reports Heavy as Fair.
    CHECK(zhiyu_thermal_pressure_from_state(2) == ZHIYU_OSX_THERMAL_PRESSURE_TRAPPING);
    CHECK(zhiyu_thermal_pressure_from_state(3) == 4ULL);
    CHECK(zhiyu_thermal_pressure_from_state(99) == 4ULL);

    uint64_t prev = 0;
    for (int64_t s = 0; s <= 4; ++s) {
        const uint64_t cur = zhiyu_thermal_pressure_from_state(s);
        CHECK(cur >= prev);
        prev = cur;
    }
    return 0;
}
