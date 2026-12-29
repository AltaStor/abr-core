# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import json
import types
import unittest
from unittest.mock import patch

from pyVmomi import vim, vmodl

from python.srv.plugins.vcenter import vcenter_backup
from python.srv.plugins.vcenter.vcenter import VCenterNode

GIB = 1024**3


def disk(key: int, size: int) -> vim.vm.device.VirtualDisk:
    return vim.vm.device.VirtualDisk(key=key, capacityInKB=size // 1024, capacityInBytes=size)


class ChangeIdCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        self.calls: list[dict[str, object]] = []
        self.answer = types.SimpleNamespace(changedArea=[], startOffset=0, length=0)
        self.vm = types.SimpleNamespace(
            config=types.SimpleNamespace(
                hardware=types.SimpleNamespace(device=[disk(2000, 40 * GIB), disk(2001, 3 * GIB + 512)])
            ),
            snapshot=types.SimpleNamespace(
                rootSnapshotList=[types.SimpleNamespace(name="backup", snapshot="snapshot-7", childSnapshotList=[])]
            ),
            QueryChangedDiskAreas=self.query,
        )
        self.node = VCenterNode.__new__(VCenterNode)
        self.node.host = "vc.local"
        self.enterContext(patch.object(VCenterNode, "_get_vm", lambda node, name: self.vm))

    def query(self, **arguments: object) -> object:
        self.calls.append(arguments)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def test_only_the_last_sector_of_the_disk_is_asked_about(self) -> None:
        for key, size in ((2000, 40 * GIB), (2001, 3 * GIB + 512)):
            with self.subTest(key=key):
                self.calls.clear()

                self.assertIsNone(self.node.check_change_id("vm", "backup", key, "52 5d/2"))

                self.assertEqual(
                    self.calls,
                    [{"snapshot": "snapshot-7", "deviceKey": key, "startOffset": size - 512, "changeId": "52 5d/2"}],
                )

    def test_a_disk_of_unknown_size_is_asked_about_from_its_start(self) -> None:
        self.node.check_change_id("vm", "backup", 3000, "52 5d/2")

        self.assertEqual([call["startOffset"] for call in self.calls], [0])

    def test_the_refusal_reaches_the_caller(self) -> None:
        self.answer = vim.fault.FileFault(file="/vmfs/x.vmdk")

        with self.assertRaises(vim.fault.FileFault):
            self.node.check_change_id("vm", "backup", 2000, "52 5d/2")

    def test_a_snapshot_that_is_gone_is_named(self) -> None:
        with self.assertRaisesRegex(ValueError, "Snapshot 'other' not found"):
            self.node.check_change_id("vm", "other", 2000, "52 5d/2")

    def test_the_whole_disk_is_still_asked_about_in_steps(self) -> None:
        answers = iter(
            [
                types.SimpleNamespace(changedArea=[types.SimpleNamespace(start=0, length=4096)], startOffset=0, length=GIB),
                types.SimpleNamespace(changedArea=[], startOffset=GIB, length=2 * GIB + 512),
            ]
        )
        self.vm.QueryChangedDiskAreas = lambda **arguments: self.calls.append(arguments) or next(answers)

        areas = self.node.query_changed_disk_areas("vm", "backup", 2001, "52 5d/2")

        self.assertEqual(areas, [{"offset": 0, "length": 4096}])
        self.assertEqual([call["startOffset"] for call in self.calls], [0, GIB])


class RefusalTests(unittest.TestCase):
    def test_which_faults_mean_that_the_change_id_is_no_good(self) -> None:
        cbt = vmodl.LocalizableMessage(key="vim.hostd.vmsvc.cbt.cannotGetChanges", message="Nonmatching change UUID.")
        for expected, fault in (
            (True, vim.fault.FileFault(file="/vmfs/x.vmdk", faultMessage=[cbt])),
            (True, vmodl.fault.InvalidArgument(invalidProperty="changeId")),
            (False, vmodl.fault.InvalidArgument(invalidProperty="startOffset")),
            (False, vim.fault.FileFault(file="/vmfs/x.vmdk")),
            (False, vim.fault.NotAuthenticated()),
        ):
            with self.subTest(fault=type(fault).__name__, expected=expected):
                self.assertIs(vcenter_backup._is_cbt_invalid_fault(fault), expected)

    def test_the_refusal_is_read_from_the_result_of_the_tool(self) -> None:
        refused = {"command": "backup", "status": "error", "error": "vSphere refused change id", "error_code": "change_id_refused"}
        for expected, stdout in (
            ("vSphere refused change id", json.dumps(refused)),
            ("vSphere refused change id", "Data to read: 1 bytes in 1 range(s)\n1%\n" + json.dumps(refused, indent=2)),
            ("vCenter refused the change ID", json.dumps({**refused, "error": ""})),
            (None, json.dumps({**refused, "error_code": "other"})),
            (None, json.dumps({"command": "backup", "status": "error", "error": "failed to read disk data"})),
            (None, "Error: failed"),
            (None, '{"error_code": "change_id_ref'),
            (None, ""),
            (None, None),
        ):
            with self.subTest(stdout=stdout):
                self.assertEqual(vcenter_backup._refused_change_id(stdout), expected)


if __name__ == "__main__":
    unittest.main()
