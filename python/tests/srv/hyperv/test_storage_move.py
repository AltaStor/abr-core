# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import contextlib
import tempfile
import unittest
from unittest.mock import patch

from python.srv.core.subprocess_util import ProcessCancelled
from python.srv.plugins.hyperv import hyperv, hyperv_backup, storage_move
from python.srv.plugins.hyperv.hyperv import HyperVError, HyperVNode
from python.srv.plugins.hyperv.storage_move import CheckpointFiles, StillMovingError, change_checkpoint
from python.tests.srv.hyperv.test_backup_completion import BackupRun, FakeNode

OLD, NEW = r"C:\VMs\vm", r"D:\VMs\vm\Virtual Hard Disks"
NOT_FOUND = "failed to open virtual disk '{}': The system cannot find the file specified (error 2)"
WRITTEN = {"status": "ok", "raw_data_size": 100, "stored_data_size": 50, "rct_id": "rct-2"}


def _disk(number: int, folder: str = OLD, *parents: str) -> dict:
    path = rf"{folder}\d{number}.vhdx"
    return {
        "slot": f"SCSI0:{number}",
        "supported": True,
        "checkpoint_path": path,
        "datastore_path": path,
        "chain_paths": [path, *parents],
        "uuid": f"uuid-{number}",
        "capacity_bytes": 1 << 30,
        "capacity_gb": 1,
        "allocated_bytes": 1 << 28,
        "controller_type": "SCSI",
        "controller_number": 0,
        "controller_location": number,
        "logical_sector_size": 512,
        "physical_sector_size": 4096,
        "block_size": 1 << 25,
        "vhd_format": "VHDX",
        "vhd_type": "Dynamic",
        "source_disk_type_code": "VHDX",
        "source_disk_type_name": "Dynamic",
        "source_disk_eager_zeroed": False,
    }


class _Host:
    """A host whose VM has its disks in folders that a test changes while the tool reads them."""

    def __init__(self, count: int) -> None:
        self.folders = {number: OLD for number in range(count)}
        self.lookups = 0
        self.unreadable = False
        self.runs: list[tuple[str, str]] = []
        self.during: dict[int, list] = {}
        self.old_files: list[str] = []

    def move(self, *numbers: int) -> None:
        self.folders.update(dict.fromkeys(numbers or self.folders, NEW))

    def disks(self) -> list[dict]:
        return [_disk(number, folder) for number, folder in self.folders.items()]

    def checkpoint_disks(self, _vm_id, _checkpoint_id):
        self.lookups += 1
        if self.unreadable:
            raise HyperVError("PowerShell failed")
        return self.disks()

    def get_vm_disks(self, _vm_id):
        return [{**disk, "current_datastore_path": disk["checkpoint_path"]} for disk in self.disks()]

    def existing_disk_files(self, _node, paths):
        return [path for path in self.old_files if any(path.startswith(disk) for disk in paths)]

    def run_disk_tool(self, _node, args, **_kwargs):
        if args[0] != "backup":
            return {"exit_code": 0, "result": {"status": "ok"}, "lines": []}
        path = args[args.index("--vhdx") + 1]
        kind = "incremental" if "--change-id" in args else "full"
        self.runs.append((path, kind))
        number = int(path.rsplit("\\d", 1)[1].removesuffix(".vhdx"))
        for step in self.during.pop(number, []):
            failure = step()
            if failure:
                return {"exit_code": 1, "result": None, "lines": [f"Error: {failure}"]}
        if path != self.disks()[number]["checkpoint_path"] and path not in self.old_files:
            return {"exit_code": 1, "result": None, "lines": [f"Error: {NOT_FOUND.format(path)}"]}
        return {"exit_code": 0, "result": WRITTEN, "lines": []}


class MovedDisksTests(unittest.TestCase):
    """The disks of a VM whose storage moves while they are backed up one after another."""

    def _back_up(self, host: _Host, *, incremental: bool = False) -> list[dict]:
        self.notes: list[dict] = []
        self.removed: list[str] = []
        root = self.enterContext(tempfile.TemporaryDirectory())
        disks = host.disks()
        with (
            patch.dict("os.environ", {"ALTASTOR_HYPERV_PARALLEL_DISKS": "1"}),
            patch.object(hyperv_backup, "cancel_requested", return_value=False),
            patch.object(hyperv_backup, "STORAGE_PROBE_PAUSE_SECONDS", 0),
            patch.object(
                hyperv_backup,
                "remove_disk_tool_backup",
                side_effect=lambda _r, _p, name, **_k: self.removed.append(name),
            ),
        ):
            return hyperv_backup._back_up_disks(
                host,
                "NODE-A",
                disks,
                task_id="task-1",
                vm_name="vm",
                incremental=incremental,
                change_ids={disk["slot"]: "rct-1" for disk in disks} if incremental else {},
                storage_args=["--mode", "s3"],
                storage_env={},
                repository={"id": "repo-1", "name": "S3", "type": "s3", "s3": {"bucket": "b", "region": "r"}},
                abr_path=root,
                repository_label="S3",
                compression_level=3,
                encryption_key="",
                tool_timeout_seconds=900,
                written_backup_names=[],
                progress_callback=self.notes.append,
                files=CheckpointFiles("vm-1", "cp-1", "NODE-A", disks),
            )

    def _messages(self) -> list[str]:
        return [str(note.get("message")) for note in self.notes]

    def test_a_disk_that_waited_is_read_where_the_move_took_it_and_stays_incremental(self) -> None:
        host = _Host(3)
        host.old_files = [rf"{OLD}\d0.vhdx"]
        host.during[0] = [host.move]

        outputs = self._back_up(host, incremental=True)

        self.assertEqual(
            host.runs,
            [
                (rf"{OLD}\d0.vhdx", "incremental"),
                (rf"{NEW}\d1.vhdx", "incremental"),
                (rf"{NEW}\d2.vhdx", "incremental"),
            ],
        )
        self.assertEqual(outputs[1]["datastore_path"], rf"{NEW}\d1.vhdx")
        self.assertEqual([output["abr_backup_name"] for output in outputs], ["01-d0.vhdx", "02-d1.vhdx", "03-d2.vhdx"])
        self.assertIn(
            rf"Hyper-V has moved disk SCSI0:1 of vm to {NEW}\d1.vhdx; it is read from there", self._messages()
        )

    def test_a_disk_that_moved_just_before_the_tool_opened_it_starts_over(self) -> None:
        host = _Host(1)
        host.during[0] = [host.move]

        outputs = self._back_up(host, incremental=True)

        self.assertEqual(host.runs, [(rf"{OLD}\d0.vhdx", "incremental"), (rf"{NEW}\d0.vhdx", "incremental")])
        self.assertEqual(outputs[0]["store_mode"], "incremental")
        self.assertEqual(self.removed, ["01-d0.vhdx"])

    def test_change_tracking_missed_at_the_old_place_is_looked_for_at_the_new_one(self) -> None:
        host = _Host(1)
        host.during[0] = [host.move, lambda: "Resilient change tracking lost the change id (0xC03A0030)"]

        self._back_up(host, incremental=True)

        self.assertEqual(host.runs[-1], (rf"{NEW}\d0.vhdx", "incremental"))

    def test_a_disk_that_moved_while_the_storage_was_lost_is_read_from_its_new_place(self) -> None:
        host = _Host(1)
        host.during[0] = [lambda: "curlCode: 7, Couldn't connect to server at endpoint http://s3:9000: network error"]
        looked = hyperv_backup._wait_for_storage

        def wait(*args):
            host.move()
            return looked(*args)

        with patch.object(hyperv_backup, "_wait_for_storage", side_effect=wait):
            self._back_up(host)

        self.assertEqual(host.runs, [(rf"{OLD}\d0.vhdx", "full"), (rf"{NEW}\d0.vhdx", "full")])

    def test_a_missing_file_of_a_disk_that_did_not_move_still_fails_the_backup(self) -> None:
        host = _Host(1)
        host.during[0] = [lambda: NOT_FOUND.format(rf"{OLD}\d0.vhdx")]

        with self.assertRaisesRegex(
            hyperv_backup.HyperVBackupError, "disk SCSI0:0 of vm failed: .*cannot find the file"
        ):
            self._back_up(host)

    def test_the_paths_are_read_again_only_for_the_disks_that_waited(self) -> None:
        host = _Host(3)

        self._back_up(host)

        self.assertEqual(host.lookups, 2)

    def test_a_host_that_does_not_tell_where_the_disks_are_leaves_them_where_they_were(self) -> None:
        host = _Host(2)
        host.unreadable = True

        with self.assertLogs(storage_move.logger, "WARNING"):
            self._back_up(host)

        self.assertEqual([path for path, _kind in host.runs], [rf"{OLD}\d0.vhdx", rf"{OLD}\d1.vhdx"])


class OldFilesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.host = _Host(2)
        self.files = CheckpointFiles("vm-1", "cp-1", "NODE-A", self.host.disks())
        self.host.old_files = [rf"{OLD}\d0.vhdx", rf"{OLD}\d0.vhdx.rct", rf"{OLD}\d1.vhdx"]

    def test_nothing_is_asked_when_no_disk_moved(self) -> None:
        self.files.moved_to([{"slot": "SCSI0:0", "path": rf"{OLD}\D0.VHDX"}])

        with patch.object(self.host, "existing_disk_files") as asked:
            self.assertEqual(self.files.left_behind(self.host), [])
        asked.assert_not_called()

    def test_the_old_files_of_the_moved_disk_alone_are_named(self) -> None:
        self.host.move(0)
        self.files.moved_to(
            [{"slot": "SCSI0:0", "path": rf"{NEW}\d0.vhdx"}, {"slot": "SCSI0:1", "path": rf"{OLD}\d1.vhdx"}]
        )

        self.assertEqual(self.files.left_behind(self.host), [rf"{OLD}\d0.vhdx", rf"{OLD}\d0.vhdx.rct"])

    def test_a_disk_followed_to_its_new_place_is_known_to_have_moved(self) -> None:
        self.host.move(0)

        self.assertEqual(self.files.locate(self.host, "SCSI0:0")["checkpoint_path"], rf"{NEW}\d0.vhdx")
        self.assertEqual(self.files.left_behind(self.host), [rf"{OLD}\d0.vhdx", rf"{OLD}\d0.vhdx.rct"])

    def test_a_parent_that_the_vm_still_uses_is_not_an_old_file(self) -> None:
        parent = r"C:\Templates\base.vhdx"
        self.host.old_files.append(parent)
        files = CheckpointFiles("vm-1", "cp-1", "NODE-A", [_disk(0, OLD, parent)])
        moved = {**_disk(0, NEW, parent), "current_datastore_path": rf"{NEW}\d0_1.avhdx"}

        files.moved_to([{"slot": "SCSI0:0", "path": rf"{NEW}\d0.vhdx"}])
        with patch.object(self.host, "get_vm_disks", return_value=[moved]):
            self.assertNotIn(parent, files.left_behind(self.host))

    def test_the_change_tracking_files_are_asked_for_with_the_disk(self) -> None:
        node = HyperVNode("hv.example", "user", "secret")
        with patch.object(node, "_run_script", return_value=[{"paths": [r"C:\a.vhdx.rct"]}]) as run:
            self.assertEqual(node.existing_disk_files("NODE-A", [r"C:\a.vhdx", r"C:\b.vhd"]), [r"C:\a.vhdx.rct"])
        run.assert_called_once_with(
            "existing_files.ps1",
            {"paths": [r"C:\a.vhdx", r"C:\b.vhd", r"C:\a.vhdx.rct", r"C:\a.vhdx.mrt"]},
            "NODE-A",
        )

    def test_a_message_names_each_folder_once(self) -> None:
        paths = [rf"{OLD}\d0.vhdx", rf"{OLD}\d0.vhdx.rct", r"D:\more\d1.vhdx"]

        self.assertEqual(storage_move.by_folder(paths), rf"{OLD}: d0.vhdx, d0.vhdx.rct; D:\more: d1.vhdx")


class _MovingVm:
    """A VM whose checkpoint Hyper-V leaves alone until its move has been asked about a number of times."""

    def __init__(self, asked: int) -> None:
        self.left = asked
        self.changes = 0

    def is_moving(self, _vm_id) -> bool:
        self.left -= 1
        return self.left >= 0

    def change(self) -> dict:
        self.changes += 1
        if self.left > 0:
            raise HyperVError("Turning the recovery checkpoint into a reference point failed with return code 32768")
        return {"reference_point_id": "rp-1"}


class ChangeCheckpointTests(unittest.TestCase):
    def _change(self, vm: _MovingVm, *, window: int = 600, stop: bool = False) -> dict:
        self.clock = [0.0]
        self.waits = 0

        def waited() -> None:
            self.waits += 1

        with (
            patch.object(storage_move.time, "monotonic", side_effect=lambda: self.clock[0]),
            patch.object(
                storage_move.time, "sleep", side_effect=lambda s: self.clock.__setitem__(0, self.clock[0] + s)
            ),
        ):
            return change_checkpoint(vm, "vm-1", vm.change, window=window, on_wait=waited, should_cancel=lambda: stop)

    def test_a_vm_that_stays_is_not_asked_whether_it_moves(self) -> None:
        vm = _MovingVm(0)

        self.assertEqual(self._change(vm), {"reference_point_id": "rp-1"})
        self.assertEqual((vm.changes, vm.left, self.waits), (1, 0, 0))

    def test_a_refusal_during_a_move_is_answered_by_waiting_for_its_end(self) -> None:
        vm = _MovingVm(4)

        self.assertEqual(self._change(vm), {"reference_point_id": "rp-1"})
        self.assertEqual((vm.changes, self.waits, self.clock[0]), (2, 1, 30.0))

    def test_a_refusal_for_another_reason_is_raised_at_once(self) -> None:
        vm = _MovingVm(1)
        with patch.object(vm, "is_moving", return_value=False), self.assertRaisesRegex(HyperVError, "32768"):
            self._change(vm)
        self.assertEqual((vm.changes, self.clock[0]), (1, 0.0))

    def test_a_move_that_goes_on_past_the_window_ends_the_wait(self) -> None:
        with self.assertRaisesRegex(StillMovingError, "within 60 s"):
            self._change(_MovingVm(1000), window=60)
        self.assertEqual(self.clock[0], 60.0)

    def test_a_stop_request_ends_the_wait(self) -> None:
        with self.assertRaises(ProcessCancelled):
            self._change(_MovingVm(1000), stop=True)

    def test_the_vms_operational_status_says_whether_it_moves(self) -> None:
        node = HyperVNode("hv.example", "user", "secret")
        for status, moving in (
            (["Ok"], False),
            (["StorageMigrationPhaseTwo"], True),
            (["InService", "MergingDisks"], False),
        ):
            with self.subTest(status), patch.object(node, "locate_vm", return_value={"operational_status": status}):
                self.assertEqual(node.is_moving("vm-1"), moving)
        self.assertLess(hyperv.MOVING_OPERATIONS, hyperv.BUSY_OPERATIONS)


class _RunNode(FakeNode):
    """Hyper-V that moves the VM, or refuses to convert its checkpoint, or to remove it as well."""

    def __init__(
        self, *, moving: bool = False, refused: bool = False, stuck: bool = False, disks: list | None = None
    ) -> None:
        super().__init__()
        self.moving, self.refused, self.stuck, self.reported = moving, refused or stuck, stuck, disks or []
        self.removed_checkpoints: list[str] = []

    def checkpoint_disks(self, vm_id, checkpoint_id):
        return [
            {**disk, "chain_paths": [disk["checkpoint_path"]]}
            for disk in super().checkpoint_disks(vm_id, checkpoint_id)
        ]

    def is_moving(self, _vm_id):
        return self.moving

    def convert_to_reference_point(self, vm_id, checkpoint_id):
        if self.moving or self.refused:
            raise HyperVError("failed with return code 32768")
        return {**super().convert_to_reference_point(vm_id, checkpoint_id), "disks": self.reported}

    def remove_snapshot(self, _vm_id, checkpoint_id):
        if self.moving or self.stuck:
            raise HyperVError("failed with return code 32775")
        self.removed_checkpoints.append(checkpoint_id)

    def get_vm_disks(self, _vm_id):
        return []

    def existing_disk_files(self, _node, paths):
        return list(paths)


class StoppedBackupTests(unittest.TestCase):
    def _clean_up(self, host: _Host) -> list[dict]:
        updates: list[dict] = []
        files = CheckpointFiles("vm-1", "cp-1", "NODE-A", host.disks())
        host.removed = []
        host.remove_snapshot = lambda _vm_id, checkpoint_id: host.removed.append((checkpoint_id, host.lookups))
        host.old_files = [rf"{OLD}\d0.vhdx"]
        host.move()
        with patch.object(hyperv_backup, "open_node", return_value=contextlib.nullcontext(host)):
            hyperv_backup._cleanup_checkpoint({}, "vm-1", "vm", "cp-1", updates.append, files)
        return updates

    def test_a_backup_that_ends_early_names_the_old_files_it_kept_open(self) -> None:
        host = _Host(1)

        updates = self._clean_up(host)

        self.assertEqual(host.removed, [("cp-1", 1)], "the disks are looked for before the checkpoint goes")
        warned = [note["warning"] for note in updates if note.get("warning")]
        self.assertEqual([warning["code"] for warning in warned], ["old_disk_files_left"])
        self.assertIn(rf"NODE-A still has them in {OLD}: d0.vhdx.", warned[0]["message"])


class MovedStorageRunTests(BackupRun, unittest.TestCase):
    FULL = {"resolved_backup_type": "Full"}

    def test_old_files_that_stayed_are_a_warning_of_the_session_and_the_restore_point(self) -> None:
        updates: list = []
        slot = FakeNode().checkpoint_disks("vm-1", "cp-1")[0]["slot"]

        result, *_ = self._run(
            self.FULL, None, node=_RunNode(disks=[{"slot": slot, "path": rf"{NEW}\d.vhdx"}]), updates=updates
        )

        codes = [note["warning"]["code"] for note in updates if note.get("warning")]
        self.assertEqual(codes, ["old_disk_files_left"])
        self.assertEqual(len(result["warnings"]), 1)
        self.assertIn("NODE-A still has them in ", result["warnings"][0])
        self.assertEqual(self._saved_manifest()["warnings"], result["warnings"])

    def test_a_backup_of_a_vm_that_goes_on_moving_is_kept_and_leaves_its_checkpoint_recorded(self) -> None:
        updates: list = []
        with patch.dict("os.environ", {"ALTASTOR_HYPERV_MOVE_WAIT_SECONDS": "0"}):
            result, *_ = self._run(self.FULL, None, node=_RunNode(moving=True), updates=updates)

        self.assertFalse(result["snapshot_removed"])
        self.assertEqual(self._saved_manifest()["disks"][0]["change_id"], "rct-2")
        self.assertIn("the next backup of et-vm removes it, and can still be incremental", result["warnings"][0])
        self.assertEqual([note["warning"]["code"] for note in updates if note.get("warning")], ["checkpoint_left"])
        recorded = [note["backup_snapshot"] for note in updates if "backup_snapshot" in note]
        self.assertEqual([entry and entry["name"] for entry in recorded], ["cp-1"])

    def test_a_checkpoint_refused_for_another_reason_is_removed_as_before(self) -> None:
        node = _RunNode(refused=True)

        result, *_ = self._run(self.FULL, None, node=node)

        self.assertEqual(node.removed_checkpoints, ["cp-1"])
        self.assertTrue(result["snapshot_removed"])
        self.assertIn("is removed instead", result["warnings"][0])


class RefusedReferencePointTests(BackupRun, unittest.TestCase):
    """Hyper-V does not turn the checkpoint into a reference point: the backup and its positions are kept."""

    FULL = {"resolved_backup_type": "Full"}
    INCREMENTAL = {"resolved_backup_type": "Incremental", "parent_point_id": "point-1", "parent_task_id": "task-1"}

    def _codes(self, updates: list) -> list[str]:
        return [note["warning"]["code"] for note in updates if note.get("warning")]

    def test_the_backup_after_a_refused_conversion_is_incremental(self) -> None:
        updates: list = []
        result, *_ = self._run(self.FULL, None, node=_RunNode(refused=True), updates=updates)
        refused = self._saved_manifest()

        self.assertEqual(self._codes(updates), ["reference_point_failed"])
        self.assertEqual(refused["reference_point_id"], "")
        self.assertTrue(refused["cbt_enabled"])
        self.assertIn("the next backup of et-vm can still be incremental", result["warnings"][0])

        disk = {**refused["disks"][0], "uuid": "disk-uuid"}
        following, *_ = self._run(self.INCREMENTAL, {**refused, "disks": [disk]}, node=_RunNode())

        self.assertEqual(following["resolved_backup_type"], "Incremental")
        self.assertEqual(self.back_up.call_args.kwargs["change_ids"], {"SCSI 0:0": "rct-2"})

    def test_a_backup_whose_checkpoint_cannot_be_removed_either_is_kept(self) -> None:
        updates: list = []

        result, _task_root, _root, _durable, discard, _fsynced = self._run(
            self.FULL, None, node=_RunNode(stuck=True), updates=updates
        )

        discard.assert_not_called()
        self.assertFalse(result["snapshot_removed"])
        self.assertEqual(self._codes(updates), ["checkpoint_left"])
        self.assertIn(
            "return code 32768), and could not be removed either (failed with return code 32775)", result["warnings"][0]
        )
        self.assertEqual(self._saved_manifest()["disks"][0]["change_id"], "rct-2")
        recorded = [note["backup_snapshot"] for note in updates if "backup_snapshot" in note]
        self.assertEqual([entry and entry["name"] for entry in recorded], ["cp-1"], "the next backup finds it")

    def test_a_disk_without_change_tracking_still_has_no_position(self) -> None:
        disk = {"index": 1, "slot": "SCSI 0:0", "change_id": "", "logical_bytes": 4, "stored_bytes": 4}

        self._run(self.FULL, None, node=_RunNode(refused=True), disk_outputs=[disk])

        self.assertFalse(self._saved_manifest()["cbt_enabled"])


if __name__ == "__main__":
    unittest.main()
