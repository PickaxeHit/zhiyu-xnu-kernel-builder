// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include <stdint.h>

namespace erhaitouch {

// Compute minimum cntvct_el0 ticks for one SPI Mode 0 half-cycle (+1 tick guarantees >= halfCycleNs
// across counter tick boundaries; same formula as commit abbf51fc, spiMaxHz from ErhaiBoard.h).
inline uint64_t spiHalfCycleTicks(uint64_t cntfrqHz, unsigned spiMaxHz) {
    if (!cntfrqHz || !spiMaxHz) return 2ULL;
    const uint64_t halfCycleNs = (500000000ULL + spiMaxHz - 1ULL) / spiMaxHz;
    if (cntfrqHz > (UINT64_MAX - 999999999ULL) / halfCycleNs) return 2ULL;
    return (cntfrqHz * halfCycleNs + 999999999ULL) / 1000000000ULL + 1ULL;
}

// Pure-TX SPI Mode 0 byte: skips MISO reads and redundant MOSI writes when consecutive bits match.
// Precondition: CS=0, CLK=0, MOSI matches mosiHigh. Leaves CLK=0 without trailing low pace.
template <typename Ops>
inline void spiWriteByte(Ops &ops, uint8_t tx, bool &mosiHigh) {
    for (unsigned i = 0; i < 8; ++i) {
        const bool bit = (tx & 0x80u) != 0;
        if (bit != mosiHigh) {
            ops.setMosi(bit);
            mosiHigh = bit;
        }
        ops.paceLow();
        ops.setClk(true);
        ops.paceHigh();
        ops.setClk(false);
        tx = static_cast<uint8_t>(tx << 1);
    }
}

// Pure-RX SPI Mode 0 byte: MOSI stays low across the entire payload read.
// Precondition: CS=0, CLK=0 held low >= half-cycle (first MISO bit settled), MOSI=0.
// On Device-nGnRnE TLMM mappings, readMiso() orders behind setClk(true), and paceHighAfterLoad()
// anchors the high-phase cntvct_el0 wait on the returned MISO value (control dependency + ISB),
// eliminating the redundant DSB SY before MISO sampling while strictly bounding CLK high time.
// Leaves CLK=0 held low >= half-cycle so consecutive calls stream seamlessly.
template <typename Ops>
inline uint8_t spiReadByte(Ops &ops) {
    uint8_t rx = 0;
    for (unsigned i = 0; i < 8; ++i) {
        ops.setClk(true);
        const uint32_t sample = ops.readMiso();
        ops.paceHighAfterLoad(sample);
        rx = static_cast<uint8_t>((rx << 1) | (sample & 1u));
        ops.setClk(false);
        ops.paceLow();
    }
    return rx;
}

}  // namespace erhaitouch
