# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import unittest
from typing import Any
from unittest.mock import patch

from python.srv.services.api_errors import ApiError
from python.srv.services.engine import conversion_choices, cross_restore, restore_request

from .test_vm_description import manifest

GIB = 1 << 30
TIB = 1 << 40
PLATFORMS = ("vsphere", "hyper-v", "proxmox-ve")
WINDOWS = "vsphere-windows"
LINUX = "vsphere-linux"
GENERATION_1 = "hyperv-generation-1"
GENERATION_2 = "hyperv-generation-2"
PVE = "pve-guest-agent"
PVE_WITH_TPM = "pve-uefi-tpm"


def assess(name: str | dict[str, Any], target: str, block: dict[str, Any] | None = None, **options: Any):
    recorded = manifest(name) if isinstance(name, str) else name
    return cross_restore.assess(recorded, target, block or {}, **options)


def texts(findings: Any) -> dict[str, str]:
    return {item.code: item.text for item in findings}


def refused(
    name: str | dict[str, Any], target: str, block: dict[str, Any] | None = None, **options: Any
) -> dict[str, str]:
    """What rules the restore out, without the refusal every target has until its plugin can write such a VM."""
    found = texts(assess(name, target, block, **options).refusals)
    found.pop("target_not_ready", None)
    return found


def warned(
    name: str | dict[str, Any], target: str, block: dict[str, Any] | None = None, **options: Any
) -> dict[str, str]:
    return texts(assess(name, target, block, **options).warnings)


class ChoiceTests(unittest.TestCase):
    def parse(self, block: Any, **options: Any) -> conversion_choices.Choices:
        given = {"keep_mac": None, "mac_available": True, "power_on": False, "cluster_role": None, **options}
        return conversion_choices.parse(block, **given)

    def assert_refused(self, reason: str, block: Any, **options: Any) -> None:
        with self.assertRaises(ApiError) as caught:
            self.parse(block, **options)
        self.assertEqual((caught.exception.status_code, caught.exception.code), (422, "invalid_conversion"))
        self.assertIn(reason, caught.exception.message)

    def test_an_empty_block_takes_every_default(self) -> None:
        choices = self.parse({})

        self.assertEqual((choices.mode, choices.network, choices.keep_mac), ("adapt", "keep", False))
        self.assertEqual(
            (choices.remove_tools, choices.install_tools, choices.wait_for_first_boot), (True, True, False)
        )
        self.assertEqual((choices.disk_controller, choices.adapter_model), (None, None))

    def test_the_settings_of_the_server_are_the_defaults_of_the_two_choices(self) -> None:
        settings = {conversion_choices.NETWORK_SETTING: "dhcp", conversion_choices.MAC_SETTING: "keep"}
        with patch.dict("os.environ", settings):
            by_default = self.parse({})
            chosen = self.parse({"network": "keep"}, keep_mac=False)

        self.assertEqual((by_default.network, by_default.keep_mac), ("dhcp", True))
        self.assertEqual((chosen.network, chosen.keep_mac), ("keep", False))

    def test_a_default_of_kept_addresses_gives_way_where_the_target_cannot_keep_them(self) -> None:
        with patch.dict("os.environ", {conversion_choices.MAC_SETTING: "keep"}):
            self.assertFalse(self.parse({}, mac_available=False).keep_mac)

        # The user's own choice stays, so that the report can say why it is refused.
        self.assertTrue(self.parse({}, keep_mac=True, mac_available=False).keep_mac)

    def test_an_unknown_setting_counts_as_the_shipped_default_and_is_logged(self) -> None:
        with patch.dict("os.environ", {conversion_choices.NETWORK_SETTING: "static"}):
            with self.assertLogs(conversion_choices.LOGGER, "WARNING") as logged:
                self.assertEqual(self.parse({}).network, "keep")
        self.assertIn("it must be keep or dhcp", logged.output[0])

    def test_disk_only_changes_nothing_in_the_guest(self) -> None:
        choices = self.parse({"mode": "disk-only"})

        self.assertEqual((choices.mode, choices.network), ("disk_only", None))
        self.assertEqual((choices.remove_tools, choices.install_tools), (False, False))

    def test_choices_that_contradict_each_other_are_refused(self) -> None:
        self.assert_refused("takes no network", {"mode": "disk_only", "network": "dhcp"})
        self.assert_refused(
            "takes no wait_for_first_boot", {"mode": "disk_only", "wait_for_first_boot": True}, power_on=True
        )
        self.assert_refused("needs the VM powered on", {"wait_for_first_boot": True})
        self.assert_refused("conversion.mode must be one of: adapt, disk_only", {"mode": "convert"})
        self.assert_refused("conversion.network must be one of: keep, dhcp", {"network": "static"})
        self.assert_refused("must be an object", ["adapt"])


class TargetHardwareTests(unittest.TestCase):
    """The hardware a VM gets on each platform."""

    def test_the_default_models_suit_the_guest(self) -> None:
        expected = {
            (WINDOWS, "hyper-v"): ("scsi", "synthetic"),
            (WINDOWS, "proxmox-ve"): ("virtio-scsi", "virtio"),
            (GENERATION_2, "vsphere"): ("pvscsi", "vmxnet3"),
            (GENERATION_2, "proxmox-ve"): ("virtio-scsi", "virtio"),
            # The guest of this VM is not recorded: LSI SAS has a driver in every Windows and Linux.
            (GENERATION_1, "vsphere"): ("lsi-sas", "vmxnet3"),
            (PVE, "vsphere"): ("pvscsi", "vmxnet3"),
            (PVE, "hyper-v"): ("scsi", "synthetic"),
        }
        for (name, target), models in expected.items():
            with self.subTest(vm=name, target=target):
                plan = assess(name, target).plan
                self.assertEqual((plan.controller.id, plan.adapter.id), models)

    def test_another_model_can_be_chosen_from_the_ones_the_target_offers(self) -> None:
        plan = assess(WINDOWS, "proxmox-ve", {"disk_controller": "SATA", "adapter_model": "e1000e"}).plan
        self.assertEqual((plan.controller.id, plan.adapter.id), ("sata", "e1000e"))

        with self.assertRaises(ApiError) as caught:
            assess(WINDOWS, "proxmox-ve", {"disk_controller": "pvscsi"})
        self.assertEqual(caught.exception.code, "invalid_conversion")
        self.assertIn(
            "Proxmox VE takes the disk controllers virtio-scsi, sata for this VM, not pvscsi", caught.exception.message
        )

    def test_the_old_adapter_of_hyperv_is_for_bios_guests_alone(self) -> None:
        self.assertEqual(assess(PVE, "hyper-v", {"adapter_model": "legacy"}).plan.adapter.id, "legacy")

        with self.assertRaises(ApiError):
            assess(PVE_WITH_TPM, "hyper-v", {"adapter_model": "legacy"})


class RefusalTests(unittest.TestCase):
    def test_no_recorded_vm_is_refused_for_its_hardware(self) -> None:
        for name in (WINDOWS, LINUX, GENERATION_1, GENERATION_2, PVE, PVE_WITH_TPM):
            for target in PLATFORMS:
                with self.subTest(vm=name, target=target):
                    self.assertEqual(refused(name, target), {})

    def test_a_disk_larger_than_the_target_takes(self) -> None:
        large = manifest(PVE)
        large["disks"][0]["capacity_bytes"] = 63 * TIB

        self.assertIn("has 63.0 TiB, and VMware takes up to 62 TiB", refused(large, "vsphere")["disk_too_large"])
        self.assertEqual(refused(large, "hyper-v"), {})

    def test_sectors_the_target_does_not_offer(self) -> None:
        native = manifest(GENERATION_2)
        for disk in native["disks"]:
            disk["logical_sector_size"] = 4096

        for target in ("vsphere", "proxmox-ve"):
            with self.subTest(target=target):
                self.assertIn("has sectors of 4096 bytes", refused(native, target)["sector_size"])

    def test_more_disks_than_the_controller_takes(self) -> None:
        many = manifest(LINUX)
        many["disks"] = [{**many["disks"][0], "disk_label": f"Hard disk {number}"} for number in range(1, 9)]

        self.assertNotIn("too_many_disks", refused(many, "proxmox-ve"))
        text = refused(many, "proxmox-ve", {"disk_controller": "sata"})["too_many_disks"]
        self.assertEqual(text, "The VM has 8 disks, and Proxmox VE takes up to 6 on SATA")

    def test_an_unknown_platform_has_no_vm_to_restore(self) -> None:
        unknown = {**manifest(PVE), "hypervisor_kind": "imported"}

        self.assertIn("The restore point comes from imported", refused(unknown, "vsphere")["vm_not_described"])
        self.assertFalse(assess(unknown, "vsphere").disk_only_possible)

    def test_no_platform_is_started_before_its_plugin_can_write_such_a_vm(self) -> None:
        for target in PLATFORMS:
            with self.subTest(target=target):
                found = assess(GENERATION_2, target)
                self.assertIn("target_not_ready", texts(found.refusals))
                self.assertFalse(found.disk_only_possible)

        self.assertEqual(assess(GENERATION_2, "mock").refusals, ())


class KeptMacAddressTests(unittest.TestCase):
    def with_mac(self, mac: str | None) -> dict[str, Any]:
        recorded = manifest(GENERATION_2)
        recorded["vm_config"]["network_adapters"][0]["mac"] = mac
        return recorded

    def test_every_platform_takes_the_addresses_of_the_others(self) -> None:
        for name in (WINDOWS, LINUX, GENERATION_2, PVE):
            for target in PLATFORMS:
                with self.subTest(vm=name, target=target):
                    self.assertEqual(refused(name, target, keep_mac=True), {})

    def test_an_address_the_target_does_not_take_is_refused_by_its_adapter(self) -> None:
        # ESXi does not power a VM on with an address of its own range as a manual one.
        text = refused(self.with_mac("000C29112233"), "vsphere", keep_mac=True)["mac_refused"]
        self.assertTrue(text.startswith("Network Adapter cannot keep its MAC address: "), text)
        self.assertEqual(refused(self.with_mac("000C29112233"), "proxmox-ve", keep_mac=True), {})

        for target in PLATFORMS:
            with self.subTest(target=target):
                text = refused(self.with_mac("01155D112233"), target, keep_mac=True)["mac_refused"]
                self.assertIn("is a multicast address", text)

    def test_an_address_the_point_does_not_record(self) -> None:
        text = refused(self.with_mac("000000000000"), "proxmox-ve", keep_mac=True)["mac_not_recorded"]
        self.assertEqual(text, "The restore point records no MAC address to keep for Network Adapter")
        self.assertEqual(refused(self.with_mac("000000000000"), "proxmox-ve", keep_mac=False), {})

        text = refused(GENERATION_1, "proxmox-ve", keep_mac=True)["mac_not_recorded"]
        self.assertIn("has no network adapters", text)


class WarningTests(unittest.TestCase):
    def test_static_addresses_conflict_while_the_source_runs(self) -> None:
        self.assertIn("the two conflict", warned(LINUX, "proxmox-ve")["static_addresses_kept"])
        self.assertNotIn("static_addresses_kept", warned(LINUX, "proxmox-ve", {"network": "dhcp"}))
        # This guest told its platform that it has its address from a DHCP server.
        self.assertNotIn("static_addresses_kept", warned(GENERATION_2, "proxmox-ve"))

    def test_kept_mac_addresses_conflict_while_the_source_runs(self) -> None:
        self.assertNotIn("mac_addresses_kept", warned(LINUX, "proxmox-ve"))
        self.assertIn("both lose their connection", warned(LINUX, "proxmox-ve", keep_mac=True)["mac_addresses_kept"])

    def test_windows_may_ask_for_its_activation(self) -> None:
        self.assertNotIn("AVMA", warned(WINDOWS, "proxmox-ve")["windows_activation"])
        self.assertNotIn("windows_activation", warned(LINUX, "proxmox-ve"))

        with patch("python.srv.services.engine.target_hardware.guest_family", return_value="windows"):
            self.assertIn("AVMA", warned(GENERATION_2, "proxmox-ve")["windows_activation"])

    def test_the_tpm_is_a_new_one(self) -> None:
        self.assertIn("does not come along", warned(PVE_WITH_TPM, "hyper-v")["tpm_new"])
        self.assertIn("key provider", warned(PVE_WITH_TPM, "vsphere")["tpm_needs_key_provider"])
        self.assertNotIn("tpm_new", warned(PVE, "hyper-v"))

    def test_a_vlan_belongs_to_the_port_group_on_vmware(self) -> None:
        tagged = manifest(PVE)
        tagged["vm_config"]["config"]["net0"] += ",tag=12"

        self.assertIn("net0 (VLAN 12)", warned(tagged, "vsphere")["vlan_in_port_group"])
        self.assertNotIn("vlan_in_port_group", warned(tagged, "hyper-v"))

    def test_an_adapter_keeps_its_recorded_vlan_unless_another_is_chosen(self) -> None:
        tagged = manifest(PVE)
        tagged["vm_config"]["config"]["net0"] += ",tag=12"

        self.assertEqual(assess(tagged, "hyper-v").plan.vlans, (12,))
        self.assertEqual(assess(tagged, "hyper-v", vlans={0: 30}).plan.vlans, (30,))
        self.assertEqual(assess(tagged, "hyper-v", vlans={0: None}).plan.vlans, (None,))
        self.assertEqual(assess(tagged, "vsphere").plan.vlans, (None,))

    def test_adapters_of_one_name_are_told_apart_by_their_id(self) -> None:
        # Every adapter Hyper-V Manager adds is named "Network Adapter".
        twins = {"nics": [{"id": "nic-1", "label": "Network Adapter"}, {"id": "nic-2", "label": "Network Adapter"}]}

        chosen = restore_request._resolve_adapter_vlans(twins, {"adapter_vlans": ["nic-1=5", "nic-2=6"]})
        self.assertEqual(chosen, {0: 5, 1: 6})

    def test_disk_only_says_that_the_guest_may_not_start(self) -> None:
        found = warned(WINDOWS, "proxmox-ve", {"mode": "disk_only"})
        self.assertIn("may not boot on the new hardware", found["guest_not_adapted"])
        self.assertIn("take the disk controller sata", found["controller_driver"])

        found = warned(WINDOWS, "proxmox-ve", {"mode": "disk_only", "disk_controller": "sata"})
        self.assertNotIn("controller_driver", found)

    def test_a_guest_the_point_does_not_name(self) -> None:
        self.assertIn("the restore point does not name it", warned(GENERATION_1, "vsphere")["guest_unknown"])


if __name__ == "__main__":
    unittest.main()
