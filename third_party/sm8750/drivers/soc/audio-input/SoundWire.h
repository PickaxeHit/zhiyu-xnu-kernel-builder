// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include "../audio/Hardware.h"

namespace erhai {
struct SoundWire {
    Mmio master;
    unsigned slave, writeDepth, readId, writeId, version, lastRegister, lastIrq;
    uint64_t identifier;
    uint8_t lastResponse;
    bool start(unsigned expectedUid);
    bool read(unsigned reg, uint8_t &value);
    bool write(unsigned reg, uint8_t value);
    bool update(unsigned reg, unsigned mask, unsigned value);
    bool verify(unsigned reg, unsigned mask, unsigned value);
    bool stream(bool enable);
private:
    bool fifoRoom();
    bool command(unsigned target, unsigned id, unsigned reg, unsigned data, bool isRead);
    bool switchBank(unsigned bank);
    bool dataBank(unsigned bank, unsigned mask);
};
}
