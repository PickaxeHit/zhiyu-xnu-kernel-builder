// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
namespace zhiyu {
// Called by the audio worker after the capture plan has obtained its PRM clocks.
// owner is the ZhiyuAudio IOService used for hardware status properties.
int captureHardwareOn(void *owner);
int captureHardwareOff(void *owner);
}
