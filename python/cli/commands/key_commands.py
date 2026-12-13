# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""abr backup key add and abr job key add: keys given back to encrypted restore points that have none."""

from __future__ import annotations

import argparse
import os
import sys
from typing import Any

from ..compact_help_formatter import CompactHelpFormatter
from ..errors import CliStructuredError
from ..exit_codes import INVALID_STATE, INVALID_USAGE
from ..parsing.secret_arguments import ENCRYPTION_KEY_ENV_VAR, read_secret
from ..progress_watch import run_with_elapsed_indicator
from .base import CommandDependencies

KEY_CHECK_TIMEOUT_SECONDS = 21600


def add_key_parser(commands: Any, group: str, help_text: str, examples: str) -> argparse.ArgumentParser:
    """The "key add" command of a command group, ready for its selector."""
    key = commands.add_parser(
        "key", help=help_text, description=help_text, formatter_class=CompactHelpFormatter
    )
    key_commands = key.add_subparsers(dest="key_command", required=True)
    add = key_commands.add_parser(
        "add",
        help=help_text,
        description=(
            f"{help_text}\n\n"
            "As after a rebuild of the catalog, each encrypted restore point without a key is tried with every key "
            "given, on its first stored chunk. A point a key opens keeps it, encrypted with the server's credential "
            f"key; a point no key opens is named. Without --encryption-key the key is read from {ENCRYPTION_KEY_ENV_VAR}, "
            "or keys are prompted for one after another until an empty line.\n\n"
            f"Examples:\n{examples}"
        ),
        formatter_class=CompactHelpFormatter,
    )
    add.add_argument(
        "--encryption-key",
        dest="encryption_keys",
        action="append",
        metavar="VALUE",
        help=(
            "A key to try, repeatable. A value typed after the flag is visible to every local user (ps, /proc) while "
            f"the command runs and stays in the shell history; use {ENCRYPTION_KEY_ENV_VAR} or the prompt instead"
        ),
    )
    return add


def _read_keys(given: list[str] | None) -> list[str]:
    keys = [key for key in given or [] if key]
    if not keys and os.environ.get(ENCRYPTION_KEY_ENV_VAR):
        keys = [os.environ[ENCRYPTION_KEY_ENV_VAR]]
    while not given and not os.environ.get(ENCRYPTION_KEY_ENV_VAR):
        try:
            key = read_secret("Encryption key (empty to finish): ")
        except EOFError:
            break
        if not key:
            break
        keys.append(key)
    if not keys:
        raise CliStructuredError(
            code="invalid_argument",
            message=f"No encryption key provided; set {ENCRYPTION_KEY_ENV_VAR} or run interactively",
            exit_code=INVALID_USAGE,
        )
    return keys


def post_keys(args: argparse.Namespace, path: str) -> int:
    deps = CommandDependencies(args)
    payload = {"encryption_keys": _read_keys(getattr(args, "encryption_keys", None))}
    result = run_with_elapsed_indicator(
        lambda: deps.context.api_client.post(path, json=payload, timeout=KEY_CHECK_TIMEOUT_SECONDS),
        label="Trying the keys",
    )
    if deps.context.output != "table":
        deps.context.print_output(result)
    else:
        _print_key_report(result)
    return INVALID_STATE if result.get("unmatched_count") or result.get("errors_count") else 0


def _print_key_report(report: dict[str, Any]) -> None:
    print(
        f"{report.get('keyed_count', 0)} of {report.get('restore_points', 0)} restore point(s) got their key, "
        f"{report.get('already_keyed', 0)} had one"
    )
    numbers: dict[int, int] = {}
    for item in report.get("keyed") or []:
        numbers[item.get("key")] = numbers.get(item.get("key"), 0) + 1
    for number, count in sorted(numbers.items()):
        print(f"  key {number} opens {count} restore point(s)")
    for point_id in report.get("unmatched") or []:
        print(f"No key given opens restore point {point_id}", file=sys.stderr)
    for item in report.get("errors") or []:
        print(f"Restore point {item.get('restore_point_id')} cannot be read: {item.get('message')}", file=sys.stderr)
    if report.get("needs_current_key"):
        print(
            f"Job {report.get('job_name')} still needs the key of its next backups: give it with "
            "abr job edit --set-encryption --encryption-key"
        )
