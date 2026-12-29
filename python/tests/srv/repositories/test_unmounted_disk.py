# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The disk of a repository is not mounted: its folder is gone, or an empty one on the system disk."""

from __future__ import annotations

import errno
import logging
import os
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from python.srv.core.mongo_db_wrapper import BACKUPS, JOBS, REPOSITORIES, TASKS
from python.srv.plugins.vcenter import vcenter_backup
from python.srv.services import notification_detectors, repository_disk, share_mount
from python.srv.services.api_errors import ApiError
from python.srv.services.engine import (
    chain_deletion,
    chain_retention,
    chain_verify,
    point_records,
    repository_admin,
    repository_records,
)
from python.tests.srv.s3_keys import S3_KEYS


class DiskCase(unittest.TestCase):
    """A repository Main in <mnt>/backup, where a disk of its own is mounted."""

    def setUp(self) -> None:
        self.enterContext(patch("python.srv.services.session_manifests.manifest_findings", return_value=([], [])))
        for store in (BACKUPS, JOBS, REPOSITORIES, TASKS):
            store.clear()
            self.addCleanup(store.clear)
        self.mnt = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.path = self.mnt / "backup"
        self.path.mkdir(mode=0o750)
        mountinfo = self.mnt / "mountinfo"
        self.enterContext(patch.object(share_mount, "MOUNTINFO", mountinfo))
        self.mounted(self.path)

    def mounted(self, *points: Path, fstype: str = "ext4") -> None:
        """The system disk and a file system at each of the points are mounted."""
        lines = ["1 0 8:1 / / rw - ext4 /dev/sda1 rw"]
        lines += [f"{number} 1 8:{number} / {point} rw - {fstype} /dev/sdb rw" for number, point in enumerate(points, start=17)]
        (self.mnt / "mountinfo").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def repository(self, *, seen_at: Path | None = None, **metadata) -> dict:
        if seen_at is not None:
            metadata["mount_point"] = str(seen_at)
        REPOSITORIES["repo-1"] = {
            "id": "repo-1", "name": "Main", "type": "local", "path": str(self.path), "metadata": metadata,
        }
        return REPOSITORIES["repo-1"]

    def backup(self, name: str = "p1", *, on_disk: bool = True, day: int = 1) -> Path:
        """A restore point of the catalog, with its files in the repository or without them."""
        folder = self.path / "job-1" / "vm-1" / name
        if on_disk:
            folder.mkdir(parents=True)
        BACKUPS[name] = {
            "id": name,
            "job_id": "job-1",
            "vm_id": "vm-1",
            "vm_name": "sql-01",
            "repository_id": "repo-1",
            "status": "available",
            "execution_type": "ActiveFull",
            "full_backup": True,
            "created_at": f"2026-01-{day:02d}T00:00:00+00:00",
            "artifact": {"disks": [{"abr_path": str(folder), "abr_backup_name": "disk0"}]},
        }
        return folder

    def mark(self) -> None:
        marker = self.path / ".abr-catalog" / "repository.abrm"
        marker.parent.mkdir()
        marker.write_bytes(b"marker")

    def unmount(self, *, folder: str = "empty") -> None:
        """Take the disk away: what was in the folder is gone, and with it the folder itself when asked."""
        shutil.rmtree(self.path)
        if folder == "empty":
            self.path.mkdir(mode=0o750)
        self.mounted()

    def problem(self) -> str | None:
        return share_mount.unmounted_share_message(REPOSITORIES["repo-1"])


class IsTheDiskThereTests(DiskCase):
    def test_a_folder_that_is_gone_is_a_missing_disk(self) -> None:
        self.repository()
        self.unmount(folder="gone")

        self.assertEqual(
            self.problem(),
            f"The folder {self.path} of repository Main does not exist, so its disk may not be mounted. Mount the disk, "
            'then try again. If the disk was replaced for good, take the folder as it is with: abr repo edit --name "Main" '
            "--new-disk",
        )

    def test_an_empty_folder_under_the_mount_point_is_a_missing_disk(self) -> None:
        self.repository(seen_at=self.path)
        self.backup()
        self.assertIsNone(self.problem())

        self.unmount()

        self.assertIn(
            f"The disk of repository Main is not mounted at {self.path}: its folder is on the file system at / now",
            self.problem(),
        )

    def test_the_disk_is_missed_before_the_first_backup_too(self) -> None:
        self.repository(seen_at=self.path)
        self.mark()
        self.assertIsNone(self.problem())

        self.unmount()

        self.assertIn("is not mounted at", self.problem())

    def test_a_marker_left_under_the_mount_point_does_not_stand_for_the_disk(self) -> None:
        self.repository(seen_at=self.path)
        self.unmount()
        self.mark()
        self.backup(on_disk=False)

        self.assertIn("is not mounted at", self.problem())

    def test_a_disk_mounted_above_the_folder_counts_as_well(self) -> None:
        self.mounted(self.mnt)
        self.repository(seen_at=self.mnt)
        self.assertIsNone(self.problem())

        self.mounted()

        self.assertIn(f"is not mounted at {self.mnt}: its folder is on the file system at / now", self.problem())

    def test_an_automatic_mount_point_without_its_disk_is_not_the_disk(self) -> None:
        self.repository(seen_at=self.path)
        self.mounted(self.path, fstype="autofs")

        self.assertIn("is not mounted at", self.problem())

    def test_backups_moved_to_another_disk_are_the_repository(self) -> None:
        self.repository(seen_at=self.path)
        self.backup()
        self.mounted()

        self.assertIsNone(self.problem())

    def test_another_disk_at_the_same_place_is_not_the_repository(self) -> None:
        self.repository(seen_at=self.path)
        self.backup(on_disk=False)

        self.assertIn("holds none of its backups, so its disk may not be mounted, or another one is", self.problem())

    def test_a_disk_mounted_over_the_backups_hides_them(self) -> None:
        self.repository(seen_at=Path("/"))
        self.backup(on_disk=False)

        self.assertIn("holds none of its backups", self.problem())

    def test_a_disk_mounted_before_the_first_backup_is_taken(self) -> None:
        self.repository(seen_at=Path("/"))

        self.assertIsNone(self.problem())

    def test_a_marker_deleted_by_hand_does_no_harm(self) -> None:
        self.repository(seen_at=self.path)
        self.backup("old", day=1)
        for day in range(2, 9):
            self.backup(f"gone-{day}", on_disk=False, day=day)

        self.assertIsNone(self.problem())

    def test_a_file_server_mounted_by_hand_is_checked_the_same_way(self) -> None:
        self.mounted(self.path, fstype="nfs4")
        self.repository(seen_at=self.path)
        self.assertIsNone(self.problem())

        self.unmount()

        self.assertIn("is not mounted at", self.problem())

    def test_a_repository_whose_mounts_cannot_be_read_goes_on(self) -> None:
        self.repository(seen_at=self.path)
        (self.mnt / "mountinfo").unlink()

        with self.assertLogs("python.srv.services.repository_disk", "WARNING"):
            self.assertIsNone(self.problem())


class UnreadableFolderTests(DiskCase):
    def failing(self, code: int, *, below: Path | None = None):
        original = Path.exists
        below = below or self.path

        def exists(path: Path, *args, **kwargs) -> bool:
            if path != below and below in path.parents:
                raise OSError(code, os.strerror(code), str(path))
            return original(path, *args, **kwargs)

        return patch.object(Path, "exists", exists)

    def test_a_folder_the_service_may_not_read_names_the_reason_and_what_to_do(self) -> None:
        self.repository(seen_at=self.path)

        with self.failing(errno.EACCES):
            problem = self.problem()

        self.assertEqual(
            problem,
            f"The folder {self.path} of repository Main cannot be opened (Permission denied): the backup service may not "
            "read it. Give the folder back to the service user (mode 750), then try again",
        )

    def test_a_disk_with_read_errors_says_so(self) -> None:
        self.repository(seen_at=self.path)

        with self.failing(errno.EIO):
            problem = self.problem()

        self.assertEqual(
            problem,
            f"The folder {self.path} of repository Main cannot be opened (Input/output error). Check the disk it lies on, "
            "then try again",
        )

    def test_a_backup_folder_that_cannot_be_read_says_so_too(self) -> None:
        self.repository(seen_at=self.path)
        folder = self.backup()

        with self.failing(errno.EIO, below=folder.parent):
            problem = self.problem()

        self.assertIn("cannot be opened (Input/output error)", problem)

    def test_a_share_mounted_by_hand_is_left_to_the_share_check(self) -> None:
        self.mounted(self.path, fstype="cifs")
        self.repository(seen_at=self.path)

        with self.failing(errno.EACCES):
            self.assertIsNone(self.problem())

    def test_the_list_shows_every_repository_and_this_one_unavailable(self) -> None:
        other = self.mnt / "other"
        other.mkdir(mode=0o750)
        self.mounted(self.path, other)
        self.repository(seen_at=self.path)
        REPOSITORIES["repo-2"] = {"id": "repo-2", "name": "Other", "type": "local", "path": str(other), "metadata": {"mount_point": str(other)}}
        (other / ".abr-catalog").mkdir()
        (other / ".abr-catalog" / "repository.abrm").write_bytes(b"marker")

        with self.failing(errno.EACCES):
            listed = {item["name"]: item for item in repository_records.list_repository_records()}

        self.assertEqual((listed["Main"]["status"], listed["Other"]["status"]), ("unavailable", "available"))
        self.assertIn("cannot be opened (Permission denied)", listed["Main"]["storage"]["error"])

    def test_a_delete_is_refused_without_pointing_to_force_since_the_data_is_still_there(self) -> None:
        self.repository(seen_at=self.path)
        self.backup()
        chain_id = str(point_records.normalize_backup_point(BACKUPS["p1"])["chain_id"])

        with self.failing(errno.EACCES), self.assertRaises(ApiError) as caught:
            chain_deletion.delete_backup_chain(chain_id)

        self.assertIn("cannot be opened (Permission denied)", caught.exception.message)
        self.assertNotIn("--force", caught.exception.message)
        self.assertIn("p1", BACKUPS)

    def test_a_backup_into_it_fails_with_the_reason(self) -> None:
        self.repository(seen_at=self.path)
        JOBS["job-1"] = {"id": "job-1", "name": "Job", "job_type": "backup", "repo_id": "repo-1"}

        with self.failing(errno.EACCES), self.assertRaisesRegex(share_mount.ShareNotMountedError, "cannot be opened"):
            vcenter_backup._resolve_backup_storage_layout(
                task={"id": "task-1", "job_id": "job-1"}, vm_name="vm", parameters={}, repository=REPOSITORIES["repo-1"]
            )


class RepositoryFromAnEarlierVersionTests(DiskCase):
    """The server does not know where the disk of such a repository is mounted before its first session."""

    def test_its_marker_or_its_backups_stand_for_the_disk(self) -> None:
        self.repository()
        self.backup()
        self.assertIsNone(self.problem())

        shutil.rmtree(self.path / "job-1")
        self.mark()
        self.assertIsNone(self.problem())

    def test_a_folder_without_any_of_its_backups_is_a_missing_disk(self) -> None:
        self.repository()
        self.backup("old", day=1)
        self.backup("new", day=2)

        self.unmount()

        self.assertIn(f"The folder {self.path} of repository Main holds none of its backups", self.problem())

    def test_one_of_the_newest_backups_is_enough(self) -> None:
        self.repository()
        for day in range(1, 5):
            self.backup(f"p{day}", on_disk=False, day=day)
        self.backup("p5", day=5)

        self.assertIsNone(self.problem())

    def test_an_empty_repository_without_backups_takes_its_first_one(self) -> None:
        self.repository()

        self.assertIsNone(self.problem())

    def test_the_first_session_remembers_where_the_disk_is_mounted(self) -> None:
        share_mount.ensure_share_mounted(self.repository())

        self.assertEqual(REPOSITORIES["repo-1"]["metadata"]["mount_point"], str(self.path))

    def test_a_missing_disk_is_not_remembered(self) -> None:
        self.repository(seen_at=self.path)
        self.unmount()

        with self.assertRaises(share_mount.ShareNotMountedError):
            share_mount.ensure_share_mounted(REPOSITORIES["repo-1"])

        self.assertEqual(REPOSITORIES["repo-1"]["metadata"]["mount_point"], str(self.path))

    def test_a_database_that_does_not_answer_does_not_stop_the_session(self) -> None:
        unavailable = ApiError(503, "catalog_unavailable", "The catalog database does not answer")
        with patch.object(repository_disk, "persist_repository", side_effect=unavailable), self.assertLogs(
            "python.srv.services.repository_disk", "WARNING"
        ):
            share_mount.ensure_share_mounted(self.repository())


class MissingDiskTests(DiskCase):
    """Nothing uses a repository whose disk is not mounted, and all goes on once it is."""

    def setUp(self) -> None:
        super().setUp()
        self.repository(seen_at=self.path)
        JOBS["job-1"] = {"id": "job-1", "name": "Job", "job_type": "backup", "repo_id": "repo-1", "retention_days": 1}
        self.backup()
        self.unmount()

    def assert_refused(self, action, *args, **options) -> str:
        with self.assertRaises(ApiError) as caught:
            action(*args, **options)
        self.assertEqual((caught.exception.status_code, caught.exception.code), (409, "repository_disk_not_mounted"))
        return caught.exception.message

    def chain_id(self) -> str:
        return str(point_records.normalize_backup_point(BACKUPS["p1"])["chain_id"])

    def layout(self) -> tuple:
        return vcenter_backup._resolve_backup_storage_layout(
            task={"id": "task-1", "job_id": "job-1"}, vm_name="vm", parameters={}, repository=REPOSITORIES["repo-1"]
        )

    def test_a_backup_fails_and_writes_nothing(self) -> None:
        with self.assertRaisesRegex(share_mount.ShareNotMountedError, "is not mounted at"):
            self.layout()

        self.assertEqual(list(self.path.iterdir()), [])

    def test_a_backup_does_not_make_the_folder_again(self) -> None:
        self.path.rmdir()

        with self.assertRaisesRegex(share_mount.ShareNotMountedError, "does not exist"):
            self.layout()

        self.assertFalse(self.path.exists())

    def test_the_next_backup_runs_once_the_disk_is_back(self) -> None:
        self.mounted(self.path)
        self.mark()

        self.assertEqual(self.layout()[0], self.path)

    def test_the_repository_is_shown_unavailable_without_the_space_of_the_system_disk(self) -> None:
        item = repository_records.normalize_repository_record(REPOSITORIES["repo-1"])

        self.assertEqual(item["status"], "unavailable")
        self.assertIn("is not mounted at", item["storage"]["error"])
        self.assertIsNone(item["free_bytes"])

    def test_verify_says_so_and_writes_nothing(self) -> None:
        result = repository_admin.verify_repository("repo-1")

        self.assertEqual(result["status"], "error")
        self.assertEqual(result["checks"][-1], {"name": "disk_mounted", "status": "failed"})
        self.assertIn("is not mounted at", result["message"])
        self.assertEqual(list(self.path.iterdir()), [])

    def test_a_verify_without_the_disk_is_forgotten_once_it_is_back(self) -> None:
        repository_admin.verify_repository("repo-1")

        self.mounted(self.path)
        self.mark()

        self.assertEqual(repository_records.normalize_repository_record(REPOSITORIES["repo-1"])["status"], "available")

    def test_a_backup_verify_is_refused_and_starts_no_session(self) -> None:
        sessions = dict(TASKS)

        message = self.assert_refused(chain_verify.verify_backup_chain_request, self.chain_id())

        self.assertIn("is not mounted at", message)
        self.assertIn('abr repo edit --name "Main" --new-disk', message)
        self.assertEqual(TASKS, sessions)
        self.assertEqual(BACKUPS["p1"]["status"], "available")

    def test_a_verify_of_one_restore_point_is_refused_too(self) -> None:
        self.assert_refused(chain_verify.verify_backup_chain, self.chain_id(), point_ids={"p1"})

        self.assertEqual(BACKUPS["p1"]["status"], "available")

    def test_a_scheduled_verify_fails_its_session_with_the_reason_and_sends_the_event(self) -> None:
        class Now:
            def __init__(self, target, args=(), **_kwargs) -> None:
                self.target, self.args = target, args

            def start(self) -> None:
                self.target(*self.args)

        now = SimpleNamespace(**{**vars(threading), "Thread": Now})
        with patch.object(chain_verify, "threading", now), patch.object(notification_detectors, "notify") as notify, self.assertLogs(
            "python.srv.services.engine.chain_verify", "WARNING"
        ) as logs:
            chain_verify.run_job_verify("job-1")

        session = next(task for task in TASKS.values() if task.get("task_type") == "verify")
        self.assertEqual(session["status"], "failed")
        self.assertIn("is not mounted at", session["result"]["message"])
        self.assertEqual(JOBS["job-1"]["last_verify"]["result"], "failed")
        self.assertEqual(notify.call_args.args[0], "backup.verify_failed")
        self.assertIn("is not mounted at", notify.call_args.args[2])
        self.assertEqual([record.levelno for record in logs.records if record.levelno > logging.WARNING], [])
        self.assertEqual(BACKUPS["p1"]["status"], "available")

    def test_a_chain_gone_meanwhile_sends_no_event(self) -> None:
        with patch.object(notification_detectors, "notify") as notify:
            notification_detectors.verify_refused({"id": "s"}, self.chain_id(), "backup_not_found", "Backup chain not found")

        notify.assert_not_called()

    def test_disks_kept_in_another_mounted_repository_are_checked_there(self) -> None:
        other = self.mnt / "other"
        (other / ".abr-catalog").mkdir(parents=True)
        (other / ".abr-catalog" / "repository.abrm").write_bytes(b"marker")
        self.mounted(other)
        REPOSITORIES["repo-2"] = {"id": "repo-2", "name": "Other", "type": "local", "path": str(other), "metadata": {"mount_point": str(other)}}
        BACKUPS["p1"]["artifact"]["disks"][0]["repository_id"] = "repo-2"

        chain_retention.ensure_points_mounted([BACKUPS["p1"]])

        BACKUPS["p1"]["artifact"]["disks"][0]["repository_id"] = ""
        self.assert_refused(chain_retention.ensure_points_mounted, [BACKUPS["p1"]])

    def test_a_chain_whose_points_are_leaving_is_not_held_by_the_disk(self) -> None:
        BACKUPS["p1"]["status"] = "deleting"

        chain_retention.ensure_points_mounted([BACKUPS["p1"]])

    def test_a_backup_verify_runs_once_the_disk_is_back(self) -> None:
        self.mounted(self.path)
        self.mark()
        verified = {"disk_key": "disk0", "status": "ok", "message": "Verified"}

        with patch.object(chain_verify, "_verify_disk_artifact", return_value=verified):
            report = chain_verify.verify_backup_chain(self.chain_id())

        self.assertEqual((report["result"], report["checked_restore_points"]), ("valid", 1))

    def test_a_rescan_does_not_mark_the_restore_points_missing(self) -> None:
        self.assert_refused(repository_admin.rescan_repository, "repo-1")

        self.assertEqual(BACKUPS["p1"]["status"], "available")

    def test_retention_keeps_the_restore_points(self) -> None:
        with self.assertLogs("python.srv.services.engine", "WARNING"):
            result = chain_retention.run_job_retention("job-1")

        self.assertEqual(result["summary"]["unavailable"], 1)
        self.assertIn("p1", BACKUPS)

    def test_a_delete_is_refused_since_the_data_would_stay_on_the_disk(self) -> None:
        message = self.assert_refused(chain_deletion.delete_backup_chain, self.chain_id())

        self.assertIn("To remove the restore points from the catalog alone, delete them with --force", message)
        self.assertIn("p1", BACKUPS)

    def test_a_forced_delete_takes_the_restore_points_out_of_the_catalog(self) -> None:
        result = chain_deletion.delete_backup_chain(self.chain_id(), force=True)

        self.assertEqual((result["deleted"], result["artifacts_removed"]), (True, False))
        self.assertIn("the data of these backups could not be deleted", result["message"])
        self.assertEqual(BACKUPS, {})


class NewDiskTests(DiskCase):
    def setUp(self) -> None:
        super().setUp()
        self.repository(seen_at=self.path)
        self.backup()
        self.marked = self.enterContext(
            patch("python.srv.services.repository_catalog.mark_repository", return_value=[])
        )
        self.unmount()

    def test_the_folder_as_it_is_becomes_the_repository(self) -> None:
        edited = repository_admin.edit_repository_record("repo-1", {"new_disk": True})

        self.assertIsNone(self.problem())
        self.assertEqual(REPOSITORIES["repo-1"]["metadata"]["mount_point"], "/")
        self.assertEqual(edited["status"], "available")
        self.assertIn("1 restore point(s) of repository Main are not on this disk and are marked missing", edited["warnings"][-1])
        self.assertEqual(BACKUPS["p1"]["status"], "missing")
        self.marked.assert_called_once()

    def test_the_edit_of_something_else_does_not_take_the_folder(self) -> None:
        repository_admin.edit_repository_record("repo-1", {"description": "Second shelf", "path": str(self.path)})

        self.assertIn("is not mounted at", self.problem())

    def test_the_folder_has_to_be_there(self) -> None:
        self.path.rmdir()

        with self.assertRaises(ApiError) as caught:
            repository_admin.edit_repository_record("repo-1", {"new_disk": True})

        self.assertIn("Mount the new disk and make the folder first", caught.exception.message)

    def test_an_s3_repository_has_no_disk(self) -> None:
        REPOSITORIES["repo-1"] = {
            "id": "repo-1", "name": "Cloud", "type": "s3", "path": "s3://bucket",
            "metadata": {"s3": {"bucket": "bucket", "region": "eu-west-1", **S3_KEYS}},
        }

        with self.assertRaises(ApiError) as caught:
            repository_admin.edit_repository_record("repo-1", {"new_disk": True})

        self.assertIn("is not a folder on a disk of this server", caught.exception.message)

    def test_a_repository_moved_to_another_folder_is_remembered_there(self) -> None:
        BACKUPS.clear()
        elsewhere = self.mnt / "elsewhere"
        elsewhere.mkdir(mode=0o750)
        self.mounted(elsewhere)

        repository_admin.edit_repository_record("repo-1", {"path": str(elsewhere)})

        self.assertEqual(REPOSITORIES["repo-1"]["metadata"]["mount_point"], str(elsewhere))


class NewRepositoryTests(DiskCase):
    def test_a_new_repository_knows_its_disk_from_the_start(self) -> None:
        with patch("python.srv.services.repository_catalog.look_before_adding", return_value=(None, [])), patch(
            "python.srv.services.repository_catalog.mark_repository", return_value=[]
        ):
            created = repository_admin.create_repository_record({"name": "Main", "type": "local", "path": str(self.path)})

        self.assertEqual(REPOSITORIES[created["id"]]["metadata"]["mount_point"], str(self.path))


if __name__ == "__main__":
    unittest.main()
