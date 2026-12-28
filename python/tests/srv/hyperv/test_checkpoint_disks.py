# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import unittest
from pathlib import Path

from python.srv.plugins.hyperv import HyperVError, HyperVVmGoneError, hyperv_backup, vhdx_tool
from python.srv.plugins.hyperv.hyperv import HyperVNode
from python.tests.srv.hyperv.test_backup_completion import BackupRun, FakeNode

SCRIPTS = Path(vhdx_tool.__file__).resolve().parent / "scripts"
VM = "11111111-2222-3333-4444-555555555555"
ROW = {"slot": "SCSI0:0", "path": "C:\\vm\\d1.vhdx", "supported": True, "chain": [{"path": "C:\\vm\\d1.vhdx", "size": 1024}]}


class ScriptTests(unittest.TestCase):
    def test_a_checkpoint_without_a_disk_list_is_looked_for_again_and_never_read_as_a_disk(self) -> None:
        script = (SCRIPTS / "checkpoint_disks.ps1").read_text(encoding="utf-8")

        self.assertNotIn("@($checkpoint.HardDrives)", script)
        steps = [
            "$drives = $checkpoint.HardDrives",
            "if ($null -eq $drives) {",
            "$null = Get-AbrVm $AbrArgs.vm_id",
            'throw "ABR_CHECKPOINT_NOT_FOUND: recovery checkpoint $($AbrArgs.checkpoint_id) is not on VM $($vm.Name): it was removed',
            "foreach ($drive in $drives) {",
        ]
        places = [script.index(step) for step in steps]
        self.assertEqual(places, sorted(places))

    def test_only_a_physical_disk_is_called_pass_through(self) -> None:
        script = (SCRIPTS / "common.ps1").read_text(encoding="utf-8")
        info = script[script.index("function Get-AbrDriveInfo") :]

        without_file = info.index("if ($null -eq $Drive.DiskNumber -and -not $path) {")
        self.assertLess(without_file, info.index("'the drive has no disk file'"))
        self.assertLess(info.index("'the drive has no disk file'"), info.index("'pass-through physical disk'"))

    def test_the_scripts_stay_ascii_for_windows_powershell_5(self) -> None:
        for name in ("checkpoint_disks.ps1", "common.ps1"):
            (SCRIPTS / name).read_bytes().decode("ascii")


class RemovedVmTests(unittest.TestCase):
    def _node(self, *, now_on: str | None) -> HyperVNode:
        node = HyperVNode("hv.example.test", "user", "placeholder")
        node._nodes = ["NODE-A", "NODE-B"]
        node._vm_nodes[VM] = "NODE-A"

        def run(name, args, target=None, **kwargs):
            if name == "checkpoint_disks.ps1":
                if target != now_on:
                    raise HyperVError(f"ABR_VM_NOT_FOUND: virtual machine {VM} is not on {target}")
                return [ROW]
            if name == "vm_absent.ps1":
                return [{"absent": True, "computer": target, "cluster_nodes": []}]
            return [{"computer": target}] if target == now_on else []

        node._run_script = run
        return node

    def test_a_vm_removed_while_its_disks_are_read_is_reported_as_gone(self) -> None:
        with self.assertRaises(HyperVVmGoneError) as refused:
            self._node(now_on=None).checkpoint_disks(VM, "cp-1")

        self.assertIn("is not on any node of hv.example.test", str(refused.exception))

    def test_a_vm_that_moved_to_another_node_meanwhile_is_read_there(self) -> None:
        [disk] = self._node(now_on="NODE-B").checkpoint_disks(VM, "cp-1")

        self.assertEqual((disk["slot"], disk["checkpoint_path"], disk["supported"]), ("SCSI0:0", "C:\\vm\\d1.vhdx", True))


class _GoneNode(FakeNode):
    def checkpoint_disks(self, vm_id, checkpoint_id):
        raise HyperVVmGoneError(f"Virtual machine {vm_id} is not on any node of hv.example.test (node-a)")


class RemovedVmBackupTests(BackupRun, unittest.TestCase):
    def test_the_backup_fails_with_the_vm_gone_and_skips_no_disk(self) -> None:
        updates: list[dict] = []

        with self.assertRaises(hyperv_backup.HyperVBackupError) as refused:
            self._run({}, None, node=_GoneNode(), updates=updates)

        self.assertIn("Virtual machine vm-1 is not on any node of hv.example.test", str(refused.exception))
        self.assertFalse([update for update in updates if "Skipping disk" in str(update.get("message"))])


if __name__ == "__main__":
    unittest.main()
