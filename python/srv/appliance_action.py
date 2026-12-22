# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The command behind the menu items of the Appliance console.

The console runs it as the server's user and reads one line of JSON from it.
An error goes to stderr with the exit code 1, and the console shows its last line.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from python.srv.core import broker_client
from python.srv.core.console_protocol import CLOCK_CONFIRM, CLOCK_STATUS, socket_path

# The console stops a check after 10 seconds and the action itself after 50.
TIMEOUT_SECONDS = {CLOCK_STATUS: 8, CLOCK_CONFIRM: 40}


def _local_time(moment: str) -> str:
    return datetime.fromisoformat(moment).astimezone().strftime("%Y-%m-%d %H:%M")


def answer(operation: str, result: dict[str, Any]) -> dict[str, Any]:
    if operation == CLOCK_STATUS:
        return {"needed": bool(result["blocked"])}
    if not result["was_blocked"]:
        return {"ok": True, "message": "Time shift protection was not active. Nothing had to be reset."}
    confirmed = _local_time(result["server_time"])
    return {
        "ok": True,
        "message": f"Time shift protection is reset. The server time {confirmed} is confirmed, "
        "and retention deletes expired restore points again.",
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="appliance-action", description="Menu items of the Appliance console.")
    parser.add_argument("operation", choices=sorted(TIMEOUT_SECONDS))
    operation = parser.parse_args(argv).operation
    try:
        result = broker_client.call(socket_path(), operation, {}, timeout=TIMEOUT_SECONDS[operation])
    except broker_client.BrokerUnavailable as exc:
        print(f"The backup server cannot be reached, it may be stopped or still starting: {exc}", file=sys.stderr)
        return 1
    except broker_client.BrokerRefused as exc:
        print(f"The backup server refused: {exc.message}", file=sys.stderr)
        return 1
    print(json.dumps(answer(operation, result)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
