# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import atexit
import os
import signal
import sys


def _stopped(exc: KeyboardInterrupt) -> int:
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    message = str(exc) if type(exc) is not KeyboardInterrupt and str(exc) else "Stopped."
    try:
        sys.stdout.flush()
    except (OSError, ValueError):
        pass
    try:
        sys.stderr.write(message + "\n")
        sys.stderr.flush()
    except (OSError, ValueError):
        pass
    atexit._run_exitfuncs()
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    os.kill(os.getpid(), signal.SIGINT)
    return 128 + signal.SIGINT


def main(argv: list[str] | None = None) -> int:
    try:
        from .abr_cli import main as _main_impl

        return _main_impl(argv)
    except KeyboardInterrupt as exc:
        return _stopped(exc)


if __name__ == "__main__":
    raise SystemExit(main())
