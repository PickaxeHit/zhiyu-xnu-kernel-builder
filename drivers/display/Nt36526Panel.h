// SPDX-License-Identifier: BSD-2-Clause-Patent
// CSOT Novatek NT36526 (3504x2190) dual-DSI DSC 1.2 panel description for Lenovo TB378FC (zhiyu).
// Timings, reset pulses, DSC parameters, and DCS sequences verified against
// /nosnap/zhiyu-linux-project/linux-kernel-zhiyu-7.4-final/drivers/gpu/drm/panel/panel-novatek-nt36526.c.
#pragma once

#include <stddef.h>
#include <stdint.h>

namespace zhiyupanel {

static constexpr uint32_t kActiveWidth = 3504;
static constexpr uint32_t kActiveHeight = 2190;
static constexpr uint32_t kWidthMm = 239;
static constexpr uint32_t kHeightMm = 149;
static constexpr uint32_t kResetGpio = 98; // TLMM 0x62, active-low
static constexpr uint64_t kResetGpioCfg = 0x0f100000UL + kResetGpio * 0x1000UL;

struct DscConfig {
    uint8_t versionMajor;
    uint8_t versionMinor;
    uint8_t bpc;
    uint8_t bpp;
    uint16_t sliceWidth;
    uint16_t sliceHeight;
    uint8_t slicesPerLink;
    bool blockPrediction;
    uint8_t firstLineBpgOffset;
    uint8_t rcRange0MaxQp;
    bool sendPpsBeforeSleepOut;
};

static constexpr DscConfig kDsc = {
    1, 2,
    10,   // RGB101010 / 10 bpc
    8,    // 8 bpp compressed
    876,  // 3504 / 2 links / 2 slices per link
    30,   // 2190 / 73
    2,
    true,
    13,   // required by NT36526 decoder (else tearing)
    8,    // rc_range_params[0].range_max_qp = 8
    true, // PPS must be latched before 0x11/0x29
};

struct TimingMode {
    uint16_t hz;
    uint16_t hfp, hsync, hbp;
    uint16_t vfp, vsync, vbp;
    bool isDfps;

    constexpr uint32_t htotal() const { return kActiveWidth + hfp + hsync + hbp; }
    constexpr uint32_t vtotal() const { return kActiveHeight + vfp + vsync + vbp; }
    constexpr uint64_t pixelClockKhz() const {
        // 60 Hz DFPS keeps the 120 Hz pixel clock and stretches VFP to 2466.
        if (isDfps) {
            return (uint64_t)(kActiveWidth + 77u + 16u + 64u) *
                   (uint64_t)(kActiveHeight + 26u + 4u + 220u) * 120ULL / 1000ULL;
        }
        return (uint64_t)htotal() * (uint64_t)vtotal() * (uint64_t)hz / 1000ULL;
    }
};

static constexpr TimingMode kModes[] = {
    {120, 77, 16,  64,   26, 4, 220, false}, // preferred
    {144, 60, 16,  16,   26, 4,  50, false},
    { 90, 84, 16, 288,   26, 4, 157, false},
    { 60, 77, 16,  64, 2466, 4, 220, true }, // DFPS stretched VFP
};

static constexpr size_t kModeCount = sizeof(kModes) / sizeof(kModes[0]);

struct ResetStep {
    uint8_t physicalLevel; // 0 = low (asserted), 1 = high (released)
    uint16_t delayMs;
};

static constexpr ResetStep kResetSequence[] = {
    {0, 11},
    {1,  1},
    {0,  3},
    {1, 10},
};

struct DcsCmd {
    uint8_t len;
    uint8_t data[17];
};

// LP-mode vendor DCS init sequence sent on primary DSI (DSI1 in dual-DSI sync)
// prior to PPS packet, 0x11 (sleep-out, 120 ms), and 0x29 (display-on, 20 ms).
static constexpr DcsCmd kOnCommands[] = {
    { 2, {0xff, 0x20}}, { 2, {0xfb, 0x01}}, { 2, {0x78, 0xd3}},
    { 2, {0xff, 0x26}}, { 2, {0xfb, 0x01}}, { 2, {0x93, 0xf4}}, { 2, {0x94, 0xee}},
    { 5, {0x9a, 0x26, 0x4c, 0x26, 0x26}},
    { 5, {0x9b, 0x0f, 0x0f, 0x0f, 0x0f}},
    { 5, {0x9c, 0xad, 0x2c, 0xad, 0xad}},
    { 5, {0x9d, 0x10, 0x0f, 0x10, 0x10}},
    { 5, {0x9e, 0x19, 0x98, 0x19, 0x19}},
    { 2, {0xff, 0x23}}, { 2, {0xfb, 0x01}}, { 2, {0x89, 0xa4}},
    { 2, {0xff, 0xe0}}, { 2, {0xfb, 0x01}}, { 2, {0xbb, 0x00}},
    { 2, {0xff, 0xf0}}, { 2, {0xfb, 0x01}}, { 2, {0xe6, 0x02}},
    { 2, {0xff, 0x27}}, { 2, {0xfb, 0x01}}, { 2, {0xd0, 0x33}}, { 2, {0xd1, 0x05}}, { 2, {0xde, 0x41}}, { 2, {0xdf, 0x00}},
    { 2, {0xff, 0x25}}, { 2, {0xfb, 0x01}}, { 2, {0x19, 0x1f}}, { 2, {0x1c, 0x10}},
    { 2, {0xff, 0x10}}, { 2, {0xfb, 0x01}},
    {10, {0x3b, 0x03, 0xe0, 0x1a, 0x04, 0x04, 0x00, 0x80, 0x36, 0xa1}},
    { 2, {0x60, 0x00}},
    { 3, {0x90, 0x03, 0x00}},
    {17, {0x91, 0xab, 0xa8, 0x00, 0x1e, 0xd2, 0x00, 0x00, 0x00, 0x03, 0x68, 0x00, 0x0c, 0x03, 0x97, 0x02, 0x17}},
    { 3, {0x92, 0x10, 0xf0}},
    { 3, {0xb2, 0x91, 0x80}},
    { 2, {0xb3, 0x40}},
};

static constexpr size_t kOnCommandCount = sizeof(kOnCommands) / sizeof(kOnCommands[0]);

// Off sequence MUST be sent in HS mode while video is still active (0x28, 20ms, 0x10, 120ms).
static constexpr bool kOffCommandsHsMode = true;
static constexpr uint16_t kDisplayOffDelayMs = 20;
static constexpr uint16_t kSleepInDelayMs = 120;
static constexpr uint16_t kSleepOutDelayMs = 120;
static constexpr uint16_t kDisplayOnDelayMs = 20;

} // namespace zhiyupanel
