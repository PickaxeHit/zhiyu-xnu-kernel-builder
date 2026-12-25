// SPDX-License-Identifier: BSD-2-Clause-Patent
// Portable Novatek NT36526E-THP touch & active stylus (AP501U) SPI report parser for Lenovo TB378FC (zhiyu).
// Verified against /nosnap/zhiyu-linux-project/linux-kernel-zhiyu-7.4-final/drivers/input/touchscreen/nt36526e-thp/.
#pragma once

#include <stddef.h>
#include <stdint.h>

namespace zhiyutouch {

static constexpr size_t kReportBytes = 0x6du; // 109 bytes
static constexpr size_t kTouchSlots = 10u;
static constexpr size_t kPointSize = 6u;
static constexpr size_t kChecksumIndex = 64u;
static constexpr unsigned kRecoveryFrames = 11u;

static constexpr uint16_t kRawXMax = 21900u;
static constexpr uint16_t kRawYMax = 35040u;
static constexpr uint8_t kDefaultRotation = 3u; // landscape: sx = y, sy = 21900 - x

static constexpr uint8_t kPenTypeNone = 0xffu;
static constexpr uint8_t kPenTypeTip = 1u;
static constexpr uint8_t kPenTypeEraser = 2u;
static constexpr uint8_t kPenTypeMac = 0xf0u;
static constexpr uint8_t kPenTypeIdentity = 0xf1u;

struct FingerContact {
    uint8_t slot = 0;
    uint16_t x = 0;
    uint16_t y = 0;
    uint8_t width = 0;
    bool active = false;
};

struct TouchFrame {
    FingerContact slots[kTouchSlots];
    uint8_t count = 0;
};

enum class PenKind : uint8_t {
    OutOfRange = 0,
    Tip = 1,
    Eraser = 2,
    ControlPacket = 3, // 0xf0 MAC / 0xf1 identity
};

struct PenFrame {
    PenKind kind = PenKind::OutOfRange;
    uint16_t x = 0;
    uint16_t y = 0;
    uint16_t pressure = 0; // 12-bit (0..4095)
    int8_t tiltX = 0;      // clamped to [-60, 60]
    int8_t tiltY = 0;      // clamped to [-60, 60]
    uint8_t distance = 0;  // hover distance clamped to [0, 255]
    bool tipDown = false;
    bool btn1 = false;
    bool btn2 = false;
    bool batteryValid = false;
    uint8_t batteryPercent = 0;
    uint8_t rawType = 0;
};

inline bool checksumValid(const uint8_t *rep, size_t len) {
    if (!rep || len <= kChecksumIndex) return false;
    uint8_t sum = 0;
    for (size_t i = 0; i <= kChecksumIndex; ++i) sum = static_cast<uint8_t>(sum + rep[i]);
    return sum == 0u;
}

inline int touchSlot(uint8_t header) {
    const unsigned id = header >> 3;
    const unsigned state = header & 7u;
    if (!id || id > kTouchSlots || (state != 1u && state != 2u)) return -1;
    return static_cast<int>(id - 1u);
}

inline bool hasRecoveryMarker(const uint8_t *rep, size_t len) {
    if (!rep || len < kPointSize) return false;
    for (size_t i = 0; i < kPointSize; ++i) {
        if (rep[i] != 0xfdu && rep[i] != 0xfeu) return false;
    }
    return true;
}

inline bool hasHandshake(const uint8_t *rep, size_t len) {
    if (!rep || len < kPointSize) return false;
    for (size_t i = 0; i < kPointSize; ++i) {
        if (rep[i] != 0x77u) return false;
    }
    return true;
}

inline void rotateCoords(uint16_t rawX, uint16_t rawY, uint8_t rot, uint16_t &sx, uint16_t &sy) {
    switch (rot) {
        case 0: sx = rawY;                         sy = rawX;                         break;
        case 2: sx = static_cast<uint16_t>(kRawYMax - rawY); sy = static_cast<uint16_t>(kRawXMax - rawX); break;
        case 3: sx = rawY;                         sy = static_cast<uint16_t>(kRawXMax - rawX); break;
        default: sx = static_cast<uint16_t>(kRawYMax - rawY); sy = rawX;              break;
    }
}

inline bool parseTouchFrame(const uint8_t *rep, size_t len, uint8_t rot, TouchFrame &out) {
    out = TouchFrame{};
    if (!checksumValid(rep, len)) return false;

    for (size_t i = 0; i < kTouchSlots; ++i) {
        const uint8_t *s = rep + i * kPointSize;
        const int slot = touchSlot(s[0]);
        if (slot < 0) continue;
        const uint16_t rawX = static_cast<uint16_t>((unsigned(s[1]) << 8) | s[2]);
        const uint16_t rawY = static_cast<uint16_t>((unsigned(s[3]) << 8) | s[4]);
        if (rawX > kRawXMax || rawY > kRawYMax) continue;

        uint16_t sx = 0, sy = 0;
        rotateCoords(rawX, rawY, rot, sx, sy);

        FingerContact &c = out.slots[slot];
        c.slot = static_cast<uint8_t>(slot);
        c.x = sx;
        c.y = sy;
        c.width = s[5] ? s[5] : 1u;
        c.active = true;
        ++out.count;
    }
    return true;
}

inline int8_t clampTilt(int8_t v) {
    if (v < -60) return -60;
    if (v > 60) return 60;
    return v;
}

inline bool parsePenFrame(const uint8_t *rep, size_t len, uint8_t rot, PenFrame &out) {
    out = PenFrame{};
    if (!rep || len < 78u) return false;
    const uint8_t type = rep[65];
    out.rawType = type;

    if (type == kPenTypeMac || type == kPenTypeIdentity) {
        out.kind = PenKind::ControlPacket;
        return true;
    }
    if (type != kPenTypeTip && type != kPenTypeEraser) {
        out.kind = PenKind::OutOfRange;
        return true;
    }

    const uint16_t rawX = static_cast<uint16_t>((unsigned(rep[66]) << 8) | rep[67]);
    const uint16_t rawY = static_cast<uint16_t>((unsigned(rep[68]) << 8) | rep[69]);
    if (rawX > kRawXMax || rawY > kRawYMax) return false;

    rotateCoords(rawX, rawY, rot, out.x, out.y);
    out.kind = (type == kPenTypeTip) ? PenKind::Tip : PenKind::Eraser;
    out.pressure = static_cast<uint16_t>((unsigned(rep[70]) << 8) | rep[71]);
    out.tiltX = clampTilt(static_cast<int8_t>(rep[72]));
    out.tiltY = clampTilt(static_cast<int8_t>(rep[73]));
    const uint16_t dist = static_cast<uint16_t>((unsigned(rep[74]) << 8) | rep[75]);
    out.distance = static_cast<uint8_t>(dist > 255u ? 255u : dist);
    out.tipDown = out.pressure > 0u;
    out.btn1 = (rep[76] & 0x01u) != 0u;
    out.btn2 = (rep[76] & 0x02u) != 0u;
    if (rep[77] <= 100u) {
        out.batteryValid = true;
        out.batteryPercent = rep[77];
    }
    return true;
}

} // namespace zhiyutouch
