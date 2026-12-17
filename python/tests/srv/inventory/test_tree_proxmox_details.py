# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import unittest
from unittest.mock import patch

from python.srv.core.mongo_db_wrapper import HYPERVISORS, RESOURCES_BY_HV
from python.srv.services.engine import inventory_records, inventory_tree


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
            return inventory_tree.list_inventory_vm_tree()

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

    def test_the_vm_facts_discovery_collects_are_in_the_tree(self) -> None:
        def nic(vm_id: str, name: str, **payload: object) -> dict:
            return {"resource_type": "network_adapter", "external_id": f"{vm_id}:{name}", "name": name, "payload": {"vm_id": vm_id, **payload}}

        vms = _vms(
            self._tree(
                {
                    "node": {"resource_type": "host", "external_id": "pve1", "name": "pve1", "payload": {}},
                    "100": {
                        "resource_type": "virtual_machine",
                        "external_id": "100",
                        "name": "db-01",
                        "payload": {
                            "vm_id": "100",
                            "host": "pve1",
                            "template": False,
                            "firmware": "efi",
                            "machine": "q35",
                            "guest_agent": True,
                            "tags": ["prod", "db"],
                            "pool": "databases",
                            "ha_state": "started",
                        },
                    },
                    "101": {
                        "resource_type": "virtual_machine",
                        "external_id": "101",
                        "name": "plain",
                        "payload": {"vm_id": "101", "host": "pve1", "firmware": "bios", "machine": "", "pool": "", "ha_state": ""},
                    },
                    "n10": nic("100", "net10", model="e1000", mac="BC:24:11:00:00:10", network="internal", vlan=None, connected=True, firewall=True),
                    "n0": nic("100", "net0", model="virtio", mac="BC:24:11:81:0A:01", network="vmbr0", vlan=312, connected=False, firewall=False),
                    "d1": _disk("100", "scsi0", "local-lvm:vm-100-disk-0"),
                }
            )
        )

        by_name = {vm["label"]: vm["proxmox"] for vm in vms}
        db = by_name["db-01"]
        self.assertEqual(
            {key: db[key] for key in ("firmware", "machine", "guest_agent", "tags", "pool", "ha_state")},
            {"firmware": "efi", "machine": "q35", "guest_agent": True, "tags": ["prod", "db"], "pool": "databases", "ha_state": "started"},
        )
        self.assertEqual(
            db["network_adapters"],
            [
                {"name": "net0", "model": "virtio", "mac": "BC:24:11:81:0A:01", "bridge": "vmbr0", "vlan": 312, "connected": False, "firewall": False},
                {"name": "net10", "model": "e1000", "mac": "BC:24:11:00:00:10", "bridge": "internal", "vlan": None, "connected": True, "firewall": True},
            ],
        )
        plain = by_name["plain"]
        self.assertEqual(
            {key: plain[key] for key in ("firmware", "machine", "guest_agent", "tags", "pool", "ha_state", "network_adapters")},
            {"firmware": "bios", "machine": None, "guest_agent": None, "tags": [], "pool": None, "ha_state": None, "network_adapters": []},
        )

    def test_cdrom_drives_and_unused_volumes_are_listed_as_not_backed_up(self) -> None:
        vms = _vms(
            self._tree(
                {
                    "node": {"resource_type": "host", "external_id": "pve1", "name": "pve1", "payload": {}},
                    "100": {
                        "resource_type": "virtual_machine",
                        "external_id": "100",
                        "name": "db-01",
                        "payload": {
                            "vm_id": "100",
                            "host": "pve1",
                            "cdrom_drives": [
                                {"name": "ide2", "media": "none", "storage": ""},
                                {"name": "ide3", "media": "local:iso/debian-13.iso", "storage": "local"},
                            ],
                            "unused_volumes": [
                                {"name": "unused0", "path": "zfs:vm-100-disk-9", "storage": "zfs", "capacity_bytes": 1 << 30},
                                {"name": "unused1", "path": "zfs:vm-100-disk-8", "storage": "zfs", "capacity_bytes": None},
                            ],
                        },
                    },
                    "101": {
                        "resource_type": "virtual_machine",
                        "external_id": "101",
                        "name": "before-the-upgrade",
                        "payload": {"vm_id": "101", "host": "pve1"},
                    },
                    "d1": _disk("100", "scsi0", "zfs:vm-100-disk-0"),
                }
            )
        )

        by_name = {vm["label"]: vm["proxmox"] for vm in vms}
        db = by_name["db-01"]
        self.assertEqual(
            db["cdrom_drives"],
            [
                {"name": "ide2", "media": "none", "storage": None, "backup": False},
                {"name": "ide3", "media": "local:iso/debian-13.iso", "storage": "local", "backup": False},
            ],
        )
        self.assertEqual(
            db["unused_volumes"],
            [
                {"name": "unused0", "storage": "zfs", "path": "zfs:vm-100-disk-9", "capacity_bytes": 1 << 30, "backup": False},
                {"name": "unused1", "storage": "zfs", "path": "zfs:vm-100-disk-8", "capacity_bytes": None, "backup": False},
            ],
        )
        self.assertEqual([disk["name"] for disk in db["disks"]], ["scsi0"])
        old = by_name["before-the-upgrade"]
        self.assertEqual((old["cdrom_drives"], old["unused_volumes"]), ([], []))

    def test_other_inventories_carry_no_proxmox_details(self) -> None:
        inventory = {"id": "inv-1", "name": "HyperV-test", "kind": "hyper-v", "status": "available"}
        RESOURCES_BY_HV["inv-1"] = {
            "vm-1": {"resource_type": "virtual_machine", "external_id": "vm-1", "name": "vm", "payload": {}},
        }
        with patch.object(inventory_records, "list_inventory_records", return_value=[inventory]):
            vms = _vms(inventory_tree.list_inventory_vm_tree())
        self.assertTrue(vms)
        self.assertNotIn("proxmox", vms[0])


if __name__ == "__main__":
    unittest.main()
