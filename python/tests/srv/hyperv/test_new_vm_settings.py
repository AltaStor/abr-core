# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import patch

from python.srv.plugins.hyperv import hyperv_restore
from python.srv.plugins.hyperv.hyperv import (
    SCRIPT_LIBRARIES,
    HyperVError,
    HyperVNode,
    recorded_mac,
    recorded_vlan,
    vlan_text,
)

SCRIPTS = Path(hyperv_restore.__file__).resolve().parent / "scripts"
CONFIG = {
    "generation": 1,
    "version": "9.0",
    "num_cpu": 2,
    "memory_mb": 1024,
    "network_adapters": [
        {"label": "Network Adapter", "target_switch": "Management", "mac": "00:15:5D:5A:0F:01", "dynamic_mac": False},
        {"label": "Legacy Network Adapter", "target_switch": "", "mac": "000000000000", "legacy": True},
    ],
    "dvd_drives": [{"slot": "IDE1:0", "controller_type": "IDE", "controller_number": 1, "controller_location": 0,
                    "path": r"D:\iso\setup.iso"}],
}


class _Node(HyperVNode):
    """A node that records the scripts it is asked to run, instead of running them on a host."""

    def __init__(self, created: dict | None = None) -> None:
        super().__init__("hv.local", "CORP\\svc", "secret")
        self.sent: list[tuple[str, dict]] = []
        self.created = created or {"vm_id": "VM-1", "path": r"C:\VMs", "version": "9.0", "version_kept": True}

    def resolve_node(self, name: str) -> str:
        return "HV-01"

    def _run_script(self, name, args, node=None, **_kwargs):
        self.sent.append((name, args))
        return [self.created]


class CreateVmShellTests(unittest.TestCase):
    def _create(self, config: dict, **created) -> tuple[dict, dict]:
        node = _Node({"vm_id": "VM-1", "path": r"C:\VMs", **created})
        result = node.create_vm_shell(
            vm_name="restored", host_name="HV-01", datastore_name=r"C:\VMs", config_metadata=config, disk_layout=[]
        )
        return node.sent[0][1], result

    def test_the_backup_version_and_its_legacy_adapters_go_to_the_host(self) -> None:
        args, _ = self._create(CONFIG)

        self.assertEqual(args["version"], "9.0")
        self.assertEqual([adapter["legacy"] for adapter in args["network_adapters"]], [False, True])

    def test_mac_addresses_are_kept_only_when_asked_for(self) -> None:
        plain, _ = self._create(CONFIG)
        kept, _ = self._create({**CONFIG, "keep_mac_addresses": True})

        self.assertEqual([adapter["mac"] for adapter in plain["network_adapters"]], ["", ""])
        # An adapter that never ran with its dynamic address has none to keep.
        self.assertEqual([adapter["mac"] for adapter in kept["network_adapters"]], ["00155D5A0F01", ""])

    def test_dvd_drives_are_recreated_in_their_slots_with_their_media(self) -> None:
        args, _ = self._create(CONFIG)

        self.assertEqual(
            args["dvd_drives"],
            [{"slot": "IDE1:0", "controller_number": 1, "controller_location": 0, "path": r"D:\iso\setup.iso"}],
        )

    def test_a_backup_that_does_not_record_dvd_drives_leaves_those_of_a_new_vm(self) -> None:
        args, _ = self._create({key: value for key, value in CONFIG.items() if key != "dvd_drives"})

        self.assertIsNone(args["dvd_drives"])

    def test_a_dvd_drive_on_a_scsi_controller_gets_that_controller(self) -> None:
        dvd = [{"slot": "SCSI1:0", "controller_type": "SCSI", "controller_number": 1, "controller_location": 0}]

        args, _ = self._create({**CONFIG, "generation": 2, "dvd_drives": dvd})

        self.assertEqual(args["scsi_controllers"], 2)

    def test_what_the_host_could_not_give_comes_back(self) -> None:
        missing = [{"slot": "IDE1:0", "path": r"D:\iso\setup.iso"}]

        _, result = self._create(CONFIG, version="12.0", version_kept=False, missing_media=missing)

        self.assertEqual((result["version"], result["version_kept"]), ("12.0", False))
        self.assertEqual(result["missing_media"], missing)


class AdapterSettingsTests(unittest.TestCase):
    TRUNK = {"mode": "Trunk", "native_id": 5, "allowed": "5,10-12"}
    SETTINGS = {"mac_spoofing": "On", "maximum_bandwidth": "100000000"}

    def test_the_vlan_and_the_settings_of_an_adapter_go_to_the_host(self) -> None:
        adapter = {"label": "nic", "vlan_mode": "Trunk", "vlan_id": 0, "vlan": self.TRUNK, "settings": self.SETTINGS}
        node = _Node()

        node.create_vm_shell(
            vm_name="restored", host_name="HV-01", datastore_name=r"C:\VMs", config_metadata={"network_adapters": [adapter]}
        )

        [sent] = node.sent[0][1]["network_adapters"]
        self.assertEqual((sent["vlan"], sent["settings"]), (self.TRUNK, self.SETTINGS))

    def test_older_restore_points_give_back_what_they_recorded(self) -> None:
        self.assertEqual(recorded_vlan({"vlan_mode": "Access", "vlan_id": 42}), {"mode": "Access", "id": 42})
        self.assertEqual(recorded_vlan({"vlan_mode": "Untagged", "vlan_id": 0}), {"mode": "Untagged"})
        # The VLANs of a trunk or private adapter were not recorded, so there is nothing to set.
        for mode in ("Trunk", "Private", ""):
            self.assertEqual(recorded_vlan({"vlan_mode": mode, "vlan_id": 0}), {})

    def test_a_vlan_is_told_in_words(self) -> None:
        private = {"mode": "Isolated", "primary_id": 10, "secondary": "20"}

        self.assertEqual(vlan_text({"mode": "Access", "id": 42}), "VLAN 42")
        self.assertEqual(vlan_text(self.TRUNK), "a trunk of VLANs 5,10-12 with native VLAN 5")
        self.assertEqual(vlan_text(private), "private VLAN 10 (isolated, secondary 20)")
        self.assertEqual(vlan_text({"mode": "Untagged"}), "untagged")

    def test_the_session_tells_what_was_set_and_warns_of_what_the_host_refused(self) -> None:
        row = {
            "label": "nic",
            "changed": [{"setting": "MAC address spoofing", "before": "Off", "after": "On"}],
            "failed": [{"setting": "SR-IOV weight", "after": "50", "reason": "not supported by the switch"}],
        }
        warnings: list[str] = []
        with patch.object(hyperv_restore, "_emit") as emit, patch.object(hyperv_restore, "_warn"):
            hyperv_restore._report_adapter_settings(row, "vm", warnings, None, 86)

        self.assertEqual(
            emit.call_args.args[3], "Network adapter nic of vm set to the backup's MAC address spoofing (Off -> On)"
        )
        self.assertEqual(
            warnings, ["Network adapter nic of vm does not have the backup's SR-IOV weight (50): not supported by the switch"]
        )

    def test_the_scripts_that_read_or_set_adapters_get_the_functions_for_it(self) -> None:
        for name in ("vm_config.ps1", "create_vm.ps1", "restore_adapters.ps1"):
            with self.subTest(name):
                self.assertEqual(SCRIPT_LIBRARIES[name], ("adapter_settings.ps1",))
                self.assertRegex((SCRIPTS / name).read_text(encoding="utf-8"), r"[GS]et-AbrAdapterSettings")


SERVICES = [
    {"id": "2497F4DE-E9FA-4204-80E4-4B75C46419C0", "name": "Time Synchronization", "enabled": False},
    {"id": "6C09BB55-D683-4DA0-8931-C9BF705F6480", "name": "Guest Service Interface", "enabled": True},
]


class IntegrationServiceTests(unittest.TestCase):
    def _hardware_args(self, config: dict) -> dict:
        node = _Node()
        with patch.object(node, "_run_vm_script", return_value=[{"changed": []}]) as run:
            node.set_vm_hardware("VM-1", config)
        vm_id, name, args = run.call_args.args
        self.assertEqual((vm_id, name), ("VM-1", "set_hardware.ps1"))
        return args

    def test_services_the_host_did_not_set_come_back_apart_from_the_changes(self) -> None:
        node = _Node()
        row = {
            "changed": [{"setting": "integration service Heartbeat", "before": "off", "after": "on"}],
            "services_not_set": [{"name": "Guest Service Interface", "enabled": True, "error": ""}],
        }
        with patch.object(node, "_run_vm_script", return_value=[row]):
            changed, not_set = node.set_vm_hardware("VM-1", {**CONFIG, "integration_services": SERVICES})

        self.assertEqual(changed, row["changed"])
        self.assertEqual(not_set, row["services_not_set"])

    def test_a_host_that_answers_nothing_changed_nothing(self) -> None:
        node = _Node()
        with patch.object(node, "_run_vm_script", return_value=[]):
            self.assertEqual(node.set_vm_hardware("VM-1", CONFIG), ([], []))

    def test_the_recorded_services_go_to_the_host_with_the_other_settings(self) -> None:
        args = self._hardware_args({**CONFIG, "integration_services": SERVICES})

        self.assertEqual(args["integration_services"], SERVICES)

    def test_a_point_that_recorded_no_services_leaves_those_of_the_vm(self) -> None:
        self.assertIsNone(self._hardware_args(CONFIG)["integration_services"])

    def test_the_backup_records_each_service_by_its_id_name_and_state(self) -> None:
        script = (SCRIPTS / "vm_config.ps1").read_text(encoding="utf-8")

        self.assertIn("integration_services = @(Get-VMIntegrationService -VM $vm", script)
        self.assertIn("id = [string]$_.Id -replace '^.*\\\\', ''; name = [string]$_.Name; enabled = [bool]$_.Enabled", script)

    def test_the_restore_turns_each_service_on_or_off_and_reports_it(self) -> None:
        script = (SCRIPTS / "set_hardware.ps1").read_text(encoding="utf-8")

        self.assertIn("$service | Enable-VMIntegrationService", script)
        self.assertIn("$service | Disable-VMIntegrationService", script)
        toggle = script.index("Enable-VMIntegrationService")
        self.assertLess(script.rindex("try {", 0, toggle), toggle)
        self.assertIn("services_not_set = $notSet", script)
        self.assertIn('$settings["integration service $($service.Name)"]', script)
        self.assertEqual(
            hyperv_restore._setting_change(
                {"setting": "integration service Time Synchronization", "before": "on", "after": "off"}
            ),
            "integration service Time Synchronization (on -> off)",
        )


class RecordedMacTests(unittest.TestCase):
    def test_an_address_in_any_spelling_becomes_twelve_hex_digits(self) -> None:
        self.assertEqual(recorded_mac({"mac": "00-15-5d-5a-0f-01"}), "00155D5A0F01")

    def test_zeros_and_nothing_are_no_address(self) -> None:
        for mac in ("000000000000", "", None, "00:15"):
            self.assertEqual(recorded_mac({"mac": mac}), "")


class _Restored:
    def __init__(self, changed=None, error: Exception | None = None, not_set=None) -> None:
        self.changed = changed or []
        self.not_set = not_set or []
        self.error = error
        self.hardware: list[tuple[str, dict]] = []

    def set_vm_hardware(self, vm_id, config):
        self.hardware.append((vm_id, config))
        if self.error:
            raise self.error
        return self.changed, self.not_set


class CompleteNewVmTests(unittest.TestCase):
    def _complete(self, node: _Restored, created: dict) -> tuple[list, list[str]]:
        notes: list = []
        warnings: list[str] = []
        with (
            patch.object(hyperv_restore, "_emit", side_effect=lambda *a, **k: notes.append(("info", a[3]))),
            patch.object(hyperv_restore, "_warn", side_effect=lambda *a, **k: notes.append(("warn", a[3]))),
        ):
            hyperv_restore._complete_new_vm(node, created, "restored", "HV-01", CONFIG, warnings, None)
        return notes, warnings

    def test_the_new_vm_gets_the_settings_an_in_place_restore_sets(self) -> None:
        changed = [{"setting": "checkpoint type", "before": "Production", "after": "ProductionOnly"}]
        node = _Restored(changed)

        notes, warnings = self._complete(node, {"vm_id": "VM-1", "version": "9.0", "version_kept": True})

        self.assertEqual(node.hardware, [("VM-1", CONFIG)])
        self.assertEqual(
            notes, [("info", "restored set to the backup's checkpoint type (Production -> ProductionOnly)")]
        )
        self.assertEqual(warnings, [])

    def test_settings_that_cannot_be_set_are_a_warning(self) -> None:
        notes, warnings = self._complete(_Restored(error=HyperVError("Set-VMProcessor failed")), {"vm_id": "VM-1"})

        self.assertEqual(len(warnings), 1)
        self.assertIn("not all of the backup's processor, memory, start settings and integration services could be set", warnings[0])
        self.assertEqual(notes[0][0], "warn")

    def test_a_service_the_host_did_not_set_is_a_warning_and_the_rest_goes_on(self) -> None:
        not_set = [
            {"name": "Guest Service Interface", "enabled": True, "error": ""},
            {"name": "Time Synchronization", "enabled": False, "error": "The operation failed."},
        ]
        changed = [{"setting": "checkpoint type", "before": "Production", "after": "Standard"}]

        notes, warnings = self._complete(
            _Restored(changed, not_set=not_set), {"vm_id": "VM-1", "version": "9.0", "version_kept": True}
        )

        self.assertEqual(notes[0], ("info", "restored set to the backup's checkpoint type (Production -> Standard)"))
        self.assertEqual(
            warnings,
            [
                "The backup's integration service Guest Service Interface (on) is not set on restored: "
                "HV-01 has no such service",
                "The integration service Time Synchronization of restored could not be turned off as the backup "
                "recorded: The operation failed. Turn it off in the VM's settings",
            ],
        )

    def test_a_host_that_cannot_create_the_backup_version_says_so(self) -> None:
        _, warnings = self._complete(_Restored(), {"vm_id": "VM-1", "version": "12.0", "version_kept": False})

        self.assertEqual(len(warnings), 1)
        self.assertIn("has configuration version 12.0, the default of HV-01", warnings[0])
        self.assertIn("cannot create the backup's version 9.0", warnings[0])

    def test_missing_media_leaves_an_empty_drive_and_a_warning(self) -> None:
        media = [{"slot": "IDE1:0", "path": r"D:\iso\setup.iso"}]
        created = {"vm_id": "VM-1", "version": "9.0", "version_kept": True, "missing_media": media}

        _, warnings = self._complete(_Restored(), created)

        self.assertEqual(warnings, [r"The DVD drive IDE1:0 of restored is empty: HV-01 has no D:\iso\setup.iso"])


CSV = r"C:\ClusterStorage\Volume2"
SHARED = [rf"{CSV}\Hyper-V\copy", rf"{CSV}\Hyper-V\copy\Virtual Hard Disks\disk0.vhdx"]


class ClusterRoleChoiceTests(unittest.TestCase):
    def test_a_copy_of_a_highly_available_vm_on_shared_storage_gets_a_role(self) -> None:
        self.assertEqual(hyperv_restore.cluster_role_choice(None, True, "HV-CLUSTER", SHARED), (True, ""))

    def test_a_copy_of_a_vm_of_one_host_gets_none_unless_asked(self) -> None:
        self.assertEqual(hyperv_restore.cluster_role_choice(None, False, "HV-CLUSTER", SHARED), (False, ""))
        self.assertEqual(hyperv_restore.cluster_role_choice(True, False, "HV-CLUSTER", SHARED), (True, ""))

    def test_no_role_is_given_when_the_restore_says_so(self) -> None:
        self.assertEqual(hyperv_restore.cluster_role_choice(False, True, "HV-CLUSTER", SHARED), (False, ""))

    def test_a_file_on_a_local_volume_keeps_the_role_away_and_is_named(self) -> None:
        paths = [SHARED[0], r"D:\VMs\copy\disk1.vhdx"]

        wanted, reason = hyperv_restore.cluster_role_choice(None, True, "HV-CLUSTER", paths)

        self.assertFalse(wanted)
        self.assertIn(r"D:\VMs\copy\disk1.vhdx is not on a Cluster Shared Volume or a share", reason)

    def test_a_host_outside_a_cluster_gets_no_role(self) -> None:
        self.assertEqual(
            hyperv_restore.cluster_role_choice(True, True, None, SHARED), (False, "its host is not a node of a cluster")
        )

    def test_a_vm_of_one_host_needs_no_reason(self) -> None:
        self.assertEqual(hyperv_restore.cluster_role_choice(None, False, None, [r"D:\VMs\copy"]), (False, ""))

    def test_a_share_is_shared_storage(self) -> None:
        self.assertTrue(hyperv_restore.on_shared_storage(r"\\filer\vms\copy\disk0.vhdx"))
        self.assertTrue(hyperv_restore.on_shared_storage(r"c:\clusterstorage\volume1\copy"))
        self.assertFalse(hyperv_restore.on_shared_storage(r"C:\ClusterStorageX\copy"))


class AddClusterRoleTests(unittest.TestCase):
    def _add(self, error: Exception | None = None) -> tuple[list, list[str]]:
        class Node:
            def add_cluster_role(self, vm_id):
                if error:
                    raise error
                return {"group": "copy", "owner": "AS-HV-TEST-02"}

        notes: list = []
        warnings: list[str] = []
        with (
            patch.object(hyperv_restore, "_emit", side_effect=lambda *a, **k: notes.append(("info", a[3]))),
            patch.object(hyperv_restore, "_warn", side_effect=lambda *a, **k: notes.append(("warn", a[3]))),
        ):
            hyperv_restore._add_cluster_role(Node(), "VM-1", "copy", "HV-CLUSTER", warnings, None)
        return notes, warnings

    def test_the_session_names_the_role_and_its_node(self) -> None:
        notes, warnings = self._add()

        self.assertEqual(
            notes, [("info", "copy is highly available in cluster HV-CLUSTER: role copy on AS-HV-TEST-02")]
        )
        self.assertEqual(warnings, [])

    def test_a_role_that_cannot_be_added_is_a_warning(self) -> None:
        _, warnings = self._add(HyperVError("the configuration is on local storage"))

        self.assertEqual(len(warnings), 1)
        self.assertIn("could not be made highly available in cluster HV-CLUSTER", warnings[0])
        self.assertIn("Configure Role, Virtual Machine", warnings[0])


class InPlaceMacTests(unittest.TestCase):
    def _sent(self, keep_mac: bool) -> list[dict]:
        sent: list = []

        class Node:
            def restore_vm_adapters(self, vm_id, adapters):
                sent.extend(adapters)
                return []

        adapter = {"label": "nic", "network": "Management", "mac": "00155D0A0B0C", "dynamic_mac": True}
        config = {"network_adapters": [adapter]}
        with patch.object(hyperv_restore, "_warn"), patch.object(hyperv_restore, "_emit"):
            hyperv_restore._restore_adapters(Node(), "vm-1", "vm", config, [], None, keep_mac=keep_mac)
        return sent

    def test_an_adapter_the_restore_adds_gets_the_recorded_address_when_asked_for(self) -> None:
        self.assertEqual([adapter["dynamic_mac"] for adapter in self._sent(False)], [True])
        self.assertEqual([adapter["dynamic_mac"] for adapter in self._sent(True)], [False])


class CreateVmScriptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.script = (SCRIPTS / "create_vm.ps1").read_text(encoding="utf-8")

    def test_the_version_is_asked_for_only_when_the_host_supports_it(self) -> None:
        self.assertIn("Get-VMHostSupportedVersion", self.script)
        asked = self.script.index("$create.Version = $version")
        self.assertLess(self.script.index("Get-VMHostSupportedVersion"), asked)

    def test_legacy_adapters_and_static_addresses_are_created(self) -> None:
        self.assertIn("$add.IsLegacy = $true", self.script)
        self.assertIn("$add.StaticMacAddress = [string]$adapter.mac", self.script)

    def test_dvd_media_the_host_lacks_leaves_the_drive_empty(self) -> None:
        self.assertIn("Test-Path -LiteralPath $media -PathType Leaf", self.script)
        self.assertIn("missing_media = @($missingMedia)", self.script)


if __name__ == "__main__":
    unittest.main()
