// SPDX-License-Identifier: BSD-2-Clause-Patent
#include <assert.h>
#include <stdio.h>
#include <string.h>
#include "../Nt36526eProtocol.h"

using namespace zhiyutouch;

static void finalizeChecksum(uint8_t rep[kReportBytes]) {
    uint8_t sum = 0;
    for (size_t i = 0; i < kChecksumIndex; ++i) sum = static_cast<uint8_t>(sum + rep[i]);
    rep[kChecksumIndex] = static_cast<uint8_t>(0u - sum);
}

static void test_touch_contacts_and_rotation() {
    uint8_t rep[kReportBytes];
    memset(rep, 0, sizeof(rep));

    // Slot 0 (id=1, state=1 down), rawX=1000, rawY=20000, width=12
    rep[0] = static_cast<uint8_t>((1u << 3) | 1u);
    rep[1] = static_cast<uint8_t>(1000u >> 8);
    rep[2] = static_cast<uint8_t>(1000u & 0xffu);
    rep[3] = static_cast<uint8_t>(20000u >> 8);
    rep[4] = static_cast<uint8_t>(20000u & 0xffu);
    rep[5] = 12u;

    // Slot 4 (id=5, state=2 move), rawX=21900, rawY=35040, width=0 -> clamped to 1
    rep[6] = static_cast<uint8_t>((5u << 3) | 2u);
    rep[7] = static_cast<uint8_t>(21900u >> 8);
    rep[8] = static_cast<uint8_t>(21900u & 0xffu);
    rep[9] = static_cast<uint8_t>(35040u >> 8);
    rep[10] = static_cast<uint8_t>(35040u & 0xffu);
    rep[11] = 0u;

    finalizeChecksum(rep);
    assert(checksumValid(rep, sizeof(rep)));

    TouchFrame frame;
    assert(parseTouchFrame(rep, sizeof(rep), kDefaultRotation, frame));
    assert(frame.count == 2u);
    assert(frame.slots[0].active);
    assert(frame.slots[0].x == 20000u);
    assert(frame.slots[0].y == 21900u - 1000u);
    assert(frame.slots[0].width == 12u);

    assert(frame.slots[4].active);
    assert(frame.slots[4].x == 35040u);
    assert(frame.slots[4].y == 0u);
    assert(frame.slots[4].width == 1u);

    // Corrupting checksum rejects frame
    rep[0] ^= 0x01u;
    assert(!parseTouchFrame(rep, sizeof(rep), kDefaultRotation, frame));
}

static void test_recovery_and_handshake() {
    uint8_t rec[kPointSize] = {0xfd, 0xfe, 0xfd, 0xfe, 0xfd, 0xfe};
    assert(hasRecoveryMarker(rec, sizeof(rec)));
    assert(!hasHandshake(rec, sizeof(rec)));

    uint8_t hs[kPointSize] = {0x77, 0x77, 0x77, 0x77, 0x77, 0x77};
    assert(hasHandshake(hs, sizeof(hs)));
    assert(!hasRecoveryMarker(hs, sizeof(hs)));
}

static void test_pen_report() {
    uint8_t rep[kReportBytes];
    memset(rep, 0, sizeof(rep));

    rep[65] = kPenTypeTip;
    // rawX = 5000, rawY = 12345
    rep[66] = 5000u >> 8; rep[67] = 5000u & 0xffu;
    rep[68] = 12345u >> 8; rep[69] = 12345u & 0xffu;
    // pressure = 2048
    rep[70] = 2048u >> 8; rep[71] = 2048u & 0xffu;
    // tiltX = -75 (clamped to -60), tiltY = 45
    rep[72] = static_cast<uint8_t>(static_cast<int8_t>(-75));
    rep[73] = 45u;
    // hover distance = 300 (clamped to 255)
    rep[74] = 300u >> 8; rep[75] = 300u & 0xffu;
    // buttons: btn1 + btn2
    rep[76] = 0x03u;
    // battery = 87%
    rep[77] = 87u;

    PenFrame pen;
    assert(parsePenFrame(rep, sizeof(rep), kDefaultRotation, pen));
    assert(pen.kind == PenKind::Tip);
    assert(pen.x == 12345u);
    assert(pen.y == 21900u - 5000u);
    assert(pen.pressure == 2048u);
    assert(pen.tiltX == -60);
    assert(pen.tiltY == 45);
    assert(pen.distance == 255u);
    assert(pen.tipDown);
    assert(pen.btn1 && pen.btn2);
    assert(pen.batteryValid && pen.batteryPercent == 87u);

    // Control packet (0xf0 MAC)
    rep[65] = kPenTypeMac;
    assert(parsePenFrame(rep, sizeof(rep), kDefaultRotation, pen));
    assert(pen.kind == PenKind::ControlPacket);

    // Out of range (0xff)
    rep[65] = kPenTypeNone;
    assert(parsePenFrame(rep, sizeof(rep), kDefaultRotation, pen));
    assert(pen.kind == PenKind::OutOfRange);
}

int main() {
    test_touch_contacts_and_rotation();
    test_recovery_and_handshake();
    test_pen_report();
    printf("PASS: test_nt36526e\n");
    return 0;
}
