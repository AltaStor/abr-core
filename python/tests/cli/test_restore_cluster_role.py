# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import unittest

from python.cli.cli_context import CliContext
from python.cli.cli_output_renderer import CliOutputRenderer
from python.cli.parsing.parser_builder import AltaStorParserBuilder
from python.cli.services.restore_service import RestoreService
from python.srv.services.engine import restore_request

NEW_VM = [
    "restore", "start", "--restore-point", "rp-1", "--new-name", "copy-01",
    "--target-inventory", "lab", "--target-host", "host-01", "--datastore", "ds-01",
]
IN_PLACE = ["restore", "start", "--restore-point", "rp-1", "--in-place", "--force"]


class ClusterRoleOptionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.parser = AltaStorParserBuilder().build()
        context = CliContext(base_url="http://example.test", output="json", api_client=None, output_renderer=CliOutputRenderer())
        self.service = RestoreService(context)

    def _payload(self, *extra: str) -> dict:
        return self.service.build_start_payload(self.parser.parse_args([*NEW_VM, *extra]))

    def test_each_flag_asks_for_its_choice(self) -> None:
        self.assertIs(self._payload("--cluster-role")["cluster_role"], True)
        self.assertIs(self._payload("--no-cluster-role")["cluster_role"], False)

    def test_without_a_flag_the_server_decides(self) -> None:
        self.assertNotIn("cluster_role", self._payload())

    def test_the_two_flags_exclude_each_other(self) -> None:
        with self.assertRaises(SystemExit):
            self.parser.parse_args([*NEW_VM, "--cluster-role", "--no-cluster-role"])

    def test_an_in_place_restore_refuses_them(self) -> None:
        for flag in ("--cluster-role", "--no-cluster-role"):
            with self.subTest(flag=flag), self.assertRaisesRegex(ValueError, "are for a restore as a new VM"):
                self.service.build_start_payload(self.parser.parse_args([*IN_PLACE, flag]))

    def test_the_server_keeps_true_false_and_no_choice_apart(self) -> None:
        point = {"id": "rp-1"}

        def normalized(*extra: str):
            return restore_request._normalize_restore_request_payload({**self._payload(*extra)}, point)["cluster_role"]

        chosen = (normalized("--cluster-role"), normalized("--no-cluster-role"), normalized())
        self.assertEqual(chosen, (True, False, None))


if __name__ == "__main__":
    unittest.main()
