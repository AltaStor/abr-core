# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""A local repository in which a file of a restore point cannot be deleted."""

from __future__ import annotations

import errno
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from python.srv.core.mongo_db_wrapper import BACKUPS, JOBS, REPOSITORIES
from python.srv.core.storage_tool import StorageToolError
from python.srv.services.api_errors import ApiError
from python.srv.services.engine import (
    chain_deletion,
    chain_retention,
    point_records,
    point_storage,
    restore_start,
)
from python.tests.srv.s3_keys import S3_KEYS

SESSION = "job-1/vm-1/20260101T000000"
FILES = ["01-disk.vmdk.abrd", "01-disk.vmdk.abri", "02-disk.vmdk.abrd", "02-disk.vmdk.abri", "manifest.abrm"]


class LocalDeleteRefusedTests(unittest.TestCase):
    def setUp(self) -> None:
        for store in (BACKUPS, JOBS, REPOSITORIES):
            store.clear()
            self.addCleanup(store.clear)
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.folder = Path(root.name).resolve() / SESSION
        self.folder.mkdir(parents=True)
        for name in FILES:
            (self.folder / name).write_text("data", encoding="utf-8")
        self.held: set[str] = set()

        REPOSITORIES["repo-1"] = {"id": "repo-1", "name": "Local", "type": "local", "path": root.name}
        BACKUPS["full-1"] = {
            "id": "full-1",
            "job_id": "job-1",
            "vm_id": "vm-1",
            "vm_name": "vm",
            "repository_id": "repo-1",
            "status": "available",
            "full_backup": True,
            "execution_type": "ActiveFull",
            "created_at": "2026-01-01T00:00:00+00:00",
            "artifact": {
                "backup_root": str(self.folder),
                "session": SESSION,
                "disks": [
                    {"abr_path": str(self.folder), "abr_backup_name": name} for name in ("01-disk.vmdk", "02-disk.vmdk")
                ],
            },
        }
        self.enterContext(patch.object(point_storage, "remove_disk_tool_backup", side_effect=self._tool_remove))
        self.enterContext(patch.object(point_storage, "list_disk_tool_backups", side_effect=self._tool_list))
        self.enterContext(patch.object(shutil, "rmtree", side_effect=self._rmtree))

    def _files(self) -> list[str]:
        return sorted(path.name for path in self.folder.iterdir()) if self.folder.exists() else []

    def _tool_remove(self, repository, abr_path, name, timeout=None) -> None:
        """Like the disk tool: the index goes first, and nothing else goes when it cannot."""
        present = [
            path for path in (Path(abr_path) / f"{name}{end}" for end in (".abri", ".abrd", ".abrm")) if path.exists()
        ]
        if not present:
            raise StorageToolError(f"Backup {name} not found")
        for path in present:
            if path.name in self.held:
                raise StorageToolError(f"Failed to delete '{path}': Operation not permitted")
            path.unlink()

    def _tool_list(self, repository, abr_path, timeout=None) -> set[str]:
        return {path.stem for path in Path(abr_path).glob("*.abri")}

    def _rmtree(self, folder) -> None:
        for path in Path(folder).iterdir():
            if path.name in self.held:
                raise OSError(errno.EPERM, os.strerror(errno.EPERM), str(folder))
            path.unlink()
        Path(folder).rmdir()

    def _delete(self) -> dict:
        self.chain_id = str(point_records.normalize_backup_point(BACKUPS["full-1"])["chain_id"])
        with self.assertLogs("python.srv.services.engine", "WARNING"):
            return chain_deletion.delete_backup_chain(self.chain_id)

    def _assert_kept_for_another_try(self, result: dict, named: Path) -> None:
        self.assertFalse(result["deleted"])
        self.assertEqual(result["refused_restore_point_ids"], ["full-1"])
        self.assertEqual(BACKUPS["full-1"]["status"], "deleting")
        self.assertIn("Repository Local could not delete the data of 1 restore point(s)", result["message"])
        self.assertIn(f"Failed to delete '{named}': Operation not permitted", result["message"])
        self.assertNotIn("storage root", result["message"])

        self.held.clear()
        self.assertEqual(chain_deletion.retry_pending_deletions(), 1)
        self.assertNotIn("full-1", BACKUPS)
        self.assertFalse(self.folder.exists())

    def test_an_index_that_cannot_be_deleted_keeps_the_whole_point(self) -> None:
        self.held = {"01-disk.vmdk.abri"}

        result = self._delete()

        self.assertEqual(self._files(), FILES)
        self._assert_kept_for_another_try(result, self.folder / "01-disk.vmdk.abri")

    def test_the_index_of_a_later_disk_keeps_that_disk_and_the_manifest(self) -> None:
        self.held = {"02-disk.vmdk.abri"}

        result = self._delete()

        self.assertEqual(self._files(), ["02-disk.vmdk.abrd", "02-disk.vmdk.abri", "manifest.abrm"])
        self._assert_kept_for_another_try(result, self.folder / "02-disk.vmdk.abri")

    def test_a_data_file_that_cannot_be_deleted_keeps_the_point_in_the_catalog(self) -> None:
        self.held = {"01-disk.vmdk.abrd"}

        result = self._delete()

        self.assertIn("01-disk.vmdk.abrd", self._files())
        self._assert_kept_for_another_try(result, self.folder)

    def test_a_manifest_that_cannot_be_deleted_keeps_the_point_in_the_catalog(self) -> None:
        self.held = {"manifest.abrm"}

        result = self._delete()

        self.assertEqual(self._files(), ["manifest.abrm"])
        self._assert_kept_for_another_try(result, self.folder)

    def test_the_server_keeps_trying_while_the_file_cannot_be_deleted(self) -> None:
        self.held = {"01-disk.vmdk.abri"}
        self._delete()

        with self.assertLogs("python.srv.services.engine.chain_deletion", "WARNING") as logs:
            self.assertEqual(chain_deletion.retry_pending_deletions(), 0)

        self.assertIn("the storage still refuses to delete their data", "\n".join(logs.output))
        self.assertEqual(BACKUPS["full-1"]["status"], "deleting")
        self.assertEqual(self._files(), FILES)

    def _retain(self) -> tuple[list[dict], dict]:
        job = {"id": "job-1", "name": "job", "repository_id": "repo-1", "retention_days": 1}
        report = chain_retention.new_retention_report(job, "vm-1", "repo-1")
        with self.assertLogs("python.srv.services.engine", "ERROR"):
            failures = chain_retention.apply_retention_to_chain(job, vm_id="vm-1", repository_id="repo-1", report=report)
        return failures, report

    def test_retention_leaves_a_point_whole_when_its_index_cannot_be_deleted(self) -> None:
        self.held = {"01-disk.vmdk.abri"}

        failures, report = self._retain()

        self.assertEqual([failure["point_id"] for failure in failures], ["full-1"])
        self.assertEqual(BACKUPS["full-1"]["status"], "deleting")
        self.assertEqual(self._files(), FILES)
        self.assertEqual(report["pending_deletion"], ["full-1"])

    def test_retention_keeps_a_point_that_lost_part_of_its_data_marked_for_deletion(self) -> None:
        for held, left in (
            ("02-disk.vmdk.abri", ["02-disk.vmdk.abrd", "02-disk.vmdk.abri", "manifest.abrm"]),
            ("01-disk.vmdk.abrd", ["01-disk.vmdk.abrd"]),
            ("manifest.abrm", ["manifest.abrm"]),
        ):
            with self.subTest(held=held):
                self.setUp()
                self.held = {held}

                failures, report = self._retain()

                self.assertEqual(self._files(), left)
                self.assertEqual(BACKUPS["full-1"]["status"], "deleting")
                self.assertTrue(BACKUPS["full-1"]["deletion_requested_at"])
                self.assertIn("Operation not permitted", failures[0]["refusal"])
                self.assertEqual((report["failed"], report["pending_deletion"]), (["full-1"], ["full-1"]))
                with self.assertRaises(ApiError) as refused:
                    restore_start.ensure_restore_point_available(BACKUPS["full-1"])
                self.assertEqual(refused.exception.status_code, 409)

                self.held.clear()
                self.assertEqual(chain_deletion.retry_pending_deletions(), 1)
                self.assertNotIn("full-1", BACKUPS)
                self.assertFalse(self.folder.exists())

    def test_the_points_retention_keeps_for_a_refused_one_stay_available(self) -> None:
        incremental_folder = self.folder.parent / "20260102T000000"
        incremental_folder.mkdir()
        for name in FILES:
            (incremental_folder / name).write_text("data", encoding="utf-8")
        BACKUPS["incr-1"] = {
            **BACKUPS["full-1"],
            "id": "incr-1",
            "full_backup": False,
            "execution_type": "Incremental",
            "parent_point_id": "full-1",
            "created_at": "2026-01-02T00:00:00+00:00",
            "artifact": {
                "backup_root": str(incremental_folder),
                "session": "job-1/vm-1/20260102T000000",
                "disks": [
                    {"abr_path": str(incremental_folder), "abr_backup_name": name}
                    for name in ("01-disk.vmdk", "02-disk.vmdk")
                ],
            },
        }
        self.held = {"02-disk.vmdk.abri"}

        _failures, report = self._retain()

        self.assertEqual(BACKUPS["incr-1"]["status"], "deleting")
        self.assertEqual(BACKUPS["full-1"]["status"], "available")
        self.assertEqual(self._files(), FILES)
        self.assertEqual(report["kept_for_chain"], ["full-1"])
        restore_start.ensure_restore_point_available(BACKUPS["full-1"])

    def test_a_point_retention_could_not_remove_for_another_reason_goes_back_to_its_status(self) -> None:
        with patch.object(point_storage, "_delete_backup_artifacts_from_point", return_value=False):
            failures, report = self._retain()

        self.assertEqual(BACKUPS["full-1"]["status"], "available")
        self.assertNotIn("refusal", failures[0])
        self.assertEqual((report["failed"], report["pending_deletion"]), (["full-1"], []))

    def test_an_s3_repository_that_refuses_a_later_disk_keeps_the_point_marked_for_deletion(self) -> None:
        REPOSITORIES["repo-1"] = {
            "id": "repo-1",
            "name": "S3",
            "type": "s3",
            "path": "s3://bucket/prefix",
            "metadata": {"s3": {"bucket": "bucket", "region": "us-east-1", **S3_KEYS}},
        }
        self.held = {"02-disk.vmdk.abri"}

        failures, _report = self._retain()

        self.assertNotIn("01-disk.vmdk.abri", self._files())
        self.assertEqual(BACKUPS["full-1"]["status"], "deleting")
        self.assertTrue(failures[0]["refusal"])

    def test_a_folder_that_another_removal_took_first_counts_as_deleted(self) -> None:
        def taken(folder) -> None:
            self._rmtree(folder)
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(folder))

        with patch.object(shutil, "rmtree", side_effect=taken):
            removal = point_storage._delete_backup_artifacts_from_point(BACKUPS["full-1"])

        self.assertIs(removal, True)


if __name__ == "__main__":
    unittest.main()
