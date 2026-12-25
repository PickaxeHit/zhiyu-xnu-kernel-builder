// SPDX-License-Identifier: BSD-2-Clause-Patent
// Host tests for the choice of the on-screen keyboard and HID keyboard classification.
#include "../OskPolicy.h"
#include <cassert>
#include <cstdio>
#include <initializer_list>

static void testDeviceClassification() {
    // Non-keyboard HID devices and boundary usages are ignored.
    assert(!erhai_osk_is_external_keyboard(false, 0x046d, 0xc52b, "USB", 1u, 2u));
    assert(!erhai_osk_is_external_keyboard(false, 0x05ac, 0x024f, "USB", 0u, 0u));
    assert(!erhai_osk_is_external_keyboard(false, 0x05ac, 0x024f, "USB", 0u, 6u));
    assert(!erhai_osk_is_external_keyboard(false, 0x05ac, 0x024f, "USB", 1u, 0u));
    assert(!erhai_osk_is_external_keyboard(false, 0x05ac, 0x024f, "USB", 1u, 7u));   // Keypad (not Keyboard)
    assert(!erhai_osk_is_external_keyboard(false, 0x05ac, 0x024f, "USB", 2u, 6u));   // Non-Generic-Desktop page
    assert(!erhai_osk_is_external_keyboard(false, 0x05ac, 0x024f, "USB", 6u, 1u));   // Swapped page/usage

    // The tablet's own HID services (cover, buttons, USB debug HID, touch screen, stylus) publish Built-In.
    assert(!erhai_osk_is_external_keyboard(true, 0x22d9, 0x3869, "Serial", 1u, 6u));
    assert(!erhai_osk_is_external_keyboard(true, 0x1af4, 0x5055, "USB", 1u, 6u));
    assert(!erhai_osk_is_external_keyboard(true, 0x1234, 0x5678, "SPI", 1u, 6u));
    // Pogo cover over Serial is excluded even without Built-In.
    assert(!erhai_osk_is_external_keyboard(false, 0x22d9, 0x3869, "Serial", 1u, 6u));
    // Built-In wins over transport and vendor.
    assert(!erhai_osk_is_external_keyboard(true, 0x05ac, 0x029c, "Bluetooth", 1u, 6u));
    // Software/virtual keyboards never suppress OSK.
    assert(!erhai_osk_is_external_keyboard(false, 0x05ac, 0x024f, "Virtual", 1u, 6u));

    // Non-keyboard PrimaryUsage values (e.g. BLE styluses, mice, pointers, gamepads,
    // consumer remotes, and digitizers) are rejected by the primary-usage gate.
    assert(!erhai_osk_is_external_keyboard(false, 0x22d9, 0x386a, "Bluetooth Low Energy", 1u, 2u));  // OnePlus Pencil Pro
    assert(!erhai_osk_is_external_keyboard(false, 0x046d, 0xb034, "Bluetooth Low Energy", 1u, 2u));  // BLE Mouse
    assert(!erhai_osk_is_external_keyboard(false, 0x046d, 0xb034, "Bluetooth Low Energy", 1u, 1u));  // Pointer
    assert(!erhai_osk_is_external_keyboard(false, 0x054c, 0x0ce6, "Bluetooth", 1u, 5u));             // Gamepad
    assert(!erhai_osk_is_external_keyboard(false, 0x0000, 0x0000, "Bluetooth Low Energy", 12u, 1u)); // Consumer Control
    assert(!erhai_osk_is_external_keyboard(false, 0x056a, 0x037a, "USB", 13u, 2u));                  // Digitizer / Pen

    // Real external USB and Bluetooth keyboards with primary usage (1, 6) count, whatever their vendor.
    assert(erhai_osk_is_external_keyboard(false, 0x05ac, 0x024f, "USB", 1u, 6u));
    assert(erhai_osk_is_external_keyboard(false, 0x3434, 0x0404, "Bluetooth Low Energy", 1u, 6u));   // BLE keyboard
    assert(erhai_osk_is_external_keyboard(false, 0x046d, 0xb35b, "BluetoothLowEnergy", 1u, 6u));
    assert(erhai_osk_is_external_keyboard(false, 0x1af4, 0x0001, "USB", 1u, 6u));
    assert(erhai_osk_is_external_keyboard(false, 0x05ac, 0x029c, "Bluetooth", 1u, 6u));
    // Detached cover over Bluetooth counts when PrimaryUsage is (1, 6).
    assert(erhai_osk_is_external_keyboard(false, 0x22d9, 0x3869, "Bluetooth", 1u, 6u));
    assert(erhai_osk_is_external_keyboard(false, 0x22d9, 0x3869, "BluetoothLowEnergy", 1u, 6u));
}

static void testRules() {
    // Every row of the rules, with each of the facts a row does not look at both ways.
    for (unsigned bits = 0; bits < 8; ++bits) {
        for (const auto touchKeyboard : {ERHAI_TOUCH_ABSENT, ERHAI_TOUCH_STARTING, ERHAI_TOUCH_THERE, ERHAI_TOUCH_FAILED}) {
            const bool switchControl = bits & 1, keyboard = bits & 2, loginOrLocked = bits & 4;
            ErhaiOskTarget want;
            if (switchControl) want = {ERHAI_OSK_LEAVE, ERHAI_OSK_LEAVE};
            else if (keyboard) want = {ERHAI_OSK_OFF, ERHAI_OSK_OFF};
            else if (loginOrLocked) want = {ERHAI_OSK_LEAVE, ERHAI_OSK_ON};
            else if (touchKeyboard == ERHAI_TOUCH_FAILED) want = {ERHAI_OSK_ON, ERHAI_OSK_ON};
            else want = {ERHAI_OSK_ON, ERHAI_OSK_OFF};
            const ErhaiOskTarget target = erhai_osk_target({switchControl, keyboard, loginOrLocked, touchKeyboard});
            assert(target.touch == want.touch && target.system == want.system);
        }
    }
}

// The daemon starts the touch keyboard once, and only where it is wanted: after a failure the system does.
static void testStart() {
    ErhaiTouchKeyboard touch = ERHAI_TOUCH_ABSENT;
    assert(!erhai_osk_starts_touch(&touch, false) && touch == ERHAI_TOUCH_ABSENT);
    assert(erhai_osk_starts_touch(&touch, true) && touch == ERHAI_TOUCH_STARTING);
    for (const auto state : {ERHAI_TOUCH_STARTING, ERHAI_TOUCH_THERE, ERHAI_TOUCH_FAILED}) {
        touch = state;
        assert(!erhai_osk_starts_touch(&touch, true) && touch == state);
    }
}

// The system's keyboard through SEQUENCE: what is wanted, whether the keyboard is on, whether it has to be switched.
struct Step {
    ErhaiOskState wanted;
    bool enabled, switches;
};

static void testSystemKeyboard() {
    const Step sequence[] = {
        {ERHAI_OSK_OFF, true, true},      // at startup with a keyboard attached, still on from the last session
        {ERHAI_OSK_OFF, true, false},     // the user opened it
        {ERHAI_OSK_OFF, false, false},    // and closed it
        {ERHAI_OSK_ON, false, true},      // the only way to type
        {ERHAI_OSK_ON, true, false},
        {ERHAI_OSK_ON, false, true},      // the user closed it: it comes back
        {ERHAI_OSK_OFF, true, true},      // the touch keyboard or a real one is there
        {ERHAI_OSK_LEAVE, false, false},  // Switch Control is on
        {ERHAI_OSK_LEAVE, true, false},
        {ERHAI_OSK_ON, false, true},
    };
    ErhaiOskState last = ERHAI_OSK_LEAVE;
    for (const Step &step : sequence) assert(erhai_osk_switches(&last, step.wanted, step.enabled) == step.switches);
}

int main() {
    testDeviceClassification();
    testRules();
    testStart();
    testSystemKeyboard();
    std::puts("osk policy PASS");
    return 0;
}
