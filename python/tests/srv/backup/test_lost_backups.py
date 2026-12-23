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
from python.srv.services.engine import chain_retention, job_start, point_storage
from python.tests.srv.backup.test_queued_decision import JOB_ID, REPO_ID, VM_ID, _task


def _stored_names(_repository: dict, folder: str, **_kwargs: object) -> set[str]:
    return {path.stem for path in Path(folder).glob("*.abri")}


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
