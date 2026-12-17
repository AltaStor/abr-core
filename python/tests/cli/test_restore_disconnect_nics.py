# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import io
import unittest
from contextlib import redirect_stdout

from python.cli.cli_context import CliContext
from python.cli.cli_output_renderer import CliOutputRenderer
from python.cli.parsing.parser_builder import AltaStorParserBuilder
from python.cli.services.restore_service import RestoreService
from python.srv.services.engine import restore_request

NEW_VM = [
    "restore", "start", "--restore-point", "rp-1", "--new-name", "copy-01",
    "--target-inventory", "lab", "--target-host", "host-01", "--datastore", "ds-01",
]


class DisconnectNicsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.parser = AltaStorParserBuilder().build()
        context = CliContext(base_url="http://example.test", output="json", api_client=None, output_renderer=CliOutputRenderer())
        self.service = RestoreService(context)

    def _payload(self, *extra: str) -> dict:
        return self.service.build_start_payload(self.parser.parse_args([*NEW_VM, *extra]))

    def test_disconnect_nics_sends_connect_nics_false(self) -> None:
        self.assertIs(self._payload("--disconnect-nics")["connect_nics"], False)

    def test_without_the_option_the_request_does_not_carry_the_field(self) -> None:
        self.assertNotIn("connect_nics", self._payload())

    def test_it_goes_along_with_network_mappings_and_power_on(self) -> None:
        payload = self._payload("--disconnect-nics", "--network-map", "Prod=Lab", "--nic-network", "net1=vmbr1", "--power-on")

        self.assertIs(payload["connect_nics"], False)
        self.assertEqual(payload["network_map"], ["Prod=Lab"])
        self.assertEqual(payload["nic_network_map"], ["net1=vmbr1"])
        self.assertIs(payload["power_on"], True)

    def test_an_in_place_restore_refuses_it(self) -> None:
        args = self.parser.parse_args(["restore", "start", "--restore-point", "rp-1", "--in-place", "--force", "--disconnect-nics"])

        with self.assertRaisesRegex(ValueError, "--disconnect-nics is for a restore as a new VM, not for --in-place"):
            self.service.build_start_payload(args)

    def test_an_in_place_restore_without_it_is_unchanged(self) -> None:
        args = self.parser.parse_args(["restore", "start", "--restore-point", "rp-1", "--in-place", "--force"])

        self.assertEqual(
            self.service.build_start_payload(args),
            {"point_id": "rp-1", "restore_mode": "in_place", "power_on": False, "force": True},
        )

    def test_the_help_names_the_option(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out), self.assertRaises(SystemExit):
            self.parser.parse_args(["restore", "start", "--help"])

        self.assertIn("--disconnect-nics", out.getvalue())
        self.assertIn("not with --in-place", " ".join(out.getvalue().split()))

    def test_the_server_reads_the_flat_field_the_cli_sends(self) -> None:
        point = {"id": "rp-1"}

        self.assertIs(restore_request._normalize_restore_request_payload({**self._payload("--disconnect-nics")}, point)["connect_nics"], False)
        self.assertIs(restore_request._normalize_restore_request_payload({**self._payload()}, point)["connect_nics"], True)


if __name__ == "__main__":
    unittest.main()
