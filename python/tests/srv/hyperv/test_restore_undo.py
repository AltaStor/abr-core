# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import contextlib
import unittest
from unittest.mock import patch

from python.srv.plugins.hyperv import hyperv_restore
from python.srv.plugins.hyperv.hyperv import HyperVError, HyperVNode, HyperVUnreachableError


class FakeNode:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.drives: list[str] = []

    def resolve_node(self, name):
        self.calls.append(("resolve_node", name))
        return "HV-NODE-02"

    def destroy_vm(self, vm_id):
        self.calls.append(("destroy_vm", vm_id))

    def replace_vm_disks(self, vm_id, disks, *, every_disk=False):
        self.calls.append(("replace_vm_disks", vm_id, [disk["path"] for disk in disks]))
        self.drives = [disk["path"] for disk in disks]
        return []

    def get_vm_disks(self, _vm_id):
        return [{"current_datastore_path": path, "chain_paths": [path]} for path in self.drives]

    def stop_disk_tool(self, node, paths):
        self.calls.append(("stop_disk_tool", node, list(paths)))
        return []

    def remove_files(self, node, paths):
        self.calls.append(("remove_files", node, list(paths)))
        return []

    def remove_empty_folders(self, node, folders):
        self.calls.append(("remove_empty_folders", node, list(folders)))
        return []


class RestoreUndoTests(unittest.TestCase):
    def _undo(self, **overrides) -> FakeNode:
        node = FakeNode()
        arguments = {
            "connection": {"host": "hv.example.test"},
            "node_name": "hv-node-02",
            "created_vm_id": None,
            "swapped": [],
            "written_files": [],
            "created_folders": [],
            "target_vm_id": "",
            "progress_callback": None,
        }
        arguments.update(overrides)
        with patch.object(hyperv_restore, "open_node", return_value=contextlib.nullcontext(node)):
            hyperv_restore._undo(**arguments)
        return node

    def test_undo_reaches_the_target_node_and_removes_what_the_restore_created(self) -> None:
        node = self._undo(
            written_files=[r"C:\Hyper-V\vm-r\Virtual Hard Disks\disk1.vhdx"],
            created_folders=[r"C:\Hyper-V\vm-r\Virtual Hard Disks", r"C:\Hyper-V\vm-r", r"C:\Hyper-V"],
        )

        self.assertEqual(
            node.calls,
            [
                ("resolve_node", "hv-node-02"),
                ("stop_disk_tool", "HV-NODE-02", [r"C:\Hyper-V\vm-r\Virtual Hard Disks\disk1.vhdx"]),
                ("remove_files", "HV-NODE-02", [r"C:\Hyper-V\vm-r\Virtual Hard Disks\disk1.vhdx"]),
                (
                    "remove_empty_folders",
                    "HV-NODE-02",
                    [r"C:\Hyper-V\vm-r\Virtual Hard Disks", r"C:\Hyper-V\vm-r", r"C:\Hyper-V"],
                ),
            ],
        )

    def test_folders_go_deepest_first_whatever_order_they_were_created_in(self) -> None:
        node = self._undo(
            created_folders=[r"C:\Hyper-V\vm-r\a", r"C:\Hyper-V\vm-r", r"C:\Hyper-V\vm-r\b\c"],
        )

        self.assertEqual(
            node.calls[-1],
            ("remove_empty_folders", "HV-NODE-02", [r"C:\Hyper-V\vm-r\b\c", r"C:\Hyper-V\vm-r\a", r"C:\Hyper-V\vm-r"]),
        )

    def test_nothing_created_means_no_connection(self) -> None:
        with patch.object(hyperv_restore, "open_node") as open_node:
            hyperv_restore._undo(
                connection={},
                node_name="hv-node-02",
                created_vm_id=None,
                swapped=[],
                written_files=[],
                created_folders=[],
                target_vm_id="",
                progress_callback=None,
            )
        open_node.assert_not_called()


class RestoreUndoAfterStopTests(unittest.TestCase):
    def test_a_stop_request_does_not_cut_the_rollback_short(self) -> None:
        node = FakeNode()

        def stop(*args, **kwargs):
            raise hyperv_restore.TaskStopRequested("Session stop requested")

        with patch.object(hyperv_restore, "open_node", return_value=contextlib.nullcontext(node)), patch.object(
            hyperv_restore, "_emit", side_effect=stop
        ), patch.object(hyperv_restore, "_warn", side_effect=stop):
            hyperv_restore._undo(
                connection={},
                node_name="hv-node-02",
                created_vm_id=None,
                swapped=[
                    {
                        "controller_type": "SCSI",
                        "controller_number": 0,
                        "controller_location": 0,
                        "previous_path": r"C:\vms\vm\disk1.vhdx",
                    }
                ],
                written_files=[r"C:\vms\vm\disk1-restored.vhdx"],
                created_folders=[r"C:\vms\vm\new"],
                target_vm_id="vm-1",
                progress_callback=None,
            )

        self.assertEqual(
            [call[0] for call in node.calls],
            ["resolve_node", "replace_vm_disks", "stop_disk_tool", "remove_files", "remove_empty_folders"],
        )


OLD = [r"C:\vms\vm\disk1.vhdx", r"C:\vms\vm\disk2.vhdx"]
NEW = [r"C:\vms\vm\disk1-restored.vhdx", r"C:\vms\vm\disk2-restored.vhdx"]


def _swap() -> list[dict]:
    return [
        {
            "controller_type": "SCSI", "controller_number": 0, "controller_location": number,
            "path": NEW[number], "previous_path": OLD[number],
        }
        for number in (0, 1)
    ]


class PointBackTests(unittest.TestCase):
    def _undo(self, node: FakeNode, notes: list[str] | None = None) -> str:
        report = None if notes is None else (lambda update: notes.append(str(update.get("message") or "")))
        with patch.object(hyperv_restore, "open_node", side_effect=lambda _connection: contextlib.nullcontext(node)), patch.object(
            hyperv_restore.time, "sleep"
        ):
            return hyperv_restore._undo({}, "hv-node-02", None, _swap(), list(NEW), [], "vm-1", report)

    def test_the_vm_gets_every_original_disk_before_the_restored_files_go(self) -> None:
        node = FakeNode()

        self.assertEqual(self._undo(node), "")

        self.assertEqual(node.calls[1], ("replace_vm_disks", "vm-1", OLD))
        self.assertEqual(node.calls[-1], ("remove_files", "HV-NODE-02", NEW))

    def test_only_the_restored_files_the_vm_still_uses_stay(self) -> None:
        node = FakeNode()
        node.drives = [NEW[0].upper(), OLD[1]]
        notes: list[str] = []
        with patch.object(node, "replace_vm_disks", side_effect=HyperVError("the drive is locked")):
            problem = self._undo(node, notes)

        self.assertEqual(node.calls[-1], ("remove_files", "HV-NODE-02", NEW[1:]))
        for text in ("the drive is locked", f"The restored files {NEW[0]} are kept", f"original disks are {', '.join(OLD)}"):
            self.assertIn(text, problem)
        self.assertIn(problem, notes)

    def test_every_restored_file_stays_when_the_drives_cannot_be_read(self) -> None:
        node = FakeNode()
        with patch.object(node, "get_vm_disks", side_effect=HyperVError("no answer from WMI")):
            problem = self._undo(node)

        self.assertNotIn("remove_files", [call[0] for call in node.calls])
        self.assertIn("its drives could not be read (no answer from WMI)", problem)
        self.assertIn(", ".join(NEW), problem)

    def test_a_file_a_late_script_attached_again_is_not_removed(self) -> None:
        node = FakeNode()
        with patch.object(node, "get_vm_disks", return_value=[{"current_datastore_path": f"{NEW[1]}_1.avhdx", "chain_paths": [f"{NEW[1]}_1.avhdx", NEW[1]]}]):
            problem = self._undo(node)

        self.assertEqual(node.calls[-1], ("remove_files", "HV-NODE-02", NEW[:1]))
        self.assertIn(f"The restored files {NEW[1]} are kept", problem)

    def test_a_physical_disk_or_a_shared_set_beside_them_does_not_keep_the_files(self) -> None:
        for path in ("Disk 2 1.00 TB Bus 0 Lun 1 Target 0", r"C:\ClusterStorage\Volume1\shared.vhds"):
            node = FakeNode()
            read = node.get_vm_disks
            with self.subTest(path), patch.object(
                node, "get_vm_disks", side_effect=lambda vm_id, read=read, path=path: [*read(vm_id), {"current_datastore_path": path, "chain_paths": []}]
            ):
                self.assertEqual(self._undo(node), "")
                self.assertEqual(node.calls[-1], ("remove_files", "HV-NODE-02", NEW))

    def test_the_undo_tries_every_disk(self) -> None:
        node = FakeNode()
        with patch.object(node, "replace_vm_disks", return_value=[]) as pointed:
            self._undo(node)

        self.assertTrue(pointed.call_args.kwargs["every_disk"])

    def test_a_cluster_record_left_behind_by_the_undo_is_named(self) -> None:
        node = FakeNode()
        notes: list[str] = []
        with patch.object(node, "replace_vm_disks", return_value=[{"cluster_error": "Access is denied"}]):
            self.assertEqual(self._undo(node, notes), "")

        self.assertTrue(any("Update-ClusterVirtualMachineConfiguration -VMId vm-1" in note for note in notes))

    def test_that_is_still_said_when_the_connection_drops_afterwards(self) -> None:
        node = FakeNode()
        dropped = [HyperVUnreachableError("hv.example.test", [5985])]

        def stop_disk_tool(_node, _paths):
            if dropped:
                raise dropped.pop()
            return []

        with patch.object(node, "replace_vm_disks", side_effect=HyperVError("the drive is locked")) as pointed, patch.object(
            node, "stop_disk_tool", side_effect=stop_disk_tool
        ):
            problem = self._undo(node)

        self.assertEqual(pointed.call_count, 1)
        self.assertIn("Could not point the VM back at all its original disks", problem)

    def test_that_is_still_said_when_the_rest_of_the_undo_fails(self) -> None:
        for failure in (HyperVError("quota"), HyperVUnreachableError("hv.example.test", [5985])):
            node = FakeNode()
            with self.subTest(type(failure).__name__), patch.object(
                node, "replace_vm_disks", side_effect=HyperVError("the drive is locked")
            ), patch.object(node, "stop_disk_tool", side_effect=failure), patch.object(hyperv_restore, "reconnect_seconds", return_value=0):
                problem = self._undo(node)

                self.assertTrue(problem.startswith("Could not point the VM back at all its original disks: the drive is locked"))
                self.assertIn(OLD[0], problem)

    def test_a_host_that_stays_away_is_told_about_without_asking_to_remove_what_the_vm_uses(self) -> None:
        node = FakeNode()
        with patch.object(node, "replace_vm_disks", side_effect=HyperVUnreachableError("hv.example.test", [5985])), patch.object(
            hyperv_restore, "reconnect_seconds", return_value=0
        ):
            problem = self._undo(node)

        self.assertIn(f"attach its original disks {', '.join(OLD)} before you remove those files", problem)
        self.assertNotIn("the file(s)", problem)

    def test_a_connection_lost_while_the_vm_is_pointed_back_is_tried_again(self) -> None:
        node = FakeNode()
        answers = [HyperVUnreachableError("hv.example.test", [5985]), None]

        def replace(_vm_id, _disks, **_options):
            answer = answers.pop(0)
            if answer is not None:
                raise answer

        with patch.object(node, "replace_vm_disks", side_effect=replace):
            self.assertEqual(self._undo(node), "")

        self.assertEqual(answers, [])
        self.assertEqual(node.calls[-1][0], "remove_files")


class RemoveFilesTests(unittest.TestCase):
    def _removed(self, paths: list[str]) -> list[str]:
        node = HyperVNode.__new__(HyperVNode)
        with patch.object(HyperVNode, "_run_script", return_value=[{"failed": []}]) as run:
            node.remove_files("HV-NODE-02", paths)
        return run.call_args.args[1]["paths"]

    def test_a_disk_goes_with_its_change_tracking_files(self) -> None:
        disk = r"C:\Hyper-V\vm-r\Virtual Hard Disks\disk1.vhdx"
        snapshot = r"C:\Hyper-V\vm-r\Virtual Hard Disks\disk1_ABC.AVHDX"

        self.assertEqual(
            self._removed([disk, snapshot]),
            [disk, snapshot, f"{disk}.rct", f"{disk}.mrt", f"{snapshot}.rct", f"{snapshot}.mrt"],
        )

    def test_other_files_are_removed_alone(self) -> None:
        config = r"C:\Hyper-V\vm-r\Virtual Machines\vm.vmcx"

        self.assertEqual(self._removed([config]), [config])


if __name__ == "__main__":
    unittest.main()
