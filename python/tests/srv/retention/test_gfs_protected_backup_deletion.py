# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from python.srv.core.mongo_db_wrapper import BACKUPS, REPOSITORIES
from python.srv.services.api_errors import ApiError
from python.srv.services.engine import chain_deletion, point_records, repository_admin


def _gfs_point(point_id: str, *, repository_id: str = "repo-1", **overrides) -> dict:
    point = point_records.normalize_backup_point(
        {
            "id": point_id,
            "job_id": "job-1",
            "vm_id": "vm-1",
            "repository_id": repository_id,
            "execution_type": "ActiveFull",
            "created_at": "2026-01-01T00:00:00+00:00",
            "gfs_marks": {"weekly": True, "monthly": False, "yearly": False},
            "artifact": {},
        }
    )
    point.update(overrides)
    return point


class DeleteBackupChainGfsOverrideTests(unittest.TestCase):
    def setUp(self) -> None:
        BACKUPS.clear()
        REPOSITORIES.clear()
        REPOSITORIES["repo-1"] = {"id": "repo-1", "name": "Repo", "type": "local", "path": "/tmp/does-not-matter"}

    def tearDown(self) -> None:
        BACKUPS.clear()
        REPOSITORIES.clear()

    def test_deleting_a_gfs_protected_chain_without_force_is_still_refused(self) -> None:
        point = _gfs_point("p1")
        BACKUPS[point["id"]] = point
        chain_id = point["chain_id"]

        with self.assertRaises(ApiError) as ctx:
            chain_deletion.delete_backup_chain(chain_id)

        self.assertEqual(ctx.exception.code, "gfs_protected_backup")
        self.assertIn(point["id"], BACKUPS, "the refusal must not have touched the catalog entry")

    def test_force_deletes_a_gfs_protected_chain_and_says_so(self) -> None:
        point = _gfs_point("p1")
        BACKUPS[point["id"]] = point
        chain_id = point["chain_id"]

        with patch("python.srv.services.engine.point_storage._delete_backup_artifacts_from_point", return_value=True):
            result = chain_deletion.delete_backup_chain(chain_id, force=True)

        self.assertTrue(result["deleted"])
        self.assertTrue(result["gfs_protection_overridden"])
        self.assertNotIn(point["id"], BACKUPS)

    def test_force_on_a_chain_with_no_gfs_marks_is_a_plain_delete(self) -> None:
        point = point_records.normalize_backup_point(
            {
                "id": "p-plain",
                "job_id": "job-1",
                "vm_id": "vm-1",
                "repository_id": "repo-1",
                "execution_type": "ActiveFull",
                "created_at": "2026-01-01T00:00:00+00:00",
                "artifact": {},
            }
        )
        BACKUPS[point["id"]] = point
        chain_id = point["chain_id"]

        with patch("python.srv.services.engine.point_storage._delete_backup_artifacts_from_point", return_value=True):
            result = chain_deletion.delete_backup_chain(chain_id, force=True)

        self.assertTrue(result["deleted"])
        self.assertNotIn("gfs_protection_overridden", result)

    def test_force_still_succeeds_when_the_repository_directory_is_already_gone(self) -> None:
        point = _gfs_point("p1", artifact={"backup_root": "/no/such/directory/at/all"})
        BACKUPS[point["id"]] = point
        chain_id = point["chain_id"]

        result = chain_deletion.delete_backup_chain(chain_id, force=True)

        self.assertTrue(result["deleted"])
        self.assertNotIn(point["id"], BACKUPS)

    def test_force_does_not_bypass_the_unrelated_chain_consistency_check(self) -> None:
        point = _gfs_point("p1", execution_type="Incremental", full_backup=False, parent_point_id=None)
        BACKUPS[point["id"]] = point
        chain_id = point["chain_id"]

        with self.assertRaises(ApiError) as ctx:
            chain_deletion.delete_backup_chain(chain_id, force=True)

        self.assertEqual(ctx.exception.code, "inconsistent_backup_chain")
        self.assertEqual(ctx.exception.details["restore_point_ids"], ["p1"])
        self.assertIn("Restore point p1 of this backup is an incremental linked to no earlier restore point", ctx.exception.message)
        self.assertIn("abr repo rescan --name Repo", ctx.exception.message)

    def test_a_backup_whose_incremental_lost_its_full_is_deleted_with_its_files(self) -> None:
        REPOSITORIES["repo-1"]["path"] = self.enterContext(tempfile.TemporaryDirectory())
        for status in ("chain_broken", "missing"):
            with self.subTest(status=status):
                point = _gfs_point(
                    "inc", execution_type="Incremental", full_backup=False, parent_point_id=None, status=status, gfs_marks={},
                    gfs_protected=False, missing_ancestor_id="gone-full",
                )
                BACKUPS[point["id"]] = point

                with patch(
                    "python.srv.services.engine.point_storage._delete_backup_artifacts_from_point", return_value=True
                ) as removed:
                    result = chain_deletion.delete_backup_chain(point["chain_id"], permanently=True)

                self.assertTrue(result["deleted"])
                self.assertEqual([call.args[0]["id"] for call in removed.call_args_list], ["inc"])
                self.assertNotIn("inc", BACKUPS)

    def test_an_incremental_holding_every_disk_in_full_needs_no_parent_to_be_deleted(self) -> None:
        REPOSITORIES["repo-1"]["path"] = self.enterContext(tempfile.TemporaryDirectory())
        point = _gfs_point(
            "inc", execution_type="Incremental", full_backup=False, parent_point_id=None, gfs_marks={}, gfs_protected=False,
            artifact={"disks": [{"abr_backup_name": "scsi0", "store_mode": "full"}]},
        )
        BACKUPS[point["id"]] = point

        with patch("python.srv.services.engine.point_storage._delete_backup_artifacts_from_point", return_value=True):
            result = chain_deletion.delete_backup_chain(point["chain_id"], permanently=True)

        self.assertTrue(result["deleted"])

    def test_the_refusal_names_the_repository_by_its_id_once_its_record_is_gone(self) -> None:
        point = _gfs_point("p1", execution_type="Incremental", full_backup=False, parent_point_id=None, repository_id="repo-gone")
        BACKUPS[point["id"]] = point

        with self.assertRaises(ApiError) as ctx:
            chain_deletion.delete_backup_chain(point["chain_id"], force=True)

        self.assertIn("abr repo rescan --id repo-gone marks the chain broken", ctx.exception.message)

    def test_the_new_full_of_the_job_goes_with_the_broken_incremental(self) -> None:
        REPOSITORIES["repo-1"]["path"] = self.enterContext(tempfile.TemporaryDirectory())
        broken = _gfs_point(
            "inc", execution_type="Incremental", full_backup=False, parent_point_id=None, status="chain_broken", gfs_marks={},
            gfs_protected=False, missing_ancestor_id="gone-full", segment_id="inc",
        )
        full = _gfs_point("new-full", created_at="2026-02-01T00:00:00+00:00", gfs_marks={}, gfs_protected=False)
        BACKUPS["inc"], BACKUPS["new-full"] = broken, full
        self.assertEqual(broken["chain_id"], full["chain_id"])

        with patch("python.srv.services.engine.point_storage._delete_backup_artifacts_from_point", return_value=True):
            result = chain_deletion.delete_backup_chain(full["chain_id"], permanently=True)

        self.assertTrue(result["deleted"])
        self.assertEqual(dict(BACKUPS), {})

    def test_force_deleting_the_last_protected_chain_unblocks_repository_removal(self) -> None:
        point = _gfs_point("p1")
        BACKUPS[point["id"]] = point
        chain_id = point["chain_id"]

        with self.assertRaises(ApiError):
            repository_admin.remove_repository_record("repo-1")

        with patch("python.srv.services.engine.point_storage._delete_backup_artifacts_from_point", return_value=True):
            chain_deletion.delete_backup_chain(chain_id, force=True)

        removal = repository_admin.remove_repository_record("repo-1")
        self.assertTrue(removal["removed"])


class DeleteBackupApiForceParamTests(unittest.TestCase):
    def setUp(self) -> None:
        BACKUPS.clear()
        REPOSITORIES.clear()
        REPOSITORIES["repo-1"] = {"id": "repo-1", "name": "Repo", "type": "local", "path": "/tmp/does-not-matter"}

    def tearDown(self) -> None:
        BACKUPS.clear()
        REPOSITORIES.clear()

    def test_the_rest_handler_threads_force_through_to_the_service_layer(self) -> None:
        from python.srv.api.backups import delete_backup

        point = _gfs_point("p1")
        BACKUPS[point["id"]] = point
        chain_id = point["chain_id"]

        with patch("python.srv.services.engine.point_storage._delete_backup_artifacts_from_point", return_value=True):
            result = delete_backup(SimpleNamespace(state=SimpleNamespace()), chain_id, segment=None, force=True)

        self.assertTrue(result["gfs_protection_overridden"])


if __name__ == "__main__":
    unittest.main()
