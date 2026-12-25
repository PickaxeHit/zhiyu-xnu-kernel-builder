// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include <IOKit/IOLocks.h>
namespace erhai {
using HardwareAction = int (*)(void *);
// All scheduling and result consumption is performed by the one GPR worker.
bool initializeHardwareJobs(IOLock *lock, void (*notifyLocked)());
int runHardwareAction(HardwareAction action, void *owner);
bool hasHardwareAction(HardwareAction action);
}
