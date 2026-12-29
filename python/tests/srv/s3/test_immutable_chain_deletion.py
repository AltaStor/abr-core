# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from python.srv.core import s3_diagnosis
from python.srv.core.mongo_db_wrapper import BACKUPS, JOBS, REPOSITORIES
from python.srv.core.s3_diagnosis import S3Reply
from python.srv.core.storage_tool import StorageToolError
from python.srv.services import api_errors
from python.srv.services.engine import (
    backup_tree,
    chain_deletion,
    chain_retention,
    point_records,
    point_storage,
    restore_start,
    server_time,
)
from python.srv.services.engine import point_records as engine_point_records
from python.srv.services.engine import point_storage as engine_point_storage
from python.tests.srv.s3_keys import S3_KEYS

IMMUTABLE = {"mode": "governance", "retention_days": 30}
REFUSED_KEY = (
    "S3 bucket 'bucket' is not accessible at endpoint http://s3.example:7834: No response body.. Create the bucket or "
    "enable bucket auto-creation."
)


class ImmutableChainDeletionTests(unittest.TestCase):
    def setUp(self) -> None:
        for store in (BACKUPS, JOBS, REPOSITORIES):
            store.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        for store in (BACKUPS, JOBS, REPOSITORIES):
            store.clear()
        self.tmp.cleanup()

    def _repository(self, *, repo_type: str = "s3", immutability: dict | None = None) -> None:
        record = {"id": "repo-1", "name": "Repo", "type": repo_type}
        if repo_type == "s3":
            record["s3"] = {"bucket": "bucket", **S3_KEYS, "region": "us-east-1", "immutability": immutability}
        else:
            record["path"] = str(self.root)
        REPOSITORIES["repo-1"] = record

    def _point(self, point_id: str, created_at: str, *, full: bool, parent: str | None = None) -> Path:
        folder = self.root / point_id
        folder.mkdir()
        manifest = folder / "manifest.json"
        manifest.write_text("{}", encoding="utf-8")
        BACKUPS[point_id] = {
            "id": point_id,
            "job_id": "job-1",
            "vm_id": "vm-1",
            "vm_name": "vm",
            "repository_id": "repo-1",
            "status": "success",
            "full_backup": full,
            "execution_type": "ActiveFull" if full else "Incremental",
            "parent_point_id": parent,
            "created_at": created_at,
            "artifact": {
                "backup_root": str(folder),
                "manifest_path": str(manifest),
                "disks": [{"abr_path": f"prefix/vm/{point_id}", "abr_backup_name": "01-vm.vhdx"}],
            },
        }
        return folder

    def _chain_id(self) -> str:
        return str(engine_point_records.normalize_backup_point(BACKUPS["full-1"])["chain_id"])

    def _refuse(self, refused_paths: set[str]):
        removed: list[tuple[str, str]] = []

        def remove(repository, abr_path, name, timeout=120):
            if abr_path in refused_paths and name != "manifest":
                raise StorageToolError("deleteObject: InvalidRequest: Object is WORM protected and cannot be overwritten")
            removed.append((abr_path, name))

        return remove, removed

    def test_a_full_its_held_incremental_needs_is_kept_and_never_tried(self) -> None:
        self._repository(immutability=IMMUTABLE)
        full_folder = self._point("full-1", "2026-01-01T00:00:00Z", full=True)
        inc_folder = self._point("inc-1", "2026-01-02T00:00:00Z", full=False, parent="full-1")
        remove, removed = self._refuse({"prefix/vm/inc-1"})

        with patch.object(point_storage, "remove_disk_tool_backup", side_effect=remove), patch.object(
            point_storage, "_stored_backup_is_absent", return_value=False
        ):
            result = chain_deletion.delete_backup_chain(self._chain_id())

        self.assertEqual(removed, [])
        self.assertIn("full-1", BACKUPS)
        self.assertIn("inc-1", BACKUPS)
        self.assertFalse(result["deleted"])
        self.assertEqual(result["retained_restore_point_ids"], ["inc-1"])
        self.assertEqual(result["kept_for_chain_restore_point_ids"], ["full-1"])
        self.assertIn("1 older restore point(s) they need to restore are marked with them", result["message"])
        self.assertTrue((full_folder / "manifest.json").exists())
        self.assertTrue((inc_folder / "manifest.json").exists())

    def test_a_point_kept_under_object_lock_keeps_its_local_manifest(self) -> None:
        self._repository(immutability=IMMUTABLE)
        folder = self._point("full-1", "2026-01-01T00:00:00Z", full=True)
        remove, removed = self._refuse({"prefix/vm/full-1"})

        with patch.object(point_storage, "remove_disk_tool_backup", side_effect=remove), patch.object(
            point_storage, "_stored_backup_is_absent", return_value=False
        ):
            result = chain_deletion.delete_backup_chain(self._chain_id())

        self.assertEqual(removed, [])
        self.assertIn("full-1", BACKUPS)
        self.assertEqual(result["retained_restore_point_ids"], ["full-1"])
        self.assertTrue((folder / "manifest.json").exists())

    def test_a_chain_the_storage_lets_go_is_removed_newest_first(self) -> None:
        self._repository(immutability=IMMUTABLE)
        full_folder = self._point("full-1", "2026-01-01T00:00:00Z", full=True)
        inc_folder = self._point("inc-1", "2026-01-02T00:00:00Z", full=False, parent="full-1")
        remove, removed = self._refuse(set())

        with patch.object(point_storage, "remove_disk_tool_backup", side_effect=remove):
            result = chain_deletion.delete_backup_chain(self._chain_id())

        self.assertTrue(result["deleted"])
        self.assertEqual(
            [path for path, name in removed if name != "manifest"],
            ["prefix/vm/inc-1", "prefix/vm/full-1"],
        )
        self.assertNotIn("full-1", BACKUPS)
        self.assertNotIn("inc-1", BACKUPS)
        self.assertFalse(full_folder.exists())
        self.assertFalse(inc_folder.exists())

    def test_without_immutability_a_refused_point_stays_in_the_catalog_marked_for_deletion(self) -> None:
        self._repository(immutability=None)
        folder = self._point("full-1", "2026-01-01T00:00:00Z", full=True)
        remove, _ = self._refuse({"prefix/vm/full-1"})

        with patch.object(point_storage, "remove_disk_tool_backup", side_effect=remove), patch.object(
            point_storage, "_stored_backup_is_absent", return_value=False
        ), patch.object(s3_diagnosis, "ask_bucket", return_value=None):
            result = chain_deletion.delete_backup_chain(self._chain_id())

        self.assertFalse(result["deleted"])
        self.assertFalse(result["artifacts_removed"])
        self.assertEqual(BACKUPS["full-1"]["status"], "deleting")
        self.assertEqual(result["refused_restore_point_ids"], ["full-1"])
        self.assertEqual(result["pending_deletion_restore_point_ids"], ["full-1"])
        self.assertNotIn("immutable_restore_points", result)
        self.assertIn("Repository Repo could not delete the data of 1 restore point(s)", result["message"])
        self.assertIn("WORM protected", result["message"])
        self.assertNotIn("outside this repository", result["message"])
        self.assertTrue((folder / "manifest.json").exists())

    def _refused_key_delete(self) -> dict:
        self._repository(immutability=None)
        REPOSITORIES["repo-1"]["s3"].update(access_key="PLACEHOLDERKEY", secret_key="placeholder-secret")
        self._point("full-1", "2026-01-01T00:00:00Z", full=True)
        self._point("inc-1", "2026-01-02T00:00:00Z", full=False, parent="full-1")
        tried: list[str] = []

        def remove(repository, abr_path, name, timeout=120):
            tried.append(abr_path)
            raise StorageToolError(REFUSED_KEY)

        with patch.object(point_storage, "remove_disk_tool_backup", side_effect=remove), patch.object(
            point_storage, "_stored_backup_is_absent", return_value=False
        ), patch.object(s3_diagnosis, "ask_bucket", return_value=S3Reply(403, "InvalidAccessKeyId", "", "")):
            result = chain_deletion.delete_backup_chain(self._chain_id())
        self.assertEqual(tried, ["prefix/vm/inc-1"])
        return result

    def test_a_refused_access_key_is_named_and_the_chain_kept_for_another_try(self) -> None:
        result = self._refused_key_delete()

        self.assertFalse(result["deleted"])
        self.assertEqual(result["refused_restore_point_ids"], ["inc-1"])
        self.assertEqual(result["kept_for_chain_restore_point_ids"], ["full-1"])
        self.assertEqual(result["pending_deletion_restore_point_ids"], ["inc-1", "full-1"])
        self.assertEqual({BACKUPS[point]["status"] for point in ("full-1", "inc-1")}, {"deleting"})
        message = result["message"]
        self.assertIn("does not know the access key 'PLACEHOLDERKEY'", message)
        self.assertIn("Their data stays in the repository, and the 2 restore point(s) stay in the catalog", message)
        self.assertIn(f"abr backup delete --id {self._chain_id()} run again deletes them", message)
        for wrong in ("outside this repository", "Create the bucket", "Object Lock"):
            self.assertNotIn(wrong, message)

    def test_a_refused_delete_is_tried_again_and_the_chain_goes_once_the_storage_accepts(self) -> None:
        self._refused_key_delete()
        chain_id = self._chain_id()

        def refuse(repository, abr_path, name, timeout=120):
            raise StorageToolError(REFUSED_KEY)

        with patch.object(point_storage, "remove_disk_tool_backup", side_effect=refuse), patch.object(
            point_storage, "_stored_backup_is_absent", return_value=False
        ), self.assertLogs("python.srv.services.engine.chain_deletion", "WARNING") as logs:
            self.assertEqual(chain_deletion.retry_pending_deletions(server_time._parse_dt("2026-02-01T00:00:00Z")), 0)
        self.assertIn("full-1", BACKUPS)
        self.assertIn("inc-1", BACKUPS)
        self.assertIn("the storage still refuses to delete their data", "\n".join(logs.output))

        remove, removed = self._refuse(set())
        with patch.object(point_storage, "remove_disk_tool_backup", side_effect=remove):
            self.assertEqual(chain_deletion.retry_pending_deletions(server_time._parse_dt("2026-02-01T00:00:00Z")), 2)
        self.assertEqual([path for path, name in removed if name != "manifest"], ["prefix/vm/inc-1", "prefix/vm/full-1"])
        self.assertNotIn(chain_id, point_records.grouped_backup_points())

    def test_a_refused_chain_deleted_again_once_the_key_is_back_is_removed(self) -> None:
        self._refused_key_delete()

        remove, _ = self._refuse(set())
        with patch.object(point_storage, "remove_disk_tool_backup", side_effect=remove):
            result = chain_deletion.delete_backup_chain(self._chain_id())

        self.assertTrue(result["deleted"])
        self.assertTrue(result["artifacts_removed"])
        self.assertNotIn("full-1", BACKUPS)
        self.assertNotIn("inc-1", BACKUPS)

    def test_a_file_outside_the_repository_still_leaves_the_catalog_with_the_outside_root_message(self) -> None:
        self._repository(repo_type="local")
        self._point("full-1", "2026-01-01T00:00:00Z", full=True)
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        BACKUPS["full-1"]["artifact"]["disks"] = [{"destination_path": str(Path(outside.name) / "disk.vmdk")}]
        BACKUPS["full-1"]["artifact"]["disks"][0]["abr_path"] = str(Path(outside.name))
        BACKUPS["full-1"]["artifact"]["disks"][0]["abr_backup_name"] = "disk"

        with patch.object(point_storage, "remove_disk_tool_backup") as remove:
            result = chain_deletion.delete_backup_chain(self._chain_id())

        remove.assert_not_called()
        self.assertTrue(result["deleted"])
        self.assertFalse(result["artifacts_removed"])
        self.assertNotIn("full-1", BACKUPS)
        self.assertNotIn("refused_restore_point_ids", result)
        self.assertIn("outside this repository's storage root", result["message"])

    def test_a_local_repository_keeps_the_folder_of_a_point_the_tool_refuses_to_remove(self) -> None:
        self._repository(repo_type="local")
        folder = self._point("full-1", "2026-01-01T00:00:00Z", full=True)
        BACKUPS["full-1"]["artifact"]["disks"][0]["abr_path"] = str(folder)
        remove, _ = self._refuse({str(folder)})

        with patch.object(point_storage, "remove_disk_tool_backup", side_effect=remove), patch.object(
            point_storage, "_stored_backup_is_absent", return_value=False
        ):
            removal = engine_point_storage._delete_backup_artifacts_from_point(engine_point_records.normalize_backup_point(BACKUPS["full-1"]))

        self.assertIsInstance(removal, engine_point_storage.StorageRefusal)
        self.assertTrue((folder / "manifest.json").exists())


class PendingDeletionTests(ImmutableChainDeletionTests):
    def _held_chain(self) -> None:
        self._repository(immutability=IMMUTABLE)
        self._point("full-1", "2026-01-01T00:00:00Z", full=True)
        self._point("inc-1", "2026-01-02T00:00:00Z", full=False, parent="full-1")
        for point_id in ("full-1", "inc-1"):
            BACKUPS[point_id]["status"] = "available"
            BACKUPS[point_id]["immutability_expires_at"] = "2026-01-10T00:00:00+00:00"

    def _delete(self, refused: set[str]) -> dict:
        remove, _ = self._refuse(refused)
        with patch.object(point_storage, "remove_disk_tool_backup", side_effect=remove), patch.object(
            point_storage, "_stored_backup_is_absent", return_value=False
        ):
            return chain_deletion.delete_backup_chain(self._chain_id())

    def _retry(self, now: str, refused: set[str]) -> tuple[int, list[tuple[str, str]]]:
        remove, removed = self._refuse(refused)
        with patch.object(point_storage, "remove_disk_tool_backup", side_effect=remove), patch.object(
            point_storage, "_stored_backup_is_absent", return_value=False
        ):
            count = chain_deletion.retry_pending_deletions(server_time._parse_dt(now))
        return count, [path for path, name in removed if name != "manifest"]

    def test_points_the_lock_holds_are_marked_for_deletion_with_the_lock_date(self) -> None:
        self._held_chain()

        result = self._delete({"prefix/vm/inc-1"})

        self.assertEqual(BACKUPS["inc-1"]["status"], "deleting")
        self.assertEqual(BACKUPS["full-1"]["status"], "deleting")
        self.assertTrue(BACKUPS["inc-1"]["deletion_requested_at"])
        self.assertEqual(result["pending_deletion_restore_point_ids"], ["inc-1", "full-1"])
        self.assertEqual(result["delete_after"], "2026-01-10T00:00:00+00:00")
        self.assertIn("held under S3 Object Lock until 2026-01-10T00:00:00+00:00", result["message"])
        self.assertIn("removed automatically once the lock expires", result["message"])
        self.assertFalse(result["deleted"])

    def test_deleting_again_keeps_the_first_request_date(self) -> None:
        self._held_chain()
        self._delete({"prefix/vm/inc-1"})
        BACKUPS["inc-1"]["deletion_requested_at"] = "2026-01-03T00:00:00+00:00"

        self._delete({"prefix/vm/inc-1"})

        self.assertEqual(BACKUPS["inc-1"]["deletion_requested_at"], "2026-01-03T00:00:00+00:00")

    def test_jobs_no_longer_see_points_waiting_for_deletion(self) -> None:
        self._held_chain()
        self.assertEqual(len(engine_point_records._points_for_job_vm_repo("job-1", "vm-1", "repo-1")), 2)

        self._delete({"prefix/vm/inc-1"})

        self.assertEqual(engine_point_records._points_for_job_vm_repo("job-1", "vm-1", "repo-1"), [])
        self.assertIsNone(engine_point_records._latest_successful_point("job-1", "vm-1", "repo-1"))
        self.assertFalse(engine_point_records._restore_point_is_available(engine_point_records.normalize_backup_point(BACKUPS["inc-1"])))

    def test_a_restore_of_a_point_waiting_for_deletion_says_why_it_is_refused(self) -> None:
        self._held_chain()
        self._delete({"prefix/vm/inc-1"})
        point = engine_point_records.normalize_backup_point(BACKUPS["inc-1"])

        with patch.object(point_records, "_resolve_restore_source_point", return_value=point), self.assertRaises(
            api_errors.ApiError
        ) as caught:
            restore_start.restore_start({"restore_point_id": "inc-1"})

        self.assertIn("waiting for deletion", caught.exception.message)
        self.assertIn("2026-01-10T00:00:00+00:00", caught.exception.message)

    def test_nothing_is_tried_before_the_lock_date(self) -> None:
        self._held_chain()
        self._delete({"prefix/vm/inc-1"})

        count, removed = self._retry("2026-01-05T00:00:00+00:00", set())

        self.assertEqual((count, removed), (0, []))
        self.assertEqual(BACKUPS["inc-1"]["status"], "deleting")

    def test_once_the_lock_expires_the_points_go_newest_first_without_their_job(self) -> None:
        self._held_chain()
        self._delete({"prefix/vm/inc-1"})
        self.assertNotIn("job-1", JOBS)

        count, removed = self._retry("2026-01-11T00:00:00+00:00", set())

        self.assertEqual(count, 2)
        self.assertEqual(removed, ["prefix/vm/inc-1", "prefix/vm/full-1"])
        self.assertNotIn("inc-1", BACKUPS)
        self.assertNotIn("full-1", BACKUPS)

    def test_a_lock_the_storage_still_enforces_keeps_the_points_for_the_next_pass(self) -> None:
        self._held_chain()
        self._delete({"prefix/vm/inc-1"})

        with self.assertLogs("python.srv.services.engine", level="WARNING") as logs:
            count, removed = self._retry("2026-01-11T00:00:00+00:00", {"prefix/vm/inc-1"})

        self.assertEqual((count, removed), (0, []))
        self.assertEqual(BACKUPS["inc-1"]["status"], "deleting")
        self.assertEqual(BACKUPS["full-1"]["status"], "deleting")
        self.assertTrue(any("still refuses" in line for line in logs.output))

    def test_newer_points_of_the_same_chain_are_left_alone(self) -> None:
        self._held_chain()
        self._delete({"prefix/vm/inc-1"})
        self._point("full-2", "2026-01-04T00:00:00Z", full=True)
        BACKUPS["full-2"]["status"] = "available"

        count, removed = self._retry("2026-01-11T00:00:00+00:00", set())

        self.assertEqual(count, 2)
        self.assertNotIn("prefix/vm/full-2", removed)
        self.assertEqual(BACKUPS["full-2"]["status"], "available")

    def test_a_rescan_does_not_overwrite_the_deletion_mark(self) -> None:
        self._held_chain()
        self._delete({"prefix/vm/inc-1"})

        with patch.object(point_storage, "_stored_backup_names", return_value=set()):
            summary = chain_retention.reconcile_repository_points(REPOSITORIES["repo-1"])

        self.assertEqual(summary["marked_missing"], 0)
        self.assertEqual(BACKUPS["inc-1"]["status"], "deleting")
        self.assertEqual(BACKUPS["full-1"]["status"], "deleting")

    def test_the_chain_shows_what_waits_for_deletion_and_until_when(self) -> None:
        self._held_chain()
        self.assertIsNone(backup_tree.backup_chain_to_dto(engine_point_records.grouped_backup_points()[self._chain_id()])["pending_deletion"])

        self._delete({"prefix/vm/inc-1"})
        dto = backup_tree.backup_chain_to_dto(engine_point_records.grouped_backup_points()[self._chain_id()])

        self.assertEqual(dto["pending_deletion"]["restore_point_count"], 2)
        self.assertEqual(dto["pending_deletion"]["delete_after"], "2026-01-10T00:00:00+00:00")
        self.assertTrue(dto["pending_deletion"]["requested_at"])
        self.assertEqual({point["status"] for point in dto["restore_points"]}, {"deleting"})


if __name__ == "__main__":
    unittest.main()
