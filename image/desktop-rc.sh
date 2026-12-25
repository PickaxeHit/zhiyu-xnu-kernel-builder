#!/bin/sh
# SPDX-License-Identifier: BSD-2-Clause-Patent
set -eu
exec /bin/sh /opt/zhiyu/libexec/zhiyu-state.sh --watch </dev/null >/dev/console 2>&1
