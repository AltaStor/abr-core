# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import types
import unittest
from unittest.mock import PropertyMock

from pyVmomi import vim, vmodl

from python.srv.plugins.vcenter.vcenter import VCenterNode
from python.srv.plugins.vcenter.vcenter_hardware import reported_guest_network

G = vim.vm.GuestInfo
NET = vim.net


def _card(key: int, mac: str) -> object:
    label = f"Network adapter {key - 3999}"
    return vim.vm.device.VirtualVmxnet3(key=key, macAddress=mac, deviceInfo=vim.Description(label=label, summary="lan"))


def _addresses(*pairs: tuple[str, int]) -> list[object]:
    return [NET.IpConfigInfo.IpAddress(ipAddress=address, prefixLength=prefix) for address, prefix in pairs]


def _default_route(gateway: str, device: str) -> object:
    hop = NET.IpRouteConfigInfo.Gateway(ipAddress=gateway, device=device)
    return NET.IpRouteConfigInfo.IpRoute(network="0.0.0.0", prefixLength=0, gateway=hop)


def _stack(routes: list[object], dns: list[str]) -> object:
    return G.StackInfo(
        ipRouteConfig=NET.IpRouteConfigInfo(ipRoute=routes),
        dnsConfig=NET.DnsConfigInfo(dhcp=False, hostName="guest", domainName="", ipAddress=dns),
    )


def _vm(
    nics: list[object], stacks: list[object], *, power: str = "poweredOn", tools: str = "guestToolsRunning"
) -> object:
    runtime = types.SimpleNamespace(powerState=power, host=types.SimpleNamespace(name="esx-01"))
    summary = types.SimpleNamespace(name="web", guestFullName="Debian", numCpu=2, memorySizeMB=2048)
    devices = [_card(4000, "00:50:56:00:00:01"), _card(4001, "00:50:56:00:00:02")]
    return types.SimpleNamespace(
        summary=types.SimpleNamespace(config=summary, runtime=runtime),
        runtime=runtime,
        config=types.SimpleNamespace(
            instanceUuid="uuid-1",
            guestId="debian12_64Guest",
            firmware="efi",
            hardware=types.SimpleNamespace(device=devices),
            bootOptions=None,
        ),
        guest=types.SimpleNamespace(net=nics, ipStack=stacks, toolsRunningStatus=tools),
    )


class ReportedGuestNetworkTests(unittest.TestCase):
    def test_tools_in_windows_tell_everything_of_each_adapter(self) -> None:
        nic = G.NicInfo(
            deviceConfigId=4001,
            macAddress="00:50:56:00:00:02",
            ipConfig=NET.IpConfigInfo(
                ipAddress=_addresses(("fe80::1", 64), ("192.0.2.10", 24)),
                dhcp=NET.DhcpConfigInfo(ipv4=NET.DhcpConfigInfo.DhcpOptions(enable=True)),
            ),
            dnsConfig=NET.DnsConfigInfo(dhcp=True, hostName="web", domainName="", ipAddress=["192.0.2.2"]),
        )

        report = reported_guest_network(_vm([nic], [_stack([_default_route("192.0.2.1", "0")], ["192.0.2.2"])]))

        self.assertEqual(
            report,
            {
                "interfaces": [
                    {
                        "adapter": "Network adapter 2",
                        "mac": "00:50:56:00:00:02",
                        "name": None,
                        "dhcp": True,
                        "addresses": [{"address": "192.0.2.10", "prefix": 24}],
                        "gateways": ["192.0.2.1"],
                        "dns_servers": ["192.0.2.2"],
                    }
                ],
                "dns_servers": ["192.0.2.2"],
                "missing": None,
            },
        )

    def test_tools_in_linux_leave_dhcp_and_the_adapters_dns_servers_open(self) -> None:
        nic = G.NicInfo(deviceConfigId=4000, ipConfig=NET.IpConfigInfo(ipAddress=_addresses(("192.0.2.20", 24))))

        report = reported_guest_network(_vm([nic], [_stack([], ["192.0.2.2"])]))

        [interface] = report["interfaces"]
        self.assertEqual((interface["dhcp"], interface["gateways"], interface["dns_servers"]), (None, [], None))
        self.assertEqual(report["dns_servers"], ["192.0.2.2"])

    def test_a_gateway_goes_to_the_interface_its_route_counts_to(self) -> None:
        # The container bridge comes first and has no adapter of the VM, but it counts.
        nics = [
            G.NicInfo(deviceConfigId=-1, ipConfig=NET.IpConfigInfo(ipAddress=_addresses(("172.17.0.1", 16)))),
            G.NicInfo(deviceConfigId=4000, ipConfig=NET.IpConfigInfo(ipAddress=_addresses(("192.0.2.20", 24)))),
            G.NicInfo(deviceConfigId=4001, ipConfig=NET.IpConfigInfo(ipAddress=_addresses(("198.51.100.20", 24)))),
        ]

        report = reported_guest_network(_vm(nics, [_stack([_default_route("198.51.100.1", "2")], [])]))

        self.assertEqual(
            [(item["adapter"], item["gateways"]) for item in report["interfaces"]],
            [("Network adapter 1", []), ("Network adapter 2", ["198.51.100.1"])],
        )

    def test_a_guest_that_reports_nothing_says_why(self) -> None:
        for reason, vm in (
            ("vm_not_running", _vm([], [], power="poweredOff")),
            ("tools_not_running", _vm([], [], tools="guestToolsNotRunning")),
            ("nothing_reported", _vm([], [])),
        ):
            with self.subTest(reason):
                self.assertEqual(reported_guest_network(vm), {"interfaces": [], "dns_servers": None, "missing": reason})

    def test_a_vcenter_that_does_not_answer_does_not_fail_the_backup(self) -> None:
        for error in (vmodl.fault.ManagedObjectNotFound(), ConnectionResetError()):
            with self.subTest(type(error).__name__):
                vm = _vm([], [])
                kind = type("UnreadableVm", (types.SimpleNamespace,), {"guest": PropertyMock(side_effect=error)})
                unreadable = kind(summary=vm.summary, config=vm.config)
                self.assertEqual(reported_guest_network(unreadable)["missing"], "no_answer")


class RestoreMetadataTests(unittest.TestCase):
    def metadata(self, vm: object) -> dict[str, object]:
        node = VCenterNode("vc.local", "administrator", "secret")
        node._get_vm = lambda vm_name: vm  # type: ignore[method-assign]
        return node.get_vm_restore_metadata("web")

    def test_a_backup_records_the_notes_high_availability_and_the_guests_network(self) -> None:
        vm = _vm([G.NicInfo(deviceConfigId=4000)], [])
        vm.config.annotation = "Front end\nof the shop"
        vm.runtime.dasVmProtection = types.SimpleNamespace(dasProtected=True)

        metadata = self.metadata(vm)

        self.assertEqual((metadata["notes"], metadata["highly_available"]), ("Front end\nof the shop", True))
        self.assertEqual([item["adapter"] for item in metadata["guest_network"]["interfaces"]], ["Network adapter 1"])

    def test_a_vm_without_notes_on_a_host_without_ha_records_that_too(self) -> None:
        metadata = self.metadata(_vm([], [], power="poweredOff"))

        self.assertEqual((metadata["notes"], metadata["highly_available"]), ("", False))
        self.assertEqual(metadata["guest_network"]["missing"], "vm_not_running")


if __name__ == "__main__":
    unittest.main()
