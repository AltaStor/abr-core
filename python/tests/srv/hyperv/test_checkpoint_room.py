# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import pathlib
import unittest
from unittest.mock import patch

from python.srv.plugins.hyperv import hyperv_backup, vhdx_tool
from python.srv.plugins.hyperv.hyperv import HyperVError
from python.tests.srv.hyperv.test_backup_completion import BackupRun, FakeNode

GIB = 1 << 30
MIB = 1 << 20
SCRIPT = pathlib.Path(vhdx_tool.__file__).resolve().parent / "scripts" / "disk_volumes.ps1"


def _disk(slot: str, size: int, free: int, volume: str = r"C:\ClusterStorage\Volume1", known: bool = True) -> dict:
    return {"slot": slot, "path": rf"{volume}\vm\{slot}.vhdx", "size": size, "volume": volume, "known": known, "free": free}


def _room(disks: list[dict], floor: int = GIB, percent: int = 10) -> tuple[str | None, list[str]]:
    return hyperv_backup.checkpoint_room(disks, "sql-01", "HV-NODE-1", floor, percent)


class CheckpointRoomTests(unittest.TestCase):
    def test_a_volume_with_room_says_nothing(self) -> None:
        self.assertEqual(_room([_disk("SCSI0:0", 100 * GIB, 40 * GIB)]), (None, []))

    def test_a_volume_below_the_floor_stops_the_backup_and_names_volume_disks_and_room(self) -> None:
        refusal, warnings = _room([_disk("SCSI0:0", 100 * GIB, 300 * MIB), _disk("SCSI0:1", 50 * GIB, 300 * MIB)])

        self.assertEqual(warnings, [])
        self.assertIn(
            r"Volume C:\ClusterStorage\Volume1 on HV-NODE-1, which holds disk(s) SCSI0:0, SCSI0:1 of sql-01,", refusal
        )
        self.assertIn("has only 0.29 GiB free", refusal)
        self.assertIn("Free room on the volume, or move the VM's disks", refusal)

    def test_disks_smaller_than_the_floor_need_only_their_own_size(self) -> None:
        small = [_disk("SCSI0:0", 200 * MIB, 500 * MIB)]

        self.assertEqual(_room(small), (None, []))
        self.assertIsNotNone(_room([_disk("SCSI0:0", 200 * MIB, 100 * MIB)])[0])

    def test_a_volume_below_the_share_of_its_disks_size_warns_and_lets_the_backup_run(self) -> None:
        refusal, warnings = _room([_disk("SCSI0:0", 60 * GIB, 9 * GIB), _disk("SCSI0:1", 40 * GIB, 9 * GIB)])

        self.assertIsNone(refusal)
        self.assertEqual(len(warnings), 1)
        self.assertIn("has 9.00 GiB free, less than 10% of the size of those disks (100.00 GiB)", warnings[0])
        self.assertIn("if the volume fills, the VMs on it stop", warnings[0])

    def test_each_volume_is_judged_by_the_disks_on_it(self) -> None:
        refusal, warnings = _room(
            [
                _disk("SCSI0:0", 100 * GIB, 50 * GIB, "D:"),
                _disk("SCSI0:1", 100 * GIB, 2 * GIB, "E:"),
                _disk("SCSI0:2", 10 * GIB, 100 * MIB, "F:"),
            ]
        )

        self.assertIn("Volume F: on HV-NODE-1, which holds disk(s) SCSI0:2", refusal)
        self.assertNotIn("Volume D:", refusal)
        self.assertEqual(len(warnings), 1)
        self.assertIn("Volume E: on HV-NODE-1", warnings[0])

    def test_a_volume_that_does_not_tell_its_room_is_not_checked(self) -> None:
        self.assertEqual(_room([_disk("SCSI0:0", 100 * GIB, 0, r"\\files\vms", known=False)]), (None, []))

    def test_zero_turns_a_check_off(self) -> None:
        tight = [_disk("SCSI0:0", 100 * GIB, 100 * MIB)]

        self.assertEqual(_room(tight, floor=0, percent=0), (None, []))
        self.assertEqual(len(_room(tight, floor=0, percent=10)[1]), 1)


class RunningNode(FakeNode):
    def __init__(self, disks: list[dict] | Exception) -> None:
        super().__init__()
        self.disks = disks
        self.order: list[str] = []

    def ensure_vm_host_connected(self, vm_id, hint=None):
        return {"name": "et-vm", "computer": "NODE-A", "state": "Running", "version": "12.0"}

    def disk_volumes(self, vm_id):
        self.order.append("room")
        if isinstance(self.disks, Exception):
            raise self.disks
        return self.disks

    def create_recovery_checkpoint(self, vm_id, consistency="application"):
        self.order.append("checkpoint")
        return super().create_recovery_checkpoint(vm_id, consistency)


class BackupChecksTheRoomTests(BackupRun, unittest.TestCase):
    def test_a_running_vm_is_checked_before_its_checkpoint_and_a_low_volume_is_a_warning(self) -> None:
        node = RunningNode([_disk("SCSI 0:0", 100 * GIB, 5 * GIB)])

        result, *_ = self._run({"resolved_backup_type": "ActiveFull"}, None, node=node)

        self.assertEqual(node.order, ["room", "checkpoint"])
        self.assertEqual(len(result["warnings"]), 1)
        self.assertIn("has 5.00 GiB free, less than 10%", result["warnings"][0])

    def test_a_volume_below_the_floor_fails_the_backup_before_any_checkpoint(self) -> None:
        node = RunningNode([_disk("SCSI 0:0", 100 * GIB, 10 * MIB)])
        self.enterContext(patch.object(hyperv_backup, "_discard_session", return_value=([], "")))

        failure = self.assertRaises(hyperv_backup.HyperVBackupError)
        with self.assertLogs(hyperv_backup.logger, level="ERROR"), failure as raised:
            hyperv_backup.run_hyperv_backup(self._task_for(node))

        self.assertEqual(node.order, ["room"])
        self.assertIn("has only 0.01 GiB free", str(raised.exception))

    def test_a_vm_that_is_off_is_not_checked(self) -> None:
        node = FakeNode()
        node.disk_volumes = lambda vm_id: self.fail("an off VM writes nothing while its checkpoint is held")

        result, *_ = self._run({"resolved_backup_type": "ActiveFull"}, None, node=node)

        self.assertEqual(result["warnings"], [])

    def test_a_host_that_cannot_tell_the_room_does_not_stop_the_backup(self) -> None:
        node = RunningNode(HyperVError("PowerShell failed"))

        with self.assertLogs(hyperv_backup.logger, level="WARNING"):
            result, *_ = self._run({"resolved_backup_type": "ActiveFull"}, None, node=node)

        self.assertEqual(node.order, ["room", "checkpoint"])
        self.assertEqual(result["warnings"], [])

    def _task_for(self, node: FakeNode) -> dict:
        """The patches of a run, left in place for a backup that is expected to fail."""
        import contextlib
        import tempfile
        from pathlib import Path

        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        root, task_root = tmp / "repo", tmp / "repo" / "et-vm" / "task-2"
        task_root.mkdir(parents=True)
        for target, value in (
            ("_get_hypervisor", {"name": "HyperV-test"}),
            ("connection_settings", {"host": "hv.example.test"}),
            ("_resolve_backup_target", ({"external_id": "vm-1", "name": "et-vm", "payload": {}}, [])),
            ("_resolve_repository", {"id": "repo-1", "name": "repo", "type": "local"}),
            ("_resolve_backup_storage_layout", (root, task_root, "et-vm/task-2")),
            ("_previous_manifest", (None, None)),
            ("_repository_label", "repo"),
            ("resolve_job_backup_mode", None),
            ("encryption_changed_since_last_backup", False),
            ("_remove_stranded_checkpoints", None),
            ("_check_repository_access", None),
            ("cancel_requested", False),
            ("open_node", contextlib.nullcontext(node)),
        ):
            self.enterContext(patch.object(hyperv_backup, target, return_value=value))
        self.enterContext(patch.object(hyperv_backup.vhdx_tool, "ensure_hyperv_repository"))
        self.enterContext(patch.object(hyperv_backup.vhdx_tool, "storage_invocation", return_value=([], {})))
        parameters = {"resolved_backup_type": "ActiveFull"}
        return {"id": "task-2", "job_id": "job-1", "hypervisor_id": "inv-1", "parameters": parameters}


class DiskVolumesScriptTests(unittest.TestCase):
    def test_the_room_is_asked_of_windows_for_the_folder_of_each_disk(self) -> None:
        script = SCRIPT.read_text(encoding="utf-8")

        self.assertIn("GetDiskFreeSpaceExW", script)
        self.assertIn("GetVolumePathNameW", script)
        self.assertIn("[AbrVolumeRoom]::Of((Split-Path -Path $path -Parent))", script)
        # A pass-through disk has no file to grow beside.
        self.assertIn("$null -ne $drive.DiskNumber", script)


if __name__ == "__main__":
    unittest.main()
