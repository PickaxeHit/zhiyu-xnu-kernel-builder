// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define ZHIYU_THERMAL_SERVICE_CLASS "Sm8750Thermal"
#define ZHIYU_THERMAL_STATE_PROP "thermal-state"
#define ZHIYU_THERMAL_NOTIFY_NAME "com.apple.system.thermalpressurelevel"
#define ZHIYU_POLICY_LPM_SYSCTL "machdep.sm8750_policy_lpm"

// OSThermalPressureLevel (<libkern/OSThermalNotification.h>). Foundation's _NSProcessInfoNotifyThermalState maps
// 1 Moderate and 2 Heavy to Fair, 3 Trapping to Serious, 4 Sleeping to Critical; powerd counts 2 and up as a bad
// system load. Neither starts ThermalTrap, which follows Thermal_Level_Warning.
enum {
    ZHIYU_OSX_THERMAL_PRESSURE_NOMINAL = 0,
    ZHIYU_OSX_THERMAL_PRESSURE_MODERATE = 1,
    ZHIYU_OSX_THERMAL_PRESSURE_HEAVY = 2,
    ZHIYU_OSX_THERMAL_PRESSURE_TRAPPING = 3,
    // libkern/OSThermalNotification.h: kOSThermalPressureLevelSleeping (4).
    ZHIYU_OSX_THERMAL_PRESSURE_SLEEPING = 4,
};

// Sm8750Thermal's thermal-state; a missing or negative state is unknown, which no pressure level expresses.
#define ZHIYU_THERMAL_PRESSURE_UNKNOWN UINT64_MAX

static inline uint64_t zhiyu_thermal_pressure_from_state(int64_t state)
{
    if (state < 0)
        return ZHIYU_THERMAL_PRESSURE_UNKNOWN;
    if (state == 0)
        return ZHIYU_OSX_THERMAL_PRESSURE_NOMINAL;
    if (state == 1)
        return ZHIYU_OSX_THERMAL_PRESSURE_MODERATE;
    if (state == 2)
        return ZHIYU_OSX_THERMAL_PRESSURE_TRAPPING;
    return ZHIYU_OSX_THERMAL_PRESSURE_SLEEPING;
}

// An unknown state is not posted: the last level stays until the service reports again.
static inline int zhiyu_thermal_pressure_should_post(uint64_t last, uint64_t next)
{
    return next != ZHIYU_THERMAL_PRESSURE_UNKNOWN && next != last;
}

#ifdef __cplusplus
}
#endif
