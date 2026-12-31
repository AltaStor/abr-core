# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import contextlib
import itertools
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from python.srv.core.mongo_db_wrapper import HYPERVISORS, REPOSITORIES, TASKS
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
        self.checkpoints: list[dict] = []
        self.chains: dict[str, list[str]] = {}
        self.busy_files = 0
        self.fails_back = False
        self.cluster_error = ""

    def locate_vm(self, _vm_id):
        return {"computer": "HV-02", "name": "db", "checkpoint_count": 0}

    def resolve_node(self, name):
        return name

    def get_vm_disks(self, _vm_id):
        return [
            {"slot": f"SCSI0:{location}", "current_datastore_path": path, "chain_paths": self.chains.get(path, [path])}
            for location, path in sorted(self.drives.items())
        ]

    def vm_checkpoints(self, _vm_id):
        return list(self.checkpoints)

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
        if self.busy_files and paths:
            self.busy_files -= 1
            return list(paths)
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
        self.manifest = manifest
        self.enterContext(
            patch.multiple(
                hyperv_restore,
                connection_settings=MagicMock(return_value={"host": "hv.example.test"}),
                _load_manifest=MagicMock(return_value=manifest),
                _restore_layers=MagicMock(return_value=[{"abr_backup_name": "layer"}]),
                restored_estimate=MagicMock(return_value=(1 << 20, "data")),
                _restore_runs=MagicMock(return_value=[]),
                _restore_adapters=MagicMock(return_value=None),
                _restore_boot_order=MagicMock(return_value=True),
                _kept_as_they_are=MagicMock(return_value=[]),
            )
        )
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

    def test_the_name_of_a_disk_does_not_grow_with_every_restore(self) -> None:
        again = "-restored-20261231122858-restored-20261231123508"
        for disk in self.manifest["disks"]:
            disk["datastore_path"] = disk["datastore_path"].replace(".vhdx", f"{again}.vhdx")

        self.restore()

        names = [path.rsplit("\\", 1)[1] for path in self.vm.drives.values()]
        self.assertEqual([len(name) for name in names], [len("disk0-restored-20261231122858.vhdx")] * 2)
        self.assertEqual([name[:15] for name in names], ["disk0-restored-", "disk1-restored-"])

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

    def checkpoint_during_the_restore(self, *, recovery: bool, name: str = "before the update") -> dict:
        layers = {path: path.replace(".vhdx", "_1.avhdx") for path in OLD.values()}
        checkpoint = {"id": "cp-1", "name": name, "recovery": recovery, "files": list(OLD.values()), "files_known": True}

        def take(*_args, **_kwargs):
            if not self.vm.checkpoints:
                self.vm.checkpoints.append(checkpoint)
                self.vm.chains = {layer: [layer, path] for path, layer in layers.items()}
                self.vm.drives = {location: layers[path] for location, path in OLD.items()}
                self.vm.files |= set(layers.values())
            return {"previous_state": "Off"}

        self.enterContext(patch.object(self.vm, "power_off_vm", side_effect=take))
        return checkpoint

    def running_backup(self, **changes) -> None:
        TASKS["backup-1"] = {
            "id": "backup-1", "task_type": "backup", "status": "running", "hypervisor_id": "hv", "resource_external_id": "VM-1", **changes,
        }
        self.addCleanup(TASKS.clear)

    def said(self) -> str:
        return "\n".join(str(update.get("message")) for update in self.updates)

    def test_the_old_disks_go_once_the_backup_has_removed_its_checkpoint(self) -> None:
        self.checkpoint_during_the_restore(recovery=True)
        self.running_backup()
        files_while_waiting: list[set[str]] = []

        def backup_ends(_seconds: float) -> None:
            files_while_waiting.append(set(self.vm.files))
            if len(files_while_waiting) == 3:
                self.vm.checkpoints.clear()

        with patch.object(hyperv_restore.time, "sleep", side_effect=backup_ends):
            result = self.restore()

        self.assertEqual(self.vm.files, set(self.vm.drives.values()))
        self.assertEqual(result["warnings"], [])
        self.assertTrue(all(set(OLD.values()) <= files for files in files_while_waiting))
        self.assertEqual(self.said().count("are deleted once backup session backup-1 has removed its checkpoint"), 1)
        self.assertIn("Removed 4 replaced disk file(s)", self.said())

    def test_the_disks_of_a_checkpoint_somebody_took_stay_and_are_named(self) -> None:
        self.checkpoint_during_the_restore(recovery=False)

        [warning] = self.restore()["warnings"]

        self.assertEqual(self.vm.files, set(self.vm.drives.values()) | set(OLD.values()))
        self.assertIn(f"since checkpoint(s) before the update, taken during the restore, need them: {OLD[0]}, {OLD[1]}", warning)
        self.assertNotIn("_1.avhdx", warning)
        self.assertEqual([update["warning"]["code"] for update in self.updates if update.get("warning")], ["in_place_checkpoint_disks"])

    def test_the_wait_for_a_backup_nobody_knows_ends_and_the_files_are_named(self) -> None:
        self.checkpoint_during_the_restore(recovery=True, name="backup checkpoint")
        clock = itertools.count(step=100)
        with patch.object(hyperv_restore.time, "monotonic", side_effect=lambda: next(clock)):
            [warning] = self.restore()["warnings"]

        self.assertIn("since checkpoint(s) backup checkpoint", warning)
        self.assertLessEqual(set(OLD.values()), self.vm.files)

    def test_a_stop_ends_the_wait_and_the_restore_is_complete(self) -> None:
        self.checkpoint_during_the_restore(recovery=True)
        self.running_backup()

        def stopped(update: dict) -> None:
            if "are deleted once" in str(update.get("message")):
                asked.append(True)
            if asked:
                raise hyperv_restore.TaskStopRequested("Session stop requested")

        asked: list[bool] = []
        with patch.object(self, "updates", new=type("Stops", (), {"append": staticmethod(stopped)})), patch.object(
            hyperv_restore, "cancel_requested", side_effect=lambda _task_id: bool(asked)
        ):
            [warning] = self.restore()["warnings"]

        self.assertTrue(all("-restored-" in path for path in self.vm.drives.values()))
        self.assertIn(OLD[0], warning)

    def test_a_checkpoint_whose_files_are_unknown_keeps_every_file(self) -> None:
        self.checkpoint_during_the_restore(recovery=False).update(files=[], files_known=False)

        [warning] = self.restore()["warnings"]

        self.assertEqual(len(self.vm.files), 6)
        self.assertIn(OLD[1], warning)

    def test_files_still_busy_after_the_checkpoint_are_tried_again(self) -> None:
        self.checkpoint_during_the_restore(recovery=True)
        self.running_backup()
        self.vm.busy_files = 2
        with patch.object(hyperv_restore.time, "sleep", side_effect=lambda _seconds: self.vm.checkpoints.clear()):
            self.assertEqual(self.restore()["warnings"], [])
        self.assertEqual(self.vm.files, set(self.vm.drives.values()))

    def test_checkpoints_that_cannot_be_read_keep_the_files_and_say_so(self) -> None:
        with patch.object(self.vm, "vm_checkpoints", side_effect=HyperVError("no answer from WMI")):
            [warning] = self.restore()["warnings"]

        self.assertLessEqual(set(OLD.values()), self.vm.files)
        self.assertIn(f"may be left on HV-02: {OLD[0]}, {OLD[1]}. They could not be deleted: no answer from WMI", warning)

    def test_a_template_under_the_disk_of_the_vm_is_never_deleted(self) -> None:
        template = r"C:\Templates\golden.vhdx"
        self.vm.files.add(template)
        self.vm.chains = {OLD[0]: [OLD[0], template]}

        self.restore()

        self.assertIn(template, self.vm.files)
        self.assertNotIn(OLD[0], self.vm.files)

    def test_a_template_under_a_differencing_disk_named_avhdx_is_never_deleted(self) -> None:
        template, clone = r"C:\Templates\golden.vhdx", rf"{FOLDER}\clone.avhdx"
        self.vm.files |= {template, clone}
        self.vm.drives[0] = clone
        self.vm.chains = {clone: [clone, template]}

        self.assertEqual(self.restore()["warnings"], [])

        self.assertIn(template, self.vm.files)
        self.assertNotIn(clone, self.vm.files)

    def test_a_disk_the_vm_got_during_the_restore_stays_and_is_named(self) -> None:
        moved = r"D:\VMs\db\disk0.vhdx"

        def move(*_args, **_kwargs):
            self.vm.drives[0] = moved
            self.vm.files = {moved, OLD[1]}
            return {"previous_state": "Off"}

        with patch.object(self.vm, "power_off_vm", side_effect=move):
            [warning] = self.restore()["warnings"]

        self.assertIn(moved, self.vm.files)
        self.assertNotIn(OLD[1], self.vm.files)
        self.assertIn(f"The disk file(s) {moved} that db used before the change are not those it had", warning)

    def test_a_checkpoint_whose_chain_could_not_be_read_keeps_the_disk_under_it(self) -> None:
        checkpoint = self.checkpoint_during_the_restore(recovery=False)
        checkpoint.update(files=[OLD[0].replace(".vhdx", "_1.avhdx"), OLD[1].replace(".vhdx", "_1.avhdx")], files_known=False)

        self.restore()

        self.assertLessEqual(set(OLD.values()), self.vm.files)

    def test_drives_whose_chain_cannot_be_read_keep_every_file(self) -> None:
        self.checkpoint_during_the_restore(recovery=False)["files"] = []
        real = self.vm.get_vm_disks

        def unread(vm_id):
            disks = real(vm_id)
            return [{**disk, "chain_paths": []} for disk in disks] if "-restored-" in disks[0]["current_datastore_path"] else disks

        with patch.object(self.vm, "get_vm_disks", side_effect=unread):
            self.restore()
        self.assertLessEqual(set(OLD.values()), self.vm.files)

    def test_the_checkpoint_of_the_next_backup_is_not_waited_for(self) -> None:
        self.checkpoint_during_the_restore(recovery=True)
        self.running_backup()

        def next_backup(_seconds: float) -> None:
            self.vm.checkpoints[:] = [{"id": "cp-2", "name": "next", "recovery": True, "files": list(self.vm.drives.values()), "files_known": True}]

        with patch.object(hyperv_restore.time, "sleep", side_effect=next_backup) as slept:
            self.assertEqual(self.restore()["warnings"], [])
        self.assertEqual(slept.call_count, 1)
        self.assertEqual(self.vm.files, set(self.vm.drives.values()))

    def test_a_connection_that_drops_during_the_wait_is_tried_again(self) -> None:
        self.checkpoint_during_the_restore(recovery=True)
        self.running_backup()
        real = self.vm.vm_checkpoints
        answers = iter([None, HyperVUnreachableError("hv.example.test", [5985]), None])

        def read(vm_id):
            answer = next(answers, None)
            if answer is not None:
                raise answer
            return real(vm_id)

        with patch.object(self.vm, "vm_checkpoints", side_effect=read), patch.object(
            hyperv_restore.time, "sleep", side_effect=lambda _seconds: self.vm.checkpoints.clear()
        ):
            self.assertEqual(self.restore()["warnings"], [])
        self.assertEqual(self.vm.files, set(self.vm.drives.values()))

    def test_two_disks_never_get_one_file(self) -> None:
        self.manifest["disks"][0]["datastore_path"] = rf"{FOLDER}\disk0-restored-20261231122858.vhdx"
        self.manifest["disks"][1]["datastore_path"] = rf"{FOLDER}\DISK0.vhdx"

        self.restore()

        paths = [path.lower() for path in self.vm.drives.values()]
        self.assertEqual(len(set(paths)), 2)
        self.assertRegex(paths[1], r"disk0-restored-\d{14}-2\.vhdx$")
        self.assertEqual(hyperv_restore._RESTORED_SUFFIX.sub("", "disk0-restored-20261231122858-2"), "disk0")

    def test_the_checkpoint_a_backup_left_does_not_ask_to_wait_for_ever(self) -> None:
        self.vm.checkpoints = [{"id": "cp-1", "name": "backup", "recovery": True, "files": [], "files_known": True}]
        self.enterContext(patch.object(self.vm, "locate_vm", return_value={"computer": "HV-02", "name": "db", "checkpoint_count": 1}))

        message = self.failed()

        self.assertIn("No backup of it runs on this server", message)
        self.assertIn("the next backup of the VM removes it if it was ours", message)

    def test_a_restore_beside_a_running_backup_names_it_and_does_not_ask_to_delete_its_checkpoint(self) -> None:
        self.vm.checkpoints = [{"id": "cp-1", "name": "backup", "recovery": True, "files": [], "files_known": True}]
        self.enterContext(patch.object(self.vm, "locate_vm", return_value={"computer": "HV-02", "name": "db", "checkpoint_count": 1}))
        self.running_backup()

        message = self.failed()

        self.assertIn("has the checkpoint of a backup that is running (session backup-1)", message)
        self.assertIn("Do not delete the checkpoint", message)
        self.vm.checkpoints[0]["recovery"] = False
        self.assertIn("db has 1 checkpoint(s); replacing its disks would break the checkpoint chain. Delete its checkpoints", self.failed())

    def test_only_a_running_backup_of_this_vm_counts(self) -> None:
        for changes in ({"status": "completed"}, {"hypervisor_id": "other"}, {"resource_external_id": "vm-2"}, {"task_type": "restore"}, {"parameters": {"copy_job": True}}):
            with self.subTest(**changes):
                self.running_backup(**changes)
                self.assertEqual(hyperv_restore._running_backup("hv", "vm-1"), "")
        self.running_backup()
        self.assertEqual(hyperv_restore._running_backup("hv", "vm-1"), "backup-1")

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
