// SPDX-License-Identifier: BSD-2-Clause-Patent
// Stub capture pipeline for Lenovo TB378FC (zhiyu) speaker bring-up (microphone capture comes next).
#include <IOKit/IOService.h>
#include "CapturePipeline.h"

namespace zhiyucapture {

bool initialize(IOService *service, IOLock *, Sm8750AdspChannel *, void (*)()) {
    if (service) service->setProperty("CaptureStartupPhase", "not enabled yet (speakers only)");
    return false;
}
void requestLocked(bool) {}
void controlLocked(int, int) {}
unsigned popLocked(int16_t *, unsigned) { return 0; }
bool needsStartLocked() { return false; }
bool active() { return false; }
bool commandPending() { return false; }
bool usable() { return false; }
void disconnect(bool) {}
void reconnect() {}
void packet(const uint8_t *, unsigned, const ArAnswer &, int) {}
void advance(uint64_t, bool) {}

} // namespace zhiyucapture
