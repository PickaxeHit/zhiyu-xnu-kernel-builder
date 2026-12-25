// SPDX-License-Identifier: BSD-2-Clause-Patent
// Portable Lenovo TB378FC magnetic Pogo-pin keyboard & touchpad UART protocol (QUP1 SE2, 921600 8N1).
// Verified against /nosnap/zhiyu-linux-project/linux-kernel-zhiyu-7.4-final/drivers/input/keyboard/lenovo_pogo_keyboard.c.
#pragma once

#include <stddef.h>
#include <stdint.h>

namespace zhiyupogo {

static constexpr uint16_t kVendorId = 0x17efu;
static constexpr uint16_t kProductId = 0x62b2u;
static constexpr uint32_t kBaudRate = 921600u;

static constexpr size_t kMaxRawLen = 256u;
static constexpr size_t kMaxFrameLen = kMaxRawLen * 2u + 8u;

static constexpr uint8_t kPppFlag = 0x7eu;
static constexpr uint8_t kPppAddr = 0xffu;
static constexpr uint8_t kPppEsc = 0x7du;
static constexpr uint8_t kPppEscXor = 0x20u;

static constexpr uint8_t kCmdKbdReport = 0x11u;
static constexpr uint8_t kCmdCuskeyReport = 0x12u;
static constexpr uint8_t kCmdTouchpadReport = 0x13u;
static constexpr uint8_t kCmdKbEnableState = 0x15u;
static constexpr uint8_t kCmdConnectNotify = 0x16u;

static constexpr uint8_t kHostCmdHeader = 0x6au;
static constexpr uint8_t kHostCmdAckHeader = 0x6bu;
static constexpr uint8_t kSubcmdTpEnable = 0x21u;
static constexpr uint8_t kSubcmdCapsLed = 0x27u;
static constexpr uint8_t kSubcmdMuteLed = 0x28u;
static constexpr uint8_t kSubcmdMicMuteLed = 0x29u;
static constexpr uint8_t kSubcmdFnLock = 0x2au;
static constexpr uint8_t kSubcmdRestoreLeds = 0x2bu;
static constexpr uint8_t kSubcmdTpAutosleep = 0x33u;
static constexpr uint8_t kSubcmdSwPower = 0x36u;

static constexpr size_t kTpMaxSlots = 4u;
static constexpr uint16_t kTpMaxX = 3211u;
static constexpr uint16_t kTpMaxY = 1879u;

static constexpr uint8_t kScramDict[64] = {
    0xb8, 0x02, 0xd9, 0x57, 0xc6, 0x48, 0xc2, 0x13,
    0xd7, 0xa6, 0x30, 0xbf, 0x40, 0xd3, 0x07, 0xce,
    0xc3, 0xab, 0xfa, 0x51, 0x62, 0x18, 0xbd, 0x84,
    0x7d, 0xca, 0xe0, 0xcf, 0xf2, 0xac, 0xbc, 0x12,
    0xf5, 0x14, 0xd0, 0x72, 0xdc, 0x1a, 0x50, 0x00,
    0x00, 0x32, 0xd1, 0x7b, 0x33, 0xb6, 0x10, 0xdd,
    0x6a, 0x21, 0xeb, 0x7e, 0x52, 0x5b, 0x3d, 0x9f,
    0x85, 0xcb, 0x1f, 0x66, 0x73, 0x96, 0xa1, 0x60,
};

inline void scramble(uint8_t *out, const uint8_t *in, size_t len, uint8_t keyIdx) {
    for (size_t i = 0; i < len; ++i) {
        out[i] = static_cast<uint8_t>(in[i] ^ kScramDict[(keyIdx + i) & 0x3fu]);
    }
}

inline size_t appendEscaped(uint8_t *dst, size_t pos, uint8_t byte, uint8_t *csum) {
    if (byte == kPppEsc || byte == kPppFlag) {
        const uint8_t escB = static_cast<uint8_t>(byte ^ kPppEscXor);
        dst[pos++] = kPppEsc;
        dst[pos++] = escB;
        if (csum) *csum = static_cast<uint8_t>(*csum + kPppEsc + escB);
    } else {
        dst[pos++] = byte;
        if (csum) *csum = static_cast<uint8_t>(*csum + byte);
    }
    return pos;
}

// Encodes plaintext payload with scrambling keyIdx into a PPP-framed UART packet.
// Returns encoded byte length, or -1 on invalid arguments.
inline int encodeFrame(const uint8_t *plain, size_t len, uint8_t keyIdx, uint8_t *out, size_t outMax) {
    if (!plain || !out || len == 0u || len > kMaxRawLen - 2u) return -1;
    if (outMax < len * 2u + 7u) return -1;

    uint8_t scram[kMaxRawLen];
    keyIdx &= 0x7fu;
    scramble(scram, plain, len, keyIdx);

    size_t pos = 0;
    uint8_t csum = 0;
    out[pos++] = kPppFlag;
    out[pos++] = kPppFlag;
    out[pos++] = kPppAddr;
    pos = appendEscaped(out, pos, keyIdx, &csum);
    for (size_t i = 0; i < len; ++i) {
        pos = appendEscaped(out, pos, scram[i], &csum);
    }
    pos = appendEscaped(out, pos, csum, nullptr);
    out[pos++] = kPppFlag;
    return static_cast<int>(pos);
}

// Decodes one PPP frame starting at a single leading 0x7e 0xff ... 0x7e (accepts optional double 0x7e prefix).
// Returns plaintext length, or <0 on error (-1 framing, -2 bad escape/length, -3 checksum, -4 overflow).
inline int decodeFrame(const uint8_t *frame, size_t frameLen, uint8_t *outPlain, size_t outMax) {
    if (!frame || !outPlain) return -1;
    // Skip any extra leading 0x7e flag bytes (host TX emits 0x7e 0x7e 0xff).
    while (frameLen >= 2u && frame[0] == kPppFlag && frame[1] == kPppFlag) {
        ++frame;
        --frameLen;
    }
    if (frameLen < 4u || frame[0] != kPppFlag || frame[1] != kPppAddr || frame[frameLen - 1u] != kPppFlag) {
        return -1;
    }

    uint8_t unesc[kMaxRawLen];
    uint8_t wireContrib[kMaxRawLen];
    size_t ulen = 0;
    bool esc = false;

    for (size_t i = 2u; i < frameLen - 1u; ++i) {
        uint8_t b = frame[i];
        uint8_t w = 0;
        if (esc) {
            if (b != (kPppEsc ^ kPppEscXor) && b != (kPppFlag ^ kPppEscXor)) return -2;
            w = static_cast<uint8_t>(kPppEsc + b);
            b = static_cast<uint8_t>(b ^ kPppEscXor);
            esc = false;
        } else if (b == kPppEsc) {
            esc = true;
            continue;
        } else {
            w = b;
        }
        if (ulen >= kMaxRawLen) return -4;
        wireContrib[ulen] = w;
        unesc[ulen++] = b;
    }

    if (esc || ulen < 3u) return -2;

    uint8_t sum = 0;
    for (size_t i = 0; i < ulen - 1u; ++i) sum = static_cast<uint8_t>(sum + wireContrib[i]);
    if (sum != unesc[ulen - 1u]) return -3;

    const size_t plainLen = ulen - 2u;
    if (plainLen > outMax) return -4;

    scramble(outPlain, &unesc[1], plainLen, unesc[0]);
    return static_cast<int>(plainLen);
}

struct KbdReport {
    uint8_t modifiers = 0;
    uint8_t keys[6] = {};
};

inline bool parseKbdReport(const uint8_t *pkt, size_t len, KbdReport &out) {
    // pkt[0]=0x11, pkt[1]=len(0x08), pkt[2..9]=standard 8-byte USB HID boot keyboard report
    if (!pkt || len < 10u || pkt[0] != kCmdKbdReport || pkt[1] < 8u) return false;
    out.modifiers = pkt[2];
    for (size_t i = 0; i < 6u; ++i) out.keys[i] = pkt[4u + i];
    return true;
}

struct CuskeyReport {
    uint16_t usages[2] = {};
};

inline bool parseCuskeyReport(const uint8_t *pkt, size_t len, CuskeyReport &out) {
    if (!pkt || len < 6u || pkt[0] != kCmdCuskeyReport) return false;
    out.usages[0] = static_cast<uint16_t>(pkt[2] | (unsigned(pkt[3]) << 8));
    out.usages[1] = static_cast<uint16_t>(pkt[4] | (unsigned(pkt[5]) << 8));
    return true;
}

struct TouchpadContact {
    uint8_t slot = 0;
    bool down = false;
    bool validFinger = false; // false -> palm
    uint16_t x = 0;
    uint16_t y = 0;
};

struct TouchpadReport {
    bool leftButton = false;
    uint8_t fingerCount = 0;
    TouchpadContact fingers[kTpMaxSlots];
};

inline bool parseTouchpadReport(const uint8_t *pkt, size_t len, TouchpadReport &out) {
    out = TouchpadReport{};
    if (!pkt || len < 3u || pkt[0] != kCmdTouchpadReport) return false;
    const uint8_t lenByte = pkt[1];
    size_t nfingers = (lenByte >= 6u) ? (lenByte - 1u) / 5u : 0u;
    if (nfingers > kTpMaxSlots) nfingers = kTpMaxSlots;
    const size_t dataLen = 2u + nfingers * 5u;
    if (1u + dataLen > len) return false;

    out.leftButton = (pkt[2] & 0x03u) != 0u;
    for (size_t i = 0; i < nfingers; ++i) {
        const uint8_t *f = &pkt[3u + i * 5u];
        const uint8_t status = f[0];
        const uint8_t slot = static_cast<uint8_t>(status >> 4);
        if (slot >= kTpMaxSlots) continue;
        TouchpadContact &c = out.fingers[out.fingerCount++];
        c.slot = slot;
        c.down = (status & 0x01u) != 0u;
        c.validFinger = (status & 0x04u) != 0u;
        c.x = static_cast<uint16_t>(f[1] | (unsigned(f[2]) << 8));
        c.y = static_cast<uint16_t>(f[3] | (unsigned(f[4]) << 8));
    }
    return true;
}

inline size_t buildTpAutosleepCmd(bool enable, uint8_t out[6]) {
    out[0] = kHostCmdHeader;
    out[1] = 0x04u;
    out[2] = kSubcmdTpAutosleep;
    out[3] = 0x02u;
    out[4] = enable ? 0x01u : 0x00u;
    out[5] = enable ? 0x05u : 0x00u;
    return 6u;
}

inline bool verifyEcho(const uint8_t *req, size_t reqLen, const uint8_t *resp, size_t respLen) {
    if (!req || !resp || reqLen != respLen) return false;
    for (size_t i = 0; i < reqLen; ++i) {
        if (req[i] != resp[i]) return false;
    }
    return true;
}

} // namespace zhiyupogo
