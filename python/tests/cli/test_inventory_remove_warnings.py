# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from python.cli.parsing.parser_builder import AltaStorParserBuilder

INVENTORY_ID = "6f8c47df-8896-45ea-8867-59d6777da95f"
LEFT = (
    "Could not remove AltaStor's API token and SSH key from the Proxmox VE cluster (pve-1: root@192.0.2.11:22 refused "
    "AltaStor's SSH key: Authentication failed). Remove the token abr@pve!altastor-6f8c47df8896 and the root SSH key "
    f"marked {INVENTORY_ID} by hand"
)


class _FakeResponse:
    def __init__(self, payload: dict[str, object]) -> None:
        self._payload = payload
        self.status_code = 200
        self.content = b"{}"
        self.headers: dict[str, str] = {}

    def json(self) -> dict[str, object]:
        return self._payload

    def raise_for_status(self) -> None:
        return None


class InventoryRemoveWarningsCliTests(unittest.TestCase):
    def _run(self, answer: dict[str, object], output: str = "table") -> tuple[str, str, list[str]]:
        args = AltaStorParserBuilder().build().parse_args(
            ["--base-url", "http://example.test", "--output", output, "inventory", "remove", "--id", INVENTORY_ID]
        )
        calls: list[str] = []

        def fake_request(method, url, **kwargs):
            calls.append(f"{method} {url}")
            return _FakeResponse(answer)

        stdout, stderr = io.StringIO(), io.StringIO()
        with patch("python.cli.api.client.requests.Session.request", side_effect=fake_request), redirect_stdout(
            stdout
        ), redirect_stderr(stderr):
            self.assertEqual(args.handler(args), 0)
        return stdout.getvalue(), stderr.getvalue(), calls

    def test_what_the_server_left_on_the_cluster_is_a_warning(self) -> None:
        stdout, stderr, calls = self._run({"id": INVENTORY_ID, "removed": True, "warnings": [LEFT]})

        self.assertEqual(calls, [f"DELETE http://example.test/api/v1/inventories/{INVENTORY_ID}"])
        self.assertIn("REMOVED", stdout)
        self.assertNotIn("by hand", stdout)
        self.assertEqual(stderr.strip(), f"Warning: {LEFT}")

    def test_each_warning_has_a_line_of_its_own(self) -> None:
        _stdout, stderr, _calls = self._run({"id": INVENTORY_ID, "removed": True, "warnings": ["first", "second"]})

        self.assertEqual(stderr.splitlines(), ["Warning: first", "Warning: second"])

    def test_json_keeps_the_warnings_as_data(self) -> None:
        stdout, stderr, _calls = self._run({"id": INVENTORY_ID, "removed": True, "warnings": [LEFT]}, output="json")

        self.assertEqual(json.loads(stdout)["warnings"], [LEFT])
        self.assertEqual(stderr.strip(), f"Warning: {LEFT}")

    def test_a_clean_removal_shows_no_warning(self) -> None:
        stdout, stderr, _calls = self._run({"id": INVENTORY_ID, "removed": True})

        self.assertIn("True", stdout)
        self.assertEqual(stderr, "")


if __name__ == "__main__":
    unittest.main()
