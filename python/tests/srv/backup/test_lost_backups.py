# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The files of a VM's last backup are gone: the next run must not build on them."""

from __future__ import annotations

import errno
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from python.srv.core.mongo_db_wrapper import BACKUPS, JOBS, REPOSITORIES, TASKS
from python.srv.core.storage_tool import StorageToolError
from python.srv.services.api_errors import ApiError
from python.srv.services.engine import (
    chain_retention,
    job_start,
    point_storage,
    restore_start,
)
from python.tests.srv.backup.test_queued_decision import JOB_ID, REPO_ID, VM_ID, _task


def _stored_names(_repository: dict, folder: str, **_kwargs: object) -> set[str]:
    return {path.stem for path in Path(folder).glob("*.abri")}


def _repository_names(_repository: dict, root: str, **_kwargs: object) -> tuple[list[str], list[str]]:
    return [str(path.relative_to(root).with_suffix("")) for path in Path(root).rglob("*.abri")], []


class LostBackupTests(unittest.TestCase):
    def setUp(self) -> None:
        for store in (BACKUPS, JOBS, REPOSITORIES, TASKS):
            store.clear()
            self.addCleanup(store.clear)
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.path / ".abr-catalog").mkdir()
        (self.path / ".abr-catalog" / "repository.abrm").write_bytes(b"marker")
        REPOSITORIES[REPO_ID] = {"id": REPO_ID, "name": "Main", "type": "local", "path": str(self.path)}
        JOBS[JOB_ID] = {"id": JOB_ID, "name": "Nightly", "job_type": "backup", "repo_id": REPO_ID, "repo_name": "Main"}
        self.listing = self.enterContext(patch.object(point_storage, "list_disk_tool_backups", side_effect=_stored_names))
        self.whole = self.enterContext(patch.object(point_storage, "list_repository_names", side_effect=_repository_names))

    def backup(self, name: str, *, day: int, on: str | None = None, **extra: object) -> Path:
        """A full backup of one disk, or an incremental on another backup, with its files in the repository."""
        folder = self.path / name
        folder.mkdir()
        (folder / "disk0.abri").write_bytes(b"index")
        (folder / "disk0.abrd").write_bytes(b"data")
        BACKUPS[name] = {
            "id": name,
            "job_id": JOB_ID,
            "vm_id": VM_ID,
            "vm_name": "sql-01",
            "repository_id": REPO_ID,
            "status": "available",
            "full_backup": on is None,
            "execution_type": "Incremental" if on else "ActiveFull",
            "parent_point_id": on,
            "created_at": f"2026-01-{day:02d}T00:00:00+00:00",
            "artifact": {"disks": [{"abr_path": str(folder), "abr_backup_name": "disk0"}]},
            **extra,
        }
        return folder

    def start(self, *queued: str) -> tuple[dict, tuple[str, str]]:
        """Start a queued run, and what it runs as."""
        task = job_start.refresh_queued_backup_decision(_task(*(queued or ("Incremental", "StandardIncremental"))))
        parameters = task["parameters"]
        return task, (parameters["resolved_backup_type"], parameters["resolved_backup_reason"])

    def statuses(self) -> dict[str, str]:
        return {name: point["status"] for name, point in BACKUPS.items()}

    def test_a_lost_full_backup_is_followed_by_a_full_one(self) -> None:
        shutil.rmtree(self.backup("full", day=1))

        task, runs_as = self.start()

        self.assertEqual(runs_as, ("ActiveFull", "MissingBackups"))
        self.assertEqual(self.statuses(), {"full": "missing"})
        warning = task["warnings"][0]
        self.assertEqual((warning["code"], warning["restore_point_ids"]), ("missing_backups", ["full"]))
        self.assertIn("The files of restore point full of this VM are not in repository Main any more", warning["message"])

    def test_the_backups_on_a_lost_full_one_are_no_base_either(self) -> None:
        full = self.backup("full", day=1)
        self.backup("monday", day=2, on="full")
        self.backup("tuesday", day=3, on="monday")
        shutil.rmtree(full)

        _, runs_as = self.start()

        self.assertEqual(runs_as, ("ActiveFull", "MissingBackups"))
        self.assertEqual(self.statuses(), {"full": "missing", "monday": "chain_broken", "tuesday": "chain_broken"})

    def test_a_run_goes_on_from_the_backup_before_the_lost_one(self) -> None:
        self.backup("full", day=1)
        shutil.rmtree(self.backup("monday", day=2, on="full"))

        task, runs_as = self.start()
        job_start.bind_backup_parent(task)

        self.assertEqual(runs_as, ("Incremental", "StandardIncremental"))
        self.assertEqual(task["parameters"]["parent_point_id"], "full")
        self.assertEqual(task["warnings"][0]["restore_point_ids"], ["monday"])

    def test_older_chains_are_looked_at_until_one_is_whole(self) -> None:
        self.backup("full-1", day=1)
        shutil.rmtree(self.backup("full-2", day=2))
        shutil.rmtree(self.backup("full-3", day=3))

        task, _ = self.start()
        job_start.bind_backup_parent(task)

        self.assertEqual(task["parameters"]["parent_point_id"], "full-1")
        self.assertEqual(sorted(task["warnings"][0]["restore_point_ids"]), ["full-2", "full-3"])

    def test_an_older_backup_with_another_key_is_no_base(self) -> None:
        self.backup("full-1", day=1, encryption_enabled=True, encryption_key="first")
        shutil.rmtree(self.backup("full-2", day=2, encryption_enabled=True, encryption_key="second"))
        JOBS[JOB_ID]["task_parameters"] = {"encryption_enabled": True, "encryption_key": "second"}

        _, runs_as = self.start()

        self.assertEqual(runs_as, ("ActiveFull", "EncryptionKeyChanged"))

    def test_a_scheduled_full_backup_stays_what_it_is(self) -> None:
        shutil.rmtree(self.backup("full", day=1))

        task, runs_as = self.start("ActiveFull", "ActiveFullSchedule")

        self.assertEqual(runs_as, ("ActiveFull", "ActiveFullSchedule"))
        self.assertEqual(task["warnings"][0]["code"], "missing_backups")

    def test_older_backups_are_not_looked_at_when_the_chain_is_damaged(self) -> None:
        shutil.rmtree(self.backup("full-1", day=1))
        self.backup("full-2", day=2, status="corrupt")

        task, runs_as = self.start()

        self.assertEqual(runs_as, ("ActiveFull", "DamagedChain"))
        self.assertEqual([warning["code"] for warning in task["warnings"]], ["damaged_chain"])
        self.assertEqual(self.statuses(), {"full-1": "available", "full-2": "corrupt"})

    def test_a_backup_copy_does_not_go_on_from_a_lost_copy(self) -> None:
        shutil.rmtree(self.backup("copied", day=1))

        job_start.refresh_queued_backup_decision(_task("Incremental", "StandardIncremental", copy_job=True))

        self.assertEqual(self.statuses(), {"copied": "missing"})

    def test_whole_backups_are_not_listed(self) -> None:
        self.backup("full", day=1)
        self.backup("monday", day=2, on="full")

        task, runs_as = self.start()

        self.assertEqual(runs_as, ("Incremental", "StandardIncremental"))
        self.assertNotIn("warnings", task)
        self.listing.assert_not_called()

    def test_a_file_the_tool_still_finds_is_not_lost(self) -> None:
        (self.backup("full", day=1) / "disk0.abri").unlink()
        self.listing.side_effect = None
        self.listing.return_value = {"disk0"}

        _, runs_as = self.start()

        self.assertEqual((runs_as, self.statuses()), (("Incremental", "StandardIncremental"), {"full": "available"}))

    def test_a_backup_whose_data_file_is_gone_is_no_base(self) -> None:
        self.backup("full", day=1)
        (self.backup("monday", day=2, on="full") / "disk0.abrd").unlink()

        task, runs_as = self.start()
        job_start.bind_backup_parent(task)

        self.assertEqual(runs_as, ("Incremental", "StandardIncremental"))
        self.assertEqual(task["parameters"]["parent_point_id"], "full")
        self.assertEqual(task["warnings"][0]["restore_point_ids"], ["monday"])
        self.assertEqual(self.statuses(), {"full": "available", "monday": "missing"})

    def test_an_empty_data_file_is_a_whole_backup(self) -> None:
        self.backup("full", day=1)
        (self.backup("monday", day=2, on="full") / "disk0.abrd").write_bytes(b"")

        task, runs_as = self.start()

        self.assertEqual(runs_as, ("Incremental", "StandardIncremental"))
        self.assertNotIn("warnings", task)
        self.listing.assert_not_called()

    def test_a_rescan_marks_a_backup_without_its_data_file_and_brings_it_back_with_the_file(self) -> None:
        self.backup("full", day=1)
        data = self.backup("monday", day=2, on="full") / "disk0.abrd"
        self.backup("tuesday", day=3, on="monday")
        data.unlink()

        summary = chain_retention.reconcile_repository_points(REPOSITORIES[REPO_ID])

        self.assertEqual((summary["marked_missing"], summary["marked_chain_broken"]), (1, 1))
        self.assertEqual(self.statuses(), {"full": "available", "monday": "missing", "tuesday": "chain_broken"})

        data.write_bytes(b"data")
        summary = chain_retention.reconcile_repository_points(REPOSITORIES[REPO_ID])

        self.assertEqual(summary["restored"], 2)
        self.assertEqual(set(self.statuses().values()), {"available"})

    def test_a_rescan_lists_the_repository_once_and_no_folder_on_its_own(self) -> None:
        self.backup("full", day=1)
        self.backup("monday", day=2, on="full")
        self.backup("tuesday", day=3, on="monday")

        summary = chain_retention.reconcile_repository_points(REPOSITORIES[REPO_ID])

        self.assertEqual((summary["checked"], summary["marked_missing"]), (3, 0))
        self.assertEqual((self.whole.call_count, self.listing.call_count), (1, 0))

    def test_a_backup_the_repository_listing_misses_is_looked_for_in_its_folder(self) -> None:
        self.backup("full", day=1)
        self.backup("monday", day=2, on="full")
        self.whole.side_effect = StorageToolError("the listing timed out")

        with self.assertLogs(point_storage.LOGGER, level="INFO"):
            summary = chain_retention.reconcile_repository_points(REPOSITORIES[REPO_ID])

        self.assertEqual((summary["marked_missing"], self.listing.call_count), (0, 2))
        self.assertEqual(set(self.statuses().values()), {"available"})

    def test_a_data_file_gone_after_the_listing_still_marks_its_point_missing(self) -> None:
        self.backup("full", day=1)
        data = self.backup("monday", day=2, on="full") / "disk0.abrd"
        data.unlink()

        summary = chain_retention.reconcile_repository_points(REPOSITORIES[REPO_ID])

        self.assertEqual(summary["marked_missing"], 1)
        self.assertEqual(self.statuses(), {"full": "available", "monday": "missing"})

    def lost_full(self, *, named: str | None = "gone-full", **extra: object) -> None:
        self.backup(
            "monday", day=2, status="chain_broken", missing_ancestor_id=named, segment_id="monday",
            recovered={"by": "rebuild", "at": "2026-02-01T00:00:00+00:00"}, **extra,
        )
        BACKUPS["monday"]["artifact"]["disks"][0]["store_mode"] = "incremental"
        BACKUPS["monday"]["full_backup"] = False
        BACKUPS["monday"]["execution_type"] = "Incremental"

    def test_a_rescan_leaves_an_incremental_whose_full_is_lost_broken_and_the_next_run_takes_a_full(self) -> None:
        self.lost_full()
        self.backup("tuesday", day=3, on="monday", status="chain_broken", missing_ancestor_id="gone-full")

        summary = chain_retention.reconcile_repository_points(REPOSITORIES[REPO_ID])

        self.assertEqual((summary["restored"], summary["marked_chain_broken"]), (0, 0))
        self.assertEqual(self.statuses(), {"monday": "chain_broken", "tuesday": "chain_broken"})
        self.assertEqual({point["missing_ancestor_id"] for point in BACKUPS.values()}, {"gone-full"})
        self.assertEqual(self.start()[1][0], "ActiveFull")

    def test_a_rescan_marks_an_incremental_whose_parent_record_is_gone(self) -> None:
        self.backup("monday", day=2, on="purged-full")

        summary = chain_retention.reconcile_repository_points(REPOSITORIES[REPO_ID])

        self.assertEqual(summary["marked_chain_broken"], 1)
        self.assertEqual((BACKUPS["monday"]["status"], BACKUPS["monday"]["missing_ancestor_id"]), ("chain_broken", "purged-full"))

    def test_a_named_full_kept_only_in_another_repository_leaves_the_copy_broken(self) -> None:
        BACKUPS["gone-full"] = {"id": "gone-full", "repository_id": "other", "status": "available", "full_backup": True}
        self.lost_full()

        summary = chain_retention.reconcile_repository_points(REPOSITORIES[REPO_ID])

        self.assertEqual((summary["restored"], BACKUPS["monday"]["status"]), (0, "chain_broken"))
        self.assertIsNone(BACKUPS["monday"]["parent_point_id"])

    def test_a_named_full_on_its_way_out_is_not_linked(self) -> None:
        self.backup("gone-full", day=1, status="deleting", recovered={"by": "rebuild", "at": "2026-02-02T00:00:00+00:00"})
        self.lost_full()

        chain_retention.reconcile_repository_points(REPOSITORIES[REPO_ID])

        self.assertEqual((BACKUPS["monday"]["status"], BACKUPS["monday"]["parent_point_id"]), ("chain_broken", None))

    def test_a_parent_kept_in_another_repository_is_left_as_it_was(self) -> None:
        BACKUPS["elsewhere"] = {"id": "elsewhere", "repository_id": "other", "status": "available", "full_backup": True}
        self.backup("monday", day=2, on="elsewhere")

        chain_retention.reconcile_repository_points(REPOSITORIES[REPO_ID])

        self.assertEqual(BACKUPS["monday"]["status"], "available")

    def test_an_incremental_with_every_disk_backed_up_in_full_needs_no_parent(self) -> None:
        self.lost_full()
        BACKUPS["monday"]["artifact"]["disks"][0]["store_mode"] = "full-capacity-changed"

        summary = chain_retention.reconcile_repository_points(REPOSITORIES[REPO_ID])

        self.assertEqual((summary["restored"], BACKUPS["monday"]["status"]), (1, "available"))

    def test_an_incremental_naming_no_parent_stays_broken(self) -> None:
        self.lost_full(named=None)

        summary = chain_retention.reconcile_repository_points(REPOSITORIES[REPO_ID])

        self.assertEqual((summary["restored"], BACKUPS["monday"]["status"]), (0, "chain_broken"))
        self.assertIsNone(BACKUPS["monday"].get("missing_ancestor_id"))

    def test_an_available_incremental_linked_to_nothing_is_marked_broken(self) -> None:
        self.lost_full(named=None)
        BACKUPS["monday"]["status"] = "available"

        summary = chain_retention.reconcile_repository_points(REPOSITORIES[REPO_ID])

        self.assertEqual((summary["marked_chain_broken"], BACKUPS["monday"]["status"]), (1, "chain_broken"))
        with self.assertRaises(ApiError) as refused:
            restore_start.ensure_restore_point_available(BACKUPS["monday"])
        self.assertIn("it is an incremental whose full backup is not in the repository", refused.exception.message)

    def test_the_full_brought_back_under_its_id_links_the_incremental_again(self) -> None:
        self.backup("gone-full", day=1, recovered={"by": "rebuild", "at": "2026-02-02T00:00:00+00:00"})
        self.lost_full()
        self.backup("tuesday", day=3, on="monday", status="chain_broken", missing_ancestor_id="gone-full", segment_id="monday")

        summary = chain_retention.reconcile_repository_points(REPOSITORIES[REPO_ID])

        self.assertEqual(summary["restored"], 2)
        monday = BACKUPS["monday"]
        self.assertEqual((monday["status"], monday["parent_point_id"], monday["segment_id"]), ("available", "gone-full", "gone-full"))
        self.assertNotIn("missing_ancestor_id", monday)
        self.assertEqual((BACKUPS["tuesday"]["status"], BACKUPS["tuesday"]["segment_id"]), ("available", "gone-full"))

    def test_the_named_point_leaves_the_catalog_database_once_the_incremental_is_linked(self) -> None:
        stored: dict[str, dict] = {}

        class Database:
            def upsert(self, collection, id_field, document, *, unset=()):
                record = stored.setdefault(document[id_field], {})
                record.update(document)
                for field in unset:
                    record.pop(field, None)

        self.backup("gone-full", day=1, recovered={"by": "rebuild", "at": "2026-02-02T00:00:00+00:00"})
        self.lost_full()
        stored["monday"] = dict(BACKUPS["monday"])

        with patch("python.srv.core.mongo_db_wrapper.get_database", return_value=Database()):
            chain_retention.reconcile_repository_points(REPOSITORIES[REPO_ID])

        self.assertEqual((stored["monday"]["status"], stored["monday"]["parent_point_id"]), ("available", "gone-full"))
        self.assertNotIn("missing_ancestor_id", stored["monday"])

    def test_a_full_the_rebuild_already_held_and_refused_is_not_linked(self) -> None:
        self.backup("gone-full", day=1, recovered={"by": "rebuild", "at": "2026-02-01T00:00:00+00:00"})
        self.lost_full()

        chain_retention.reconcile_repository_points(REPOSITORIES[REPO_ID])

        self.assertEqual((BACKUPS["monday"]["status"], BACKUPS["monday"]["parent_point_id"]), ("chain_broken", None))

    def test_a_full_of_another_vm_under_that_id_is_not_linked(self) -> None:
        self.backup("gone-full", day=1, vm_id="vm-other", recovered={"by": "rebuild", "at": "2026-02-02T00:00:00+00:00"})
        self.lost_full()

        chain_retention.reconcile_repository_points(REPOSITORIES[REPO_ID])

        self.assertIsNone(BACKUPS["monday"]["parent_point_id"])

    def test_a_full_of_another_job_under_that_id_is_not_linked(self) -> None:
        self.backup("gone-full", day=1, job_id="job-other", recovered={"by": "rebuild", "at": "2026-02-02T00:00:00+00:00"})
        self.lost_full()

        chain_retention.reconcile_repository_points(REPOSITORIES[REPO_ID])

        self.assertEqual((BACKUPS["monday"]["status"], BACKUPS["monday"]["parent_point_id"]), ("chain_broken", None))

    def test_a_data_file_that_cannot_be_looked_at_marks_nothing(self) -> None:
        self.backup("full", day=1)
        self.backup("monday", day=2, on="full")
        real_stat = os.stat

        def stat(path, *args, **kwargs):
            if str(path).endswith(".abrd"):
                raise OSError(errno.EIO, "Input/output error")
            return real_stat(path, *args, **kwargs)

        with patch("os.stat", side_effect=stat):
            summary = chain_retention.reconcile_repository_points(REPOSITORIES[REPO_ID])
            _, runs_as = self.start()

        self.assertEqual((summary["unreadable"], summary["marked_missing"]), (2, 0))
        self.assertEqual(runs_as, ("Incremental", "StandardIncremental"))
        self.assertEqual(set(self.statuses().values()), {"available"})

    def test_an_s3_listing_is_taken_as_it_is(self) -> None:
        self.listing.side_effect = None
        self.listing.return_value = {"disk0"}
        repository = {"id": "s3", "name": "Objects", "type": "s3", "bucket": "backups"}

        self.assertEqual(point_storage._whole_backup_names(repository, "job/vm/session"), {"disk0"})

    def test_a_folder_that_cannot_be_listed_marks_nothing(self) -> None:
        (self.backup("full", day=1) / "disk0.abri").unlink()
        self.listing.side_effect = StorageToolError("Input/output error")

        _, runs_as = self.start()

        self.assertEqual((runs_as, self.statuses()), (("Incremental", "StandardIncremental"), {"full": "available"}))

    def test_a_repository_whose_disk_is_away_marks_nothing(self) -> None:
        self.backup("full", day=1)
        shutil.rmtree(self.path)

        with self.assertLogs("python.srv.services.engine.chain_retention", "WARNING") as logged:
            _, runs_as = self.start()

        self.assertEqual((runs_as, self.statuses()), (("Incremental", "StandardIncremental"), {"full": "available"}))
        self.assertIn("could not be looked for", logged.output[0])
        self.path.mkdir()


if __name__ == "__main__":
    unittest.main()
