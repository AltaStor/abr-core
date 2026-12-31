# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import contextlib
import itertools
import unittest
from pathlib import Path
from unittest.mock import patch

from python.srv.core.mongo_db_wrapper import HYPERVISORS, REPOSITORIES
from python.srv.plugins.hyperv import hyperv_restore
from python.srv.plugins.hyperv.hyperv import HyperVError, HyperVUnreachableError

FOLDER = r"C:\ClusterStorage\Volume1\db"
OLD = {0: rf"{FOLDER}\disk0.vhdx", 1: rf"{FOLDER}\disk1.vhdx"}
CLUSTER_ERROR = "Access is denied"
SCRIPT = Path(hyperv_restore.__file__).resolve().parent / "scripts" / "replace_disks.ps1"


class ClusteredVm:
    cluster_name = "HV-CLUSTER"

    def __init__(self) -> None:
        self.drives = dict(OLD)
        self.files = set(OLD.values())
        self.fails_at: int | None = None
        self.failure: Exception = HyperVError("PowerShell failed on HV-02: the disk is in use")
        self.changes_first = False
        self.fails_back = False
        self.cluster_error = ""

    def locate_vm(self, _vm_id):
        return {"computer": "HV-02", "name": "db", "checkpoint_count": 0}

    def resolve_node(self, name):
        return name

    def get_vm_disks(self, _vm_id):
        return [{"slot": f"SCSI0:{location}", "current_datastore_path": path} for location, path in sorted(self.drives.items())]

    def replace_vm_disks(self, _vm_id, disks, *, every_disk=False):
        back = every_disk
        if back and self.fails_back:
            raise HyperVError("the drive is locked")
        rows = []
        for disk in disks:
            location = disk["controller_location"]
            if location == self.fails_at and not back:
                if self.changes_first:
                    self.drives[location] = disk["path"]
                raise self.failure
            rows.append({**disk, "previous_path": self.drives.get(location, ""), "cluster_error": self.cluster_error})
            self.drives[location] = disk["path"]
        return rows

    def remove_files(self, _node, paths):
        self.files -= set(paths)
        return []

    def host_resources(self, _node):
        return {"volumes": [{"name": r"C:\ClusterStorage\Volume1", "free": 1 << 40}], "switches": [], "vm_names": []}

    def create_folders(self, _node, _folders, _paths):
        return [], []

    def set_vm_hardware(self, _vm_id, _config):
        return [], []

    def get_vm_restore_metadata(self, _vm_id):
        return {}

    def power_off_vm(self, _vm_id):
        return {"previous_state": "Running"}

    def ensure_disk_tool(self, _node):
        return "tool"

    def take_host_notices(self, _node):
        return []

    def stop_disk_tool(self, _node, _paths):
        return []

    def remove_empty_folders(self, _node, _folders):
        return []


class InPlaceDiskTests(unittest.TestCase):
    def setUp(self) -> None:
        self.vm = ClusteredVm()
        HYPERVISORS["hv"] = {"id": "hv", "name": "HV", "kind": "hyper-v", "metadata": {}}
        REPOSITORIES["repo"] = {"id": "repo", "name": "Repo", "type": "s3"}
        self.addCleanup(HYPERVISORS.pop, "hv")
        self.addCleanup(REPOSITORIES.pop, "repo")
        self.updates: list[dict] = []
        manifest = {
            "vm_name": "db",
            "vm_external_id": "vm-1",
            "vm_config": {},
            "disks": [
                {
                    "slot": f"SCSI0:{location}", "controller_type": "SCSI", "controller_number": 0, "controller_location": location,
                    "datastore_path": path, "capacity_bytes": 1 << 30, "allocated_bytes": 1 << 20, "abr_backup_name": f"{location}.vhdx",
                }
                for location, path in OLD.items()
            ],
        }
        replaced = {
            "connection_settings": {"host": "hv.example.test"},
            "_load_manifest": manifest,
            "_restore_layers": [{"abr_backup_name": "layer"}],
            "restored_estimate": (1 << 20, "data"),
            "_restore_runs": [],
            "_restore_adapters": None,
            "_restore_boot_order": True,
            "_kept_as_they_are": [],
        }
        for name, value in replaced.items():
            self.enterContext(patch.object(hyperv_restore, name, return_value=value))
        self.enterContext(patch.object(hyperv_restore, "_restore_disk_layers", side_effect=lambda _c, _n, _r, path, **_k: self.vm.files.add(path)))
        self.enterContext(patch.object(hyperv_restore, "open_node", side_effect=lambda _connection: contextlib.nullcontext(self.vm)))
        self.enterContext(patch.object(hyperv_restore.time, "sleep"))
        for name in ("for_hyperv_host", "ensure_hyperv_repository", "ensure_hosts_account"):
            self.enterContext(patch.object(hyperv_restore.vhdx_tool, name, side_effect=lambda repository, *_args: repository))
        self.enterContext(patch("python.srv.services.engine.inventory_admin.schedule_inventory_discovery"))

    def restore(self) -> dict:
        return hyperv_restore.run_hyperv_restore(
            {"id": "task-1", "hypervisor_id": "hv", "parameters": {"restore_mode": "in_place", "point_id": "p", "repository_id": "repo"}},
            self.updates.append,
        )

    def failed(self) -> str:
        with self.assertRaises(hyperv_restore.HyperVRestoreError) as caught:
            self.restore()
        return str(caught.exception)

    def test_the_vm_gets_the_restored_disks_and_the_old_files_go(self) -> None:
        result = self.restore()

        self.assertEqual(self.vm.files, set(self.vm.drives.values()))
        self.assertTrue(all("-restored-" in path for path in self.vm.drives.values()))
        self.assertEqual(result["warnings"], [])

    def test_a_failure_at_any_disk_leaves_the_vm_on_the_disks_it_had(self) -> None:
        failures = (HyperVError("the disk is in use"), HyperVUnreachableError("hv.example.test", [5985]))
        for location, failure, changed in itertools.product(OLD, failures, (False, True)):
            with self.subTest(location=location, failure=type(failure).__name__, changed=changed):
                self.vm.__init__()
                self.vm.fails_at, self.vm.failure, self.vm.changes_first = location, failure, changed

                self.assertEqual(self.failed(), str(failure))

                self.assertEqual(self.vm.drives, OLD)
                self.assertEqual(self.vm.files, set(OLD.values()))

    def test_a_stop_after_the_change_leaves_the_vm_on_the_disks_it_had_and_no_files(self) -> None:
        def stop(update: dict) -> None:
            if "now uses the restored disks" in str(update.get("message")):
                raise hyperv_restore.TaskStopRequested("Session stop requested")

        with patch.object(self, "updates", new=type("Stops", (), {"append": staticmethod(stop)})), self.assertRaises(
            hyperv_restore.TaskStopRequested
        ):
            self.restore()

        self.assertEqual(self.vm.drives, OLD)
        self.assertEqual(self.vm.files, set(OLD.values()))

    def test_a_vm_that_cannot_go_back_keeps_the_files_it_uses_and_the_session_names_both(self) -> None:
        self.vm.fails_at, self.vm.fails_back = 1, True

        message = self.failed()

        self.assertIn("-restored-", self.vm.drives[0])
        self.assertLessEqual(set(self.vm.drives.values()), self.vm.files)
        self.assertIn("the disk is in use. Could not point the VM back at all its original disks: the drive is locked", message)
        self.assertIn(f"Its original disks are {OLD[0]}, {OLD[1]}; check the drives", message)
        self.assertEqual(len(self.vm.files), 3)

    def test_a_stop_that_could_not_be_undone_says_so(self) -> None:
        self.vm.fails_back = True

        def stop(update: dict) -> None:
            if "now uses the restored disks" in str(update.get("message")):
                raise hyperv_restore.TaskStopRequested("Session stop requested")

        with patch.object(self, "updates", new=type("Stops", (), {"append": staticmethod(stop)})), self.assertRaises(
            hyperv_restore.TaskStopRequested
        ) as caught:
            self.restore()

        self.assertIn("Session stop requested; Could not point the VM back at all its original disks", str(caught.exception))
        self.assertLessEqual(set(self.vm.drives.values()), self.vm.files)

    def test_a_cluster_record_left_behind_is_a_warning_with_the_command(self) -> None:
        self.vm.cluster_error = CLUSTER_ERROR

        [warning] = self.restore()["warnings"]

        self.assertIn(f"The disks of db are changed, but its record in the cluster could not be updated: {CLUSTER_ERROR}", warning)
        self.assertIn("Update-ClusterVirtualMachineConfiguration -VMId vm-1", warning)

    def test_the_script_accepts_only_the_error_of_the_cluster_and_only_with_the_drive_changed(self) -> None:
        script = SCRIPT.read_text(encoding="utf-8")

        accepted = script.index("if ($reason -match 'Update-ClusterVirtualMachineConfiguration')")
        checked = script.index("$changed = $current -eq $wanted")
        updated = script.index("Update-ClusterVirtualMachineConfiguration -VMId $vm.Id")
        self.assertLess(accepted, checked)
        self.assertLess(checked, updated)


if __name__ == "__main__":
    unittest.main()
