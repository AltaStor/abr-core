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

FULL = {"type": "periodic", "every": "3650d"}
STORES = (BACKUPS, HYPERVISORS, JOBS, REPOSITORIES, RESOURCES_BY_HV, TASKS)


class SyntheticFullFloorTests(unittest.TestCase):
    def setUp(self) -> None:
        registrable = patch("python.srv.services.engine.inventory_admin.assert_inventory_registrable", return_value=None)
        registrable.start()
        self.addCleanup(registrable.stop)
        for store in STORES:
            store.clear()
        self.addCleanup(lambda: [store.clear() for store in STORES])
        REPOSITORIES["local"] = {"id": "local", "name": "Local", "type": "local", "path": tempfile.mkdtemp()}
        REPOSITORIES["copies"] = {"id": "copies", "name": "Copies", "type": "local", "path": tempfile.mkdtemp()}
        self.inventory = inventory_admin.create_inventory_record(
            {"name": "vCenter", "type": "vsphere", "address": "10.0.0.2", "username": "administrator", "password": "secret"}
        )
        RESOURCES_BY_HV[str(self.inventory["id"])] = {
            ("virtual_machine", "vm-1"): {
                "resource_type": "virtual_machine",
                "external_id": "vm-1",
                "name": "vc-01",
                "payload": {},
                "discovered_at": datetime.now(timezone.utc).isoformat(),
            }
        }

    def _create(self, name: str, synthetic: dict | None) -> dict:
        payload = {"name": name, "vms": ["vc-01"], "inventory_id": self.inventory["id"], "repo_id": "local", "active_full_schedule": FULL}
        if synthetic is not None:
            payload["synthetic_full_schedule"] = synthetic
        return job_create.create_backup_job(payload)

    def _refused(self, call) -> ApiError:
        with self.assertRaises(ApiError) as caught:
            call()
        return caught.exception

    def test_a_synthetic_full_more_often_than_daily_is_refused_and_not_made(self) -> None:
        for every in ("5m", "30m", "23h"):
            with self.subTest(every=every):
                error = self._refused(lambda every=every: self._create(f"syn-{every}", {"type": "periodic", "every": every}))

                self.assertEqual((error.status_code, error.code), (422, "invalid_schedule"))
                self.assertIn(f"every must be at least 1d, not {every}", error.message)
                self.assertNotIn("--", error.message)
        self.assertEqual(list(JOBS.values()), [])

    def test_daily_or_rarer_periodic_and_weekly_synthetic_fulls_are_taken(self) -> None:
        for name, synthetic in (
            ("syn-1d", {"type": "periodic", "every": "1d"}),
            ("syn-24h", {"type": "periodic", "every": "24h"}),
            ("syn-7d", {"type": "periodic", "every": "7d"}),
            ("syn-weekly", {"type": "weekly", "days": ["sunday"], "time": "03:00"}),
        ):
            with self.subTest(name=name):
                self.assertEqual(self._create(name, synthetic)["name"], name)

    def test_job_edit_refuses_a_shorter_interval_and_keeps_the_schedule(self) -> None:
        job = self._create("syn", {"type": "periodic", "every": "1d"})

        error = self._refused(lambda: job_admin.edit_job_record(job["id"], {"synthetic_full_schedule": {"type": "periodic", "every": "30m"}}))

        self.assertEqual(error.status_code, 422)
        self.assertEqual(JOBS[job["id"]]["synthetic_full_schedule"]["every"], "1d")

    def test_the_regular_schedule_keeps_any_interval(self) -> None:
        job = self._create("plain", None)

        edited = job_admin.edit_job_record(job["id"], {"schedule": {"type": "periodic", "every": "15m"}})

        self.assertEqual(edited["schedule"]["every"], "15m")

    def _create_with(self, name: str, **schedules: dict) -> dict:
        payload = {"name": name, "vms": ["vc-01"], "inventory_id": self.inventory["id"], "repo_id": "local", "active_full_schedule": FULL}
        payload.update(schedules)
        return job_create.create_backup_job(payload)

    def test_an_active_full_or_a_verify_more_often_than_daily_is_refused_and_not_made(self) -> None:
        for key, reason in (("active_full_schedule", "An active full makes a whole new full backup"), ("verify_schedule", "A verify reads the backup chain")):
            for every in ("5m", "1h", "12h", "23h"):
                with self.subTest(key=key, every=every):
                    error = self._refused(lambda key=key, every=every: self._create_with(f"{key}-{every}", **{key: {"type": "periodic", "every": every}}))

                    self.assertEqual((error.status_code, error.code), (422, "invalid_schedule"))
                    self.assertEqual(error.message, f"{reason}, so it runs at most once a day: every must be at least 1d, not {every}")
        self.assertEqual(list(JOBS.values()), [])

    def test_daily_or_rarer_active_fulls_and_verifies_are_taken(self) -> None:
        for key in ("active_full_schedule", "verify_schedule"):
            for name, schedule in (
                ("1d", {"type": "periodic", "every": "1d"}),
                ("1440m", {"type": "periodic", "every": "1440m"}),
                ("daily", {"type": "daily", "time": "03:00"}),
                ("weekly", {"type": "weekly", "days": ["sunday"], "time": "03:00"}),
            ):
                with self.subTest(key=key, name=name):
                    self.assertEqual(self._create_with(f"{key}-{name}", **{key: schedule})["name"], f"{key}-{name}")

    def test_job_edit_refuses_a_shorter_active_full_or_verify_and_keeps_the_job(self) -> None:
        job = self._create_with("edit", verify_schedule={"type": "periodic", "every": "7d"})
        for key in ("active_full_schedule", "verify_schedule"):
            with self.subTest(key=key):
                before = JOBS[job["id"]][key]["every"]

                error = self._refused(lambda key=key: job_admin.edit_job_record(job["id"], {key: {"type": "periodic", "every": "5m"}}))

                self.assertEqual(error.code, "invalid_schedule")
                self.assertEqual(JOBS[job["id"]][key]["every"], before)

    def test_a_job_stored_with_a_shorter_interval_still_takes_other_edits(self) -> None:
        job = self._create_with("stored")
        JOBS[job["id"]]["active_full_schedule"] = {**JOBS[job["id"]]["active_full_schedule"], "every": "5m", "interval_minutes": 5}

        edited = job_admin.edit_job_record(job["id"], {"description": "kept"})

        self.assertEqual((edited["description"], edited["active_full_schedule"]["every"]), ("kept", "5m"))

    def test_a_backup_copy_job_refuses_a_shorter_active_full_or_verify(self) -> None:
        self._create("Nightly", None)
        for key in ("active_full_schedule", "verify_schedule"):
            with self.subTest(key=key):
                schedules = {"active_full_schedule": FULL, key: {"type": "periodic", "every": "5m"}}
                error = self._refused(lambda schedules=schedules: job_create.create_backup_copy_job({"name": "Copy", "source_jobs": ["Nightly"], "repo": "Copies", **schedules}))

                self.assertEqual(error.code, "invalid_schedule")

    def test_a_backup_copy_job_has_the_same_floor(self) -> None:
        self._create("Nightly", None)

        error = self._refused(
            lambda: job_create.create_backup_copy_job(
                {
                    "name": "Copy",
                    "source_jobs": ["Nightly"],
                    "repo": "Copies",
                    "active_full_schedule": FULL,
                    "synthetic_full_schedule": {"type": "periodic", "every": "5m"},
                }
            )
        )

        self.assertEqual(error.code, "invalid_schedule")


if __name__ == "__main__":
    unittest.main()
