# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The guest profiles and what they allow."""

from __future__ import annotations

import unittest
from typing import Any

from python.srv.convert import profiles, support
from python.srv.plugins.hyperv import target as hyperv
from python.srv.plugins.pve import target as pve
from python.srv.plugins.vcenter import vcenter_target as vcenter

RULES = {
    "vsphere": [vcenter.hardware_rules],
    "proxmox-ve": [pve.hardware_rules],
    "hyper-v": [lambda _vm: hyperv.GENERATION_1, lambda _vm: hyperv.GENERATION_2],
}


def found(*systems: dict[str, Any], encrypted: tuple[str, ...] = (), damaged: tuple[str, ...] = ()) -> dict[str, Any]:
    volumes = [{"device": f"/dev/sda{number}", "type": kind} for number, kind in enumerate(encrypted, start=1)]
    return {"systems": list(systems), "encrypted": volumes, "damaged": list(damaged), "replayed": []}


def windows(build: int, variant: str = "server", **more: Any) -> dict[str, Any]:
    known = {"family": "windows", "name": "Windows", "build": build, "variant": variant, "architecture": "x86_64"}
    return {**known, "version": "10.0", "root": "/dev/sda2", "hibernated": False, "kernels": [], **more}


def linux(distribution: str, version: str, **more: Any) -> dict[str, Any]:
    known = {"family": "linux", "name": f"{distribution} {version}", "distribution": distribution, "version": version}
    return {**known, "architecture": "x86_64", "root": "/dev/sda1", "hibernated": False, "kernels": [], **more}


def kernel(version: str, *modules: str) -> dict[str, Any]:
    return {"version": version, "modules": list(modules)}


def codes(problems: list[support.Problem]) -> list[str]:
    return [problem.code for problem in problems]


class ProfileTests(unittest.TestCase):
    def test_every_model_a_restore_can_choose_has_a_profile(self) -> None:
        from types import SimpleNamespace

        vm = SimpleNamespace(guest=None, guest_os="")
        for platform, rule_sets in RULES.items():
            profile = profiles.platform(platform)
            for rules in rule_sets:
                with self.subTest(platform=platform):
                    self.assertLessEqual({model.id for model in rules(vm).controllers}, set(profile.controllers))
                    self.assertLessEqual({model.id for model in rules(vm).adapters}, set(profile.adapters))

    def test_a_profile_names_its_platform_and_has_a_version(self) -> None:
        for platform in profiles.PLATFORMS:
            profile = profiles.platform(platform)
            self.assertEqual((profile.platform, profile.version >= 1), (platform, True))
        self.assertIsNone(profiles.platform("mock"))

    def test_a_bios_guest_on_hyper_v_needs_the_drivers_of_its_ide_disk_too(self) -> None:
        profile = profiles.platform("hyper-v")

        self.assertNotIn("ata_piix", profile.boot_hardware("scsi", "efi").linux_modules)
        self.assertIn("ata_piix", profile.boot_hardware("scsi", "bios").linux_modules)
        with self.assertRaisesRegex(profiles.ProfileError, "no disk controller virtio-scsi"):
            profile.boot_hardware("virtio-scsi", "efi")


class SupportTests(unittest.TestCase):
    def test_recent_guests_can_be_changed(self) -> None:
        for system in (
            windows(17763),
            windows(20348),
            windows(26100),
            windows(22631, "client"),
            windows(28000, "client"),
            linux("debian", "13"),
            linux("ubuntu", "24.04"),
            linux("rocky", "9.6"),
            linux("rhel", "10.1"),
            linux("almalinux", "8.10"),
        ):
            with self.subTest(name=system["name"], build=system.get("build")):
                self.assertEqual(support.refusals(found(system)), [])

    def test_others_are_refused(self) -> None:
        for system in (
            windows(14393),
            windows(19045, "client"),
            windows(25398),
            linux("debian", "11"),
            linux("ubuntu", "20.04"),
            linux("ubuntu", "24.10"),
            linux("sles", "15.6"),
            linux("rhel", "7.9"),
            {**linux("freebsd", "14"), "family": "freebsd"},
        ):
            with self.subTest(name=system["name"], build=system.get("build")):
                self.assertEqual(codes(support.refusals(found(system))), ["guest_version"])

    def test_an_encrypted_system_volume_is_named(self) -> None:
        problem = support.refusals(found(encrypted=("bitlocker", "crypto_luks")))[0]

        self.assertEqual(problem.code, "guest_encrypted")
        self.assertIn("/dev/sda1 (BitLocker), /dev/sda2 (LUKS)", problem.text)

    def test_an_encrypted_volume_of_data_is_a_warning(self) -> None:
        seen = found(windows(26100), encrypted=("bitlocker",))

        self.assertEqual((codes(support.refusals(seen)), codes(support.warnings(seen))), ([], ["volume_encrypted"]))

    def test_disks_without_one_readable_guest_are_refused(self) -> None:
        two = found(windows(26100), linux("debian", "13"))

        self.assertEqual(codes(support.refusals(found())), ["guest_not_found"])
        self.assertEqual(codes(support.refusals(found(damaged=("/dev/sda2",)))), ["volume_damaged"])
        self.assertEqual(codes(support.refusals(two)), ["several_guests"])

    def test_every_reason_is_given_at_once(self) -> None:
        system = linux("debian", "11", architecture="i386", hibernated=True)

        self.assertEqual(
            codes(support.refusals(found(system))), ["guest_architecture", "guest_version", "guest_hibernated"]
        )


class DriverTests(unittest.TestCase):
    BOOT = profiles.Hardware(linux_modules=("virtio_pci", "virtio_scsi"))
    NETWORK = profiles.Hardware(linux_modules=("virtio_net",))

    def problems(self, *kernels: dict[str, Any]) -> tuple[list[str], list[str]]:
        seen = found(linux("debian", "13", kernels=list(kernels)))
        refused, warned = support.hardware_problems(seen, self.BOOT, self.NETWORK, profiles.platform("proxmox-ve"))
        return codes(refused), codes(warned)

    def test_one_kernel_with_the_drivers_is_enough(self) -> None:
        full = kernel("6.12", "virtio_pci", "virtio_scsi", "virtio_net")

        self.assertEqual(self.problems(full), ([], []))
        self.assertEqual(self.problems(full, kernel("6.1", "virtio_net")), ([], ["kernel_cannot_start"]))

    def test_without_any_the_guest_would_not_start(self) -> None:
        self.assertEqual(self.problems(kernel("6.1", "virtio_pci", "virtio_net")), (["kernel_driver_missing"], []))
        self.assertEqual(self.problems(), (["kernel_not_found"], []))

    def test_a_missing_network_driver_is_a_warning(self) -> None:
        self.assertEqual(self.problems(kernel("6.1", "virtio_pci", "virtio_scsi")), ([], ["kernel_without_network"]))


class WindowsDriverTests(unittest.TestCase):
    def problems(
        self, target: str, controller: str, adapter: str, *, installs_tools: bool = True, **system: Any
    ) -> tuple[list[str], list[str]]:
        profile = profiles.platform(target)
        known = {"drivers": ["LSI_SAS", "stornvme", "vmbus", "storvsc", "storflt"], "driver_packages": ["wnetvsc.inf"]}
        refused, warned = support.hardware_problems(
            found(windows(17763, **{**known, **system})),
            profile.boot_hardware(controller, "efi"),
            profile.network_hardware(adapter),
            profile,
            installs_tools=installs_tools,
        )
        return codes(refused), codes(warned)

    def test_windows_server_2019_has_no_pvscsi(self) -> None:
        self.assertEqual(self.problems("vsphere", "pvscsi", "vmxnet3"), (["driver_missing"], []))
        self.assertEqual(self.problems("vsphere", "lsi-sas", "vmxnet3"), ([], []))

    def test_the_drivers_of_the_payload_count_as_there(self) -> None:
        self.assertEqual(self.problems("proxmox-ve", "virtio-scsi", "virtio", installs_tools=False), ([], []))

    def test_a_network_driver_can_come_with_the_tools(self) -> None:
        self.assertEqual(
            self.problems("vsphere", "nvme", "vmxnet3", installs_tools=False), ([], ["network_driver_missing"])
        )
        self.assertEqual(self.problems("hyper-v", "scsi", "legacy"), ([], ["network_driver_missing"]))
        self.assertEqual(self.problems("hyper-v", "scsi", "synthetic"), ([], []))

    def test_every_release_of_windows_has_its_drivers_on_the_iso(self) -> None:
        for build, variant, folder in ((17763, "server", "2k19"), (26100, "server", "2k25"), (26200, "client", "w11")):
            self.assertEqual(profiles.windows_release(windows(build, variant)).virtio_win, folder)
