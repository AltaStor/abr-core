# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import tempfile
import threading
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
from python.srv.services.engine import (
    inventory_admin,
    point_records,
    repository_admin,
    restore_start,
)


class RestoreOntoTheSameNewVmTests(unittest.TestCase):
    def setUp(self) -> None:
        reachable = patch("python.srv.services.engine.inventory_admin.assert_inventory_registrable", return_value=None)
        reachable.start()
        self.addCleanup(reachable.stop)
        for catalog in (BACKUPS, HYPERVISORS, JOBS, REPOSITORIES, RESOURCES_BY_HV, TASKS):
            catalog.clear()
        self.addCleanup(lambda: [catalog.clear() for catalog in (BACKUPS, HYPERVISORS, JOBS, REPOSITORIES, RESOURCES_BY_HV, TASKS)])
        self.inventory = self._inventory("esxi", "192.0.2.37", "esx-01.local", "tstds")
        self.repository = repository_admin.create_repository_record({"name": "RepoA", "type": "local", "path": tempfile.mkdtemp()})
        BACKUPS["rp-1"] = point_records.normalize_backup_point(
            {
                "id": "rp-1",
                "chain_id": "backup-1",
                "vm_id": "vm-1",
                "vm_name": "tstvm",
                "inventory_id": self.inventory["id"],
                "inventory_name": "esxi",
                "repository_id": self.repository["id"],
                "repository_name": self.repository["name"],
                "execution_type": "ActiveFull",
                "created_at": "2026-05-26T20:00:00+00:00",
                "artifact": {"manifest_path": "/tmp/backups/tstvm/x.json", "backup_root": "/tmp/backups/tstvm"},
                "status": "available",
            }
        )

    def _inventory(self, name: str, address: str, host: str, datastore: str) -> dict[str, object]:
        inventory = inventory_admin.create_inventory_record(
            {"name": name, "type": "vsphere", "address": address, "username": "root", "password": "secret"}
        )
        RESOURCES_BY_HV[inventory["id"]][("host", host)] = {
            "resource_type": "host",
            "external_id": host,
            "name": host,
            "payload": {"datastores": [datastore]},
            "discovered_at": datetime.now(timezone.utc).isoformat(),
        }
        return inventory

    def _add_source_vm(self) -> None:
        RESOURCES_BY_HV[self.inventory["id"]][("virtual_machine", "vm-1")] = {
            "resource_type": "virtual_machine",
            "external_id": "vm-1",
            "name": "tstvm",
            "payload": {"host_external_id": "esx-01.local"},
            "discovered_at": datetime.now(timezone.utc).isoformat(),
        }
        BACKUPS["rp-1"]["artifact"]["disks"] = [{"datastore_path": "[tstds] tstvm/tstvm.vmdk"}]

    def _start(self, name: str = "restoredtstvm", **target: str) -> dict[str, object]:
        payload = {
            "point_id": "rp-1",
            "name": name,
            "target_inventory_id": self.inventory["id"],
            "target_host": "esx-01.local",
            "target_datastore": "tstds",
            **target,
        }
        return restore_start.restore_start(payload)

    def test_a_second_restore_onto_the_same_new_name_is_refused_while_the_first_is_queued(self) -> None:
        first = self._start()

        with self.assertRaises(ApiError) as caught:
            self._start()

        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(caught.exception.code, "restore_target_busy")
        self.assertEqual(
            caught.exception.message,
            f"A restore onto restoredtstvm is already running (session {first['restore_session_id']}): wait for it to end, "
            "or restore under another name",
        )
        self.assertEqual([task["id"] for task in TASKS.values()], [first["restore_session_id"]])

    def test_the_name_is_compared_without_case(self) -> None:
        self._start(name="RestoredTstVm")

        with self.assertRaises(ApiError):
            self._start(name="restoredtstvm")

    def test_a_running_restore_still_holds_its_name(self) -> None:
        first = self._start()
        TASKS[first["restore_session_id"]]["status"] = "running"

        with self.assertRaises(ApiError):
            self._start()

    def test_the_name_is_free_again_once_the_first_restore_has_ended(self) -> None:
        for status in ("completed", "failed", "stopped"):
            with self.subTest(status=status):
                TASKS.clear()
                first = self._start()
                TASKS[first["restore_session_id"]]["status"] = status

                self.assertTrue(self._start()["restore_session_id"])

    def test_another_name_or_another_inventory_is_not_held_up(self) -> None:
        self._start()
        other = self._inventory("other", "203.0.113.38", "esx-02.local", "otherds")

        self.assertTrue(self._start(name="restoredtstvm-2")["restore_session_id"])
        self.assertTrue(
            self._start(target_inventory_id=other["id"], target_host="esx-02.local", target_datastore="otherds")["restore_session_id"]
        )

    def test_two_starts_at_the_same_moment_queue_one_restore(self) -> None:
        barrier = threading.Barrier(2)
        original = restore_start.plan_restore_session
        outcomes: list[object] = []

        def plan_together(payload: dict[str, object]):
            planned = original(payload)
            barrier.wait(timeout=10)
            return planned

        def start() -> None:
            try:
                outcomes.append(self._start())
            except ApiError as exc:
                outcomes.append(exc)

        with patch("python.srv.services.engine.restore_start.plan_restore_session", side_effect=plan_together):
            workers = [threading.Thread(target=start) for _ in range(2)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(timeout=20)

        refused = [outcome for outcome in outcomes if isinstance(outcome, ApiError)]
        self.assertEqual(len(outcomes), 2)
        self.assertEqual([error.code for error in refused], ["restore_target_busy"])
        self.assertEqual(len(TASKS), 1)

    def _start_in_place(self) -> dict[str, object]:
        return restore_start.restore_start({"point_id": "rp-1", "restore_mode": "in_place", "force": True})

    def test_a_second_in_place_restore_of_a_vm_is_refused_until_the_first_has_ended(self) -> None:
        self._add_source_vm()
        first = self._start_in_place()["restore_session_id"]

        for status in ("queued", "running", "stopping"):
            TASKS[first]["status"] = status
            with self.subTest(status=status), self.assertRaises(ApiError) as caught:
                self._start_in_place()
            self.assertEqual((caught.exception.status_code, caught.exception.code), (409, "restore_target_busy"))
            self.assertEqual(
                caught.exception.message, f"An in-place restore of tstvm is already running (session {first}): wait for it to end"
            )
        self.assertEqual(list(TASKS), [first])

        TASKS[first]["status"] = "failed"
        self.assertTrue(self._start_in_place()["restore_session_id"])

    def test_a_restore_beside_the_vm_is_not_held_up_by_one_in_place(self) -> None:
        self._add_source_vm()
        self._start_in_place()

        self.assertTrue(self._start()["restore_session_id"])


if __name__ == "__main__":
    unittest.main()
