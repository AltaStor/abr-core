# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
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
from python.srv.services.engine import inventory_admin, job_admin, job_create

FULL = {"type": "weekly", "days": ["sunday"], "time": "02:00"}
STORES = (BACKUPS, HYPERVISORS, JOBS, REPOSITORIES, RESOURCES_BY_HV, TASKS)


class JobInventoryMoveTests(unittest.TestCase):
    def setUp(self) -> None:
        registrable = patch("python.srv.services.engine.inventory_admin.assert_inventory_registrable", return_value=None)
        registrable.start()
        self.addCleanup(registrable.stop)
        for store in STORES:
            store.clear()
        self.addCleanup(lambda: [store.clear() for store in STORES])
        REPOSITORIES["s3"] = {"id": "s3", "name": "Bucket", "type": "s3", "s3": {"bucket": "bucket", "region": "us-east-1"}}
        REPOSITORIES["local"] = {"id": "local", "name": "Local", "type": "local", "path": tempfile.mkdtemp()}
        self.vc_a = self._inventory("vsphere", "vCenter A", "10.0.0.1", {"vm-1": "web", "vm-2": "db"})
        self.vc_b = self._inventory("vsphere", "vCenter B", "10.0.0.2", {"vm-9": "web", "vm-8": "mail"})
        self.vc_twins = self._inventory("vsphere", "vCenter C", "10.0.0.3", {"vm-1": "web", "vm-7": "web"})

    def _inventory(self, kind: str, name: str, address: str, vms: dict[str, str]) -> dict:
        inventory = inventory_admin.create_inventory_record(
            {"name": name, "type": kind, "address": address, "username": "administrator", "password": "secret"}
        )
        RESOURCES_BY_HV[str(inventory["id"])] = {
            ("virtual_machine", vm_id): {
                "resource_type": "virtual_machine",
                "external_id": vm_id,
                "name": vm_name,
                "payload": {},
                "discovered_at": datetime.now(timezone.utc).isoformat(),
            }
            for vm_id, vm_name in vms.items()
        }
        return inventory

    def _create(self, name: str, vms: list[str]) -> dict:
        return job_create.create_backup_job(
            {"name": name, "vms": vms, "inventory_id": self.vc_a["id"], "repo_id": "s3", "active_full_schedule": FULL}
        )

    def _refused(self, call) -> ApiError:
        with self.assertRaises(ApiError) as caught:
            call()
        return caught.exception

    def test_a_move_without_vms_finds_the_same_named_vms_in_the_new_inventory(self) -> None:
        job = self._create("nightly", ["web"])

        job_admin.edit_job_record(job["id"], {"inventory_id": self.vc_b["id"]})

        stored = JOBS[job["id"]]
        self.assertEqual((stored["inventory_id"], stored["vm_ids"], stored["vm_names"]), (self.vc_b["id"], ["vm-9"], ["web"]))

    def test_a_move_without_vms_is_refused_when_a_vm_is_not_in_the_new_inventory(self) -> None:
        job = self._create("nightly", ["web", "db"])

        error = self._refused(lambda: job_admin.edit_job_record(job["id"], {"inventory_id": self.vc_b["id"]}))

        self.assertEqual((error.status_code, error.code), (422, "vm_not_in_inventory"))
        self.assertIn("Inventory vCenter B has no single VM named db, which job nightly backs up", error.message)
        self.assertIn("--vm", error.message)
        self.assertEqual(error.details["vms"], ["db"])
        stored = JOBS[job["id"]]
        self.assertEqual((stored["inventory_id"], stored["vm_ids"]), (self.vc_a["id"], ["vm-1", "vm-2"]))

    def test_a_name_twice_in_the_new_inventory_takes_the_vm_with_the_job_id(self) -> None:
        job = self._create("nightly", ["web"])

        job_admin.edit_job_record(job["id"], {"inventory_id": self.vc_twins["id"]})

        self.assertEqual(JOBS[job["id"]]["vm_ids"], ["vm-1"])

    def test_a_name_twice_without_the_job_id_is_refused(self) -> None:
        job = self._create("nightly", ["db"])
        RESOURCES_BY_HV[str(self.vc_twins["id"])][("virtual_machine", "vm-6")] = {
            "resource_type": "virtual_machine",
            "external_id": "vm-6",
            "name": "db",
            "payload": {},
        }
        RESOURCES_BY_HV[str(self.vc_twins["id"])][("virtual_machine", "vm-5")] = {
            "resource_type": "virtual_machine",
            "external_id": "vm-5",
            "name": "db",
            "payload": {},
        }

        error = self._refused(lambda: job_admin.edit_job_record(job["id"], {"inventory_id": self.vc_twins["id"]}))

        self.assertEqual(error.code, "vm_not_in_inventory")

    def test_an_id_that_names_another_vm_in_the_new_inventory_is_not_taken(self) -> None:
        job = self._create("nightly", ["db"])
        RESOURCES_BY_HV[str(self.vc_b["id"])][("virtual_machine", "vm-2")] = {
            "resource_type": "virtual_machine",
            "external_id": "vm-2",
            "name": "other",
            "payload": {},
        }

        error = self._refused(lambda: job_admin.edit_job_record(job["id"], {"inventory_id": self.vc_b["id"]}))

        self.assertEqual(error.details["vms"], ["db"])

    def test_a_vm_renamed_since_the_job_was_made_is_found_by_its_current_name(self) -> None:
        job = self._create("nightly", ["db"])
        RESOURCES_BY_HV[str(self.vc_a["id"])][("virtual_machine", "vm-2")]["name"] = "mail"

        job_admin.edit_job_record(job["id"], {"inventory_id": self.vc_b["id"]})

        self.assertEqual((JOBS[job["id"]]["vm_ids"], JOBS[job["id"]]["vm_names"]), (["vm-8"], ["mail"]))

    def test_the_old_name_of_a_renamed_vm_does_not_pick_another_vm(self) -> None:
        job = self._create("nightly", ["web"])
        RESOURCES_BY_HV[str(self.vc_a["id"])][("virtual_machine", "vm-1")]["name"] = "web-old"

        error = self._refused(lambda: job_admin.edit_job_record(job["id"], {"inventory_id": self.vc_b["id"]}))

        self.assertEqual(error.details["vms"], ["web-old"])
        self.assertEqual(JOBS[job["id"]]["vm_ids"], ["vm-1"])

    def test_a_vm_without_a_stored_name_is_not_matched_by_its_id(self) -> None:
        job = self._create("nightly", ["web"])
        JOBS[job["id"]]["vm_names"] = []
        RESOURCES_BY_HV[str(self.vc_b["id"])][("virtual_machine", "vm-1")] = {
            "resource_type": "virtual_machine",
            "external_id": "vm-1",
            "name": "someone-else",
            "payload": {},
        }

        error = self._refused(lambda: job_admin.edit_job_record(job["id"], {"inventory_id": self.vc_b["id"]}))

        self.assertEqual(error.details["vms"], ["vm-1"])

    def test_a_move_with_vms_uses_the_given_vms(self) -> None:
        job = self._create("nightly", ["db"])

        job_admin.edit_job_record(job["id"], {"inventory_id": self.vc_b["id"], "vms": ["mail"]})

        self.assertEqual((JOBS[job["id"]]["vm_ids"], JOBS[job["id"]]["vm_names"]), (["vm-8"], ["mail"]))

    def test_the_same_inventory_again_keeps_the_vms(self) -> None:
        job = self._create("nightly", ["web", "db"])

        job_admin.edit_job_record(job["id"], {"inventory_id": self.vc_a["id"]})

        self.assertEqual(JOBS[job["id"]]["vm_ids"], ["vm-1", "vm-2"])

    def test_an_edit_without_an_inventory_keeps_the_vms(self) -> None:
        job = self._create("nightly", ["web"])

        job_admin.edit_job_record(job["id"], {"description": "moved later"})

        self.assertEqual((JOBS[job["id"]]["inventory_id"], JOBS[job["id"]]["vm_ids"]), (self.vc_a["id"], ["vm-1"]))


if __name__ == "__main__":
    unittest.main()
