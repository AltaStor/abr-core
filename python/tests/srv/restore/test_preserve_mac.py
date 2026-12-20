# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from python.srv.core.mongo_db_wrapper import (
    BACKUPS,
    HYPERVISORS,
    JOBS,
    REPOSITORIES,
    RESOURCES_BY_HV,
    TASKS,
)
from python.srv.services.api_errors import ApiError
from python.srv.services.engine import (
    inventory_admin,
    point_records,
    repository_admin,
    restore_listing,
    restore_start,
)

CATALOGS = (BACKUPS, HYPERVISORS, JOBS, REPOSITORIES, RESOURCES_BY_HV, TASKS)
RECORDED = {
    "name": "win-01",
    "num_cpu": 4,
    "cores_per_socket": 2,
    "tpm_enabled": True,
    "firmware": "efi",
    "network_adapters": [
        {"label": "Network adapter 1", "network": "VM Network", "connected": True, "mac": "00:50:56:01:00:0a", "address_type": "manual", "model": "e1000e"},
        {"label": "Network adapter 2", "network": "VM Network", "connected": True, "mac": "00:50:56:b8:00:0b", "address_type": "assigned", "model": "vmxnet3"},
    ],
}
OLDER = {"name": "win-01", "num_cpu": 4, "firmware": "efi", "network_adapters": [{"label": "Network adapter 1", "network": "VM Network", "connected": True}]}
HYPERV = {
    "name": "win-01",
    "generation": 2,
    "network_adapters": [
        {"label": "Network Adapter", "network": "Management", "mac": "00155D5A0F01", "dynamic_mac": False},
        {"label": "Backup", "network": "Storage", "mac": "00155D0A0B0C", "dynamic_mac": True},
    ],
}


class PreserveMacTests(unittest.TestCase):
    def setUp(self) -> None:
        reachable = patch("python.srv.services.engine.inventory_admin.assert_inventory_registrable", return_value=None)
        reachable.start()
        self.addCleanup(reachable.stop)
        for catalog in CATALOGS:
            catalog.clear()
        self.addCleanup(lambda: [catalog.clear() for catalog in CATALOGS])
        self.folder = Path(tempfile.mkdtemp())
        self.inventory = inventory_admin.create_inventory_record(
            {"name": "esxi", "type": "vsphere", "address": "192.0.2.37", "username": "root", "password": "secret"}
        )
        RESOURCES_BY_HV[self.inventory["id"]][("host", "esx-01.local")] = {
            "resource_type": "host",
            "external_id": "esx-01.local",
            "name": "esx-01.local",
            "payload": {"datastores": ["tstds"]},
            "discovered_at": datetime.now(timezone.utc).isoformat(),
        }
        self.repository = repository_admin.create_repository_record({"name": "RepoA", "type": "local", "path": tempfile.mkdtemp()})

    def point(self, point_id: str, vm_config: dict[str, object], kind: str = "vcenter") -> str:
        manifest = self.folder / f"{point_id}.json"
        manifest.write_text(json.dumps({"vm_config": vm_config}), encoding="utf-8")
        BACKUPS[point_id] = point_records.normalize_backup_point(
            {
                "id": point_id,
                "chain_id": f"chain-{point_id}",
                "vm_id": "vm-1",
                "vm_name": "win-01",
                "hypervisor_kind": kind,
                "inventory_id": self.inventory["id"],
                "inventory_name": "esxi",
                "repository_id": self.repository["id"],
                "repository_name": self.repository["name"],
                "execution_type": "ActiveFull",
                "created_at": "2026-12-07T10:00:00+00:00",
                "artifact": {"manifest_path": str(manifest), "backup_root": str(self.folder)},
                "status": "available",
            }
        )
        return point_id

    def start(self, point_id: str, **options: object) -> dict[str, object]:
        return restore_start.restore_start(
            {
                "restore_point_id": point_id,
                "target": {"inventory_id": self.inventory["id"], "host_id": "esx-01.local", "datastore_id": "tstds", "vm_name": "win-01-restored"},
                "options": options,
            }
        )

    def test_the_context_shows_what_the_point_records(self) -> None:
        context = restore_listing.get_restore_context(self.point("rp-new", RECORDED))

        source = context["source_vm"]
        self.assertEqual(
            [(nic["model"], nic["mac_address"], nic["mac_address_source"]) for nic in source["nics"]],
            [("e1000e", "00:50:56:01:00:0a", "restore_point"), ("vmxnet3", "00:50:56:b8:00:0b", "restore_point")],
        )
        self.assertEqual((source["cores_per_socket"], source["tpm_enabled"]), (2, True))
        self.assertTrue(context["capabilities"]["supports_preserve_mac"])
        self.assertIsNone(context["capabilities"]["preserve_mac_unavailable_reason"])
        self.assertFalse(context["defaults"]["preserve_mac_addresses"])

    def test_the_context_of_an_older_point_says_why_the_option_is_unavailable(self) -> None:
        context = restore_listing.get_restore_context(self.point("rp-old", OLDER))

        source = context["source_vm"]
        self.assertEqual((source["nics"][0]["model"], source["nics"][0]["mac_address_source"]), (None, None))
        self.assertEqual((source["cores_per_socket"], source["tpm_enabled"]), (None, None))
        self.assertFalse(context["capabilities"]["supports_preserve_mac"])
        self.assertIn("made before MAC addresses were recorded", context["capabilities"]["preserve_mac_unavailable_reason"])

    def test_the_option_reaches_the_restore_of_a_point_that_records_mac_addresses(self) -> None:
        session = self.start(self.point("rp-new", RECORDED), preserve_mac_addresses=True)

        self.assertTrue(TASKS[session["restore_session_id"]]["parameters"]["preserve_mac_addresses"])

    def test_without_the_option_the_restore_gets_new_mac_addresses(self) -> None:
        session = self.start(self.point("rp-new", RECORDED))

        self.assertFalse(TASKS[session["restore_session_id"]]["parameters"]["preserve_mac_addresses"])

    def test_a_hyperv_point_whose_adapters_have_addresses_can_keep_them(self) -> None:
        capabilities = restore_listing.get_restore_context(self.point("rp-hv", HYPERV, "hyper-v"))["capabilities"]

        self.assertTrue(capabilities["supports_preserve_mac"])
        self.assertIsNone(capabilities["preserve_mac_unavailable_reason"])

    def test_a_hyperv_vm_that_never_ran_with_its_dynamic_address_cannot(self) -> None:
        adapters = [HYPERV["network_adapters"][0], {**HYPERV["network_adapters"][1], "mac": "000000000000"}]

        point = self.point("rp-hv-new", {**HYPERV, "network_adapters": adapters}, "hyper-v")
        capabilities = restore_listing.get_restore_context(point)["capabilities"]

        self.assertFalse(capabilities["supports_preserve_mac"])
        reason = capabilities["preserve_mac_unavailable_reason"]
        self.assertIn("records no MAC address for Backup (the VM had not run with it)", reason)

    def test_a_cluster_role_is_refused_for_a_point_of_another_platform(self) -> None:
        self.point("rp-cluster", RECORDED)

        with self.assertRaises(ApiError) as caught:
            restore_start.plan_restore_session(
                {
                    "restore_point_id": "rp-cluster",
                    "target": {"inventory_id": self.inventory["id"], "host_id": "esx-01.local", "datastore_id": "tstds", "vm_name": "x"},
                    "options": {"cluster_role": False},
                }
            )

        self.assertEqual((caught.exception.status_code, caught.exception.code), (422, "restore_option_unsupported"))
        self.assertIn("cluster_role is for a Hyper-V VM restored as a new VM", caught.exception.message)

    def test_the_option_is_refused_with_the_reason(self) -> None:
        cases = (
            ("rp-old", OLDER, "vcenter", "was made before MAC addresses were recorded in backups"),
            ("rp-none", {**RECORDED, "network_adapters": []}, "vcenter", "records no network adapters"),
            ("rp-unset", {**RECORDED, "network_adapters": [{**RECORDED["network_adapters"][0], "mac": None}]}, "vcenter", "records no MAC address for Network adapter 1"),
            ("rp-pve", RECORDED, "proxmox-ve", "not supported for Proxmox VE restore points yet"),
        )
        for point_id, vm_config, kind, reason in cases:
            with self.subTest(point=point_id):
                self.point(point_id, vm_config, kind)
                with self.assertRaises(ApiError) as caught:
                    restore_start.plan_restore_session(
                        {
                            "restore_point_id": point_id,
                            "target": {"inventory_id": self.inventory["id"], "host_id": "esx-01.local", "datastore_id": "tstds", "vm_name": "x"},
                            "options": {"preserve_mac_addresses": True},
                        }
                    )
                self.assertEqual((caught.exception.status_code, caught.exception.code), (422, "restore_option_unsupported"))
                self.assertIn(reason, caught.exception.message)


if __name__ == "__main__":
    unittest.main()
