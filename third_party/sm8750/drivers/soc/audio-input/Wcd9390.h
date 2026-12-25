// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include "SoundWire.h"
namespace erhai {
bool prepareWcd(SoundWire &bus);
bool setWcdCapture(SoundWire &bus, bool enable);
}
