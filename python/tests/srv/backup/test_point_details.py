# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import unittest
from unittest.mock import patch

from python.srv.core import mongo_db_wrapper
from python.srv.core.mongo_db_wrapper import BACKUPS, JOBS, REPOSITORIES
from python.srv.services import backup_catalog, point_details, session_manifests

VSPHERE = {
    "format_version": 2,
    "hypervisor_kind": "vcenter",
    "vm_name": "dl-test-02",
    "vm_external_id": "42195c33",
    "service_type": "VirtualCenter",
    "resolved_backup_type": "ActiveFull",
    "cbt_enabled": True,
    "snapshot_name": "FullBackup_1",
    "snapshot_moref": "snapshot-32937",
    "transport_mode": "hotadd",
    "vsphere_transport": "vddk",
    "incremental_full_fallback_used": True,
    "vm_config": {
        "name": "dl-test-02",
        "instance_uuid": "501933eb-e18a-ca4a-090d-7b2315e37fbe",
        "guest_os": "Debian GNU/Linux 12 (64-bit)",
        "guest_id": "debian12_64Guest",
        "firmware": "bios",
        "num_cpu": 2,
        "memory_mb": 2048,
        "power_state": "poweredOn",
        "source_host": "192.168.14.102",
        "network_adapters": [{"connected": True, "label": "Network adapter 1", "network": "VM Network"}],
    },
    "disks": [
        {
            "index": 1,
            "disk_label": "Hard disk 1",
            "abr_backup_name": "01-dl-test-02.vmdk",
            "uuid": "6000C29a-a6a4-0ea8-7140-a2cdda5abe61",
            "capacity_gb": 10.0,
            "controller_type": "paravirtual",
            "controller_bus": 0,
            "unit_number": 0,
            "datastore_path": "[ds-02] dl-test-02/dl-test-02.vmdk",
            "change_id": "52 a4/111",
            "stored_bytes": 715708978,
        }
    ],
}

HYPERV = {
    "format_version": 2,
    "hypervisor_kind": "hyper-v",
    "vm_name": "dl-flr-win-01",
    "vm_external_id": "a8d3d505",
    "service_type": "Hyper-V cluster",
    "resolved_backup_type": "Incremental",
    "checkpoint_id": "c1146249",
    "reference_point_id": "Microsoft:C1146249",
    "source_node": "AS-HV-TEST-02",
    "cluster_name": "as-hv-test-cluster",
    "consistency_requested": "application",
    "excluded_disks": [{"slot": "SCSI0:3", "path": "C:\\pass.vhdx", "reason": "pass-through"}],
    "vm_config": {
        "name": "dl-flr-win-01",
        "instance_uuid": "a8d3d505-815f-464c-8ee0-d442afcfd88d",
        "generation": 2,
        "version": "12.0",
        "num_cpu": 2,
        "memory_mb": 2048,
        "secure_boot_enabled": True,
        "tpm_enabled": False,
        "source_host": "AS-HV-TEST-02",
        "network_adapters": [],
    },
    "disks": [
        {
            "index": 1,
            "slot": "SCSI0:0",
            "disk_label": "SCSI0:0",
            "abr_backup_name": "01-system.vhdx",
            "capacity_bytes": 42949672960,
            "controller_type": "SCSI",
            "controller_number": 0,
            "controller_location": 0,
            "store_mode": "incremental",
            "change_id": "rctX:032ae2ca",
            "logical_sector_size": 512,
            "physical_sector_size": 4096,
        }
    ],
}

PVE = {
    "format_version": 2,
    "hypervisor_kind": "proxmox-ve",
    "vm_name": "abr-m5-creposmb",
    "vm_external_id": "9500",
    "service_type": "Proxmox VE cluster",
    "resolved_backup_type": "Incremental",
    "unchanged": True,
    "pve": {"node": "as-pve9-01", "upid": "UPID:1", "archive": "backup/9500/qemu-1", "provider_version": "1.0.17"},
    "vm_config": {
        "name": "abr-m5-creposmb",
        "vmid": "9500",
        "node": "as-pve9-01",
        "num_cpu": 2,
        "memory_mb": 1024,
        "guest_config": "cores: 2\nsmbios1: uuid=6f1c2d3e-0000-4000-8000-00000000000a\n",
        "network_adapters": [
            {"label": "net0", "mac_address": "BC:24:11:BD:37:19", "model": "virtio", "network": "cloudlan"}
        ],
    },
    "disks": [
        {
            "index": 1,
            "drive": "scsi0",
            "abr_backup_name": "scsi0",
            "capacity_bytes": 3221225472,
            "storage": "pve-01-thin-lvm",
            "format": "raw",
            "store_mode": "incremental",
            "change_id": "snapshot-access:abr",
        }
    ],
}


def _keys(value: dict, prefix: str = "") -> set[str]:
    keys = set()
    for key, item in value.items():
        if key == "platform":
            continue
        keys.add(prefix + key)
        if isinstance(item, dict):
            keys |= _keys(item, f"{prefix}{key}.")
    return keys


class PointDetailsTests(unittest.TestCase):
    def test_every_hypervisor_gets_the_same_keys(self) -> None:
        details = [point_details.point_details(manifest) for manifest in (VSPHERE, HYPERV, PVE)]

        self.assertEqual(_keys(details[0]), _keys(details[1]))
        self.assertEqual(_keys(details[0]), _keys(details[2]))
        self.assertEqual(set(details[0]["disks"][0]), set(details[1]["disks"][0]))
        self.assertEqual(set(details[0]["disks"][0]), set(details[2]["disks"][0]))

    def test_the_vm_is_identified_by_its_uuid_on_every_platform(self) -> None:
        vsphere, hyperv, pve = (point_details.point_details(manifest)["vm"] for manifest in (VSPHERE, HYPERV, PVE))

        self.assertEqual(vsphere["uuid"], "501933eb-e18a-ca4a-090d-7b2315e37fbe")
        self.assertEqual(hyperv["uuid"], "a8d3d505-815f-464c-8ee0-d442afcfd88d")
        self.assertEqual(pve["uuid"], "6f1c2d3e-0000-4000-8000-00000000000a")
        self.assertEqual(
            (vsphere["host"], hyperv["host"], pve["host"]), ("192.168.14.102", "AS-HV-TEST-02", "as-pve9-01")
        )
        self.assertEqual(
            (hyperv["generation"], hyperv["secure_boot"], hyperv["cluster"]), (2, True, "as-hv-test-cluster")
        )
        self.assertEqual(pve["network_adapters"][0]["mac_address"], "BC:24:11:BD:37:19")

    def test_change_tracking_snapshots_and_transports_use_common_keys(self) -> None:
        vsphere, hyperv, pve = (point_details.point_details(manifest)["backup"] for manifest in (VSPHERE, HYPERV, PVE))

        self.assertEqual(
            [item["change_tracking"]["method"] for item in (vsphere, hyperv, pve)], ["cbt", "rct", "dirty-bitmap"]
        )
        self.assertEqual(hyperv["change_tracking"]["reference"], "Microsoft:C1146249")
        self.assertEqual(
            (vsphere["snapshot"]["id"], hyperv["snapshot"]["id"], pve["snapshot"]["id"]),
            ("snapshot-32937", "c1146249", "UPID:1"),
        )
        self.assertEqual((vsphere["transport"], pve["transport"]), ("hotadd", "vzdump"))
        self.assertEqual(vsphere["fallbacks"], ["incremental_full_fallback_used"])
        self.assertTrue(pve["unchanged"])

    def test_disks_are_named_and_sized_alike(self) -> None:
        vsphere, hyperv, pve = (
            point_details.point_details(manifest)["disks"][0] for manifest in (VSPHERE, HYPERV, PVE)
        )

        self.assertEqual((vsphere["name"], hyperv["name"], pve["name"]), ("Hard disk 1", "SCSI0:0", "scsi0"))
        self.assertEqual(vsphere["capacity_bytes"], 10 << 30)
        self.assertEqual(vsphere["controller"], {"type": "paravirtual", "bus": 0, "unit": 0})
        self.assertEqual(hyperv["controller"], {"type": "SCSI", "bus": 0, "unit": 0})
        self.assertIsNone(pve["controller"])
        self.assertEqual(hyperv["physical_sector_size"], 4096)

    def test_what_only_one_platform_has_is_kept_under_platform(self) -> None:
        vsphere, hyperv, pve = (
            point_details.point_details(manifest)["platform"] for manifest in (VSPHERE, HYPERV, PVE)
        )

        self.assertEqual((vsphere["kind"], vsphere["vsphere_transport"]), ("vcenter", "vddk"))
        self.assertEqual((hyperv["node"], hyperv["consistency_requested"]), ("AS-HV-TEST-02", "application"))
        self.assertEqual((pve["node"], pve["smbios_uuid"]), ("as-pve9-01", "6f1c2d3e-0000-4000-8000-00000000000a"))
        self.assertEqual(point_details.point_details(HYPERV)["excluded_disks"][0]["reason"], "pass-through")

    def test_no_manifest_gives_no_details(self) -> None:
        self.assertIsNone(point_details.point_details({}))
        self.assertEqual(point_details.record_fields(None), {})


class RegisteredBackupDetailsTests(unittest.TestCase):
    def setUp(self) -> None:
        for table in (BACKUPS, JOBS, REPOSITORIES):
            table.clear()
            self.addCleanup(table.clear)
        self.enterContext(patch.object(mongo_db_wrapper, "get_database", return_value=None))
        self.enterContext(patch.object(session_manifests, "_MEMORY", {}))
        REPOSITORIES["repo"] = {"id": "repo", "name": "Main", "type": "local", "path": "/tmp/repo"}

    def test_a_new_backup_keeps_the_details_of_the_manifest_its_session_wrote(self) -> None:
        manifest = {
            **PVE,
            "point_id": "p-new",
            "server_id": "server-1",
            "job_type": "backup",
            "parent_session": "j/9500/t0",
        }
        session_manifests.store_manifest("p-new", manifest)
        task = {
            "id": "t1",
            "task_type": "backup",
            "status": "completed",
            "hypervisor_id": "",
            "resource_type": "virtual_machine",
            "resource_external_id": "9500",
            "parameters": {"repository_id": "repo"},
            "result": {
                "point_id": "p-new",
                "vm_external_id": "9500",
                "resolved_backup_type": "ActiveFull",
                "disks": [],
            },
        }

        point = backup_catalog.register_backup_from_completed_task(task)

        self.assertEqual(point["id"], "p-new")
        self.assertEqual((point["server_id"], point["job_type"]), ("server-1", "backup"))
        self.assertEqual(point["details"]["vm"]["uuid"], "6f1c2d3e-0000-4000-8000-00000000000a")
        self.assertEqual(point["artifact"]["parent_session"], "j/9500/t0")

    def test_points_recorded_before_get_their_details_from_the_catalogs_copy(self) -> None:
        BACKUPS["p-old"] = {"id": "p-old", "repository_id": "repo", "created_at": "2026-11-01T00:00:00+00:00"}
        BACKUPS["p-none"] = {"id": "p-none", "repository_id": "repo", "created_at": "2026-11-01T00:00:00+00:00"}
        session_manifests.store_manifest("p-old", VSPHERE)

        self.assertEqual(backup_catalog.backfill_point_details(), 1)

        self.assertEqual(BACKUPS["p-old"]["details"]["vm"]["guest_id"], "debian12_64Guest")
        self.assertNotIn("details", BACKUPS["p-none"])
        self.assertEqual(backup_catalog.backfill_point_details(), 0)


if __name__ == "__main__":
    unittest.main()
