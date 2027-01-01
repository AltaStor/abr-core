# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import unittest

from python.srv.plugins import guest_network


class GuestNetworkTests(unittest.TestCase):
    """The shape in which every platform records what it was told."""

    def test_a_mac_address_is_read_however_a_platform_writes_it(self) -> None:
        for value in ("00155D0C1C50", "00-15-5D-0C-1C-50", "00:15:5d:0c:1c:50"):
            with self.subTest(value):
                self.assertEqual(guest_network.mac_address(value), "00:15:5d:0c:1c:50")
        for value in (None, "", "000000000000", "00:15:5d", "no address"):
            with self.subTest(value):
                self.assertIsNone(guest_network.mac_address(value))

    def test_a_mask_becomes_a_prefix_length(self) -> None:
        masks = (23, "23", "/64", "255.255.254.0", "0.0.0.0", 0, "", None, "255.0.255.0", "wide")
        self.assertEqual(
            [guest_network.prefix_length(mask) for mask in masks], [23, 23, 64, 23, 0, 0, None, None, None, None]
        )

    def test_addresses_the_guest_made_up_itself_are_left_out(self) -> None:
        interface = guest_network.interface(
            adapter="net0",
            mac="bc:24:11:00:00:01",
            addresses=[
                ("fe80::1%eth0", 64),
                ("169.254.7.9", 16),
                ("127.0.0.1", 8),
                ("192.0.2.10", "255.255.255.0"),
                ("2001:db8::10", 64),
                ("not an address", 24),
            ],
        )

        self.assertEqual(
            interface["addresses"], [{"address": "192.0.2.10", "prefix": 24}, {"address": "2001:db8::10", "prefix": 64}]
        )

    def test_what_is_not_told_differs_from_none_at_all(self) -> None:
        untold = guest_network.interface(adapter="net0", mac=None)
        self.assertEqual((untold["dhcp"], untold["gateways"], untold["dns_servers"]), (None, None, None))

        told = guest_network.interface(
            adapter="net0", mac=None, dhcp=False, gateways=[], dns_servers=["192.0.2.1%eth0", "192.0.2.1"]
        )
        self.assertEqual((told["dhcp"], told["gateways"], told["dns_servers"]), (False, [], ["192.0.2.1"]))

    def test_a_report_without_interfaces_says_why(self) -> None:
        interface = guest_network.interface(adapter="net0", mac=None)

        self.assertIsNone(guest_network.report([interface], guest_network.TOOLS_NOT_RUNNING)["missing"])
        self.assertEqual(guest_network.report([], guest_network.AGENT_OFF)["missing"], "agent_off")
        self.assertEqual(guest_network.report([])["missing"], "nothing_reported")


if __name__ == "__main__":
    unittest.main()
