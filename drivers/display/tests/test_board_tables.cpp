// SPDX-License-Identifier: BSD-2-Clause-Patent
#include <assert.h>
#include <stdio.h>
#include "../Nt36526Panel.h"
#include "../../gpu/ZhiyuStockFirmware.h"
#include "../../audio/Aw88480Tables.h"

int main() {
    // 1. Panel & DSC invariants
    assert(zhiyupanel::kActiveWidth == 3504u);
    assert(zhiyupanel::kActiveHeight == 2190u);
    assert(zhiyupanel::kDsc.bpc == 10u);
    assert(zhiyupanel::kDsc.bpp == 8u);
    assert(zhiyupanel::kDsc.sliceWidth * zhiyupanel::kDsc.slicesPerLink * 2u == zhiyupanel::kActiveWidth);
    assert(zhiyupanel::kActiveHeight % zhiyupanel::kDsc.sliceHeight == 0u);
    assert(zhiyupanel::kDsc.firstLineBpgOffset == 13u);
    assert(zhiyupanel::kDsc.rcRange0MaxQp == 8u);
    assert(zhiyupanel::kDsc.sendPpsBeforeSleepOut);
    assert(zhiyupanel::kOffCommandsHsMode);
    assert(zhiyupanel::kModeCount == 4u);
    assert(zhiyupanel::kModes[0].hz == 120u);
    // 60 Hz DFPS keeps the exact 120 Hz pixel clock
    assert(zhiyupanel::kModes[3].pixelClockKhz() == zhiyupanel::kModes[0].pixelClockKhz());
    assert(zhiyupanel::kOnCommandCount > 30u);

    // 2. GPU firmware table invariants
    assert(zhiyugpu::kGpuChipId == 0xffff44050001ULL);
    assert(zhiyugpu::kFileCount == 4u);
    assert(zhiyugpu::kFiles[3].length == 12088u);
    assert(zhiyugpu::kFiles[3].digest[0] == 0x55u && zhiyugpu::kFiles[3].digest[1] == 0x55u);

    // 3. Quad AW88480 ACF table invariants
    for (unsigned i = 0; i < 4u; ++i) {
        assert(zhiyuaudio::kMusicChannels[i].channel == i);
        assert(zhiyuaudio::kMusicChannels[i].regCount > 50u);
        assert(zhiyuaudio::kMusicChannels[i].regs != nullptr);
    }
    assert(zhiyuaudio::kMusicChannels[0].i2cAddr == 0x35u && zhiyuaudio::kMusicChannels[0].resetGpio == 128u);
    assert(zhiyuaudio::kMusicChannels[1].i2cAddr == 0x34u && zhiyuaudio::kMusicChannels[1].resetGpio == 106u);
    assert(zhiyuaudio::kMusicChannels[2].i2cAddr == 0x36u && zhiyuaudio::kMusicChannels[2].resetGpio == 120u);
    assert(zhiyuaudio::kMusicChannels[3].i2cAddr == 0x37u && zhiyuaudio::kMusicChannels[3].resetGpio == 108u);

    printf("PASS: test_board_tables (panel=%ux%u, gpu_files=%zu, aw88480_ch0_regs=%zu)\n",
           zhiyupanel::kActiveWidth, zhiyupanel::kActiveHeight,
           zhiyugpu::kFileCount, zhiyuaudio::kMusicChannels[0].regCount);
    return 0;
}
