# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import unittest
from types import SimpleNamespace

from python.srv.plugins.vcenter.vcenter import _disk_size_bytes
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
