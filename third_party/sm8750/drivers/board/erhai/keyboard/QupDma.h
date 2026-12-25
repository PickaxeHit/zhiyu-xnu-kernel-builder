// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include <stdint.h>
class IOService;
namespace erhaikbdma {
// One IOVA page in the wrapper's own stage-1 domain. RX and TX have disjoint cache lines.
constexpr unsigned rxBus=0x40000000, rxSize=2048, txBus=rxBus+rxSize, txSize=32;
bool prepare(IOService *owner);
void armRx();
void fetchRx(uint8_t *out,unsigned n);
void putTx(const uint8_t *data,unsigned n);
void publishFault(IOService *owner);
}
