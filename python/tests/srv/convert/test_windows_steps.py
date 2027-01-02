# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""What the steps change in a Windows guest, on one in memory."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any

from python.srv.convert import (
    first_boot,
    payloads,
    profiles,
    registry,
    steps,
    windows_boot,
    windows_files,
    windows_network,
    windows_tools,
)
from python.srv.flr.worker import WorkerError
from python.tests.srv.convert.windows_guest import (
    EFI_PARTITION,
    SYSTEM_PARTITION,
    WindowsGuest,
    context_of,
    control_sets,
    program,
)

DRIVERS = "/Windows/System32/drivers"
FOLDER = "/ProgramData/AltaStor/FirstBoot"
SERVICES = "ControlSet001\\Services"


def service(name: str, start: int, file: str | None = None) -> dict[str, dict[str, Any]]:
    """The key of a service in both control sets. file is its ImagePath."""
    return control_sets(f"Services\\{name}", {"Start": start, **({"ImagePath": file} if file else {})})


class BootTests(unittest.TestCase):
    def test_a_driver_of_windows_starts_with_it_in_every_control_set(self) -> None:
        keys = service("LSI_SAS", 3) | control_sets("Services\\LSI_SAS\\StartOverride", {"0": 3})
        g = WindowsGuest({f"{DRIVERS}/lsi_sas.sys": b""}, keys)
        windows_boot.prepare_boot(context_of(g, "hyper-v", "vsphere", controller="lsi-sas"))

        for control_set in ("ControlSet001", "ControlSet002"):
            self.assertEqual(g.values("SYSTEM", f"{control_set}\\Services\\LSI_SAS"), {"Start": 0})
            self.assertIsNone(g.values("SYSTEM", f"{control_set}\\Services\\LSI_SAS\\StartOverride"))

    def test_a_driver_that_windows_lacks_is_named(self) -> None:
        for keys in ({"SYSTEM\\Select": {"Current": 1}}, service("pvscsi", 0)):
            with self.subTest(keys=len(keys)), self.assertRaisesRegex(WorkerError, "no driver pvscsi.* on VMware"):
                windows_boot.prepare_boot(
                    context_of(WindowsGuest(keys=keys), "hyper-v", "vsphere", controller="pvscsi")
                )

    def test_the_virtio_driver_is_put_in_place(self) -> None:
        g = WindowsGuest(keys=control_sets("Services\\Disk", {"Start": 0}))
        with tempfile.TemporaryDirectory() as folder:
            local = Path(folder, "payload/drivers/vioscsi/vioscsi.sys")
            local.parent.mkdir(parents=True)
            local.write_bytes(b"driver")
            context = context_of(g, folder=folder)
            windows_boot.prepare_boot(context)

        self.assertEqual(g.files[f"{DRIVERS}/vioscsi.sys"], b"driver")
        self.assertEqual(g.who_may_change(f"{DRIVERS}/vioscsi.sys"), "protected")
        driver = g.values("SYSTEM", "ControlSet002\\Services\\vioscsi")
        self.assertEqual((driver["Start"], driver["ImagePath"]), (0, "system32\\drivers\\vioscsi.sys"))
        device = "DriverDatabase\\DeviceIds\\PCI\\VEN_1AF4&DEV_1048&SUBSYS_11001AF4&REV_01"
        self.assertIn("abr_vioscsi.inf", g.values("SYSTEM", device))
        self.assertIn("added the driver vioscsi 0.1.302, which starts with Windows", context.changes)

    def test_a_virtio_driver_that_windows_has_is_kept(self) -> None:
        g = WindowsGuest({f"{DRIVERS}/vioscsi.sys": b"its own"}, service("vioscsi", 4))
        windows_boot.prepare_boot(context_of(g))

        self.assertEqual(g.files[f"{DRIVERS}/vioscsi.sys"], b"its own")
        self.assertEqual(g.values("SYSTEM", f"{SERVICES}\\vioscsi")["Start"], 0)

    def test_disks_come_online_and_the_policy_is_kept_for_later(self) -> None:
        for before, later in ((2, {"set_san_policy": {"value": 2}}), (1, {})):
            keys = service("vioscsi", 0) | control_sets("Services\\partmgr\\Parameters", {"SanPolicy": before})
            g = WindowsGuest({f"{DRIVERS}/vioscsi.sys": b""}, keys)
            context = context_of(g)
            windows_boot.prepare_boot(context)
            with self.subTest(before=before):
                self.assertEqual(g.values("SYSTEM", f"{SERVICES}\\partmgr\\Parameters"), {"SanPolicy": 1})
                self.assertEqual(context.first_boot, later)

    def test_a_volume_that_was_not_closed_is_checked_once(self) -> None:
        key = "Control\\Session Manager"
        status = "/Windows/bootstat.dat"
        cut_off, closed = (bytes.fromhex(f"c800000001000000001e{flags}") + bytes(52) for flags in ("0100", "0101"))
        g = WindowsGuest({status: cut_off}, control_sets(key, {"BootExecute": ["autocheck autochk *"]}))
        windows_boot.check_disk(context_of(g))
        self.assertEqual(g.values("SYSTEM", f"ControlSet001\\{key}"), {"BootExecute": ["autocheck autochk *"]})
        self.assertEqual(g.files[status], cut_off)

        for _ in range(2):
            windows_boot.check_disk(context_of(g, replayed=True))
        wanted = ["autocheck autochk /p \\??\\C:", "autocheck autochk *"]
        self.assertEqual(g.values("SYSTEM", f"ControlSet001\\{key}"), {"BootExecute": wanted})
        self.assertEqual(g.files[status], closed, "the recovery would start after the check")


class LoaderTests(unittest.TestCase):
    windows = {windows_boot.WINDOWS_LOADER: b"loader", windows_boot.BOOT_MENU: b"menu"}

    def check(self, files: dict[str, bytes], firmware: str = "efi") -> tuple[WindowsGuest, list[str]]:
        g = WindowsGuest()
        g.add_efi_partition(files)
        context = context_of(g, options={"firmware": firmware})
        windows_boot.check_loader(context)
        self.assertEqual(g.mounted, SYSTEM_PARTITION)
        return g, context.changes

    def test_the_loader_is_copied_to_where_a_new_firmware_looks(self) -> None:
        g, changes = self.check(self.windows)

        self.assertEqual(g.partitions[EFI_PARTITION][0]["/EFI/Boot/bootx64.efi"], b"loader")
        self.assertEqual(len(changes), 1)

    def test_a_loader_that_is_there_stays(self) -> None:
        g, changes = self.check({**self.windows, "/EFI/BOOT/BOOTX64.EFI": b"another"})

        self.assertEqual((len(g.partitions[EFI_PARTITION][0]), changes), (3, []))

    def test_a_partition_without_windows_is_refused(self) -> None:
        for files, text in (
            ({"/EFI/debian/shimx64.efi": b""}, "No EFI partition of the guest has the boot loader"),
            ({windows_boot.WINDOWS_LOADER: b"loader"}, "has no boot configuration of Windows"),
        ):
            with self.subTest(text=text), self.assertRaisesRegex(WorkerError, text):
                self.check(files)

    def test_a_bios_needs_no_loader(self) -> None:
        self.assertEqual(self.check({}, "bios")[1], [])


class FileTests(unittest.TestCase):
    def test_the_file_of_a_service_is_found(self) -> None:
        for image, path in {
            "": "/Windows/System32/drivers/vmci.sys",
            "System32\\drivers\\vmci.sys": "/Windows/System32/drivers/vmci.sys",
            "\\SystemRoot\\System32\\drivers\\a b.sys": "/Windows/System32/drivers/a b.sys",
            "%SystemRoot%\\system32\\x.exe -k net": "/Windows/system32/x.exe",
            '"C:\\Program Files\\VMware\\vmtoolsd.exe" -n': "/Program Files/VMware/vmtoolsd.exe",
            "C:\\Program Files\\A\\b.exe -n": "/Program Files/A/b.exe",
            "\\??\\C:\\x\\y.sys": "/x/y.sys",
            "D:\\tools\\b.exe": "",
        }.items():
            with self.subTest(image=image):
                self.assertEqual(windows_files.program_path(image, "vmci", "C"), path)

    def test_a_folder_that_a_user_made_before_becomes_a_protected_one(self) -> None:
        for planted in ("link", "file", "folder"):
            g = WindowsGuest()
            g.links |= {"/ProgramData/AltaStor"} if planted == "link" else set()
            g.files |= {"/ProgramData/AltaStor": b""} if planted == "file" else {}
            g.folders |= {"/ProgramData/AltaStor"} if planted == "folder" else set()
            windows_files.make_private_folder(g, "/ProgramData/AltaStor")
            with self.subTest(planted=planted):
                self.assertEqual((g.is_dir("/ProgramData/AltaStor"), g.links), (True, set()))
                self.assertEqual(g.who_may_change("/ProgramData/AltaStor"), "protected")

    def test_users_may_read_a_driver_and_nothing_of_the_first_boot(self) -> None:
        users = windows_files._sid(windows_files.USERS)

        self.assertIn(users, windows_files.descriptor(windows_files.PUBLIC, folder=False))
        self.assertNotIn(users, windows_files.descriptor(windows_files.PRIVATE, folder=True))


class OldToolsTests(unittest.TestCase):
    TOOLS = "C:\\Program Files\\VMware\\VMware Tools"
    PRODUCT = "SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\{55F0F698-8B00-40BF-8583-A16452EC3FF9}"

    def guest(self) -> WindowsGuest:
        files = {
            "/Program Files/VMware/VMware Tools/vmtoolsd.exe": program("VMware, Inc."),
            f"{DRIVERS}/vmmouse.sys": program("VMware, Inc."),
            f"{DRIVERS}/vsock.sys": program("Microsoft Corporation"),
        }
        keys = (
            service("VMTools", 2, f'"{self.TOOLS}\\vmtoolsd.exe"')
            | service("vmci", 0, "System32\\drivers\\vmci.sys")
            | service("vsock", 0)
            | service("vmmouse", 3)
            | control_sets("Control\\Class\\{mouse}", {"Class": "Mouse", "UpperFilters": ["VMMouse", "mouclass"]})
            | control_sets("Enum\\PCI\\VEN_15AD&DEV_0740\\3&1", {"Service": "vmci"})
            | control_sets("Enum\\PCI\\VEN_8086&DEV_7190\\3&0", {})
            | {self.PRODUCT: {"DisplayName": "VMware Tools", "DisplayVersion": "12.4.0", "WindowsInstaller": 1}}
        )
        return WindowsGuest(files, keys)

    def start_of(self, g: WindowsGuest, name: str) -> int:
        return g.values("SYSTEM", f"{SERVICES}\\{name}")["Start"]

    def test_services_and_drivers_that_are_not_of_windows_are_turned_off(self) -> None:
        g = self.guest()
        context = context_of(g)
        windows_tools.retire(context)

        found = {name: self.start_of(g, name) for name in ("VMTools", "vmci", "vsock", "vmmouse")}
        self.assertEqual(found, {"VMTools": 4, "vmci": 4, "vsock": 0, "vmmouse": 3}, "vsock is one of Windows here")
        self.assertEqual(g.values("SYSTEM", "ControlSet002\\Control\\Class\\{mouse}")["UpperFilters"], ["mouclass"])

    def test_the_first_start_gets_what_it_has_to_remove(self) -> None:
        context = context_of(self.guest())
        windows_tools.retire(context)

        self.assertEqual(context.first_boot["remove_devices"], {"instance_ids": ["PCI\\VEN_15AD&DEV_0740\\3&1"]})
        removal = context.first_boot["remove_tools"]
        self.assertEqual(
            removal["products"],
            [{"name": "VMware Tools", "version": "12.4.0", "product_code": self.PRODUCT[-38:], "command": None}],
        )
        self.assertEqual(removal["services"], ["VMTools", "vmci", "vmmouse"])
        self.assertEqual(removal["folders"], ["Program Files\\VMware\\VMware Tools"])
        self.assertIn("SOFTWARE\\VMware, Inc.\\VMware Tools", removal["registry_keys"])
        self.assertEqual(removal["driver_vendors"], ["VMware", "Broadcom"])

    def test_tools_that_stay_are_left_as_they_are(self) -> None:
        g = self.guest()
        context = context_of(g, options={"remove_tools": False})
        windows_tools.retire(context)

        self.assertEqual((self.start_of(g, "VMTools"), self.start_of(g, "vmci")), (2, 0))
        self.assertEqual(list(context.first_boot), ["remove_devices"])

    def test_a_setup_with_several_products_goes_first(self) -> None:
        uninstall = "Microsoft\\Windows\\CurrentVersion\\Uninstall"
        code = "{CF3894FA-EA82-4917-A8E9-4C1C8E123AAF}"
        keys = {"SYSTEM\\Select": {"Current": 1}} | {
            f"SOFTWARE\\{uninstall}\\{code}": {"DisplayName": "QEMU guest agent", "WindowsInstaller": 1},
            f"SOFTWARE\\WOW6432Node\\{uninstall}\\bundle": {
                "DisplayName": "Virtio-win-guest-tools",
                "QuietUninstallString": "setup.exe /uninstall /quiet",
                "BundleProviderKey": "{d76c31f9}",
            },
            f"SOFTWARE\\{uninstall}\\spice": {"DisplayName": "Spice Agent", "QuietUninstallString": "remove.exe /S"},
            f"SOFTWARE\\{uninstall}\\other": {"DisplayName": "Another program"},
        }
        context = context_of(WindowsGuest(keys=keys), "proxmox-ve", "vsphere")
        windows_tools.retire(context)

        products = context.first_boot["remove_tools"]["products"]
        self.assertEqual(
            [(product["name"], product["command"] or product["product_code"]) for product in products],
            [
                ("Spice Agent", "remove.exe /S"),
                # The setup of several products would restart Windows itself, in the middle of the first boot
                ("Virtio-win-guest-tools", "setup.exe /uninstall /quiet /norestart"),
                ("QEMU guest agent", code),
            ],
        )

    def test_hyper_v_leaves_its_devices_only(self) -> None:
        keys = service("vmicheartbeat", 3) | control_sets("Enum\\VMBUS\\{f8615163}\\5&1", {})
        context = context_of(WindowsGuest(keys=keys), "hyper-v")
        windows_tools.retire(context)

        self.assertEqual(context.first_boot, {"remove_devices": {"instance_ids": ["VMBUS\\{f8615163}\\5&1"]}})


class NetworkTests(unittest.TestCase):
    """The names and contents of the addresses and routes are those that a Windows Server 2025 wrote."""

    CLASS = windows_network.NETWORK_CLASS
    ROUTE4 = "00000000c0a84e0019000000000000000000000000000000000000028000060000000002800006000a141e0800000000"
    ROUTE6 = (
        "00000000fd00bbbb000100000000000000000000300000000000000000000000000000000000000000000002800006000000000280000600"
        "fd00aaaa000000000000000000000008"
    )
    GATEWAY6 = "0" * 80 + "0000000280000600" * 2 + "fd00aaaa000000000000000000000001"

    def adapter(self, number: int, name: str, device: str, *, arrived: int = 200, **ipv4: Any) -> dict[str, Any]:
        guid = f"{{guid-{number}}}"
        enum = f"Enum\\{device}"
        keys: dict[str, Any] = {}
        for key, values in {
            f"Control\\Class\\{self.CLASS}\\{number:04}": {
                "NetCfgInstanceId": guid,
                "DeviceInstanceID": device,
                "*IfType": 6,
                "NetLuidIndex": 0x8000 + number,
            },
            f"Control\\Network\\{self.CLASS}\\{guid}\\Connection": {"Name": name},
            f"Services\\Tcpip\\Parameters\\Interfaces\\{guid}": {"EnableDHCP": 1, **ipv4},
            enum: {"LocationInformation": f"@pci.sys,#65536;PCI bus 0;(0,{number},0)"},
            f"{enum}\\{windows_network.ARRIVED}": {"default": arrived.to_bytes(8, "little")},
            f"Enum\\{windows_network.ALWAYS_THERE}\\{windows_network.ARRIVED}": {
                "default": (100).to_bytes(8, "little")
            },
        }.items():
            keys |= control_sets(key, values)
        return keys

    STATIC = {
        "EnableDHCP": 0,
        "IPAddress": ["10.20.30.40", "10.20.31.41"],
        "SubnetMask": ["255.255.255.0", "255.255.255.128"],
        "DefaultGateway": ["10.20.30.1"],
        "DefaultGatewayMetric": ["0"],
        "NameServer": "10.20.30.2,10.20.30.3",
        "Domain": "example.test",
        "RegistrationEnabled": 0,
        "InterfaceMetric": 15,
        "MTU": 1400,
    }

    def captured(self, keys: dict[str, Any], *adapters: dict[str, Any], **options: Any) -> Any:
        context = context_of(WindowsGuest(keys=keys), options={"adapters": list(adapters), **options})
        windows_network.capture(context)
        return context

    def test_static_settings_go_to_the_adapter_with_the_reported_address(self) -> None:
        keys = self.adapter(1, "Ethernet", "PCI\\a\\1") | self.adapter(2, "Production", "PCI\\b\\2", **self.STATIC)
        nsi = "Control\\Nsi\\" + windows_network.NSI[6]
        address = "0000000280000600" + "fd00aaaa000000000000000000000010"
        keys |= control_sets(f"{nsi}\\10", {address: b"\xff" * 16 + b"\x40" + b"\xff" * 39})
        keys |= control_sets(
            f"{nsi}\\16", {self.GATEWAY6: b"\xff" * 64, self.ROUTE6: b"\xff" * 12 + b"\x21" + bytes(51)}
        )
        keys |= control_sets(
            f"Control\\Nsi\\{windows_network.NSI[4]}\\16", {self.ROUTE4: b"\xff" * 12 + b"\x2c" + bytes(51)}
        )
        keys |= control_sets("Services\\Tcpip6\\Parameters\\Interfaces\\{guid-2}", {"NameServer": "fd00:aaaa::53"})
        reported = [{"name": None, "addresses": ["fe80::1/64", "10.20.30.40/24"]}]
        context = self.captured(
            keys,
            {"label": "first", "mac": "BC:24:11:00:00:01", "source_mac": None, "interfaces": reported},
            {"label": "second", "mac": "BC:24:11:00:00:02", "source_mac": None},
        )

        found = {item["label"]: item for item in context.first_boot["set_network"]["adapters"]}
        self.assertEqual(
            found["first"],
            {
                "mac": "BC:24:11:00:00:01",
                "label": "first",
                "connection": "Production",
                "ipv4": {
                    "dhcp": False,
                    "addresses": ["10.20.30.40/24", "10.20.31.41/25"],
                    "gateways": [{"address": "10.20.30.1", "metric": None}],
                    "dns_servers": ["10.20.30.2", "10.20.30.3"],
                },
                "ipv6": {
                    "addresses": ["fd00:aaaa::10/64"],
                    "gateways": [{"address": "fd00:aaaa::1", "metric": None}],
                    "dns_servers": ["fd00:aaaa::53"],
                },
                "routes": [
                    {"destination": "192.168.78.0/25", "next_hop": "10.20.30.8", "metric": 44},
                    {"destination": "fd00:bbbb:1::/48", "next_hop": "fd00:aaaa::8", "metric": 33},
                ],
                "dns_suffix": "example.test",
                "register_in_dns": False,
                "metric": 15,
                "mtu": 1400,
            },
        )
        self.assertEqual((found["second"]["connection"], found["second"]["ipv4"]["dhcp"]), ("Ethernet", True))
        self.assertEqual(context.warnings, [])

    def test_the_mac_address_in_the_name_of_a_device_decides(self) -> None:
        keys = self.adapter(1, "A", "PCI\\x\\005056FFFF01020300", **self.STATIC) | self.adapter(2, "B", "PCI\\y\\7")
        context = self.captured(
            keys,
            {"label": "first", "source_mac": "00:50:56:09:09:09"},
            {"label": "second", "source_mac": "00:50:56:01:02:03"},
        )

        found = {item["connection"]: item["label"] for item in context.first_boot["set_network"]["adapters"]}
        self.assertEqual((found, context.warnings), ({"A": "second", "B": "first"}, []))

    def test_without_any_sign_the_order_decides_and_a_warning_says_so(self) -> None:
        keys = self.adapter(1, "A", "PCI\\x\\1", **self.STATIC) | self.adapter(2, "B", "PCI\\x\\2")
        context = self.captured(keys, {"label": "first"}, {"label": "second"})

        found = {item["connection"]: item["label"] for item in context.first_boot["set_network"]["adapters"]}
        self.assertEqual(found, {"A": "first", "B": "second"})
        self.assertEqual([item["code"] for item in context.warnings], ["connections_by_order"])
        self.assertIn("A (10.20.30.40/24, 10.20.31.41/25) to first", context.warnings[0]["text"])

    def test_an_adapter_that_was_gone_already_gets_no_new_one(self) -> None:
        keys = self.adapter(1, "Old", "PCI\\x\\1", arrived=50, **self.STATIC) | self.adapter(2, "B", "PCI\\x\\2")
        context = self.captured(keys, {"label": "first"})

        self.assertEqual([item["connection"] for item in context.first_boot["set_network"]["adapters"]], ["B"])
        self.assertEqual(context.first_boot["remove_devices"], {"instance_ids": ["PCI\\x\\1", "PCI\\x\\2"]})
        self.assertEqual(context.warnings, [])

    def test_settings_without_an_adapter_are_named(self) -> None:
        keys = self.adapter(1, "A", "PCI\\x\\1", **self.STATIC) | self.adapter(
            2, "Team", "COMPOSITEBUS\\t\\1", **self.STATIC
        )
        context = self.captured(keys)

        self.assertEqual([item["code"] for item in context.warnings], ["virtual_connections", "connections_lost"])
        self.assertNotIn("set_network", context.first_boot)

    def test_an_address_with_a_wrong_mask_does_not_stop_the_change(self) -> None:
        broken = {
            "EnableDHCP": 0,
            "IPAddress": ["10.20.30.40", "10.20.31.41"],
            "SubnetMask": ["255.0.255.0", "255.255.255.0"],
        }
        context = self.captured(self.adapter(1, "A", "PCI\\x\\1", **broken), {"label": "first"})

        kept = context.first_boot["set_network"]["adapters"][0]["ipv4"]["addresses"]
        self.assertEqual(kept, ["10.20.31.41/24"])

    def test_with_dhcp_only_the_old_adapters_go(self) -> None:
        context = self.captured(self.adapter(1, "A", "PCI\\x\\1", **self.STATIC), {"label": "first"}, network="dhcp")

        self.assertEqual(context.first_boot, {"remove_devices": {"instance_ids": ["PCI\\x\\1"]}})


class FirstBootTests(unittest.TestCase):
    NETWORK = {"set_network": {"adapters": [{"mac": "00:50:56:00:00:01"}]}}

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name
        for name in ("vioscsi", "netkvm", "vioser", "viostor"):
            os.makedirs(f"{self.folder}/payload/drivers/{name}")
            for kind in ("inf", "sys"):
                Path(f"{self.folder}/payload/drivers/{name}/{name}.{kind}").write_bytes(b"d")
        for name in ("payload/virtio-win-guest-tools.exe", "agent.exe", "VMware-tools-12.4.0-1-x64.exe"):
            Path(self.folder, name).write_bytes(name.encode())
        self.agent = f"{self.folder}/agent.exe"

    def staged(
        self, g: WindowsGuest, *arguments: str, payload: dict[str, Any] | None = None, **more: Any
    ) -> dict[str, Any]:
        options = {"payloads": {"agent": self.agent, **(payload or {})}, **more.pop("options", {})}
        first_boot.stage(context_of(g, *arguments, options=options, folder=self.folder, **more))
        return json.loads(g.files[f"{FOLDER}/steps.json"])

    def test_everything_is_protected_and_the_service_registered(self) -> None:
        g = WindowsGuest({f"{FOLDER}/left.ps1": b"from an earlier run"}, control_sets("Services\\x", {}))
        order = self.staged(g)

        self.assertEqual(g.files[f"{FOLDER}/abr-firstboot.exe"], b"agent.exe")
        self.assertNotIn(f"{FOLDER}/left.ps1", g.files)
        made = [path for path in (*g.files, *g.folders) if path.startswith("/ProgramData/")]
        self.assertEqual({path: g.who_may_change(path) for path in made}, dict.fromkeys(made, "protected"))
        for control_set in ("ControlSet001", "ControlSet002"):
            found = g.values("SYSTEM", f"{control_set}\\Services\\AltaStorFirstBoot")
            self.assertEqual((found["Start"], found["ObjectName"]), (2, "LocalSystem"))
            self.assertEqual(found["ImagePath"], "%SystemDrive%\\ProgramData\\AltaStor\\FirstBoot\\abr-firstboot.exe")
        self.assertEqual((order["format"], order["status"], order["session"]), (1, "file", "s-1"))

    def steps(self, order: dict[str, Any]) -> list[str]:
        return [step["name"] for step in order["steps"]]

    def test_static_addresses_wait_for_the_old_adapters_to_go(self) -> None:
        left = {
            "set_san_policy": {"value": 2},
            "remove_tools": {"products": []},
            **self.NETWORK,
            "remove_devices": {"instance_ids": ["PCI\\x\\1"]},
        }
        g = WindowsGuest(keys=control_sets("Services\\x", {}))
        wanted = ["add_drivers", "remove_devices", "set_network", "remove_tools", "install_tools", "set_san_policy"]

        self.assertEqual(self.steps(self.staged(g, first_boot=left)), wanted)

    def test_the_network_waits_for_tools_that_bring_its_driver(self) -> None:
        for known, wanted in (
            ([], ["install_tools", "set_network"]),
            (["vmxnet3.inf"], ["set_network", "install_tools"]),
        ):
            g = WindowsGuest(keys=control_sets("Services\\x", {}))
            system = {"driver_packages": known}
            order = self.staged(g, "hyper-v", "vsphere", system=system, first_boot=dict(self.NETWORK))
            with self.subTest(known=known):
                self.assertEqual(self.steps(order), wanted)

    def test_vmware_tools_come_from_the_cd_or_from_the_payload_folder(self) -> None:
        name = "VMware-tools-12.4.0-1-x64.exe"
        for payload, sources in (
            ({}, [{"cd": "setup64.exe"}]),
            ({"installer": f"{self.folder}/{name}"}, [{"cd": "setup64.exe"}, {"file": f"tools/{name}"}]),
        ):
            g = WindowsGuest(keys=control_sets("Services\\x", {}))
            order = self.staged(g, "hyper-v", "vsphere", payload=payload)
            with self.subTest(sources=sources):
                self.assertEqual(order["steps"][-1]["sources"], sources)
                self.assertEqual(f"{FOLDER}/tools/{name}" in g.files, bool(payload))
                self.assertEqual(order["steps"][-1]["product"], "VMware Tools")

    def test_the_agent_is_told_how_windows_names_the_installed_tools(self) -> None:
        g = WindowsGuest(keys=control_sets("Services\\x", {}))
        install = self.staged(g, "vsphere", "proxmox-ve")["steps"][-1]

        self.assertEqual((install["name"], install["product"]), ("install_tools", "Virtio-win-guest-tools"))
        self.assertEqual(install["sources"], [{"file": "tools/virtio-win-guest-tools.exe"}])

    def test_hyper_v_and_a_choice_without_tools_install_nothing(self) -> None:
        for arguments, options in ((("vsphere", "hyper-v"), {}), (("vsphere", "proxmox-ve"), {"install_tools": False})):
            g = WindowsGuest(keys=control_sets("Services\\x", {}))
            with self.subTest(arguments=arguments):
                self.assertNotIn("install_tools", self.steps(self.staged(g, *arguments, options=options)))

    def test_the_san_policy_of_a_change_that_never_started_is_kept(self) -> None:
        g = WindowsGuest(keys=control_sets("Services\\x", {}))
        self.staged(g, first_boot={"set_san_policy": {"value": 2}})
        again = self.staged(g)

        self.assertEqual(again["steps"][-1], {"name": "set_san_policy", "value": 2})

    def test_the_whole_change_can_be_repeated(self) -> None:
        g = WindowsGuest(keys=control_sets("Services\\partmgr\\Parameters", {"SanPolicy": 2}))
        orders, changes = [], []
        for _ in range(2):
            context = context_of(g, options={"payloads": {"agent": self.agent}}, folder=self.folder)
            steps.run(context, steps.STEPS, lambda _step: None, lambda: None)
            orders.append({**json.loads(g.files[f"{FOLDER}/steps.json"]), "written_at": None})
            changes.append(context.changes)

        self.assertEqual(orders[0], orders[1])
        self.assertEqual(g.values("SYSTEM", f"{SERVICES}\\vioscsi")["Start"], 0)
        record = "/ProgramData/AltaStor/conversion.json"
        self.assertEqual(g.who_may_change(record), "protected")
        self.assertEqual(changes[0][-1], f"recorded the change in {record}")
        self.assertIn("after an earlier one of 20", changes[1][-1])

    def test_without_the_agent_nothing_is_staged(self) -> None:
        with self.assertRaisesRegex(WorkerError, "no abr-firstboot.exe"):
            first_boot.stage(context_of(WindowsGuest()))


class PayloadTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.agent = self.folder / "agent.exe"

    def problems(self, target: str, agent: Path | None) -> tuple[list[str], list[str]]:
        store = payloads.Store(self.folder / "payloads", agent)
        refused, warned = payloads.problems(store, profiles.platform(target))
        return [item.code for item in refused], [item.code for item in warned]

    def put(self, *names: str) -> None:
        (self.folder / "payloads").mkdir(exist_ok=True)
        for name in names:
            (self.folder / "payloads" / name).write_bytes(b"")

    def test_what_is_missing_is_named(self) -> None:
        self.assertEqual(self.problems("proxmox-ve", None), (["agent_missing", "drivers_missing"], []))
        self.assertEqual(self.problems("hyper-v", self.agent), ([], []))

    def test_the_tested_version_is_taken_before_a_newer_one(self) -> None:
        self.put("virtio-win-0.1.285.iso", "virtio-win-0.1.1000.iso")
        self.assertEqual(self.problems("proxmox-ve", self.agent), ([], ["drivers_untested"]))
        store = payloads.Store(self.folder / "payloads", self.agent)
        self.assertEqual(payloads.choose(store, profiles.platform("proxmox-ve")).iso_version, "0.1.1000")

        self.put("virtio-win-0.1.302.iso")
        self.assertEqual(self.problems("proxmox-ve", self.agent), ([], []))
        self.assertEqual(payloads.choose(store, profiles.platform("proxmox-ve")).iso_version, "0.1.302")


class HiveTests(unittest.TestCase):
    def test_a_change_with_an_error_is_not_written(self) -> None:
        g = WindowsGuest(keys={"SYSTEM\\Select": {"Current": 2}})
        written: list[None] = []
        g.hivex_commit = written.append
        with self.assertRaises(WorkerError), registry.opened(g, "SYSTEM", write=True) as hive:
            self.assertEqual(hive.control_set(), "ControlSet002")
            raise WorkerError("step_failed", "no")

        self.assertEqual((written, g.open_hive), ([], ""))


if __name__ == "__main__":
    unittest.main()
