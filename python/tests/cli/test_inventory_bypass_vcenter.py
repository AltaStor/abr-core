# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import io
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from python.cli.parsing.parser_builder import build_parser

ADD = ["inventory", "add", "--name", "esx", "--type", "vsphere", "--address", "192.0.2.20", "--username", "root", "--password", "p"]
WARNING = "This ESXi host is managed by vCenter 192.0.2.10 and is reached directly only because --bypass-vcenter was given"


class BypassVcenterCliTests(unittest.TestCase):
    def _run(self, argv: list[str], method: str, answer: dict) -> tuple[dict, str]:
        args = build_parser().parse_args(["--base-url", "http://127.0.0.1:8000", "--output", "json", *argv])
        errors = io.StringIO()
        with (
            patch(f"python.cli.api.client.AltaStorApiClient.{method}", return_value=answer) as call,
            redirect_stdout(io.StringIO()),
            redirect_stderr(errors),
        ):
            args.handler(args)
        return call.call_args.kwargs.get("json") or {}, errors.getvalue()

    def test_inventory_add_sends_the_flag_only_when_it_is_given(self) -> None:
        sent, _ = self._run([*ADD, "--bypass-vcenter"], "post", {"id": "inv-1"})
        self.assertIs(sent["bypass_vcenter"], True)

        sent, _ = self._run(ADD, "post", {"id": "inv-1"})
        self.assertNotIn("bypass_vcenter", sent)

    def test_inventory_add_prints_the_servers_warning(self) -> None:
        _, errors = self._run([*ADD, "--bypass-vcenter"], "post", {"id": "inv-1", "warnings": [WARNING]})

        self.assertEqual(errors.strip(), f"Warning: {WARNING}")

    def test_inventory_test_prints_the_servers_warning(self) -> None:
        answer = {"id": "inv-1", "status": "success", "message": "Connection successful", "warnings": [WARNING]}

        _, errors = self._run(["inventory", "test", "--id", "inv-1"], "post", answer)

        self.assertEqual(errors.strip(), f"Warning: {WARNING}")


if __name__ == "__main__":
    unittest.main()
