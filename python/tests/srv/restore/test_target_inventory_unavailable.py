# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import json
import shutil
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
    restore_start,
)

CATALOGS = (BACKUPS, HYPERVISORS, JOBS, REPOSITORIES, RESOURCES_BY_HV, TASKS)
TOKEN_REFUSED = (
    "GET /cluster/resources: Authentication failed!. The PVE API refused AltaStor's API token: it was removed, "
    "expired or replaced. Set the cluster up again with abr inventory edit --password and root's password"
)
KEY_REFUSED = (
    "SSH to the cluster's nodes fails, so no backup or restore can run on them: node1: root@192.0.2.11:22 refused "
    "AltaStor's SSH key: Authentication failed. Set the cluster up again with abr inventory edit --password and "
    "root's password"
)


class TargetInventoryUnavailableTests(unittest.TestCase):
    def setUp(self) -> None:
        reachable = patch("python.srv.services.engine.inventory_admin.assert_inventory_registrable", return_value=None)
        reachable.start()
        self.addCleanup(reachable.stop)
        for catalog in CATALOGS:
            catalog.clear()
        self.addCleanup(lambda: [catalog.clear() for catalog in CATALOGS])
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, True)
        repository_folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, repository_folder, True)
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
        repository = repository_admin.create_repository_record({"name": "RepoA", "type": "local", "path": repository_folder})
        manifest = folder / "manifest.json"
        manifest.write_text(json.dumps({"vm_config": {"name": "web-01"}}), encoding="utf-8")
        BACKUPS["rp-1"] = point_records.normalize_backup_point(
            {
                "id": "rp-1",
                "chain_id": "chain-1",
                "vm_id": "vm-1",
                "vm_name": "web-01",
                "hypervisor_kind": "vcenter",
                "inventory_id": self.inventory["id"],
                "inventory_name": "esxi",
                "repository_id": repository["id"],
                "repository_name": repository["name"],
                "execution_type": "ActiveFull",
                "created_at": "2026-12-07T10:00:00+00:00",
                "artifact": {"manifest_path": str(manifest), "backup_root": str(folder)},
                "status": "available",
            }
        )

    def refusal(self, **fields: object) -> ApiError:
        HYPERVISORS[self.inventory["id"]] = {**HYPERVISORS[self.inventory["id"]], "status": "unavailable", **fields}
        with self.assertRaises(ApiError) as caught:
            restore_start.plan_restore_session(
                {
                    "restore_point_id": "rp-1",
                    "target": {"inventory_id": self.inventory["id"], "host_id": "esx-01.local", "datastore_id": "tstds", "vm_name": "x"},
                }
            )
        self.assertEqual((caught.exception.status_code, caught.exception.code), (409, "target_inventory_unavailable"))
        return caught.exception

    def test_the_refusal_names_the_reason_the_inventory_recorded_and_its_fix(self) -> None:
        for reason in (TOKEN_REFUSED, KEY_REFUSED):
            with self.subTest(reason=reason[:40]):
                refused = self.refusal(status_error=reason, last_scan_error=reason)

                self.assertEqual(refused.message, f"Target inventory esxi is not reachable: {reason}")
                self.assertEqual(refused.details, {"inventory_id": self.inventory["id"], "error": reason})

    def test_the_reason_of_the_last_scan_is_named_when_no_check_recorded_one(self) -> None:
        refused = self.refusal(status_error=None, last_scan_error=TOKEN_REFUSED)

        self.assertEqual(refused.details["error"], TOKEN_REFUSED)

    def test_the_latest_check_wins_over_an_older_scan(self) -> None:
        refused = self.refusal(status_error=KEY_REFUSED, last_scan_error=TOKEN_REFUSED)

        self.assertEqual(refused.details["error"], KEY_REFUSED)

    def test_without_a_recorded_reason_the_refusal_says_how_to_find_it(self) -> None:
        for fields in ({"status_error": None, "last_scan_error": "  "}, {"status_error": "", "last_scan_error": TOKEN_REFUSED}):
            with self.subTest(fields=fields):
                refused = self.refusal(**fields)

                self.assertEqual(
                    refused.message,
                    'Target inventory esxi is not reachable; abr inventory rescan --name "esxi" checks it again and says why',
                )
                self.assertEqual(refused.details, {"inventory_id": self.inventory["id"]})


if __name__ == "__main__":
    unittest.main()
