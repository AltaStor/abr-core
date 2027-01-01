# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import unittest
from pathlib import Path
from typing import Any

from python.srv.plugins.hyperv import hyperv
from python.srv.plugins.hyperv.hyperv import HyperVNode, reported_guest_network

SCRIPT = Path(hyperv.__file__).resolve().parent / "scripts" / "vm_config.ps1"
ADAPTER = "AD2B7C5E-0000-4000-8000-000000000001"


def _config(**changes: Any) -> dict[str, Any]:
    adapter = {"label": "Network Adapter", "adapter_id": ADAPTER, "mac": "00155D000001"}
    return {
        "name": "web",
        "power_state": "Running",
        "guest_os": "Debian GNU/Linux 13",
        "network_adapters": [adapter],
        **changes,
    }


def _row(**changes: Any) -> dict[str, Any]:
    return {
        "adapter_id": ADAPTER.lower(),
        "dhcp": True,
        "addresses": ["192.0.2.10", "fe80::215:5dff:fe00:1"],
        "subnets": ["255.255.254.0", "/64"],
        "gateways": ["192.0.2.1"],
        "dns_servers": ["192.0.2.2%eth0"],
        **changes,
    }


class ReportedGuestNetworkTests(unittest.TestCase):
    def test_the_guests_answer_comes_under_the_label_of_its_adapter(self) -> None:
        self.assertEqual(
            reported_guest_network(_config(), [_row(), _row(adapter_id="an adapter removed meanwhile")]),
            {
                "interfaces": [
                    {
                        "adapter": "Network Adapter",
                        "mac": "00:15:5d:00:00:01",
                        "name": None,
                        "dhcp": True,
                        "addresses": [{"address": "192.0.2.10", "prefix": 23}],
                        "gateways": ["192.0.2.1"],
                        "dns_servers": ["192.0.2.2"],
                    }
                ],
                "dns_servers": None,
                "missing": None,
            },
        )

    def test_only_windows_is_believed_when_it_says_no_dhcp(self) -> None:
        for guest_os, expected in (
            ("Windows Server 2025 Standard", False),
            ("Debian GNU/Linux 13", None),
            (None, None),
        ):
            with self.subTest(guest_os):
                report = reported_guest_network(_config(guest_os=guest_os), [_row(dhcp=False)])
                self.assertIs(report["interfaces"][0]["dhcp"], expected)

    def test_an_address_without_its_mask_is_kept(self) -> None:
        report = reported_guest_network(
            _config(), [_row(addresses=["192.0.2.10", "2001:db8::10"], subnets=["255.255.254.0"])]
        )

        self.assertEqual(
            report["interfaces"][0]["addresses"],
            [{"address": "192.0.2.10", "prefix": 23}, {"address": "2001:db8::10", "prefix": None}],
        )

    def test_a_guest_that_reports_nothing_says_why(self) -> None:
        self.assertEqual(reported_guest_network(_config(power_state="Off"), [_row()])["missing"], "vm_not_running")
        for nothing in ([], None):
            with self.subTest(nothing):
                self.assertEqual(reported_guest_network(_config(), nothing)["missing"], "nothing_reported")


class RestoreMetadataTests(unittest.TestCase):
    def test_a_backup_records_the_guests_network_in_the_common_shape_only(self) -> None:
        node = HyperVNode("hv.local", "CORP\\svc", "secret")
        node._run_vm_script = lambda vm_name, script, args: [_config(guest_interfaces=[_row()])]  # type: ignore[method-assign]

        metadata = node.get_vm_restore_metadata("web")

        self.assertNotIn("guest_interfaces", metadata)
        self.assertEqual(metadata["guest_network"]["interfaces"][0]["adapter"], "Network Adapter")

    def test_the_script_asks_a_running_guest_by_path_not_by_a_slow_query(self) -> None:
        script = SCRIPT.read_text(encoding="utf-8")

        self.assertLess(script.index("if ([string]$vm.State -eq 'Running')"), script.index("[wmi]"))
        self.assertIn(":Msvm_GuestNetworkAdapterConfiguration.InstanceID=", script)
        self.assertNotIn("-ClassName Msvm_GuestNetworkAdapterConfiguration", script)


if __name__ == "__main__":
    unittest.main()
