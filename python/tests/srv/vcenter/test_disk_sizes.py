# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from python.srv.core.storage_tool import StorageToolError
from python.srv.plugins.vcenter import vcenter_restore
from python.srv.plugins.vcenter.vcenter import VCenterNode, _disk_size_bytes
from python.srv.plugins.vcenter.vcenter_backup import _vm_config_changed_since_parent
from python.srv.plugins.vcenter.vcenter_restore import _build_disk_layout, _disk_capacity_gb

GIB = 1 << 30
MIB = 1 << 20
UUID = "6000C29a-0000-0000-0000-000000000001"


def _current(capacity_bytes: int) -> list[dict]:
    return [{"payload": {"uuid": UUID, "capacity_gb": round(capacity_bytes / GIB, 2), "capacity_bytes": capacity_bytes}}]


class VSphereDiskSizeTests(unittest.TestCase):
    def test_discovery_takes_the_bytes_and_else_the_kib_of_a_disk(self) -> None:
        self.assertEqual(_disk_size_bytes(SimpleNamespace(capacityInBytes=GIB + 512, capacityInKB=GIB // 1024)), GIB + 512)
        self.assertEqual(_disk_size_bytes(SimpleNamespace(capacityInKB=GIB // 1024)), GIB)

    def test_a_restore_creates_a_disk_no_smaller_than_the_original(self) -> None:
        # 100.004 GB, which capacity_gb rounds down to 100.0
        size = 100 * GIB + 4 * MIB
        disk = {"capacity_bytes": size, "capacity_gb": 100.0, "datastore_path": "[ds] vm/vm.vmdk"}

        layout = _build_disk_layout([disk])

        self.assertEqual(int(layout[0]["capacity_gb"] * 1024 * 1024), size // 1024)
        self.assertEqual(int(_disk_capacity_gb({"capacity_bytes": size + 512}) * 1024 * 1024), size // 1024 + 1)
        self.assertEqual(_disk_capacity_gb({"capacity_gb": 100.0}), 100.0)

    def test_a_restore_creates_a_disk_under_1_gib_with_its_own_size(self) -> None:
        disk = {"capacity_bytes": 256 * MIB, "capacity_gb": 0.25, "datastore_path": "[ds] vm/vm.vmdk"}

        self.assertEqual(_disk_capacity_gb(disk), 0.25)
        self.assertEqual(_build_disk_layout([disk])[0]["capacity_gb"], 0.25)
        self.assertEqual(_disk_capacity_gb({"capacity_gb": 0.25}), 0.25)
        for unknown in ({}, {"capacity_gb": None}, {"capacity_gb": "?"}, {"capacity_gb": 0}):
            self.assertEqual(_disk_capacity_gb(unknown), 1.0, unknown)

        node = VCenterNode("esxi.local", "root", "secret")
        manager = MagicMock()
        node.si = MagicMock()
        node.si.RetrieveContent.return_value.virtualDiskManager = manager
        with patch.object(node, "_wait_for_task"):
            node.create_managed_disk(
                datastore_name="ds", disk_path="[ds] vm.vmdk", capacity_gb=_disk_capacity_gb(disk), disk_type_code=1
            )

        self.assertEqual(manager.CreateVirtualDisk_Task.call_args.kwargs["spec"].capacityKb, 256 * 1024)

    def test_every_provisioning_the_api_names_is_taken(self) -> None:
        eager_source = {"source_disk_type_code": 5, "source_disk_eager_zeroed": True}
        for requested, thin, eager in (
            ("thin", True, False),
            ("thick", False, False),
            ("eager-zeroed", False, True),
            ("original", False, True),
            (None, False, True),
        ):
            found = vcenter_restore._resolve_disk_provisioning(
                parameters={"disk_type": requested}, disk_entry=eager_source, disk_index=1
            )
            self.assertEqual((found["thin_provisioned"], found["eager_zeroed"]), (thin, eager), requested)

        one_disk = {"disk_type": "thin", "disk_types": {"2": "eager-zeroed"}}
        found = [
            vcenter_restore._resolve_disk_provisioning(parameters=one_disk, disk_entry={"source_disk_type_code": 5}, disk_index=index)
            for index in (1, 2)
        ]
        self.assertEqual([disk["eager_zeroed"] for disk in found], [False, True])

    def test_a_restore_of_an_older_record_takes_the_size_of_its_backup(self) -> None:
        layers = [
            {"abr_path": "/repo/full", "abr_backup_name": "disk", "source": "/repo/full/disk"},
            {"abr_path": "/repo/inc", "abr_backup_name": "disk", "source": "/repo/inc/disk"},
        ]
        size = 100 * GIB + 4 * MIB
        older = {"capacity_gb": 100.0}
        exact = {"capacity_gb": 100.0, "capacity_bytes": size}
        unreadable = {"capacity_gb": 100.0}
        info = {"sectors": size // 512, "sector_size": 512}

        with patch.object(vcenter_restore, "read_storage_backup_info", return_value=info) as read:
            vcenter_restore._fill_exact_capacity(older, layers, {"type": "local"})
            vcenter_restore._fill_exact_capacity(exact, layers, {"type": "local"})
        with patch.object(vcenter_restore, "read_storage_backup_info", side_effect=StorageToolError("gone")):
            vcenter_restore._fill_exact_capacity(unreadable, layers, {"type": "local"})

        self.assertEqual(older["capacity_bytes"], size)
        # The newest backup of the chain tells the size, and only a record without one is asked for
        read.assert_called_once_with({"type": "local"}, "/repo/inc", "disk")
        self.assertNotIn("capacity_bytes", unreadable)

    def test_a_disk_grown_by_less_than_the_rounding_is_a_change(self) -> None:
        parent = {"disks": [{"uuid": UUID, "capacity_gb": 40.0, "capacity_bytes": 40 * GIB}]}

        changed, reason = _vm_config_changed_since_parent(_current(40 * GIB + 4 * MIB), parent)

        self.assertTrue(changed)
        self.assertIn(f"{40 * GIB + 4 * MIB} bytes", reason)

    def test_a_parent_with_the_rounded_size_alone_matches_the_same_disk(self) -> None:
        parent = {"disks": [{"uuid": UUID, "capacity_gb": 40.0}]}

        self.assertEqual(_vm_config_changed_since_parent(_current(40 * GIB), parent), (False, ""))


if __name__ == "__main__":
    unittest.main()
