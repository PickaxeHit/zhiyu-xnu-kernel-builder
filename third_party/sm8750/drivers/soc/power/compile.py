#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Compile the board's PMIC GLINK battery and USB-C observer."""
import json
from pathlib import Path
import runpy
import tomllib

repo = Path('/project')
work = Path('/build/power')
work.mkdir(exist_ok=True)
here = Path(__file__).resolve().parent
board = tomllib.loads((repo/'boards/zhiyu/board.toml').read_text())['power']
if board['battery_layout'] != 'oplus' or not 1 <= board['ucsi_connector'] <= 127:
    raise ValueError('Unsupported battery layout or UCSI connector')
(work/'ZhiyuPowerBoard.h').write_text(
    '// SPDX-License-Identifier: BSD-2-Clause-Patent\n'
    f'#define ZHIYU_PMIC_CHANNEL {json.dumps(board["glink_channel"])}\n'
    f'#define ZHIYU_UCSI_CONNECTOR {board["ucsi_connector"]}\n'
    f'#define ZHIYU_FIXED_PD_MV {board["fixed_pd_mv"]}\n'
    f'#define ZHIYU_PD_INPUT_MAX_UA {board["fixed_pd_max_input_ua"]}\n'
    f'#define ZHIYU_PUMP_SOURCE_5V_UA {board["pump_source_5v_input_ua"]}\n'
    f'#define ZHIYU_OTG_BOOST_MA {board["otg_boost_ma"]}\n')
drivers = runpy.run_path(str(repo/'tools/build-support/drivers.py'))
drivers['compile_driver']('ZhiyuPower',
    [here/'ZhiyuPower.cpp', here/'AppleSMCBridge.cpp', here/'PowerSource.cpp', here/'protocol/BatteryBattmgr.c',
     here/'Sm8750Power/PortEvents.c'],
    [here, here/'protocol', work, here/'Sm8750Power'],
    descriptor=here/'ZhiyuPower.json')
