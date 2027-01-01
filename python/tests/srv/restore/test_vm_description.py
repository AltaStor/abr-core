# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import copy
import json
import unittest
from pathlib import Path
from typing import Any

from python.srv.services import restore_chains
from python.srv.services.engine import cross_restore, vm_description

RECORDED = Path(__file__).with_name("recorded")
GIB = 1 << 30


def manifest(name: str) -> dict[str, Any]:
    """The manifest of a backup made in the lab, with names, addresses and IDs replaced."""
    return json.loads((RECORDED / f"{name}.json").read_text(encoding="utf-8"))


def left_behind(description: vm_description.VmDescription) -> dict[str, str]:
    return {item.code: item.text for item in description.not_carried}


class RecordedManifestTests(unittest.TestCase):
    """Each platform's backups, described in the same terms."""

    HARDWARE = {
        # name: platform, firmware, Secure Boot, TPM, sockets, cores per socket, memory
        "vsphere-windows": ("vsphere", "efi", True, False, 1, 6, 16384),
        "vsphere-linux": ("vsphere", "efi", True, False, 1, 4, 8192),
        "hyperv-generation-1": ("hyper-v", "bios", False, False, 1, 2, 2048),
        "hyperv-generation-2": ("hyper-v", "efi", False, False, 1, 2, 2048),
        "pve-uefi-tpm": ("proxmox-ve", "efi", False, True, 1, 2, 1024),
        "pve-guest-agent": ("proxmox-ve", "bios", False, False, 1, 2, 1024),
    }
    DISKS = {
        # name: each disk's name, place on the source platform and size in GiB, the boot disk first
        "vsphere-windows": [("Hard disk 1", "PVSCSI 0:0", 290), ("Hard disk 2", "PVSCSI 0:1", 90)],
        "vsphere-linux": [("Hard disk 1", "PVSCSI 0:0", 80), ("Hard disk 2", "PVSCSI 0:1", 100)],
        "hyperv-generation-1": [("IDE0:0", "IDE0:0", 40), ("SCSI0:0", "SCSI0:0", 8)],
        "hyperv-generation-2": [("SCSI0:0", "SCSI0:0", 10)],
        "pve-uefi-tpm": [("scsi0", "scsi0", 3), ("scsi1", "scsi1", 1)],
        "pve-guest-agent": [("scsi0", "scsi0", 3)],
    }

    def test_the_hardware_of_every_platform(self) -> None:
        for name, expected in self.HARDWARE.items():
            with self.subTest(name):
                vm = cross_restore.describe_vm(manifest(name))
                self.assertEqual(
                    (vm.platform, vm.firmware, vm.secure_boot, vm.tpm, vm.sockets, vm.cores_per_socket, vm.memory_mb),
                    expected,
                )

    def test_the_disks_of_every_platform_in_their_order_with_the_boot_disk(self) -> None:
        for name, expected in self.DISKS.items():
            with self.subTest(name):
                vm = cross_restore.describe_vm(manifest(name))
                self.assertEqual([(disk.name, disk.slot, disk.capacity_bytes // GIB) for disk in vm.disks], expected)
                self.assertEqual([disk.name for disk in vm.disks if disk.boot], [expected[0][0]])
                self.assertEqual(vm.boot_disk, vm.disks[0])

    def test_a_disk_has_the_name_of_its_chain(self) -> None:
        for name in self.DISKS:
            with self.subTest(name):
                source = manifest(name)
                chains = [restore_chains._disk_name(disk, index) for index, disk in enumerate(source["disks"], start=1)]
                names = [disk.name for disk in cross_restore.describe_vm(source).disks]
                self.assertEqual(
                    names, [chain for chain in chains if not chain.startswith(restore_chains.FIRMWARE_DRIVES)]
                )

    def test_the_guests_view_comes_with_the_adapter_it_belongs_to(self) -> None:
        windows = cross_restore.describe_vm(manifest("vsphere-windows"))
        first, second = windows.adapters
        self.assertEqual((first.label, first.network, first.vlan), ("Network adapter 1", "VM Network", None))
        self.assertEqual(first.interfaces[0].addresses, (("192.0.2.179", 23),))
        self.assertEqual((first.interfaces[0].dhcp, first.interfaces[0].gateways), (True, ("192.0.2.1",)))
        self.assertEqual(second.interfaces, ())

        agent = cross_restore.describe_vm(manifest("pve-guest-agent"))
        self.assertEqual([item.name for item in agent.adapters[0].interfaces], ["ens18"])
        # The agent does not tell where the address came from, nor the gateways.
        self.assertEqual((agent.adapters[0].interfaces[0].dhcp, agent.adapters[0].interfaces[0].gateways), (None, None))

    def test_mac_addresses_have_one_form(self) -> None:
        macs = [
            cross_restore.describe_vm(manifest(name)).adapters[0].mac
            for name in ("hyperv-generation-2", "pve-uefi-tpm")
        ]
        self.assertEqual([mac[:8] for mac in macs], ["00:15:5d", "bc:24:11"])

    def test_a_point_from_before_the_view_was_recorded_says_so(self) -> None:
        self.assertEqual(cross_restore.describe_vm(manifest("pve-uefi-tpm")).guest_network_missing, "not_recorded")
        self.assertIsNone(cross_restore.describe_vm(manifest("pve-guest-agent")).guest_network_missing)

        stopped = manifest("vsphere-linux")
        stopped["vm_config"]["guest_network"] = {"interfaces": [], "dns_servers": None, "missing": "vm_not_running"}
        self.assertEqual(cross_restore.describe_vm(stopped).guest_network_missing, "vm_not_running")

    def test_high_availability_is_unknown_for_a_point_that_does_not_tell(self) -> None:
        clustered = manifest("hyperv-generation-2")
        clustered["vm_config"]["clustered"] = True
        self.assertIs(cross_restore.describe_vm(clustered).highly_available, True)
        self.assertIs(cross_restore.describe_vm(manifest("vsphere-linux")).highly_available, False)
        self.assertIsNone(cross_restore.describe_vm(manifest("pve-uefi-tpm")).highly_available)


class BootDiskTests(unittest.TestCase):
    def test_hyperv_boots_from_the_first_hard_disk_of_its_boot_order(self) -> None:
        source = manifest("hyperv-generation-2")
        slots = ["SCSI0:2", "SCSI0:10", "SCSI0:0"]
        source["disks"] = [{**source["disks"][0], "slot": slot, "disk_label": slot} for slot in slots]
        source["vm_config"]["hard_drives"] = [{"slot": slot} for slot in slots]
        for devices, expected in (
            (["SCSI0:1", "Network Adapter", "SCSI0:10", "SCSI0:0"], "SCSI0:10"),
            # A file of the firmware and a DVD drive name no hard disk.
            (["HD(1,GPT)/\\EFI\\debian\\shimx64.efi", "SCSI0:1"], "SCSI0:0"),
        ):
            with self.subTest(devices):
                source["vm_config"]["boot_order"] = [{"boot_type": "Drive", "device": device} for device in devices]
                self.assertEqual(cross_restore.describe_vm(source).boot_disk.name, expected)

    def test_hyperv_generation_1_never_boots_from_scsi(self) -> None:
        source = manifest("hyperv-generation-1")
        source["disks"] = source["disks"][1:]

        self.assertIsNone(cross_restore.describe_vm(source).boot_disk)

    def test_vsphere_boots_from_the_disk_its_boot_order_names(self) -> None:
        source = manifest("vsphere-windows")
        second = source["disks"][1]
        source["vm_config"]["boot_order"] = [
            {"type": "network", "label": "Network adapter 1"},
            {"type": "disk", "label": "Hard disk 2", "uuid": second["uuid"]},
        ]
        self.assertEqual(cross_restore.describe_vm(source).boot_disk.name, "Hard disk 2")

        source["vm_config"]["boot_order"][1] = {"type": "disk", "label": "Hard disk 3", "uuid": "a disk left out"}
        self.assertIsNone(cross_restore.describe_vm(source).boot_disk)

    def test_proxmox_boots_by_its_order_its_boot_disk_or_the_first_bus(self) -> None:
        for lines, expected in (
            ({"boot": "order=ide2;net0;scsi1;scsi0"}, "scsi1"),
            ({"boot": "cdn", "bootdisk": "scsi1"}, "scsi1"),
            ({"boot": "legacy=cdn"}, "scsi0"),
            ({}, "scsi0"),
            ({"boot": "order=net0"}, None),
        ):
            with self.subTest(lines):
                source = manifest("pve-uefi-tpm")
                del source["vm_config"]["config"]["boot"]
                source["vm_config"]["config"].update(lines)
                boot = cross_restore.describe_vm(source).boot_disk
                self.assertEqual(boot.name if boot else None, expected)


class NotCarriedTests(unittest.TestCase):
    """What the report before a restore names. A VM with the usual settings has nothing to name."""

    def test_usual_settings_are_not_worth_a_word(self) -> None:
        self.assertEqual(left_behind(cross_restore.describe_vm(manifest("vsphere-windows"))), {})
        self.assertEqual(left_behind(cross_restore.describe_vm(manifest("pve-uefi-tpm"))), {})

    def test_hyperv(self) -> None:
        source = manifest("hyperv-generation-1")
        source["excluded_disks"] = [{"slot": "SCSI0:5", "path": "", "reason": "it is a physical disk"}]
        config = source["vm_config"]
        config.update(dynamic_memory=True, automatic_stop_action="ShutDown", cpu_limit=50, shielded=True)
        config["network_adapters"] = [
            {
                "label": "Network Adapter",
                "vlan": {"mode": "Trunk", "native_id": 5, "allowed": "5,10-12"},
                "settings": {"mac_spoofing": "On", "dhcp_guard": "Off", "vmq_weight": "100"},
            }
        ]
        config["integration_services"] = [
            {"name": "Guest Service Interface", "enabled": False},
            {"name": "Heartbeat", "enabled": True},
            {"name": "Time Synchronization", "enabled": False},
        ]

        vm = cross_restore.describe_vm(source)

        self.assertIsNone(vm.adapters[0].vlan)
        self.assertEqual(
            left_behind(vm),
            {
                "disk_not_in_backup": "disk SCSI0:5, which the backup left out: it is a physical disk",
                "shielded": "the protection of a shielded VM",
                "dynamic_memory": "dynamic memory from 512 to 1048576 MB: the VM gets its startup memory of 2048 MB",
                "vm_settings": "automatic stop action ShutDown, CPU limit 50",
                "adapter_vlan": "Network Adapter: a trunk of VLANs 5,10-12 with native VLAN 5",
                "adapter_settings": "Network Adapter: MAC address spoofing On",
                "integration_services": "integration services: Time Synchronization off",
                "cd_media": "the media of DVD drives IDE1:0 (windows_server_2022_x64_dvd.iso), IDE1:1 (unattend.iso)",
            },
        )

    def test_vsphere(self) -> None:
        source = manifest("vsphere-windows")
        source["skipped_disks"] = [{"disk_label": "Hard disk 3", "reason": "it is independent"}]
        source["vm_config"].update(
            cpu_hot_add=True, memory_hot_add=True, latency_sensitivity="high", max_mks_connections=2
        )
        source["vm_config"]["video_card"].update(displays=2, enable_3d=True)

        self.assertEqual(
            left_behind(cross_restore.describe_vm(source)),
            {
                "disk_not_in_backup": "disk Hard disk 3, which the backup left out: it is independent",
                "hot_plug": "CPU hot add, memory hot add",
                "latency_sensitivity": "latency sensitivity high",
                "video_card": "video card with 2 displays and 3D support",
                "console_limit": "limit of 2 remote consoles",
            },
        )

    def test_proxmox(self) -> None:
        source = manifest("pve-uefi-tpm")
        source["vm_config"]["firewall_config"] = "[OPTIONS]\nenable: 1\n"
        source["vm_config"]["config"].update(
            balloon=512,
            onboot=1,
            numa=0,
            hostpci0="0000:01:00.0",
            cipassword="secret-of-the-guest",
            ide2="local:iso/debian-13.iso,media=cdrom",
            ide3="local-lvm:vm-9600-cloudinit,media=cdrom",
            net0="virtio=BC:24:11:00:00:10,bridge=vmbr0,tag=42,rate=10,trunks=2;3",
            scsi7="local-lvm:vm-9600-disk-7,backup=0,size=1G",
        )

        vm = cross_restore.describe_vm(source)

        self.assertEqual(vm.adapters[0].vlan, 42)
        self.assertEqual(
            left_behind(vm),
            {
                "disk_not_in_backup": "disk scsi7, which is not in the backup",
                "dynamic_memory": "memory ballooning down to 512 MB",
                "vm_settings": "settings of the Proxmox VE configuration: cipassword, hostpci0, onboot",
                "adapter_settings": "net0: rate limit 10, trunk VLANs 2;3",
                "firewall": "the VM's firewall rules and options",
                "cloud_init": "the cloud-init drive",
                "cd_media": "the media of CD/DVD drives ide2 (debian-13.iso)",
            },
        )
        self.assertNotIn("secret-of-the-guest", str(vm))


class SecureBootTests(unittest.TestCase):
    def test_proxmox_has_it_when_the_firmware_disk_was_made_with_the_keys(self) -> None:
        for bios, keys, expected in (("ovmf", 1, True), ("ovmf", 0, False), ("seabios", 1, False)):
            with self.subTest(bios=bios, keys=keys):
                source = manifest("pve-uefi-tpm")
                efi_disk = f"local-lvm:vm-9600-disk-0,efitype=4m,pre-enrolled-keys={keys},size=4M"
                source["vm_config"]["config"].update(bios=bios, efidisk0=efi_disk)
                self.assertIs(cross_restore.describe_vm(source).secure_boot, expected)


class CpuTests(unittest.TestCase):
    def test_cpus_without_a_usable_number_of_cores_share_one_socket(self) -> None:
        for cpus, cores, expected in ((8, 4, (2, 4)), (8, None, (1, 8)), (6, 4, (1, 6)), (2, 1, (2, 1))):
            with self.subTest(cpus=cpus, cores=cores):
                self.assertEqual(vm_description.topology(cpus, cores), expected)

    def test_proxmox_counts_the_cpus_that_are_plugged_in(self) -> None:
        source = manifest("pve-uefi-tpm")
        source["vm_config"]["config"].update(sockets=4, cores=2, vcpus=4)
        vm = cross_restore.describe_vm(source)
        self.assertEqual((vm.sockets, vm.cores_per_socket), (2, 2))


class OlderAndUnusablePointTests(unittest.TestCase):
    def test_a_size_recorded_in_gb_alone_is_enough(self) -> None:
        source = manifest("vsphere-linux")
        for disk in source["disks"]:
            del disk["capacity_bytes"]
        self.assertEqual(
            [disk.capacity_bytes for disk in cross_restore.describe_vm(source).disks], [80 * GIB, 100 * GIB]
        )

    def test_a_point_that_cannot_be_described_says_what_it_lacks(self) -> None:
        whole = manifest("vsphere-linux")
        for change, message in (
            ({"hypervisor_kind": "xcp-ng"}, "comes from xcp-ng"),
            ({"hypervisor_kind": None}, "an unknown platform"),
            ({"vm_config": None}, "records no VM configuration"),
            ({"vm_config": {**whole["vm_config"], "num_cpu": None}}, "no number of CPUs"),
            ({"vm_config": {**whole["vm_config"], "memory_mb": 0}}, "no memory size"),
            ({"disks": [{"disk_label": "Hard disk 1"}]}, "no size of disk Hard disk 1"),
        ):
            with self.subTest(message), self.assertRaisesRegex(vm_description.VmDescriptionError, message):
                cross_restore.describe_vm({**copy.deepcopy(whole), **change})

        without_lines = manifest("pve-uefi-tpm")
        del without_lines["vm_config"]["config"]
        with self.assertRaisesRegex(vm_description.VmDescriptionError, "no Proxmox VE configuration"):
            cross_restore.describe_vm(without_lines)


if __name__ == "__main__":
    unittest.main()
