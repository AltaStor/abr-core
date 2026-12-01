# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from python.cli.commands.inventory_commands import (
    INVENTORY_SCAN_TIMEOUT_SECONDS,
    INVENTORY_SETUP_TIMEOUT_SECONDS,
    InventoryCommands,
)
from python.cli.parsing.parser_builder import build_parser

RECORD = {"id": "inv-1", "name": "pve", "type": "proxmox-ve", "endpoint": "pve.example", "status": "available"}


class InventorySetupWaitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.parser = build_parser()
        self.command = InventoryCommands()
        environment = patch.dict(os.environ, {"ABR_INVENTORY_PASSWORD": "placeholder"})
        environment.start()
        self.addCleanup(environment.stop)
        printed = patch("python.cli.cli_context.CliContext.print_output")
        printed.start()
        self.addCleanup(printed.stop)

    def _args(self, *argv: str):
        return self.parser.parse_args(["--base-url", "http://127.0.0.1:8000", *argv])

    def test_the_setup_wait_matches_a_rescan(self) -> None:
        self.assertEqual(INVENTORY_SETUP_TIMEOUT_SECONDS, INVENTORY_SCAN_TIMEOUT_SECONDS)
        self.assertEqual(INVENTORY_SETUP_TIMEOUT_SECONDS, 900)

    @patch("python.cli.api.client.AltaStorApiClient.post", return_value=RECORD)
    def test_add_waits_for_the_setup(self, post) -> None:
        args = self._args(
            "inventory", "add", "--name", "pve", "--type", "proxmox-ve", "--address", "pve.example",
            "--username", "root@pam",
        )

        self.assertEqual(self.command.add(args), 0)

        post.assert_called_once()
        self.assertEqual(post.call_args.args[0], "api/v1/inventories")
        self.assertEqual(post.call_args.kwargs["timeout"], INVENTORY_SETUP_TIMEOUT_SECONDS)
        self.assertEqual(post.call_args.kwargs["json"]["password"], "placeholder")
        self.assertEqual(post.call_args.kwargs["json"]["type"], "proxmox-ve")

    @patch("python.cli.api.client.AltaStorApiClient.post", return_value=RECORD)
    def test_add_of_every_type_waits_alike(self, post) -> None:
        for kind in ("vsphere", "hyper-v", "proxmox-ve"):
            with self.subTest(kind=kind):
                post.reset_mock()
                args = self._args(
                    "inventory", "add", "--name", "inv", "--type", kind, "--address", "host.example",
                    "--username", "user",
                )
                self.command.add(args)
                self.assertEqual(post.call_args.kwargs["timeout"], INVENTORY_SETUP_TIMEOUT_SECONDS)

    @patch("python.cli.api.client.AltaStorApiClient.patch", return_value=RECORD)
    @patch("python.cli.api.client.AltaStorApiClient.get", return_value={"items": [RECORD]})
    def test_edit_with_the_root_password_waits_for_the_setup(self, get, patch_call) -> None:
        args = self._args("inventory", "edit", "--name", "pve", "--password")

        self.assertEqual(self.command.edit(args), 0)

        patch_call.assert_called_once()
        self.assertEqual(patch_call.call_args.args[0], "api/v1/inventories/inv-1")
        self.assertEqual(patch_call.call_args.kwargs["timeout"], INVENTORY_SETUP_TIMEOUT_SECONDS)
        self.assertEqual(patch_call.call_args.kwargs["json"], {"password": "placeholder"})

    @patch("python.cli.api.client.AltaStorApiClient.patch", return_value=RECORD)
    @patch("python.cli.api.client.AltaStorApiClient.get", return_value={"items": [RECORD]})
    def test_an_edit_that_finds_no_inventory_sends_nothing(self, get, patch_call) -> None:
        args = self._args("inventory", "edit", "--name", "missing", "--address", "other.example")

        with self.assertRaisesRegex(ValueError, "Inventory not found: missing"):
            self.command.edit(args)

        patch_call.assert_not_called()

    @patch("python.cli.api.client.AltaStorApiClient.post", return_value=RECORD)
    @patch("python.cli.api.client.AltaStorApiClient.get", return_value={"items": [RECORD]})
    def test_rescan_keeps_its_wait(self, get, post) -> None:
        self.command.rescan(self._args("inventory", "rescan", "--name", "pve"))

        self.assertEqual(post.call_args.kwargs["timeout"], INVENTORY_SCAN_TIMEOUT_SECONDS)


if __name__ == "__main__":
    unittest.main()
