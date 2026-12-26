# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Sessions the catalog holds as running while the repository holds their finished backup.

The catalog is older than the repository in two cases: the server stopped right after a session wrote its manifest,
or the server was restored from a copy taken during the backup. These tests start a server on such a catalog.
"""

from __future__ import annotations

import json
import pathlib
from typing import Any
from unittest.mock import patch

from python.srv.core import mongo_db_wrapper
from python.srv.core.mongo_db_wrapper import BACKUPS, HYPERVISORS, JOBS, REPOSITORIES, TASKS
from python.srv.core.storage_tool import StorageToolError
from python.srv.services import (
    backup_catalog,
    catalog_events,
    catalog_rebuild,
    finished_sessions,
    session_manifests,
)
from python.tests.srv.backup.disk_tool_fake import FakeDiskTool
from python.tests.srv.sessions.test_interrupted_tasks import HV_ID, REPO_ID, SweepTestCase, _task

FINISHED_AT = "2026-12-24T19:11:46+00:00"
KEY = "enc:v1:job-key"


class FinishedSessionTestCase(SweepTestCase):
    def setUp(self) -> None:
        super().setUp()
        JOBS.clear()
        self.addCleanup(JOBS.clear)
        self.enterContext(patch.object(mongo_db_wrapper, "get_database", return_value=None))
        self.enterContext(patch.object(session_manifests, "_MEMORY", {}))
        self.tool = self.enterContext(FakeDiskTool().installed())
        self.removed: list[str] = []
        for module in (finished_sessions, backup_catalog):
            self.enterContext(patch.object(module, "list_disk_tool_backups", self.tool.backup_names))
        self.enterContext(patch.object(backup_catalog, "remove_disk_tool_backup", self._remove))
        self.addCleanup(catalog_events.remove_handlers)
        finished_sessions.install()

    def _remove(self, repository: dict, abr_path: str, name: str, timeout: int | None = None) -> None:
        self.removed.append(name)
        for path in pathlib.Path(abr_path).glob(f"{name}.abr*"):
            path.unlink()

    def folder(self, task_id: str) -> pathlib.Path:
        return pathlib.Path(self._root) / "job-1" / "vm-1" / task_id

    def manifest(self, task_id: str, *, parent: str | None = None, encrypted: bool = False) -> dict[str, Any]:
        return {
            "format_version": 2,
            "operation": "vm-backup",
            "hypervisor_kind": "vcenter",
            "hypervisor_id": HV_ID,
            "inventory_id": HV_ID,
            "job_id": "job-1",
            "job_name": "Daily",
            "task_id": task_id,
            "point_id": f"point-{task_id}",
            "session": f"job-1/vm-1/{task_id}",
            "vm_name": "web01",
            "vm_external_id": "vm-1",
            "created_at": FINISHED_AT if parent else "2026-12-23T19:11:46+00:00",
            "resolved_backup_type": "Incremental" if parent else "ActiveFull",
            "resolved_backup_reason": "StandardIncremental" if parent else "FirstRun",
            "backup_mode": "incremental" if parent else "full",
            "incremental": bool(parent),
            "parent_point_id": parent,
            "encryption_enabled": encrypted,
            "encryption_key_id": 0 if encrypted else None,
            "processed_bytes": 4000,
            "transferred_bytes": 1000,
            "logical_bytes": 4000,
            "repository_id": REPO_ID,
            "repository_type": "local",
            "disks": [
                {
                    "index": 1,
                    "disk_label": "Hard disk 1",
                    "abr_backup_name": "01-disk.vmdk",
                    "abr_path": str(self.folder(task_id)),
                    "capacity_bytes": 1 << 30,
                    "store_mode": "incremental" if parent else "full",
                    "change_id": "52 aa/7",
                    "datastore_path": "[ds1] web01/web01.vmdk",
                }
            ],
        }

    def stored_session(self, task_id: str, *, manifest: bool = True, disk: bool = True, **options: Any) -> pathlib.Path:
        """What a session leaves in the repository: its disk backup, and its manifest once the backup is finished."""
        folder = self.folder(task_id)
        folder.mkdir(parents=True, exist_ok=True)
        if disk:
            (folder / "01-disk.vmdk.abri").write_bytes(b"index")
            (folder / "01-disk.vmdk.abrd").write_bytes(b"data")
        if manifest:
            (folder / "manifest.abrm").write_text(json.dumps(self.manifest(task_id, **options)), encoding="utf-8")
        return folder

    def registered_full(self) -> dict[str, Any]:
        """The full backup an earlier session of the job registered."""
        folder = self.stored_session("task-full")
        point = catalog_rebuild.point_from_manifest(
            self.manifest("task-full"),
            repository=REPOSITORIES[REPO_ID],
            session_abr_path=str(folder),
            point_id="point-task-full",
            task_id="task-full",
            parent=None,
        )
        BACKUPS[point["id"]] = point
        return point

    def point_of(self, task_id: str) -> dict[str, Any] | None:
        return next((point for point in BACKUPS.values() if point["origin"]["task_id"] == task_id), None)


class FinishedBackupTests(FinishedSessionTestCase):
    def test_a_session_left_running_whose_backup_is_finished_is_completed_and_nothing_is_removed(self) -> None:
        TASKS["task-a"] = _task("task-a", "running")
        folder = self.stored_session("task-a")

        self.assertEqual(backup_catalog.fail_interrupted_tasks(), 1)

        session = TASKS["task-a"]
        point = self.point_of("task-a")
        self.assertEqual(session["status"], "completed")
        self.assertNotIn("failure_kind", session["result"])
        self.assertEqual(session["result"]["restore_point_id"], "point-task-a")
        self.assertEqual(session["result"]["progress"], 100)
        self.assertEqual(session["result"]["finished_at"], "2026-12-23T19:11:46+00:00")
        self.assertIn("the repository holds its finished backup", session["result"]["message"])
        self.assertIn("restore point point-task-a was registered", session["logs"][-1]["message"])
        self.assertEqual((point["id"], point["status"], point["full_backup"]), ("point-task-a", "available", True))
        self.assertEqual(point["recovered"]["by"], "start")
        self.assertEqual(point["artifact"]["session"], "job-1/vm-1/task-a")
        self.assertEqual(session_manifests.stored_manifest("point-task-a")["task_id"], "task-a")
        self.assertEqual(self.removed, [])
        self.assertEqual(
            sorted(path.name for path in folder.iterdir()), ["01-disk.vmdk.abrd", "01-disk.vmdk.abri", "manifest.abrm"]
        )

    def test_the_snapshot_the_session_left_on_the_vm_is_still_removed(self) -> None:
        TASKS["task-a"] = _task("task-a", "running")
        TASKS["task-a"]["result"] = {"backup_snapshot": {"vm_name": "web01", "name": "FullBackup_1"}}
        self.stored_session("task-a")

        backup_catalog.fail_interrupted_tasks()

        self.assertEqual(self.node.removed, [("web01", "FullBackup_1")])
        self.assertEqual(TASKS["task-a"]["status"], "completed")

    def test_an_incremental_continues_the_restore_point_its_manifest_names(self) -> None:
        self.registered_full()
        TASKS["task-i"] = _task("task-i", "running")
        self.stored_session("task-i", parent="point-task-full")

        backup_catalog.fail_interrupted_tasks()

        point = self.point_of("task-i")
        self.assertEqual((point["status"], point["parent_point_id"]), ("available", "point-task-full"))
        self.assertEqual(point["segment_id"], "point-task-full")
        self.assertEqual(point["chain_id"], BACKUPS["point-task-full"]["chain_id"])

    def test_an_incremental_whose_full_the_catalog_lacks_is_registered_with_a_broken_chain(self) -> None:
        TASKS["task-i"] = _task("task-i", "running")
        self.stored_session("task-i", parent="point-gone")

        backup_catalog.fail_interrupted_tasks()

        point = self.point_of("task-i")
        self.assertEqual((point["status"], point["missing_ancestor_id"]), ("chain_broken", "point-gone"))
        self.assertEqual(TASKS["task-i"]["status"], "completed")
        self.assertEqual(self.removed, [])

    def test_an_encrypted_backup_keeps_the_key_its_session_used(self) -> None:
        TASKS["task-e"] = _task("task-e", "running", encryption_key=KEY)
        self.stored_session("task-e", encrypted=True)

        backup_catalog.fail_interrupted_tasks()

        point = self.point_of("task-e")
        self.assertEqual(
            (point["encryption_enabled"], point["encryption_key"], point["encryption_key_id"]), (True, KEY, 0)
        )

    def test_a_session_that_was_being_stopped_keeps_the_backup_it_had_finished(self) -> None:
        TASKS["task-s"] = _task("task-s", "stopping")
        TASKS["task-s"]["cancel_requested"] = True
        self.stored_session("task-s")

        backup_catalog.fail_interrupted_tasks()

        self.assertEqual(TASKS["task-s"]["status"], "completed")
        self.assertIsNotNone(self.point_of("task-s"))

    def test_the_registration_is_told_like_that_of_a_backup(self) -> None:
        told: list[tuple[str, str, str]] = []
        catalog_events.on_point_registered(
            lambda task, point: told.append((task["status"], task["result"]["operation"], point["id"]))
        )
        TASKS["task-a"] = _task("task-a", "running")
        self.stored_session("task-a")

        backup_catalog.fail_interrupted_tasks()

        self.assertEqual(told, [("completed", "backup", "point-task-a")])

    def test_what_follows_the_registration_adds_to_the_session(self) -> None:
        def handler(task: dict, point: dict) -> None:
            backup_catalog._record_session_warning(task, "A reference point could not be removed", component="catalog")

        catalog_events.on_point_registered(handler)
        TASKS["task-a"] = _task("task-a", "running")
        self.stored_session("task-a")

        backup_catalog.fail_interrupted_tasks()

        self.assertEqual(TASKS["task-a"]["warnings"], [{"message": "A reference point could not be removed"}])
        self.assertEqual(TASKS["task-a"]["logs"][-1]["message"], "A reference point could not be removed")

    def test_a_second_start_changes_nothing(self) -> None:
        TASKS["task-a"] = _task("task-a", "running")
        self.stored_session("task-a")
        backup_catalog.fail_interrupted_tasks()

        self.assertEqual(backup_catalog.fail_interrupted_tasks(), 0)
        self.assertEqual(len(BACKUPS), 1)


class UnfinishedBackupTests(FinishedSessionTestCase):
    def assert_discarded(self, task_id: str) -> None:
        self.assertEqual(TASKS[task_id]["status"], "failed")
        self.assertEqual(TASKS[task_id]["result"]["failure_kind"], "interrupted")
        self.assertIn("any partial output it had written was discarded", TASKS[task_id]["result"]["message"])
        self.assertIsNone(self.point_of(task_id))
        self.assertFalse(self.folder(task_id).exists())

    def test_a_session_without_a_manifest_is_discarded(self) -> None:
        TASKS["task-p"] = _task("task-p", "running")
        self.stored_session("task-p", manifest=False)

        backup_catalog.fail_interrupted_tasks()

        self.assert_discarded("task-p")
        self.assertEqual(self.removed, ["01-disk.vmdk", "manifest"])

    def test_a_manifest_without_the_disk_backup_it_names_is_discarded(self) -> None:
        TASKS["task-p"] = _task("task-p", "running")
        self.stored_session("task-p", disk=False)

        backup_catalog.fail_interrupted_tasks()

        self.assert_discarded("task-p")

    def test_a_disk_backup_without_its_data_file_is_not_a_finished_backup(self) -> None:
        TASKS["task-p"] = _task("task-p", "running")
        (self.stored_session("task-p") / "01-disk.vmdk.abrd").unlink()

        backup_catalog.fail_interrupted_tasks()

        self.assert_discarded("task-p")

    def test_a_manifest_that_names_another_session_is_not_taken(self) -> None:
        TASKS["task-p"] = _task("task-p", "running")
        folder = self.stored_session("task-p", manifest=False)
        (folder / "manifest.abrm").write_text(json.dumps(self.manifest("task-other")), encoding="utf-8")

        backup_catalog.fail_interrupted_tasks()

        self.assert_discarded("task-p")

    def test_a_manifest_cut_while_it_was_written_is_discarded(self) -> None:
        TASKS["task-p"] = _task("task-p", "running")
        (self.stored_session("task-p", manifest=False) / "manifest.abrm").write_text('{"task_id": "task-p", "dis')

        backup_catalog.fail_interrupted_tasks()

        self.assert_discarded("task-p")

    def test_a_session_that_is_not_a_backup_is_not_asked_about(self) -> None:
        TASKS["task-r"] = {**_task("task-r", "running"), "task_type": "restore"}
        self.stored_session("task-r")

        backup_catalog.fail_interrupted_tasks()

        self.assertEqual(TASKS["task-r"]["status"], "failed")
        self.assertEqual(len(BACKUPS), 0)


class UnreadableRepositoryTests(FinishedSessionTestCase):
    def assert_left(self, task_id: str, reason: str) -> None:
        session = TASKS[task_id]
        self.assertEqual(session["status"], "failed")
        self.assertIn(
            f"whether the backup of this session is finished in {self.folder(task_id)} could not be checked",
            session["result"]["message"],
        )
        self.assertIn(reason, session["result"]["message"])
        self.assertIn("A rebuild of the repository registers it when it is finished", session["result"]["message"])
        self.assertEqual(session["logs"][-1]["level"], "warn")
        self.assertEqual(self.removed, [])
        self.assertTrue((self.folder(task_id) / "01-disk.vmdk.abrd").exists())
        self.assertIsNone(self.point_of(task_id))

    def test_nothing_is_removed_when_the_manifest_cannot_be_read(self) -> None:
        TASKS["task-u"] = _task("task-u", "running")
        self.stored_session("task-u")

        failure = StorageToolError("Error: failed to open file 'manifest.abrm': Permission denied\nError: no manifest")
        with patch.object(self.tool, "load", side_effect=failure):
            backup_catalog.fail_interrupted_tasks()

        self.assert_left(
            "task-u",
            "(its manifest cannot be read: failed to open file 'manifest.abrm': Permission denied; no manifest)",
        )

    def test_nothing_is_removed_when_the_disk_backups_cannot_be_listed(self) -> None:
        TASKS["task-u"] = _task("task-u", "running")
        self.stored_session("task-u")

        with patch.object(finished_sessions, "list_disk_tool_backups", side_effect=StorageToolError("Access Denied")):
            backup_catalog.fail_interrupted_tasks()

        self.assert_left("task-u", "(its disk backups cannot be listed: Access Denied)")

    def test_nothing_is_removed_when_the_registration_fails(self) -> None:
        TASKS["task-u"] = _task("task-u", "running")
        self.stored_session("task-u")

        with patch.object(finished_sessions, "persist_backup", side_effect=RuntimeError("the database is down")):
            backup_catalog.fail_interrupted_tasks()

        self.assert_left("task-u", "the database is down")

    def test_a_hyperv_session_folder_stays_too(self) -> None:
        HYPERVISORS[HV_ID]["kind"] = "hyper-v"
        (pathlib.Path(self._root) / ".abr-catalog").mkdir()
        TASKS["task-u"] = _task("task-u", "running")
        self.stored_session("task-u")

        with (
            patch.object(self.tool, "load", side_effect=StorageToolError("Connection timed out")),
            patch.object(backup_catalog, "_end_session_tool", return_value=([], [])),
        ):
            backup_catalog.fail_interrupted_tasks()

        self.assert_left("task-u", "Connection timed out")
        self.assertNotIn("left_session_data", TASKS["task-u"]["result"])


class ObjectLockTests(FinishedSessionTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.bucket = pathlib.Path(self._root) / "bucket"
        self.tool.bucket_root = self.bucket
        REPOSITORIES[REPO_ID] = {
            "id": REPO_ID,
            "name": "Locked",
            "type": "s3",
            "s3": {
                "bucket": "backups",
                "prefix": "abr",
                "endpoint_url": "https://s3.example.com",
                "immutability": {"mode": "compliance", "retention_days": 7},
            },
        }

    def test_the_restore_point_knows_until_when_s3_holds_its_disk_backups(self) -> None:
        TASKS["task-a"] = _task("task-a", "running")
        folder = self.bucket / "abr" / "job-1" / "vm-1" / "task-a"
        folder.mkdir(parents=True)
        (folder / "01-disk.vmdk.abri").write_bytes(b"index")
        manifest = {**self.manifest("task-a"), "repository_type": "s3"}
        (folder / "manifest.abrm").write_text(json.dumps(manifest), encoding="utf-8")
        asked: list[tuple[str, str]] = []

        def info(repository: dict, abr_path: str, name: str, **_kwargs: Any) -> dict:
            asked.append((abr_path, name))
            return {"name": name, "immutability": "compliance", "retention_till": "2026-12-31T19:11:46Z"}

        with patch.object(finished_sessions, "read_storage_backup_info", info):
            backup_catalog.fail_interrupted_tasks()

        point = self.point_of("task-a")
        self.assertEqual(asked, [("abr/job-1/vm-1/task-a", "01-disk.vmdk")])
        self.assertEqual(point["immutability_expires_at"], "2026-12-31T19:11:46+00:00")
        self.assertEqual(TASKS["task-a"]["status"], "completed")
        self.assertEqual(self.removed, [])


class HandlerTests(FinishedSessionTestCase):
    def test_without_the_handler_a_session_is_discarded_as_before(self) -> None:
        catalog_events.remove_handlers()
        TASKS["task-a"] = _task("task-a", "running")
        self.stored_session("task-a")

        backup_catalog.fail_interrupted_tasks()

        self.assertEqual(TASKS["task-a"]["status"], "failed")
        self.assertEqual(self.removed, ["01-disk.vmdk", "manifest"])

    def test_a_restore_point_already_registered_is_left_to_the_link_of_its_session(self) -> None:
        self.registered_full()
        TASKS["task-full"] = _task("task-full", "running")

        self.assertIsNone(finished_sessions.take_finished(TASKS["task-full"]))
        self.assertEqual(len(BACKUPS), 1)
