// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include <stdbool.h>
#include <stdint.h>
#include <string.h>

#ifdef __cplusplus
extern "C" {
#endif

static inline bool erhai_osk_streq(const char *a, const char *b) {
    return a && b && strcmp(a, b) == 0;
}

// USB HID Usage Tables 1.4: Generic Desktop Page (0x01), Keyboard (0x06).
#define ERHAI_OSK_HID_PAGE_GENERIC_DESKTOP 0x01u
#define ERHAI_OSK_HID_USAGE_GD_KEYBOARD 0x06u

// Classify an IOHIDDevice as an external physical keyboard. The tablet's own HID services publish Built-In
// (the pogo cover's keyboard is tracked through ErhaiKeyboard's erhai-keyboard-attached instead), software
// keyboards must not hide the on-screen keyboard, and composite non-keyboard HID devices (such as BLE
// styluses, mice, gamepads, or consumer remotes whose PrimaryUsage is not Generic Desktop / Keyboard) must
// not suppress OSK merely because they expose a secondary keyboard shortcut collection in DeviceUsagePairs.
static inline bool erhai_osk_is_external_keyboard(bool builtIn,
                                                  uint32_t vendorId,
                                                  uint32_t productId,
                                                  const char *transport,
                                                  uint32_t primaryUsagePage,
                                                  uint32_t primaryUsage) {
    if (builtIn) return false;
    if (primaryUsagePage != ERHAI_OSK_HID_PAGE_GENERIC_DESKTOP ||
        primaryUsage != ERHAI_OSK_HID_USAGE_GD_KEYBOARD) {
        return false;
    }
    // The same cover paired over Bluetooth uses a non-Serial transport and counts.
    if (vendorId == 0x22d9u && productId == 0x3869u && erhai_osk_streq(transport, "Serial")) return false;
    return !erhai_osk_streq(transport, "Virtual");
}

// ErhaiTouchKeyboard's application, as far as it has been heard of.
enum ErhaiTouchKeyboard {
    ERHAI_TOUCH_ABSENT,    // the system starts it only when a text first has the focus, so the daemon does
    ERHAI_TOUCH_STARTING,
    ERHAI_TOUCH_THERE,     // its HID device is
    ERHAI_TOUCH_FAILED,    // until its device is there after all
};

static inline bool erhai_osk_starts_touch(enum ErhaiTouchKeyboard *touch, bool wanted) {
    if (!wanted || *touch != ERHAI_TOUCH_ABSENT) return false;
    *touch = ERHAI_TOUCH_STARTING;
    return true;
}

typedef struct {
    bool switchControl;  // it draws a keyboard of its own
    bool keyboard;       // the cover's or an external one
    bool loginOrLocked;  // no input method runs there, the system's keyboard does
    enum ErhaiTouchKeyboard touchKeyboard;
} ErhaiOskFacts;

enum ErhaiOskState { ERHAI_OSK_LEAVE, ERHAI_OSK_ON, ERHAI_OSK_OFF };

typedef struct {
    enum ErhaiOskState touch;   // ErhaiTouchKeyboard
    enum ErhaiOskState system;  // the Accessibility Keyboard
} ErhaiOskTarget;

static inline ErhaiOskTarget erhai_osk_target(ErhaiOskFacts now) {
    ErhaiOskTarget target = {ERHAI_OSK_LEAVE, ERHAI_OSK_LEAVE};
    if (now.switchControl) return target;
    if (now.keyboard) {
        target.touch = target.system = ERHAI_OSK_OFF;
    } else {
        if (!now.loginOrLocked) target.touch = ERHAI_OSK_ON;
        // Not while ours is starting: the system's would stand on the desktop after every login.
        target.system = now.loginOrLocked || now.touchKeyboard == ERHAI_TOUCH_FAILED ? ERHAI_OSK_ON : ERHAI_OSK_OFF;
    }
    return target;
}

// Whether the system's keyboard has to be switched. Where it is the only way to type it comes back whenever it is closed;
// otherwise it is closed once and is then the user's to open. LAST is what was wanted before.
static inline bool erhai_osk_switches(enum ErhaiOskState *last, enum ErhaiOskState wanted, bool enabled) {
    const bool changed = wanted != *last;
    *last = wanted;
    return wanted == ERHAI_OSK_ON ? !enabled : wanted == ERHAI_OSK_OFF && enabled && changed;
}

#ifdef __cplusplus
}
#endif
