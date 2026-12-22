# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import copy
import unittest
from unittest.mock import patch

from python.srv.core.mongo_db_wrapper import BACKUPS, HYPERVISORS, JOBS, REPOSITORIES
from python.srv.services.engine import backup_tree, job_records, point_records, repository_records, restore_listing


def _point(point_id: str, repository_id: str = "repo-1", vm_id: str = "vm-1", **fields) -> dict:
    return {
        "id": point_id,
        "job_id": "job-1",
        "job_name": "Nightly",
        "vm_id": vm_id,
        "vm_name": vm_id,
        "inventory_id": "hv-1",
        "repository_id": repository_id,
        "chain_id": f"backup::job-1::{vm_id}::{repository_id}",
        "execution_type": "ActiveFull",
        "status": "available",
        "size_bytes": 100,
        "created_at": f"2026-12-22T0{len(BACKUPS)}:00:00+00:00",
        "artifact": {"session": "s-1", "disks": [{"label": "disk-0", "abr_path": "/repo/s-1"}]},
        "placements": [{"repository_id": repository_id, "repository_name": "Old name"}],
        "gfs_marks": {"weekly": True, "monthly": False, "yearly": False},
        **fields,
    }


class PointListTests(unittest.TestCase):
    def setUp(self) -> None:
        for store in (BACKUPS, HYPERVISORS, JOBS, REPOSITORIES):
            store.clear()
            self.addCleanup(store.clear)
        JOBS["job-1"] = {"id": "job-1", "name": "Nightly", "repo_id": "repo-1", "inventory_id": "hv-1"}
        HYPERVISORS["hv-1"] = {"id": "hv-1", "name": "vCenter"}
        for number in (1, 2, 3):
            REPOSITORIES[f"repo-{number}"] = {"id": f"repo-{number}", "name": f"Repo {number}", "type": "local", "path": "/nonexistent"}

    def add(self, *points: dict) -> None:
        for point in points:
            BACKUPS[point["id"]] = point

    def test_each_repository_counts_its_own_points_and_chains(self) -> None:
        self.add(_point("p-1"), _point("p-2"), _point("p-3", vm_id="vm-2", size_bytes=None, manifest_pending=True))
        self.add(_point("p-4", repository_id="repo-2", size_bytes=7))

        listed = {item["id"]: item["catalog"] for item in repository_records.list_repository_records()}

        self.assertEqual(listed["repo-1"], {"backup_chains": 2, "restore_points": 3, "used_bytes": 200, "pending_manifests": 1})
        self.assertEqual(listed["repo-2"], {"backup_chains": 1, "restore_points": 1, "used_bytes": 7, "pending_manifests": 0})
        self.assertEqual(listed["repo-3"], {"backup_chains": 0, "restore_points": 0, "used_bytes": 0, "pending_manifests": 0})
        for repository_id, catalog in listed.items():
            self.assertEqual(repository_records.resolve_repository(record_id=repository_id)["catalog"], catalog)

    def test_a_point_of_an_older_version_counts_too(self) -> None:
        self.add(
            {
                "id": "p-old",
                "size_bytes": 5,
                "origin": {"job_id": "job-1"},
                "source": {"vm_external_id": "vm-9"},
                "placements": [{"repository_id": "repo-2"}],
            }
        )
        use = point_records.catalog_use_by_repository()

        self.assertEqual(use, {"repo-2": {"backup_chains": 1, "restore_points": 1, "used_bytes": 5, "pending_manifests": 0}})
        [point] = point_records.normalized_backup_points()
        self.assertEqual((point["repository_id"], point["chain_id"]), ("repo-2", "backup::job-1::vm-9::repo-2"))

    def test_the_repository_list_reads_the_points_and_the_jobs_once(self) -> None:
        self.add(_point("p-1"), _point("p-2", repository_id="repo-2"))
        with (
            patch.object(point_records, "catalog_use_by_repository", wraps=point_records.catalog_use_by_repository) as points_read,
            patch.object(job_records, "normalized_job_records", wraps=job_records.normalized_job_records) as jobs_read,
        ):
            listed = repository_records.list_repository_records()

        self.assertEqual((points_read.call_count, jobs_read.call_count), (1, 1))
        self.assertEqual([item["jobs_count"] for item in listed], [1, 0, 0])

    def test_a_renamed_job_inventory_or_repository_shows_its_new_name_at_once(self) -> None:
        self.add(_point("p-1"))
        restore_listing.list_restore_points()
        JOBS["job-1"] = {**JOBS["job-1"], "name": "Hourly"}
        HYPERVISORS["hv-1"] = {**HYPERVISORS["hv-1"], "name": "Lab"}
        REPOSITORIES["repo-1"] = {**REPOSITORIES["repo-1"], "name": "Archive"}

        [listed] = restore_listing.list_restore_points()
        [point] = point_records.normalized_backup_points()

        self.assertEqual((listed["job_name"], listed["inventory_name"], listed["repository_name"]), ("Hourly", "Lab", "Archive"))
        self.assertEqual(point["placements"][0]["repository_name"], "Archive")

    def test_the_lists_and_what_a_caller_does_with_a_point_leave_the_catalog_as_it_is(self) -> None:
        self.add(_point("p-1"), _point("p-2"))
        stored = copy.deepcopy(BACKUPS)

        backup_tree.list_backup_tree()
        repository_records.list_repository_records()
        for point in point_records.normalized_backup_points():
            point["status"] = "deleting"
            point["artifact"]["session"] = "s-2"
            point["artifact"]["disks"] = []
            point["placements"][0]["repository_name"] = "Changed"
            point["placements"].append({})
            point["gfs_marks"]["weekly"] = False

        self.assertEqual(BACKUPS, stored)


if __name__ == "__main__":
    unittest.main()
