// SPDX-License-Identifier: BSD-2-Clause-Patent
#include <assert.h>
#include <stdio.h>
#include <string.h>
#include "../LenovoPogoProtocol.h"

using namespace zhiyupogo;

static void test_ppp_roundtrip_and_escapes() {
    // Test every key_idx 0..127 with payload that triggers 0x7d/0x7e escapes
    const uint8_t plain[] = {0x6a, 0x04, 0x33, 0x02, 0x00, 0x00, 0x7d, 0x7e, 0xff, 0x00};
    uint8_t frame[kMaxFrameLen];
    uint8_t decoded[kMaxRawLen];

    for (unsigned key = 0; key < 128u; ++key) {
        int flen = encodeFrame(plain, sizeof(plain), static_cast<uint8_t>(key), frame, sizeof(frame));
        assert(flen > 0);
        assert(frame[0] == kPppFlag && frame[1] == kPppFlag && frame[2] == kPppAddr);
        assert(frame[flen - 1] == kPppFlag);

        // Decode with double leading flag (TX format)
        int plen = decodeFrame(frame, static_cast<size_t>(flen), decoded, sizeof(decoded));
        assert(plen == static_cast<int>(sizeof(plain)));
        assert(memcmp(plain, decoded, sizeof(plain)) == 0);

        // Decode with single leading flag (RX assembler format)
        plen = decodeFrame(frame + 1, static_cast<size_t>(flen - 1), decoded, sizeof(decoded));
        assert(plen == static_cast<int>(sizeof(plain)));
        assert(memcmp(plain, decoded, sizeof(plain)) == 0);
    }

    // Checksum corruption must fail with -3
    int flen = encodeFrame(plain, sizeof(plain), 0x15u, frame, sizeof(frame));
    assert(flen > 6);
    frame[flen - 2] ^= 0x01u;
    assert(decodeFrame(frame, static_cast<size_t>(flen), decoded, sizeof(decoded)) == -3);
}

static void test_hid_reports() {
    // Keyboard report: LCtrl (0x01) + 'a' (0x04) + 'b' (0x05)
    const uint8_t kbdPkt[] = {kCmdKbdReport, 0x08, 0x01, 0x00, 0x04, 0x05, 0, 0, 0, 0};
    KbdReport kbd;
    assert(parseKbdReport(kbdPkt, sizeof(kbdPkt), kbd));
    assert(kbd.modifiers == 0x01u);
    assert(kbd.keys[0] == 0x04u && kbd.keys[1] == 0x05u);

    // Consumer key report: Volume Up (0x00e9) + Brightness Up (0x006f)
    const uint8_t cusPkt[] = {kCmdCuskeyReport, 0x04, 0xe9, 0x00, 0x6f, 0x00};
    CuskeyReport cus;
    assert(parseCuskeyReport(cusPkt, sizeof(cusPkt), cus));
    assert(cus.usages[0] == 0x00e9u && cus.usages[1] == 0x006fu);

    // Touchpad report: 2 contacts + left click
    // Contact 0: slot 0, down + valid finger (0x05), x=1600, y=900
    // Contact 1: slot 2, down + palm (0x21), x=2000, y=1000
    const uint8_t tpPkt[] = {
        kCmdTouchpadReport, 11, 0x01,
        0x05, (1600u & 0xffu), (1600u >> 8), (900u & 0xffu), (900u >> 8),
        0x21, (2000u & 0xffu), (2000u >> 8), (1000u & 0xffu), (1000u >> 8),
    };
    TouchpadReport tp;
    assert(parseTouchpadReport(tpPkt, sizeof(tpPkt), tp));
    assert(tp.leftButton);
    assert(tp.fingerCount == 2u);
    assert(tp.fingers[0].slot == 0u && tp.fingers[0].down && tp.fingers[0].validFinger);
    assert(tp.fingers[0].x == 1600u && tp.fingers[0].y == 900u);
    assert(tp.fingers[1].slot == 2u && tp.fingers[1].down && !tp.fingers[1].validFinger);
    assert(tp.fingers[1].x == 2000u && tp.fingers[1].y == 1000u);
}

static void test_autosleep_command_and_echo() {
    uint8_t cmd[6];
    assert(buildTpAutosleepCmd(false, cmd) == 6u);
    const uint8_t expectedOff[6] = {0x6a, 0x04, 0x33, 0x02, 0x00, 0x00};
    assert(memcmp(cmd, expectedOff, 6) == 0);
    assert(verifyEcho(cmd, 6, expectedOff, 6));

    uint8_t badEcho[6] = {0x6a, 0x04, 0x33, 0x02, 0x01, 0x05};
    assert(!verifyEcho(cmd, 6, badEcho, 6));
}

int main() {
    test_ppp_roundtrip_and_escapes();
    test_hid_reports();
    test_autosleep_command_and_echo();
    printf("PASS: test_lenovo_pogo\n");
    return 0;
}
