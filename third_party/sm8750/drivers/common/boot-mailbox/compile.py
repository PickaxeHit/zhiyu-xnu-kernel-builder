#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Compile ErhaiBootMailbox against the pinned XNU build."""
from pathlib import Path
import runpy

here = Path(__file__).resolve().parent
drivers = runpy.run_path('/project/tools/build-support/drivers.py')
drivers['compile_driver'](
    'ErhaiBootMailbox',
    [here / 'ErhaiBootMailbox.cpp'],
    [here, drivers['INCLUDE']],
    ['U:TARGET_OS_OSX', 'TARGET_OS_OSX=1'],
    descriptor=here / 'ErhaiBootMailbox.json',
)
