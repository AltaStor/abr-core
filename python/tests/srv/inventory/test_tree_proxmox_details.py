# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import unittest
from unittest.mock import patch

from python.srv.core.mongo_db_wrapper import HYPERVISORS, RESOURCES_BY_HV
from python.srv.services import abr_v41
from python.srv.services.engine import inventory_records


def _vms(nodes: list[dict]) -> list[dict]:
    found = []
    for node in nodes:
        if node.get("kind") == "vm":
            found.append(node)
        found.extend(_vms(node.get("children") or []))
    return found


def _disk(vm_id: str, drive: str, volume: str, *, backup: bool = True) -> dict:
    return {
        "resource_type": "disk",
        "external_id": f"{vm_id}:{drive}",
        "name": drive,
        "payload": {
            "vm_id": vm_id,
            "datastore_path": volume,
            "storage": volume.split(":", 1)[0] if ":" in volume else "",
            "format": "raw",
            "capacity_bytes": 8 << 30,
            "backup": backup,
        },
    }


class ProxmoxTreeDetailsTests(unittest.TestCase):
    """ABR-741: the tree tells which Proxmox VE disks a backup leaves out or takes as physical disks, and templates."""

    def setUp(self) -> None:
        RESOURCES_BY_HV.clear()
        HYPERVISORS.pop("inv-pve", None)

    def tearDown(self) -> None:
        RESOURCES_BY_HV.clear()
        HYPERVISORS.pop("inv-pve", None)

    def _tree(self, resources: dict) -> list[dict]:
        inventory = {"id": "inv-pve", "name": "pve-lab", "type": "proxmox-ve", "kind": "proxmox", "status": "available"}
        HYPERVISORS["inv-pve"] = dict(inventory)
        RESOURCES_BY_HV["inv-pve"] = resources
        with patch.object(inventory_records, "list_inventory_records", return_value=[inventory]):
            return abr_v41.list_inventory_vm_tree()

    def test_excluded_and_passthrough_disks_and_templates_are_marked(self) -> None:
        vms = _vms(
            self._tree(
                {
                    "node": {"resource_type": "host", "external_id": "pve1", "name": "pve1", "payload": {}},
                    "100": {
                        "resource_type": "virtual_machine",
                        "external_id": "100",
                        "name": "db-01",
                        "payload": {"vm_id": "100", "host": "pve1", "template": False},
                    },
                    "9000": {
                        "resource_type": "virtual_machine",
                        "external_id": "9000",
                        "name": "debian-template",
                        "payload": {"vm_id": "9000", "host": "pve1", "template": True},
                    },
                    "d1": _disk("100", "virtio1", "local-lvm:vm-100-disk-1", backup=False),
                    "d2": _disk("100", "scsi0", "local-lvm:vm-100-disk-0"),
                    "d3": _disk("100", "scsi1", "/dev/disk/by-id/ata-WDC_WD40"),
                    "d4": _disk("9000", "scsi0", "local-lvm:base-9000-disk-0"),
                }
            )
        )

        by_name = {vm["label"]: vm for vm in vms}
        db = by_name["db-01"]["proxmox"]
        self.assertFalse(db["template"])
        self.assertEqual([disk["name"] for disk in db["disks"]], ["scsi0", "scsi1", "virtio1"])
        self.assertEqual(
            [(disk["backup"], disk["passthrough"]) for disk in db["disks"]],
            [(True, False), (True, True), (False, False)],
        )
        self.assertEqual(db["disks"][1]["path"], "/dev/disk/by-id/ata-WDC_WD40")
        self.assertTrue(by_name["debian-template"]["proxmox"]["template"])

    def test_other_inventories_carry_no_proxmox_details(self) -> None:
        inventory = {"id": "inv-1", "name": "HyperV-test", "kind": "hyper-v", "status": "available"}
        RESOURCES_BY_HV["inv-1"] = {
            "vm-1": {"resource_type": "virtual_machine", "external_id": "vm-1", "name": "vm", "payload": {}},
        }
        with patch.object(inventory_records, "list_inventory_records", return_value=[inventory]):
            vms = _vms(abr_v41.list_inventory_vm_tree())
        self.assertTrue(vms)
        self.assertNotIn("proxmox", vms[0])


if __name__ == "__main__":
    unittest.main()
