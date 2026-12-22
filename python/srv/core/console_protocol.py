# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""What the server and the command of the Appliance console agree on: the socket and the operations on it."""

from __future__ import annotations

import os

SOCKET_ENV = "ABR_CONSOLE_SOCKET"
DEFAULT_SOCKET = "/run/altastor-backup/console.sock"

CLOCK_STATUS = "clock-status"
CLOCK_CONFIRM = "clock-confirm"


def socket_path() -> str:
    return os.environ.get(SOCKET_ENV, "").strip() or DEFAULT_SOCKET
