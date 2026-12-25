// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include <stdint.h>
namespace erhaicharger {
struct State {
    bool ready;
    uint32_t sequence,generation;
    uint64_t uptimeMs;
    bool operator==(const State &s) const {
        return ready==s.ready && sequence==s.sequence && generation==s.generation && uptimeMs==s.uptimeMs;
    }
};
// Registration covers both an existing provider and its later publication.
// Only the keyboard worker reads or replaces its current provider.
bool subscribe();
bool refresh(State &state);
bool stillReady(const State &state);
}
