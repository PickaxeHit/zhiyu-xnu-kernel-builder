// SPDX-License-Identifier: BSD-2-Clause-Patent
#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include "TouchSpiTiming.h"

namespace {

using namespace zhiyutouch;

struct MockSpiSlave {
    bool clk = false;
    bool mosi = false;
    bool pacedSinceEdge = true;
    bool misoReadThisHigh = false;
    uint32_t lastMisoSample = 0;
    unsigned mosiWrites = 0;
    unsigned misoReads = 0;
    unsigned lowPaces = 0;
    unsigned highPaces = 0;
    unsigned highAfterLoadPaces = 0;
    uint8_t txCaptured = 0;
    unsigned txBits = 0;
    uint8_t rxSource = 0;
    unsigned rxBitIndex = 0;

    void setMosi(bool high) {
        assert(!clk);  // Mode 0: MOSI only changes while CLK is low.
        mosi = high;
        ++mosiWrites;
        pacedSinceEdge = false;  // Require setup pace after MOSI change before CLK rises.
    }
    void setClk(bool high) {
        assert(high != clk);
        assert(pacedSinceEdge);  // Every half-cycle must be paced before the opposite edge.
        clk = high;
        pacedSinceEdge = false;
        misoReadThisHigh = false;
        if (high) {
            txCaptured = static_cast<uint8_t>((txCaptured << 1) | (mosi ? 1u : 0u));
            ++txBits;
        }
    }
    uint32_t readMiso() {
        assert(clk);  // Mode 0: sample MISO while CLK is high.
        assert(!misoReadThisHigh);
        ++misoReads;
        const uint32_t bit = (rxSource >> (7u - rxBitIndex)) & 1u;
        ++rxBitIndex;
        misoReadThisHigh = true;
        // Inject non-zero bits in 7..1 and upper bits so both raw dep forwarding and bit-0 masking are tested.
        lastMisoSample = 0xdead00feu | bit;
        // Reading MISO alone does not satisfy the high-phase deadline: paceHighAfterLoad must follow.
        assert(!pacedSinceEdge);
        return lastMisoSample;
    }
    void paceLow() {
        assert(!clk);
        ++lowPaces;
        pacedSinceEdge = true;
    }
    void paceHigh() {
        assert(clk);
        ++highPaces;
        pacedSinceEdge = true;
    }
    void paceHighAfterLoad(uint32_t dep) {
        assert(clk);
        assert(misoReadThisHigh);      // Must occur strictly after readMiso().
        assert(dep == lastMisoSample); // Must carry the exact loaded word for control dependency.
        ++highAfterLoadPaces;
        pacedSinceEdge = true;
    }
};

void testHalfCycleTicks() {
    assert(spiHalfCycleTicks(0, 12000000u) == 2ULL);
    assert(spiHalfCycleTicks(19200000ULL, 0u) == 2ULL);
    // 19.2 MHz, 12 MHz SPI (halfCycleNs = 42 ns): ceil(19.2e6 * 42 / 1e9) + 1 = 1 + 1 = 2 ticks.
    assert(spiHalfCycleTicks(19200000ULL, 12000000u) == 2ULL);
    // 24 MHz, 12 MHz SPI: ceil(24e6 * 42 / 1e9) + 1 = 2 + 1 = 3 ticks.
    assert(spiHalfCycleTicks(24000000ULL, 12000000u) == 3ULL);
    // Overflow guard on huge frequency or tiny spiMaxHz.
    assert(spiHalfCycleTicks(UINT64_MAX, 12000000u) == 2ULL);
    assert(spiHalfCycleTicks(19200000ULL, 1u) == 9600001ULL);
}

void testWriteByte() {
    MockSpiSlave s{};
    bool mosiHigh = false;
    // 0x00 with mosiHigh=false: zero MOSI writes, zero MISO reads.
    spiWriteByte(s, 0x00, mosiHigh);
    assert(s.txBits == 8 && s.txCaptured == 0x00 && !mosiHigh);
    assert(s.mosiWrites == 0 && s.misoReads == 0 && !s.clk);
    assert(s.lowPaces == 8 && s.highPaces == 8 && s.highAfterLoadPaces == 0);

    // 0xFF from mosiHigh=false: exactly 1 MOSI write (false -> true on bit 7).
    s.txBits = 0; s.txCaptured = 0; s.mosiWrites = 0;
    spiWriteByte(s, 0xFF, mosiHigh);
    assert(s.txBits == 8 && s.txCaptured == 0xFF && mosiHigh);
    assert(s.mosiWrites == 1 && s.misoReads == 0 && !s.clk);

    // 0xA5 (10100101) from mosiHigh=true: transitions 1->0->1->0,0->1->0->1 = 6 transitions.
    s.txBits = 0; s.txCaptured = 0; s.mosiWrites = 0;
    spiWriteByte(s, 0xA5, mosiHigh);
    assert(s.txBits == 8 && s.txCaptured == 0xA5 && mosiHigh);
    assert(s.mosiWrites == 6 && s.misoReads == 0 && !s.clk);
}

void testReadTransaction() {
    // Full read() sequence: write(addr & 0x7f) -> write(0x00) -> paceLow() -> readByte() x 2.
    MockSpiSlave s{};
    bool mosiHigh = false;
    spiWriteByte(s, 0x35, mosiHigh);  // MSB=0, ends on bit 0 = 1 (mosiHigh=true)
    assert(s.txCaptured == 0x35 && mosiHigh);
    s.txBits = 0; s.txCaptured = 0;
    spiWriteByte(s, 0x00, mosiHigh);  // Drives MOSI back low on bit 7 and keeps it low.
    assert(s.txCaptured == 0x00 && !mosiHigh && !s.mosi);
    assert(!s.clk && !s.pacedSinceEdge);

    // Caller must pace low after dummy byte before streaming pure-RX bytes.
    s.paceLow();
    const unsigned mosiWritesBeforeRx = s.mosiWrites;
    const unsigned highPacesBeforeRx = s.highPaces;
    s.rxSource = 0xD3;
    s.rxBitIndex = 0;
    const uint8_t b0 = spiReadByte(s);
    assert(b0 == 0xD3 && !s.clk && s.pacedSinceEdge);

    // Second consecutive byte streams directly with zero MOSI writes and zero DSB-style highPaces.
    s.rxSource = 0x4A;
    s.rxBitIndex = 0;
    const uint8_t b1 = spiReadByte(s);
    assert(b1 == 0x4A && !s.clk && s.pacedSinceEdge);
    assert(s.mosiWrites == mosiWritesBeforeRx);
    assert(s.highPaces == highPacesBeforeRx);
    assert(s.misoReads == 16);
    assert(s.highAfterLoadPaces == 16);
}

}  // namespace

int main() {
    testHalfCycleTicks();
    testWriteByte();
    testReadTransaction();
    puts("touch spi-timing: passed");
    return 0;
}
