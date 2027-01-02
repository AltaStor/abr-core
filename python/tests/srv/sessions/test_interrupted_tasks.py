# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import errno
import pathlib
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch

from python.srv.core.mongo_db_wrapper import BACKUPS, HYPERVISORS, REPOSITORIES, TASKS
from python.srv.services import backup_catalog
from python.tests.srv.s3_keys import S3_KEYS

REPO_ID = "repo-1"
HV_ID = "hv-1"


def _task(task_id: str, status: str, **parameters) -> dict:
    return {
        "id": task_id,
        "task_type": "backup",
        "status": status,
        "job_id": "job-1",
        "hypervisor_id": HV_ID,
        "resource_type": "virtual_machine",
        "resource_external_id": "vm-1",
        "parameters": {"repository_id": REPO_ID, "vm_name": "web01", **parameters},
    }


class FakeNode:
    def __init__(self) -> None:
        self.removed: list[tuple[str, str]] = []
        self.raise_on_remove: Exception | None = None
        self.connected = 0
        self.lock_releases: list[tuple[str, str | None]] = []
        self.raise_on_release: Exception | None = None
        self.lock_held = True
        self.consolidations: list[str] = []
        self.raise_on_consolidate: Exception | None = None
        self.calls: list[tuple[str, str]] = []
        self.raise_on_wait: Exception | None = None

    def __enter__(self) -> "FakeNode":
        self.connected += 1
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        return None

    def use_vm(self, vm_name: str, *, moref: str) -> str:
        self.calls.append(("use", moref))
        return moref

    def wait_for_snapshot_creation(self, vm_name: str) -> None:
        self.calls.append(("wait", vm_name))
        if self.raise_on_wait is not None:
            raise self.raise_on_wait

    def remove_snapshot(self, vm_name: str, snapshot_name: str) -> None:
        self.calls.append(("remove", vm_name))
        if self.raise_on_remove is not None:
            raise self.raise_on_remove
        self.removed.append((vm_name, snapshot_name))

    def consolidate_disks(self, vm_name: str) -> bool:
        self.consolidations.append(vm_name)
        if self.raise_on_consolidate is not None:
            raise self.raise_on_consolidate
        return True

    def release_access_lock(self, vm_name: str, vm_moref: str | None = None) -> bool:
        self.lock_releases.append((vm_name, vm_moref))
        if self.raise_on_release is not None:
            raise self.raise_on_release
        return self.lock_held


def _removed_names(remove_mock) -> list[str]:
    return [call.args[2] for call in remove_mock.call_args_list]


class SweepTestCase(unittest.TestCase):
    def setUp(self) -> None:
        for store in (BACKUPS, HYPERVISORS, REPOSITORIES, TASKS):
            store.clear()
        self._root = tempfile.mkdtemp(prefix="abr-interrupted-")
        self.addCleanup(lambda: None)
        REPOSITORIES[REPO_ID] = {"id": REPO_ID, "name": "Local", "type": "local", "path": self._root}
        HYPERVISORS[HV_ID] = {
            "id": HV_ID,
            "kind": "vcenter",
            "metadata": {"host": "vc.local", "credentials": {"username": "a", "password": "b"}},
        }
        self.node = FakeNode()
        build_plugin = patch(
            "python.srv.plugins.build_hypervisor_plugin",
            return_value=self.node,
        )
        self.build_plugin = build_plugin.start()
        self.addCleanup(build_plugin.stop)
        self._real_sweep_spawn = backup_catalog._start_interrupted_task_sweep
        sweep_now = patch(
            "python.srv.services.backup_catalog._start_interrupted_task_sweep",
            side_effect=backup_catalog._sweep_interrupted_tasks,
        )
        self._sweep_now = sweep_now.start()
        self.addCleanup(sweep_now.stop)

    def tearDown(self) -> None:
        for store in (BACKUPS, HYPERVISORS, REPOSITORIES, TASKS):
            store.clear()

    def _output_dir(self, task_id: str) -> pathlib.Path:
        folder = pathlib.Path(self._root) / "job-1" / "vm-1" / task_id
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "01-disk.vmdk.abri").write_bytes(b"partial")
        return folder

class InterruptedTaskReconciliationTests(SweepTestCase):
    @patch("python.srv.services.backup_catalog.remove_disk_tool_backup")
    @patch("python.srv.services.backup_catalog.list_disk_tool_backups", return_value={"01-disk.vmdk"})
    def test_a_task_left_running_is_failed_and_its_output_discarded(self, list_mock, remove_mock) -> None:
        TASKS["task-a"] = _task("task-a", "running")
        self._output_dir("task-a")

        abandoned = backup_catalog.fail_interrupted_tasks()

        self.assertEqual(abandoned, 1)
        self.assertEqual(TASKS["task-a"]["status"], "failed")
        self.assertEqual(TASKS["task-a"]["result"]["failure_kind"], "interrupted")
        self.assertIn("server stopped", TASKS["task-a"]["result"]["message"])
        self.assertTrue(TASKS["task-a"]["result"]["finished_at"])
        self.assertEqual(_removed_names(remove_mock), ["01-disk.vmdk", "manifest"])

    @patch("python.srv.services.backup_catalog.remove_disk_tool_backup")
    @patch("python.srv.services.backup_catalog.list_disk_tool_backups", return_value={"01-disk.vmdk"})
    def test_a_session_that_was_being_stopped_ends_as_stopped_and_its_output_is_discarded(self, list_mock, remove_mock) -> None:
        TASKS["task-s"] = _task("task-s", "stopping")
        TASKS["task-s"]["cancel_requested"] = True
        self._output_dir("task-s")

        self.assertEqual(backup_catalog.fail_interrupted_tasks(), 1)

        self.assertEqual(TASKS["task-s"]["status"], "stopped")
        self.assertIn("while this session was being stopped", TASKS["task-s"]["result"]["message"])
        self.assertTrue(TASKS["task-s"]["result"]["finished_at"])
        self.assertEqual(_removed_names(remove_mock), ["01-disk.vmdk", "manifest"])

    def test_a_stopped_session_whose_pve_task_runs_on_is_queued_to_end_that_task(self) -> None:
        TASKS["task-p"] = _task("task-p", "stopping")
        TASKS["task-p"]["result"] = {"pve_run": {"upid": "UPID:node1:1", "node": "node1"}}

        self.assertEqual(backup_catalog.fail_interrupted_tasks(), 0)

        self.assertEqual((TASKS["task-p"]["status"], TASKS["task-p"]["cancel_requested"]), ("queued", True))
        self.assertIn("looks for vzdump task UPID:node1:1 on node node1 and ends it", TASKS["task-p"]["logs"][-1]["message"])

    @patch("python.srv.services.backup_catalog.list_disk_tool_backups", return_value={"01-disk.vmdk"})
    def test_the_manifests_go_with_the_data_and_the_folder_with_them(self, list_mock) -> None:
        TASKS["task-m"] = _task("task-m", "running")
        folder = self._output_dir("task-m")
        (folder / "manifest.json").write_text("{}")
        (folder / "manifest.abrm").write_bytes(b"meta")

        def tool_remove(repository, abr_path, name, timeout=None):
            for path in pathlib.Path(abr_path).glob(f"{name}*"):
                path.unlink()

        with patch("python.srv.services.backup_catalog.remove_disk_tool_backup", side_effect=tool_remove):
            backup_catalog.fail_interrupted_tasks()

        self.assertFalse(folder.exists())

    def test_discarding_reports_whether_everything_went(self) -> None:
        task = _task("task-r", "running")
        self._output_dir("task-r")
        with patch("python.srv.services.backup_catalog.list_disk_tool_backups", return_value={"01-disk.vmdk"}), patch(
            "python.srv.services.backup_catalog.remove_disk_tool_backup"
        ):
            self.assertTrue(backup_catalog.discard_unregistered_output(task))
        with patch("python.srv.services.backup_catalog.list_disk_tool_backups", return_value={"01-disk.vmdk"}), patch(
            "python.srv.services.backup_catalog.remove_disk_tool_backup", side_effect=RuntimeError("busy")
        ):
            self.assertFalse(backup_catalog.discard_unregistered_output(task))
        with patch("python.srv.services.backup_catalog.list_disk_tool_backups", side_effect=RuntimeError("cannot list")):
            self.assertFalse(backup_catalog.discard_unregistered_output(task))

    @patch("python.srv.services.backup_catalog.remove_disk_tool_backup")
    @patch("python.srv.services.backup_catalog.list_disk_tool_backups", return_value=set())
    def test_tasks_that_are_not_running_are_left_alone(self, list_mock, remove_mock) -> None:
        for status in ("completed", "failed", "stopped", "queued"):
            TASKS[f"task-{status}"] = _task(f"task-{status}", status)

        abandoned = backup_catalog.fail_interrupted_tasks()

        self.assertEqual(abandoned, 0)
        self.assertEqual({task["status"] for task in TASKS.values()},
                         {"completed", "failed", "stopped", "queued"})
        remove_mock.assert_not_called()

    @patch("python.srv.services.backup_catalog.remove_disk_tool_backup")
    @patch("python.srv.services.backup_catalog.list_disk_tool_backups", return_value={"01-disk.vmdk"})
    def test_output_a_restore_point_already_references_is_kept(self, list_mock, remove_mock) -> None:
        TASKS["task-b"] = _task("task-b", "running")
        folder = self._output_dir("task-b")
        BACKUPS["point-1"] = {
            "id": "point-1",
            "vm_id": "vm-1",
            "vm_name": "web01",
            "artifact": {
                "manifest_path": str(folder / "manifest.json"),
                "disks": [{"abr_path": str(folder)}],
            },
        }

        abandoned = backup_catalog.fail_interrupted_tasks()

        self.assertEqual(abandoned, 1)
        self.assertEqual(TASKS["task-b"]["status"], "failed")
        remove_mock.assert_not_called()
        list_mock.assert_not_called()

    @patch("python.srv.services.backup_catalog.remove_disk_tool_backup")
    @patch("python.srv.services.backup_catalog.list_disk_tool_backups", side_effect=RuntimeError("offline"))
    def test_a_repository_that_cannot_be_listed_still_fails_the_task(self, list_mock, remove_mock) -> None:
        TASKS["task-c"] = _task("task-c", "running")

        abandoned = backup_catalog.fail_interrupted_tasks()

        self.assertEqual(abandoned, 1)
        self.assertEqual(TASKS["task-c"]["status"], "failed")
        remove_mock.assert_not_called()

    @patch("python.srv.services.backup_catalog.remove_disk_tool_backup")
    @patch("python.srv.services.backup_catalog.list_disk_tool_backups", return_value={"01-disk.vmdk"})
    def test_an_s3_repository_is_swept_by_its_prefix(self, list_mock, remove_mock) -> None:
        REPOSITORIES[REPO_ID] = {
            "id": REPO_ID,
            "name": "S3",
            "type": "s3",
            "metadata": {"s3": {"bucket": "abr-dev", "prefix": "chains", **S3_KEYS}},
        }
        TASKS["task-d"] = _task("task-d", "running")

        backup_catalog.fail_interrupted_tasks()

        self.assertEqual(list_mock.call_args.args[1], "chains/job-1/vm-1/task-d")
        self.assertEqual(remove_mock.call_args.args[1], "chains/job-1/vm-1/task-d")

    @patch("python.srv.services.backup_catalog.remove_disk_tool_backup")
    @patch("python.srv.services.backup_catalog.list_disk_tool_backups", return_value={"01-disk.vmdk"})
    def test_an_s3_disk_whose_upload_was_cut_is_removed_by_the_name_the_session_recorded(self, list_mock, remove_mock) -> None:
        REPOSITORIES[REPO_ID] = {
            "id": REPO_ID,
            "name": "S3",
            "type": "s3",
            "metadata": {"s3": {"bucket": "abr-dev", "prefix": "chains", **S3_KEYS}},
        }
        TASKS["task-u"] = {**_task("task-u", "running"), "result": {"written_backup_names": ["01-disk.vmdk", "02-disk.vmdk", "../x", "a/b", ""]}}

        backup_catalog.fail_interrupted_tasks()

        self.assertEqual(_removed_names(remove_mock), ["01-disk.vmdk", "02-disk.vmdk", "manifest"])
        self.assertEqual({call.args[1] for call in remove_mock.call_args_list}, {"chains/job-1/vm-1/task-u"})
        self.assertEqual(TASKS["task-u"]["status"], "failed")
        self.assertEqual(TASKS["task-u"]["result"]["message"], backup_catalog.INTERRUPTED_DISCARDED)

    @patch("python.srv.services.backup_catalog.remove_disk_tool_backup", side_effect=RuntimeError("upload not aborted"))
    @patch("python.srv.services.backup_catalog.list_disk_tool_backups", return_value=set())
    def test_an_s3_upload_that_could_not_be_removed_is_named_with_its_place(self, list_mock, remove_mock) -> None:
        REPOSITORIES[REPO_ID] = {
            "id": REPO_ID,
            "name": "S3",
            "type": "s3",
            "metadata": {"s3": {"bucket": "abr-dev", "prefix": "chains", **S3_KEYS}},
        }
        TASKS["task-v"] = {**_task("task-v", "running"), "result": {"written_backup_names": ["01-disk.vmdk"]}}

        with self.assertLogs(backup_catalog.logger, "WARNING"):
            backup_catalog.fail_interrupted_tasks()

        message = (
            "The server stopped while this task was running, so it was abandoned; some of what it had written could not be "
            "removed from chains/job-1/vm-1/task-v in bucket abr-dev (see the server log)"
        )
        self.assertEqual(TASKS["task-v"]["result"]["message"], message)
        self.assertIn(message, [entry["message"] for entry in TASKS["task-v"]["logs"]])

    @patch("python.srv.services.backup_catalog.remove_disk_tool_backup")
    @patch("python.srv.services.backup_catalog.list_disk_tool_backups", return_value={"01-disk.vmdk"})
    def test_a_local_session_removes_only_what_the_tool_lists(self, list_mock, remove_mock) -> None:
        TASKS["task-w"] = {**_task("task-w", "running"), "result": {"written_backup_names": ["01-disk.vmdk", "02-disk.vmdk"]}}
        self._output_dir("task-w")

        backup_catalog.fail_interrupted_tasks()

        self.assertEqual(_removed_names(remove_mock), ["01-disk.vmdk", "manifest"])

    @patch("python.srv.services.backup_catalog.list_disk_tool_backups", return_value={"01-disk.vmdk"})
    def test_a_local_disk_whose_tool_was_killed_is_removed_by_the_name_the_session_recorded(self, list_mock) -> None:
        recorded = ["01-disk.vmdk", "02-disk.vmdk", "03-disk.vmdk", "04-disk.vmdk"]
        TASKS["task-k"] = {**_task("task-k", "running"), "result": {"written_backup_names": recorded}}
        folder = self._output_dir("task-k")
        # The tool lists a backup once it is complete: the second disk was being written, the third had only begun
        (folder / "02-disk.vmdk.abrd").write_bytes(b"a part of the data")
        (folder / "02-disk.vmdk.abri.tmp").write_bytes(b"")
        (folder / "03-disk.vmdk.abri.tmp").write_bytes(b"")
        removed = []

        def tool_remove(repository, abr_path, name, timeout=None):
            removed.append(name)
            for path in pathlib.Path(abr_path).glob(f"{name}.*"):
                path.unlink()

        with patch("python.srv.services.backup_catalog.remove_disk_tool_backup", side_effect=tool_remove):
            backup_catalog.fail_interrupted_tasks()

        self.assertEqual(removed, ["01-disk.vmdk", "02-disk.vmdk", "03-disk.vmdk", "manifest"])
        self.assertFalse(folder.exists())
        self.assertEqual(TASKS["task-k"]["result"]["message"], backup_catalog.INTERRUPTED_DISCARDED)

    @patch("python.srv.services.backup_catalog.remove_disk_tool_backup")
    @patch("python.srv.services.backup_catalog.list_disk_tool_backups", side_effect=RuntimeError("Directory does not exist"))
    def test_sessions_that_wrote_nothing_keep_the_discarded_message_when_listing_fails(self, list_mock, remove_mock) -> None:
        TASKS["task-r"] = {**_task("task-r", "running"), "task_type": "restore"}
        TASKS["task-f"] = {**_task("task-f", "running"), "task_type": "verify"}
        TASKS["task-n"] = _task("task-n", "running")

        backup_catalog.fail_interrupted_tasks()

        for task_id in ("task-r", "task-f", "task-n"):
            self.assertEqual(TASKS[task_id]["result"]["message"], backup_catalog.INTERRUPTED_DISCARDED)
            self.assertFalse(any(entry["level"] == "warn" for entry in TASKS[task_id].get("logs") or []))

    @patch("python.srv.services.backup_catalog.remove_disk_tool_backup")
    @patch("python.srv.services.backup_catalog.list_disk_tool_backups", side_effect=RuntimeError("offline"))
    def test_a_local_folder_left_behind_is_named(self, list_mock, remove_mock) -> None:
        TASKS["task-l"] = _task("task-l", "running")
        folder = self._output_dir("task-l")

        with self.assertLogs(backup_catalog.logger, "WARNING"):
            backup_catalog.fail_interrupted_tasks()

        self.assertIn(f"could not be removed from {folder} (see the server log)", TASKS["task-l"]["result"]["message"])

    @patch("python.srv.services.backup_catalog.remove_disk_tool_backup")
    @patch("python.srv.services.backup_catalog.list_disk_tool_backups", return_value=set())
    def test_a_session_with_recorded_disks_reads_being_removed_until_the_sweep_ends(self, list_mock, remove_mock) -> None:
        REPOSITORIES[REPO_ID] = {
            "id": REPO_ID,
            "name": "S3",
            "type": "s3",
            "metadata": {"s3": {"bucket": "abr-dev", "prefix": "chains", **S3_KEYS}},
        }
        TASKS["task-p"] = {**_task("task-p", "running"), "result": {"written_backup_names": ["01-disk.vmdk"]}}
        seen: list[str] = []

        def _sweep(tasks):
            seen.append(TASKS["task-p"]["result"]["message"])
            backup_catalog._sweep_interrupted_tasks(tasks)

        self._sweep_now.side_effect = _sweep
        backup_catalog.fail_interrupted_tasks()

        self.assertEqual(seen, ["The server stopped while this task was running, so it was abandoned; what it had written is being removed"])
        self.assertEqual(TASKS["task-p"]["result"]["message"], backup_catalog.INTERRUPTED_DISCARDED)

    @patch("python.srv.services.backup_catalog.release_task_access_lock")
    @patch("python.srv.services.backup_catalog.remove_disk_tool_backup", side_effect=RuntimeError("offline"))
    @patch("python.srv.services.backup_catalog.list_disk_tool_backups", return_value=set())
    def test_a_failing_outcome_note_does_not_stop_the_sweep(self, list_mock, remove_mock, release_mock) -> None:
        REPOSITORIES[REPO_ID] = {
            "id": REPO_ID,
            "name": "S3",
            "type": "s3",
            "metadata": {"s3": {"bucket": "abr-dev", "prefix": "chains", **S3_KEYS}},
        }
        TASKS["task-x"] = {**_task("task-x", "running"), "result": {"written_backup_names": ["01-disk.vmdk"]}}
        TASKS["task-y"] = {**_task("task-y", "running"), "result": {"written_backup_names": ["01-disk.vmdk"]}}

        with (
            patch("python.srv.services.backup_catalog._note_interrupted_outcome", side_effect=RuntimeError("db down")),
            self.assertLogs(backup_catalog.logger, "WARNING"),
        ):
            backup_catalog._sweep_interrupted_tasks([dict(TASKS["task-x"]), dict(TASKS["task-y"])])

        self.assertEqual(release_mock.call_count, 2)

    @patch("python.srv.services.backup_catalog.remove_disk_tool_backup", side_effect=RuntimeError("object is locked"))
    @patch("python.srv.services.backup_catalog.list_disk_tool_backups", return_value={"01-disk.vmdk", "02-disk.vmdk"})
    def test_output_that_cannot_be_removed_still_fails_the_task(self, list_mock, remove_mock) -> None:
        TASKS["task-e"] = _task("task-e", "running")
        self._output_dir("task-e")

        abandoned = backup_catalog.fail_interrupted_tasks()

        self.assertEqual(abandoned, 1)
        self.assertEqual(TASKS["task-e"]["status"], "failed")
        self.assertEqual(len(_removed_names(remove_mock)), 3)
        self.assertEqual(_removed_names(remove_mock)[-1], "manifest")

    def test_a_slow_sweep_does_not_hold_up_the_caller(self) -> None:
        self._sweep_now.side_effect = self._real_sweep_spawn
        release = threading.Event()
        entered = threading.Event()

        def _slow(*args, **kwargs):
            entered.set()
            release.wait(10)
            return {"01-disk.vmdk"}

        TASKS["task-f"] = _task("task-f", "running")
        with patch("python.srv.services.backup_catalog.list_disk_tool_backups", side_effect=_slow), \
                patch("python.srv.services.backup_catalog.remove_disk_tool_backup"):
            started = time.monotonic()
            abandoned = backup_catalog.fail_interrupted_tasks()
            elapsed = time.monotonic() - started
            self.assertTrue(entered.wait(5))
            release.set()
            for thread in threading.enumerate():
                if thread.name == "interrupted-task-sweep":
                    thread.join(5)

        self.assertEqual(abandoned, 1)
        self.assertEqual(TASKS["task-f"]["status"], "failed")
        self.assertLess(elapsed, 2)


class InterruptedBackupSnapshotTests(SweepTestCase):
    @staticmethod
    def _running_with_snapshot(task_id: str, name: str = "FullBackup_1790942477") -> dict:
        task = _task(task_id, "running")
        task["result"] = {
            "stage": "transfer",
            "progress": 44,
            "message": "Backing up disk 1/2",
            "backup_snapshot": {"vm_name": "web01", "name": name},
        }
        return task

    @patch("python.srv.services.backup_catalog.remove_disk_tool_backup")
    @patch("python.srv.services.backup_catalog.list_disk_tool_backups", return_value={"01-disk.vmdk"})
    def test_the_snapshot_an_abandoned_backup_left_is_removed_at_startup(self, list_mock, remove_mock) -> None:
        TASKS["task-s1"] = self._running_with_snapshot("task-s1")
        self._output_dir("task-s1")

        abandoned = backup_catalog.fail_interrupted_tasks()

        self.assertEqual(abandoned, 1)
        self.assertEqual(self.node.removed, [("web01", "FullBackup_1790942477")])
        self.assertEqual(TASKS["task-s1"]["status"], "failed")
        self.assertEqual(TASKS["task-s1"]["result"]["failure_kind"], "interrupted")
        self.assertNotIn("backup_snapshot", TASKS["task-s1"]["result"])
        self.assertEqual(_removed_names(remove_mock), ["01-disk.vmdk", "manifest"])

    @patch("python.srv.services.backup_catalog.remove_disk_tool_backup")
    @patch("python.srv.services.backup_catalog.list_disk_tool_backups", return_value={"01-disk.vmdk"})
    def test_the_snapshot_is_removed_from_the_vm_the_session_noted_and_not_from_its_namesake(self, list_mock, remove_mock) -> None:
        TASKS["task-s9"] = self._running_with_snapshot("task-s9")
        TASKS["task-s9"]["result"]["backup_snapshot"]["vm_moref"] = "vm-42"
        self._output_dir("task-s9")

        backup_catalog.fail_interrupted_tasks()

        self.assertEqual(self.node.calls, [("use", "vm-42"), ("wait", "web01"), ("remove", "web01")])
        self.assertNotIn("backup_snapshot", TASKS["task-s9"]["result"])

    @patch("python.srv.services.backup_catalog.remove_disk_tool_backup")
    @patch("python.srv.services.backup_catalog.list_disk_tool_backups", return_value={"01-disk.vmdk"})
    def test_removing_an_abandoned_backups_snapshot_consolidates_the_vm(self, list_mock, remove_mock) -> None:
        TASKS["task-c1"] = self._running_with_snapshot("task-c1")
        self._output_dir("task-c1")

        backup_catalog.fail_interrupted_tasks()

        self.assertEqual(self.node.consolidations, ["web01"])
        self.assertNotIn("backup_snapshot", TASKS["task-c1"]["result"])

    @patch("python.srv.services.backup_catalog.remove_disk_tool_backup")
    @patch("python.srv.services.backup_catalog.list_disk_tool_backups", return_value={"01-disk.vmdk"})
    def test_a_consolidation_that_fails_at_startup_is_logged_and_the_snapshot_still_counts_as_removed(
        self, list_mock, remove_mock
    ) -> None:
        self.node.raise_on_consolidate = RuntimeError("Unable to access file since it is locked")
        TASKS["task-c2"] = self._running_with_snapshot("task-c2")
        self._output_dir("task-c2")

        with self.assertLogs("python.srv.services.backup_catalog", level="WARNING") as logs:
            backup_catalog.fail_interrupted_tasks()

        self.assertIn("needs disk consolidation", "\n".join(logs.output))
        self.assertNotIn("backup_snapshot", TASKS["task-c2"]["result"])

    @patch("python.srv.services.backup_catalog.remove_disk_tool_backup")
    @patch("python.srv.services.backup_catalog.list_disk_tool_backups", return_value={"01-disk.vmdk"})
    def test_a_snapshot_that_could_not_be_removed_is_not_consolidated(self, list_mock, remove_mock) -> None:
        self.node.raise_on_remove = RuntimeError("vCenter is still booting")
        TASKS["task-c3"] = self._running_with_snapshot("task-c3")
        self._output_dir("task-c3")

        backup_catalog.fail_interrupted_tasks()

        self.assertEqual(self.node.consolidations, [])

    @patch("python.srv.services.backup_catalog.remove_disk_tool_backup")
    @patch("python.srv.services.backup_catalog.list_disk_tool_backups", return_value={"01-disk.vmdk"})
    def test_a_snapshot_that_cannot_be_removed_yet_is_kept_for_the_next_backup(self, list_mock, remove_mock) -> None:
        self.node.raise_on_remove = RuntimeError("vCenter is still booting")
        TASKS["task-s2"] = self._running_with_snapshot("task-s2")
        self._output_dir("task-s2")

        abandoned = backup_catalog.fail_interrupted_tasks()

        self.assertEqual(abandoned, 1)
        self.assertEqual(TASKS["task-s2"]["status"], "failed")
        self.assertEqual(
            TASKS["task-s2"]["result"]["backup_snapshot"],
            {"vm_name": "web01", "name": "FullBackup_1790942477"},
        )
        self.assertEqual(_removed_names(remove_mock), ["01-disk.vmdk", "manifest"])
        self.assertEqual(
            backup_catalog.stranded_backup_snapshots(HV_ID, "web01"),
            [("task-s2", "FullBackup_1790942477")],
        )

    @patch("python.srv.services.backup_catalog.remove_disk_tool_backup")
    @patch("python.srv.services.backup_catalog.list_disk_tool_backups", return_value=set())
    def test_a_backup_that_recorded_no_snapshot_never_reaches_the_hypervisor(self, list_mock, remove_mock) -> None:
        TASKS["task-s3"] = _task("task-s3", "running")

        backup_catalog.fail_interrupted_tasks()

        self.build_plugin.assert_not_called()
        self.assertEqual(self.node.removed, [])

    @patch("python.srv.services.backup_catalog.remove_disk_tool_backup")
    @patch("python.srv.services.backup_catalog.list_disk_tool_backups", return_value={"01-disk.vmdk"})
    def test_a_hypervisor_that_is_gone_leaves_the_snapshot_recorded(self, list_mock, remove_mock) -> None:
        HYPERVISORS.clear()
        TASKS["task-s4"] = self._running_with_snapshot("task-s4")
        self._output_dir("task-s4")

        abandoned = backup_catalog.fail_interrupted_tasks()

        self.assertEqual(abandoned, 1)
        self.build_plugin.assert_not_called()
        self.assertIn("backup_snapshot", TASKS["task-s4"]["result"])
        self.assertEqual(_removed_names(remove_mock), ["01-disk.vmdk", "manifest"])

    @patch("python.srv.services.backup_catalog.remove_disk_tool_backup")
    @patch("python.srv.services.backup_catalog.list_disk_tool_backups", return_value=set())
    def test_a_snapshot_still_being_created_is_waited_for_before_it_is_removed(self, list_mock, remove_mock) -> None:
        TASKS["task-w1"] = self._running_with_snapshot("task-w1")

        backup_catalog.fail_interrupted_tasks()

        self.assertEqual(self.node.calls, [("wait", "web01"), ("remove", "web01")])
        self.assertNotIn("backup_snapshot", TASKS["task-w1"]["result"])
        self.assertNotIn("warnings", TASKS["task-w1"])

    @patch("python.srv.services.backup_catalog.remove_disk_tool_backup")
    @patch("python.srv.services.backup_catalog.list_disk_tool_backups", return_value=set())
    def test_a_snapshot_that_cannot_be_removed_is_named_in_the_failed_session(self, list_mock, remove_mock) -> None:
        self.node.raise_on_remove = RuntimeError("vCenter is still booting.")
        TASKS["task-w2"] = self._running_with_snapshot("task-w2")

        backup_catalog.fail_interrupted_tasks()

        message = (
            "Backup snapshot FullBackup_1790942477 of VM web01 could not be removed after the server restart: "
            "vCenter is still booting. The next backup of this VM removes it"
        )
        self.assertEqual(
            TASKS["task-w2"]["warnings"],
            [{"code": "snapshot_left", "message": message, "vm_name": "web01", "snapshot_name": "FullBackup_1790942477"}],
        )
        self.assertIn(("warn", message), [(entry["level"], entry["message"]) for entry in TASKS["task-w2"]["logs"]])
        self.assertEqual(TASKS["task-w2"]["status"], "failed")

    @patch("python.srv.services.backup_catalog.remove_disk_tool_backup")
    @patch("python.srv.services.backup_catalog.list_disk_tool_backups", return_value=set())
    def test_a_creation_that_does_not_finish_in_time_keeps_the_snapshot_and_names_it(self, list_mock, remove_mock) -> None:
        self.node.raise_on_wait = RuntimeError("vCenter is still creating a snapshot of VM 'web01'")
        TASKS["task-w3"] = self._running_with_snapshot("task-w3")

        backup_catalog.fail_interrupted_tasks()

        self.assertEqual(self.node.removed, [])
        self.assertIn("backup_snapshot", TASKS["task-w3"]["result"])
        self.assertIn("still creating a snapshot", TASKS["task-w3"]["warnings"][0]["message"])

    @patch("python.srv.services.backup_catalog.remove_disk_tool_backup")
    @patch("python.srv.services.backup_catalog.list_disk_tool_backups", return_value=set())
    def test_a_snapshot_on_a_hypervisor_that_is_gone_is_named_in_the_failed_session(self, list_mock, remove_mock) -> None:
        HYPERVISORS.clear()
        TASKS["task-w4"] = self._running_with_snapshot("task-w4")

        backup_catalog.fail_interrupted_tasks()

        self.assertEqual(
            TASKS["task-w4"]["warnings"][0]["message"],
            "Backup snapshot FullBackup_1790942477 of VM web01 could not be removed after the server restart: "
            "its hypervisor is no longer registered, so remove the snapshot by hand",
        )

    @patch("python.srv.services.backup_catalog.remove_disk_tool_backup")
    @patch("python.srv.services.backup_catalog.list_disk_tool_backups", return_value={"01-disk.vmdk"})
    def test_each_abandoned_backup_gets_its_own_snapshot_removed(self, list_mock, remove_mock) -> None:
        TASKS["task-s5"] = self._running_with_snapshot("task-s5", "FullBackup_1")
        TASKS["task-s6"] = self._running_with_snapshot("task-s6", "FullBackup_2")
        self._output_dir("task-s5")
        self._output_dir("task-s6")

        abandoned = backup_catalog.fail_interrupted_tasks()

        self.assertEqual(abandoned, 2)
        self.assertEqual(
            sorted(name for _vm, name in self.node.removed),
            ["FullBackup_1", "FullBackup_2"],
        )

    def test_only_snapshots_of_the_same_vm_and_hypervisor_are_offered_to_a_backup(self) -> None:
        TASKS["task-done"] = self._running_with_snapshot("task-done", "FullBackup_mine")
        TASKS["task-done"]["status"] = "failed"
        TASKS["task-live"] = self._running_with_snapshot("task-live", "FullBackup_live")
        other_vm = self._running_with_snapshot("task-other-vm", "FullBackup_other")
        other_vm["status"] = "failed"
        other_vm["result"]["backup_snapshot"]["vm_name"] = "db01"
        TASKS["task-other-vm"] = other_vm
        other_hv = self._running_with_snapshot("task-other-hv", "FullBackup_hv")
        other_hv["status"] = "failed"
        other_hv["hypervisor_id"] = "hv-2"
        TASKS["task-other-hv"] = other_hv

        self.assertEqual(
            backup_catalog.stranded_backup_snapshots(HV_ID, "web01"),
            [("task-done", "FullBackup_mine")],
        )
        self.assertEqual(
            backup_catalog.stranded_backup_snapshots(HV_ID, "web01", exclude_task_id="task-done"),
            [],
        )

    def test_forgetting_a_snapshot_leaves_the_rest_of_the_result_alone(self) -> None:
        TASKS["task-s7"] = self._running_with_snapshot("task-s7")

        backup_catalog.forget_task_backup_snapshot("task-s7")

        self.assertNotIn("backup_snapshot", TASKS["task-s7"]["result"])
        self.assertEqual(TASKS["task-s7"]["result"]["progress"], 44)
        backup_catalog.forget_task_backup_snapshot("task-s7")
        backup_catalog.forget_task_backup_snapshot("no-such-task")


class AccessLockReleaseTests(SweepTestCase):
    def _with_lock(self, task_id: str, status: str, **parameters) -> dict:
        task = _task(task_id, status, **parameters)
        task["access_lock"] = {"vm_name": "web01", "vm_moref": "vm-42"}
        return task

    def _messages(self, task_id: str) -> list[tuple[str, str]]:
        return [(entry["level"], entry["message"]) for entry in TASKS[task_id].get("logs") or []]

    @patch("python.srv.services.backup_catalog.remove_disk_tool_backup")
    @patch("python.srv.services.backup_catalog.list_disk_tool_backups", return_value=set())
    def test_the_relocation_block_an_abandoned_backup_left_is_lifted_at_startup(self, list_mock, remove_mock) -> None:
        TASKS["task-l1"] = self._with_lock("task-l1", "running")

        backup_catalog.fail_interrupted_tasks()

        self.assertEqual(self.node.lock_releases, [("web01", "vm-42")])
        self.assertIsNone(TASKS["task-l1"]["access_lock"])
        self.assertEqual(TASKS["task-l1"]["status"], "failed")
        self.assertIn("Lifted the block on relocating VM web01", self._messages("task-l1")[-1][1])

    def test_a_lock_record_on_a_direct_esxi_host_is_dropped_without_a_warning(self) -> None:
        from python.srv.plugins.vcenter.vcenter import VCenterNode

        class _DirectEsxiNode(VCenterNode):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def _enable_methods(self, entity, methods):
                raise AssertionError("EnableMethods must not be sent to an ESXi host")

        esxi = _DirectEsxiNode("esxi.local", "root", "secret")
        esxi.si = types.SimpleNamespace(RetrieveContent=lambda: types.SimpleNamespace(about=types.SimpleNamespace(apiType="HostAgent")))
        esxi._vm_holding_access_lock = lambda vm_name, vm_moref: types.SimpleNamespace(
            disabledMethod=["CloneVM_Task", "MigrateVM_Task", "RelocateVM_Task"]
        )
        self.build_plugin.return_value = esxi
        TASKS["task-e1"] = self._with_lock("task-e1", "completed")

        self.assertEqual(backup_catalog.release_pending_access_locks(), 0)

        self.assertIsNone(TASKS["task-e1"]["access_lock"])
        self.assertFalse([message for level, message in self._messages("task-e1") if level == "warn"])
        self.assertFalse(TASKS["task-e1"].get("warnings"))
        self.assertEqual(backup_catalog.release_pending_access_locks(), 0)

    @patch("python.srv.services.backup_catalog.remove_disk_tool_backup")
    @patch("python.srv.services.backup_catalog.list_disk_tool_backups", return_value=set())
    def test_a_block_that_cannot_be_lifted_yet_is_reported_once_and_retried_until_it_is(self, list_mock, remove_mock) -> None:
        self.node.raise_on_release = RuntimeError("vCenter is unreachable")
        TASKS["task-l2"] = self._with_lock("task-l2", "running")

        backup_catalog.fail_interrupted_tasks()
        self.assertEqual(backup_catalog.release_pending_access_locks(), 0)

        self.assertEqual(len(self.node.lock_releases), 2)
        self.assertTrue(TASKS["task-l2"]["access_lock"]["retry_noted"])
        warnings = [message for level, message in self._messages("task-l2") if level == "warn"]
        self.assertEqual(len(warnings), 1)
        self.assertIn("vCenter is unreachable", warnings[0])
        self.assertIn("keeps retrying", warnings[0])
        self.assertEqual([warning["message"] for warning in TASKS["task-l2"]["warnings"]], warnings)

        self.node.raise_on_release = None
        self.assertEqual(backup_catalog.release_pending_access_locks(), 1)

        self.assertIsNone(TASKS["task-l2"]["access_lock"])
        self.assertIn("Lifted the block on relocating VM web01", self._messages("task-l2")[-1][1])
        self.assertEqual(backup_catalog.release_pending_access_locks(), 0)
        self.assertEqual(len(self.node.lock_releases), 3)

    def test_the_retry_leaves_the_blocks_of_sessions_still_in_progress_alone(self) -> None:
        for status in ("queued", "running", "stopping"):
            TASKS[f"task-{status}"] = self._with_lock(f"task-{status}", status)

        self.assertEqual(backup_catalog.release_pending_access_locks(), 0)

        self.build_plugin.assert_not_called()
        self.assertTrue(all("access_lock" in task for task in TASKS.values()))

    def test_the_retry_waits_while_another_session_works_on_the_vm(self) -> None:
        TASKS["task-l3"] = self._with_lock("task-l3", "failed")
        TASKS["restore-1"] = {
            "id": "restore-1",
            "task_type": "restore",
            "status": "running",
            "hypervisor_id": HV_ID,
            "parameters": {"target_vm_name": "web01"},
        }

        self.assertEqual(backup_catalog.release_pending_access_locks(), 0)
        self.build_plugin.assert_not_called()
        self.assertIn("access_lock", TASKS["task-l3"])

        TASKS["restore-1"]["status"] = "completed"
        self.assertEqual(backup_catalog.release_pending_access_locks(), 1)
        self.assertIsNone(TASKS["task-l3"]["access_lock"])

    def test_a_vm_that_carries_no_block_is_forgotten_without_a_log_line(self) -> None:
        self.node.lock_held = False
        TASKS["task-l4"] = self._with_lock("task-l4", "failed")

        self.assertEqual(backup_catalog.release_pending_access_locks(), 0)

        self.assertEqual(self.node.lock_releases, [("web01", "vm-42")])
        self.assertIsNone(TASKS["task-l4"]["access_lock"])
        self.assertEqual(self._messages("task-l4"), [])

    def test_a_hypervisor_that_is_gone_forgets_the_block(self) -> None:
        HYPERVISORS.clear()
        TASKS["task-l5"] = self._with_lock("task-l5", "failed")

        self.assertEqual(backup_catalog.release_pending_access_locks(), 0)

        self.build_plugin.assert_not_called()
        self.assertIsNone(TASKS["task-l5"]["access_lock"])

    def test_another_vm_or_hypervisor_does_not_count_as_in_use(self) -> None:
        TASKS["other-vm"] = {"id": "other-vm", "status": "running", "hypervisor_id": HV_ID, "parameters": {"vm_name": "db01"}}
        TASKS["other-hv"] = {"id": "other-hv", "status": "running", "hypervisor_id": "hv-2", "parameters": {"vm_name": "web01"}}
        TASKS["mine"] = {"id": "mine", "status": "running", "hypervisor_id": HV_ID, "parameters": {"vm_name": "web01"}}

        self.assertFalse(backup_catalog.vm_in_use_by_another_task(HV_ID, "web01", exclude_task_id="mine"))
        self.assertTrue(backup_catalog.vm_in_use_by_another_task(HV_ID, "web01"))

    def test_the_replica_a_replication_works_on_counts_as_in_use(self) -> None:
        TASKS["copying"] = {"id": "copying", "status": "running", "hypervisor_id": HV_ID, "parameters": {"vm_name": "web01", "replica_name": "web01-dr"}}

        self.assertTrue(backup_catalog.vm_in_use_by_another_task(HV_ID, "web01-dr"))
        self.assertFalse(backup_catalog.vm_in_use_by_another_task("hv-2", "web01-dr"))

    def test_a_vcenter_that_cannot_be_reached_is_named_in_the_message(self) -> None:
        self.assertEqual(
            backup_catalog.access_lock_failure_reason("vc.local", OSError(22, "Invalid argument")),
            "vCenter vc.local cannot be reached ([Errno 22] Invalid argument)",
        )
        self.assertEqual(
            backup_catalog.access_lock_failure_reason("vc.local", RuntimeError("Permission denied")),
            "Permission denied",
        )

    def test_an_esxi_host_that_cannot_be_reached_is_named_as_one(self) -> None:
        self.assertEqual(
            backup_catalog.access_lock_failure_reason("esx.local", OSError(110, "Connection timed out"), "ESXi host"),
            "ESXi host esx.local cannot be reached ([Errno 110] Connection timed out)",
        )

    def test_the_retry_names_the_endpoint_the_backup_recorded(self) -> None:
        self.node.raise_on_release = OSError(110, "Connection timed out")
        TASKS["task-l7"] = self._with_lock("task-l7", "failed")
        TASKS["task-l7"]["access_lock"]["endpoint"] = "ESXi host"

        backup_catalog.release_pending_access_locks()

        warnings = [message for level, message in self._messages("task-l7") if level == "warn"]
        self.assertEqual(len(warnings), 1)
        self.assertIn("ESXi host ", warnings[0])
        self.assertIn("cannot be reached ([Errno 110] Connection timed out)", warnings[0])
        self.assertNotIn("vCenter ", warnings[0])

    def test_a_cleared_record_is_written_as_none_so_a_restart_does_not_bring_it_back(self) -> None:
        TASKS["task-l6"] = self._with_lock("task-l6", "failed")
        with patch("python.srv.services.backup_catalog.persist_task", wraps=backup_catalog.persist_task) as persist:
            backup_catalog.release_pending_access_locks()
        self.assertIn("access_lock", persist.call_args.args[0])
        self.assertIsNone(persist.call_args.args[0]["access_lock"])


class InterruptedHyperVBackupTests(SweepTestCase):
    def setUp(self) -> None:
        super().setUp()
        HYPERVISORS[HV_ID] = {"id": HV_ID, "kind": "hyper-v", "metadata": {"host": "hv.local", "credentials": {}}}
        (pathlib.Path(self._root) / ".abr-catalog").mkdir()
        self.enterContext(patch("python.srv.services.backup_catalog.list_disk_tool_backups", return_value=set()))
        self.enterContext(patch("python.srv.services.backup_catalog.remove_disk_tool_backup"))
        self.ended: list[str] = []

        def end(task_id, hypervisor):
            self.node.calls.append(("end", task_id))
            self.ended.append(hypervisor["id"])
            return ["abr-vhdx-tool (process 784, started 2026-12-15T15:25:36) on hv-node-01"], []

        self.end = self.enterContext(patch.object(backup_catalog, "_end_session_tool", side_effect=end))

    def _running(self, task_id: str) -> pathlib.Path:
        TASKS[task_id] = _task(task_id, "running")
        TASKS[task_id]["result"] = {"backup_snapshot": {"vm_name": "web01", "name": "checkpoint-1"}}
        folder = self._output_dir(task_id)
        (folder / "01-web01.vhdx.abrd").write_bytes(b"data")
        return folder

    def _log(self, task_id: str) -> list[str]:
        return [line["message"] for line in TASKS[task_id].get("logs") or []]

    def test_until_the_sweep_is_done_the_session_says_its_output_is_being_removed(self) -> None:
        self._running("hv-a")
        self._sweep_now.side_effect = None

        backup_catalog.fail_interrupted_tasks()

        self.assertEqual(
            TASKS["hv-a"]["result"]["message"],
            "The server stopped while this task was running, so it was abandoned; what it had written is being removed",
        )

    def test_a_session_a_restore_point_already_uses_keeps_its_folder_and_no_tool_is_ended(self) -> None:
        folder = self._running("hv-reg")
        BACKUPS["point-1"] = {"id": "point-1", "vm_id": "vm-1", "artifact": {"disks": [{"abr_path": str(folder)}]}}

        backup_catalog.fail_interrupted_tasks()

        self.end.assert_not_called()
        self.assertTrue(folder.exists())
        self.assertEqual(TASKS["hv-reg"]["result"]["message"], backup_catalog.INTERRUPTED_DISCARDED)

    def test_a_share_that_is_not_mounted_yet_is_not_taken_for_a_removed_folder(self) -> None:
        folder = self._running("hv-mnt")
        (pathlib.Path(self._root) / ".abr-catalog").rmdir()

        with patch.object(backup_catalog.shutil, "rmtree") as rmtree, self.assertLogs(backup_catalog.logger, "WARNING"):
            backup_catalog.fail_interrupted_tasks()

        rmtree.assert_not_called()
        reason = f"{pathlib.Path(self._root).resolve()} has no .abr-catalog folder, so the repository's share may not be mounted there"
        self.assertEqual(TASKS["hv-mnt"]["result"]["left_session_data"]["reason"], reason)
        self.assertEqual(
            TASKS["hv-mnt"]["result"]["message"],
            f"The server stopped while this task was running, so it was abandoned; what it had written was left in {folder}: "
            f"{reason}. The next backup of this job removes it",
        )

    def test_a_session_without_a_job_is_not_promised_to_the_next_backup(self) -> None:
        folder = self._running("hv-nojob")
        TASKS["hv-nojob"]["job_id"] = None
        busy = OSError(errno.EBUSY, "Device or resource busy", f"{folder}/01-web01.vhdx.abrd")

        with (
            patch.object(backup_catalog, "_interrupted_task_output_location", return_value=(REPOSITORIES[REPO_ID], str(folder))),
            patch.object(backup_catalog.shutil, "rmtree", side_effect=busy),
            patch.dict("os.environ", {"ALTASTOR_HYPERV_DISCARD_RETRY_SECONDS": "0"}),
            self.assertLogs(backup_catalog.logger, "WARNING"),
        ):
            backup_catalog.fail_interrupted_tasks()

        self.assertTrue(TASKS["hv-nojob"]["result"]["message"].endswith(". Remove it by hand"))
        self.assertNotIn("left_session_data", TASKS["hv-nojob"]["result"])

    def test_a_folder_outside_the_repository_is_named_and_never_removed(self) -> None:
        self._running("hv-out")
        outside = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())) / "hv-out"
        outside.mkdir()
        (outside / "01-web01.vhdx.abrd").write_bytes(b"data")

        with patch.object(backup_catalog, "_interrupted_task_output_location", return_value=(REPOSITORIES[REPO_ID], str(outside))):
            backup_catalog.fail_interrupted_tasks()

        self.assertTrue(outside.exists())
        self.assertEqual(
            TASKS["hv-out"]["result"]["message"],
            f"The server stopped while this task was running, so it was abandoned; what it had written is in {outside}, "
            "outside repository Local, and was not removed",
        )
        self.assertNotIn("left_session_data", TASKS["hv-out"]["result"])

    def test_a_repository_removed_meanwhile_does_not_keep_saying_it_is_being_removed(self) -> None:
        self._running("hv-gone")
        self._sweep_now.side_effect = None
        backup_catalog.fail_interrupted_tasks()
        task = dict(TASKS["hv-gone"])
        REPOSITORIES.clear()

        backup_catalog._sweep_interrupted_tasks([task])

        self.assertEqual(
            TASKS["hv-gone"]["result"]["message"],
            "The server stopped while this task was running, so it was abandoned; its repository is no longer registered, "
            "so what it had written was not removed",
        )

    def test_the_tool_still_writing_is_ended_before_the_checkpoint_and_the_folder_goes(self) -> None:
        folder = self._running("hv-b")

        backup_catalog.fail_interrupted_tasks()

        self.assertEqual(self.node.calls, [("end", "hv-b"), ("wait", "web01"), ("remove", "web01")])
        self.assertEqual(self.ended, [HV_ID])
        self.assertFalse(folder.exists())
        self.assertFalse((pathlib.Path(self._root) / "job-1").exists())
        self.assertEqual(TASKS["hv-b"]["result"]["message"], backup_catalog.INTERRUPTED_DISCARDED)
        self.assertNotIn("left_session_data", TASKS["hv-b"]["result"])
        self.assertIn(
            "Ended abr-vhdx-tool (process 784, started 2026-12-15T15:25:36) on hv-node-01, which was still writing the "
            "backup of this session",
            self._log("hv-b"),
        )

    def test_files_the_host_still_holds_are_named_and_left_to_the_next_backup_of_the_job(self) -> None:
        folder = self._running("hv-c")

        busy = OSError(errno.EBUSY, "Device or resource busy", f"{folder}/01-web01.vhdx.abrd")
        with (
            patch.object(backup_catalog.shutil, "rmtree", side_effect=busy),
            patch.dict("os.environ", {"ALTASTOR_HYPERV_DISCARD_RETRY_SECONDS": "0"}),
            self.assertLogs(backup_catalog.logger, "WARNING"),
        ):
            backup_catalog.fail_interrupted_tasks()

        message = (
            f"The server stopped while this task was running, so it was abandoned; what it had written was left in {folder}: "
            f"Device or resource busy ({folder}/01-web01.vhdx.abrd). The next backup of this job removes it"
        )
        result = TASKS["hv-c"]["result"]
        self.assertEqual(result["message"], message)
        self.assertEqual(
            result["left_session_data"],
            {"path": str(folder), "repository_id": REPO_ID, "reason": f"Device or resource busy ({folder}/01-web01.vhdx.abrd)"},
        )
        self.assertEqual(TASKS["hv-c"]["warnings"][-1], {"code": "session_data_left", "message": message, "path": str(folder)})
        self.assertIn(message, self._log("hv-c"))
        self.assertEqual(backup_catalog.left_session_data("job-1", exclude_task_id="next"), [("hv-c", result["left_session_data"])])

    def test_hosts_that_cannot_be_reached_are_named_and_the_folder_still_goes(self) -> None:
        folder = self._running("hv-d")
        self.end.side_effect = None
        self.end.return_value = ([], ["hv-node-02 (connection refused)"])

        backup_catalog.fail_interrupted_tasks()

        self.assertIn("Could not look for abr-vhdx-tool of this session on hv-node-02 (connection refused)", self._log("hv-d"))
        self.assertFalse(folder.exists())

    def test_an_inventory_that_cannot_be_reached_is_named_and_the_folder_still_goes(self) -> None:
        folder = self._running("hv-e")
        self.end.side_effect = ConnectionError("hv.local:5986 refused the connection.")

        with self.assertLogs(backup_catalog.logger, "WARNING"):
            backup_catalog.fail_interrupted_tasks()

        self.assertIn(
            "Could not reach the Hyper-V hosts to end abr-vhdx-tool of this session: hv.local:5986 refused the connection",
            self._log("hv-e"),
        )
        self.assertFalse(folder.exists())

    def test_a_folder_that_cannot_be_settled_does_not_keep_saying_it_is_being_removed(self) -> None:
        self._running("hv-f")

        with (
            patch.object(backup_catalog, "_remove_session_folder", side_effect=RuntimeError("mount gone")),
            self.assertLogs(backup_catalog.logger, "ERROR"),
        ):
            backup_catalog.fail_interrupted_tasks()

        self.assertEqual(
            TASKS["hv-f"]["result"]["message"],
            "The server stopped while this task was running, so it was abandoned; what it had written could not be removed (mount gone)",
        )

    def test_an_s3_repository_is_swept_by_its_prefix_after_the_tool_is_ended(self) -> None:
        REPOSITORIES[REPO_ID] = {
            "id": REPO_ID,
            "name": "S3",
            "type": "s3",
            "metadata": {"s3": {"bucket": "b", "prefix": "p", **S3_KEYS}},
        }
        TASKS["hv-g"] = _task("hv-g", "running")

        with patch.object(backup_catalog, "_remove_session_folder") as remove:
            backup_catalog.fail_interrupted_tasks()

        remove.assert_not_called()
        self.assertEqual(self.node.calls, [("end", "hv-g")])
        self.assertEqual(TASKS["hv-g"]["result"]["message"], backup_catalog.INTERRUPTED_DISCARDED)

    def test_s3_objects_that_could_not_be_removed_are_not_called_discarded(self) -> None:
        REPOSITORIES[REPO_ID] = {
            "id": REPO_ID,
            "name": "S3",
            "type": "s3",
            "metadata": {"s3": {"bucket": "b", "prefix": "p", **S3_KEYS}},
        }
        TASKS["hv-h"] = _task("hv-h", "running")

        with (
            patch("python.srv.services.backup_catalog.list_disk_tool_backups", return_value={"01-web01.vhdx"}),
            patch("python.srv.services.backup_catalog.remove_disk_tool_backup", side_effect=RuntimeError("object is locked")),
            self.assertLogs(backup_catalog.logger, "WARNING"),
        ):
            backup_catalog.fail_interrupted_tasks()

        self.assertEqual(
            TASKS["hv-h"]["result"]["message"],
            "The server stopped while this task was running, so it was abandoned; some of what it had written could not be "
            "removed from p/job-1/vm-1/hv-h in bucket b (see the server log)",
        )

    def test_other_tasks_keep_their_own_sweep(self) -> None:
        TASKS["hv-restore"] = {**_task("hv-restore", "running"), "task_type": "restore"}
        HYPERVISORS["hv-vc"] = {"id": "hv-vc", "kind": "vcenter", "metadata": {}}
        TASKS["vc-backup"] = {**_task("vc-backup", "running"), "hypervisor_id": "hv-vc"}

        backup_catalog.fail_interrupted_tasks()

        self.end.assert_not_called()
        for task_id in ("hv-restore", "vc-backup"):
            self.assertEqual(TASKS[task_id]["result"]["message"], backup_catalog.INTERRUPTED_DISCARDED)


class SessionToolStopTests(unittest.TestCase):
    def node(self, answers):
        node = types.SimpleNamespace(nodes=list(answers), asked=[])

        def stop(name, paths):
            node.asked.append((name, paths))
            answer = answers[name]
            if isinstance(answer, Exception):
                raise answer
            return answer

        node.stop_disk_tool = stop
        return node

    def run_with(self, node):
        class Plugin:
            def __enter__(self):
                return node

            def __exit__(self, *args):
                return None

        with patch("python.srv.plugins.build_hypervisor_plugin", return_value=Plugin()):
            return backup_catalog._end_session_tool("task-1", {"kind": "hyper-v"})

    def test_every_node_is_asked_to_end_the_tool_writing_the_session(self) -> None:
        node = self.node({"HV-NODE-01": ["abr-vhdx-tool (process 784, started 2026-12-15T15:25:36)"], "HV-NODE-02": []})

        stopped, unreached = self.run_with(node)

        self.assertEqual(node.asked, [("HV-NODE-01", ["task-1"]), ("HV-NODE-02", ["task-1"])])
        self.assertEqual(stopped, ["abr-vhdx-tool (process 784, started 2026-12-15T15:25:36) on HV-NODE-01"])
        self.assertEqual(unreached, [])

    def test_a_node_that_does_not_answer_is_named_and_the_others_are_still_asked(self) -> None:
        node = self.node({"HV-NODE-01": ConnectionError("hv-node-01:5986 refused the connection."), "HV-NODE-02": ["abr-vhdx-tool (process 9)"]})

        with self.assertLogs(backup_catalog.logger, "WARNING"):
            stopped, unreached = self.run_with(node)

        self.assertEqual(stopped, ["abr-vhdx-tool (process 9) on HV-NODE-02"])
        self.assertEqual(unreached, ["HV-NODE-01 (hv-node-01:5986 refused the connection)"])


class SessionFolderRemovalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.folder = self.root / "job-1" / "vm-1" / "task-1"
        self.folder.mkdir(parents=True)
        (self.folder / "01-disk.vhdx.abrd").write_bytes(b"data")
        self.repository = {"id": "repo-1", "name": "Shared", "type": "smb", "path": str(self.root)}
        self.enterContext(patch.object(backup_catalog.time, "sleep"))
        self.busy = OSError(errno.EBUSY, "Device or resource busy", str(self.folder / "01-disk.vhdx.abrd"))

    def test_the_folder_goes_once_the_host_lets_go_and_empty_parents_with_it(self) -> None:
        real = backup_catalog.shutil.rmtree
        calls = [self.busy, self.busy]

        def rmtree(path):
            if calls:
                raise calls.pop(0)
            real(path)

        with patch.object(backup_catalog.shutil, "rmtree", side_effect=rmtree):
            self.assertEqual(backup_catalog._remove_session_folder(self.repository, self.folder), "")

        self.assertFalse((self.root / "job-1").exists())
        self.assertTrue(self.root.exists())

    def test_a_folder_still_held_after_the_retries_is_named_with_the_reason(self) -> None:
        with (
            patch.object(backup_catalog.shutil, "rmtree", side_effect=self.busy),
            patch.dict("os.environ", {"ALTASTOR_HYPERV_DISCARD_RETRY_SECONDS": "0"}),
        ):
            reason = backup_catalog._remove_session_folder(self.repository, self.folder)

        self.assertEqual(reason, f"Device or resource busy ({self.folder / '01-disk.vhdx.abrd'})")
        self.assertTrue(self.folder.exists())

    def test_a_folder_that_is_already_gone_counts_as_removed(self) -> None:
        backup_catalog.shutil.rmtree(self.folder)

        self.assertEqual(backup_catalog._remove_session_folder(self.repository, self.folder), "")

    def test_only_folders_under_the_repository_count_as_its_session_folders(self) -> None:
        outside = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())) / "task-1"

        self.assertTrue(backup_catalog._inside_repository(self.repository, self.folder))
        self.assertFalse(backup_catalog._inside_repository(self.repository, outside))
        self.assertFalse(backup_catalog._inside_repository(self.repository, self.root))


class InterruptedOutputLocationTests(SweepTestCase):
    def test_the_recorded_task_folder_wins_over_the_vms_current_name(self) -> None:
        task = _task("task-r1", "running", vm_name="web01-renamed")
        task["result"] = {"backup_root": str(pathlib.Path(self._root) / "web01" / "task-r1")}
        self.assertEqual(
            backup_catalog._interrupted_task_output_location(task),
            (REPOSITORIES[REPO_ID], str(pathlib.Path(self._root) / "web01" / "task-r1")),
        )

    def test_a_task_that_recorded_no_folder_is_found_where_it_would_have_written(self) -> None:
        root = pathlib.Path(self._root)
        BACKUPS["point-old"] = {
            "id": "point-old",
            "job_id": "job-1",
            "artifact": {"backup_root": str(root / "web01" / "task-old"), "manifest_path": str(root / "web01" / "task-old" / "manifest.json")},
        }
        for name, parameters, job_id, folder in (
            ("a new chain", {}, "job-1", root / "job-1" / "vm-1"),
            ("an incremental of a chain by name", {"parent_point_id": "point-old"}, "job-1", root / "web01"),
            ("a backup without a job", {}, None, root / "web01-renamed"),
        ):
            with self.subTest(name):
                task = _task("task-r2", "running", vm_name="web01-renamed", **parameters)
                task["job_id"] = job_id
                self.assertEqual(
                    backup_catalog._interrupted_task_output_location(task),
                    (REPOSITORIES[REPO_ID], str(folder / "task-r2")),
                )

    def test_a_recorded_folder_of_another_task_is_not_trusted(self) -> None:
        task = _task("task-r3", "running", vm_name="web01")
        task["result"] = {"backup_root": str(pathlib.Path(self._root) / "elsewhere" / "task-other")}
        self.assertEqual(
            backup_catalog._interrupted_task_output_location(task),
            (REPOSITORIES[REPO_ID], str(pathlib.Path(self._root) / "job-1" / "vm-1" / "task-r3")),
        )

    def test_an_id_layout_task_folder_is_found_under_its_job_and_vm(self) -> None:
        task = _task("task-r5", "running", vm_name="web01")
        task["result"] = {"backup_root": str(pathlib.Path(self._root) / "job-1" / "vm-1" / "task-r5")}
        self.assertEqual(
            backup_catalog._interrupted_task_output_location(task),
            (REPOSITORIES[REPO_ID], str(pathlib.Path(self._root) / "job-1" / "vm-1" / "task-r5")),
        )

    def test_an_id_layout_s3_task_keeps_both_levels_in_its_prefix(self) -> None:
        REPOSITORIES["repo-s3"] = {
            "id": "repo-s3",
            "name": "S3",
            "type": "s3",
            "metadata": {"s3": {"bucket": "b", "prefix": "tenant", "region": "us-east-1", **S3_KEYS}},
        }
        cache_root = pathlib.Path(self._root) / "cache"
        task = _task("task-r6", "running", vm_name="web01", repository_id="repo-s3")
        task["result"] = {"backup_root": str(cache_root / ".catalog" / "repositories" / "repo-s3" / "job-1" / "vm-1" / "task-r6")}
        with patch("python.srv.services.backup_catalog.is_s3_repository", return_value=True), patch(
            "python.srv.services.backup_catalog.extract_s3_config", return_value={"prefix": "tenant"}
        ), patch("python.srv.plugins.vcenter.vcenter_backup._default_backup_root", return_value=cache_root):
            location = backup_catalog._interrupted_task_output_location(task)
        self.assertEqual(location[1], "tenant/job-1/vm-1/task-r6")

    def test_an_s3_task_uses_the_folder_it_recorded_in_its_prefix(self) -> None:
        REPOSITORIES["repo-s3"] = {
            "id": "repo-s3",
            "name": "S3",
            "type": "s3",
            "metadata": {"s3": {"bucket": "b", "prefix": "tenant", "region": "us-east-1", **S3_KEYS}},
        }
        task = _task("task-r4", "running", vm_name="web01-renamed", repository_id="repo-s3")
        task["result"] = {"backup_root": "/var/cache/abr/repo-s3/web01/task-r4"}
        with patch("python.srv.services.backup_catalog.is_s3_repository", return_value=True), patch(
            "python.srv.services.backup_catalog.extract_s3_config", return_value={"prefix": "tenant"}
        ):
            location = backup_catalog._interrupted_task_output_location(task)
        self.assertEqual(location[1], "tenant/web01/task-r4")



CHAIN_ID = f"backup::job-1::vm-1::{REPO_ID}"


def _tool_remove(repository, abr_path, name, timeout=None):
    for path in pathlib.Path(abr_path).glob(f"{name}.abr*"):
        path.unlink()


def _tool_list(repository, abr_path, timeout=None):
    return {path.name.split(".abr")[0] for path in pathlib.Path(abr_path).glob("*.abr*")} - {"manifest"}


class ChainDeleteLeftoverTests(SweepTestCase):
    def setUp(self) -> None:
        super().setUp()
        for target, side_effect in (
            ("python.srv.services.engine.point_storage.remove_disk_tool_backup", _tool_remove),
            ("python.srv.services.engine.chain_verify.list_disk_tool_backups", _tool_list),
            ("python.srv.services.engine.point_storage.list_disk_tool_backups", _tool_list),
            ("python.srv.services.backup_catalog.remove_disk_tool_backup", _tool_remove),
            ("python.srv.services.backup_catalog.list_disk_tool_backups", _tool_list),
        ):
            patcher = patch(target, side_effect=side_effect)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.chain_folder = pathlib.Path(self._root) / "job-1" / "vm-1"

    def _session_dir(self, task_id: str, *names: str, parent: pathlib.Path | None = None) -> pathlib.Path:
        folder = (parent or self.chain_folder) / task_id
        folder.mkdir(parents=True, exist_ok=True)
        for name in names:
            (folder / name).write_bytes(b"x")
        return folder

    def _point(self, point_id: str, task_id: str, execution_type: str = "ActiveFull", parent: str | None = None) -> pathlib.Path:
        folder = self._session_dir(task_id, "01-disk.vmdk.abrd", "01-disk.vmdk.abri", "manifest.abrm", "manifest.json")
        BACKUPS[point_id] = {
            "id": point_id,
            "job_id": "job-1",
            "vm_id": "vm-1",
            "vm_name": "web01",
            "repository_id": REPO_ID,
            "execution_type": execution_type,
            "full_backup": execution_type == "ActiveFull",
            "parent_point_id": parent,
            "status": "available",
            "created_at": f"2026-10-26T10:0{len(BACKUPS)}:00+00:00",
            "origin": {"task_id": task_id},
            "artifact": {
                "backup_root": str(folder),
                "manifest_path": str(folder / "manifest.json"),
                "disks": [{"abr_path": str(folder), "abr_backup_name": "01-disk.vmdk"}],
            },
        }
        TASKS[task_id] = dict(_task(task_id, "completed"), result={"backup_root": str(folder)})
        return folder

    def _abandoned(self, task_id: str, status: str = "failed", **result) -> pathlib.Path:
        folder = self._session_dir(task_id, "manifest.abrm", "manifest.json")
        TASKS[task_id] = dict(_task(task_id, status), result={"backup_root": str(folder), **result})
        return folder

    def _delete(self, **kwargs) -> dict:
        from python.srv.services.engine import chain_deletion

        return chain_deletion.delete_backup_chain(CHAIN_ID, **kwargs)

    def test_deleting_a_chain_removes_an_abandoned_sessions_manifest_and_every_folder_under_it(self) -> None:
        self._point("point-1", "task-full")
        self._abandoned("task-crashed", failure_kind="interrupted")
        self._abandoned("task-old")

        result = self._delete()

        self.assertTrue(result["deleted"])
        self.assertFalse((pathlib.Path(self._root) / "job-1").exists())
        self.assertTrue(pathlib.Path(self._root).is_dir())

    def test_a_session_still_in_progress_keeps_its_folder(self) -> None:
        self._point("point-1", "task-full")
        running = self._abandoned("task-running", status="running")
        self._abandoned("task-crashed", failure_kind="interrupted")

        self._delete()

        self.assertEqual(sorted(path.name for path in running.iterdir()), ["manifest.abrm", "manifest.json"])
        self.assertEqual([path.name for path in self.chain_folder.iterdir()], ["task-running"])

    def test_another_jobs_sessions_in_a_shared_vm_folder_are_left_alone(self) -> None:
        shared = pathlib.Path(self._root) / "web01"
        self._point("point-1", "task-full")
        BACKUPS["point-1"]["artifact"]["backup_root"] = str(self._session_dir("task-full", parent=shared))
        other = self._session_dir("task-other-job", "manifest.abrm", parent=shared)
        TASKS["task-other-job"] = dict(_task("task-other-job", "failed"), job_id="job-2", result={"backup_root": str(other)})

        self._delete()

        self.assertTrue((other / "manifest.abrm").exists())
        self.assertTrue(shared.is_dir())

    def test_a_folder_another_restore_point_records_is_kept(self) -> None:
        self._point("point-1", "task-full")
        kept = self._abandoned("task-shared")
        BACKUPS["point-other"] = {
            "id": "point-other", "job_id": "job-9", "vm_id": "vm-9", "repository_id": REPO_ID, "execution_type": "ActiveFull",
            "status": "available", "created_at": "2026-10-26T09:00:00+00:00",
            "artifact": {"backup_root": str(kept), "manifest_path": str(kept / "manifest.json"), "disks": []},
        }

        self._delete()

        self.assertTrue((kept / "manifest.abrm").exists())

    def test_deleting_one_segment_leaves_the_rest_of_the_folder_alone(self) -> None:
        self._point("point-1", "task-full")
        orphan = self._abandoned("task-crashed", failure_kind="interrupted")

        self._delete(segment_id="point-1")

        self.assertTrue((orphan / "manifest.abrm").exists())

    def test_an_s3_chain_only_sweeps_the_sessions_a_crash_abandoned(self) -> None:
        from python.srv.services.engine import chain_deletion

        REPOSITORIES["repo-s3"] = {
            "id": "repo-s3",
            "name": "S3",
            "type": "s3",
            "metadata": {"s3": {"bucket": "b", "prefix": "tenant", "region": "us-east-1", **S3_KEYS}},
        }
        BACKUPS["point-s3"] = {
            "id": "point-s3", "job_id": "job-1", "vm_id": "vm-1", "repository_id": "repo-s3", "execution_type": "ActiveFull",
            "status": "available", "created_at": "2026-10-26T09:00:00+00:00", "artifact": {"disks": []},
        }
        for task_id, result in (
            ("task-crashed", {"failure_kind": "interrupted"}),
            ("task-imported", {"failure_kind": "ended_by_import"}),
            ("task-failed", {"failure_kind": "runtime"}),
        ):
            TASKS[task_id] = dict(_task(task_id, "failed", repository_id="repo-s3"), result=result)

        with patch("python.srv.services.backup_catalog.discard_unregistered_output") as discard:
            chain_deletion.delete_backup_chain("backup::job-1::vm-1::repo-s3")

        self.assertEqual(
            sorted(call.args[0]["id"] for call in discard.call_args_list), ["task-crashed", "task-imported"]
        )


class InterruptedInPlaceRestoreTests(SweepTestCase):
    def in_place(self, task_id: str, **extra) -> dict:
        task = {
            **_task(task_id, "running", restore_mode="in_place", target_vm_name="web01"),
            "task_type": "restore",
            "result": {"in_place_vm_id": "vm-1", "staging_vm_id": "vm-9"},
            "logs": [],
            **extra,
        }
        TASKS[task_id] = task
        return task

    def test_an_interrupted_in_place_restore_is_settled_after_the_restart(self) -> None:
        self.in_place("restore-ip")

        with patch(
            "python.srv.plugins.vcenter.vcenter_restore.recover_interrupted_in_place", return_value="Removed the temporary VM web01-restoring-restore-"
        ) as recover:
            backup_catalog.fail_interrupted_tasks()

        recover.assert_called_once()
        self.assertEqual(recover.call_args.args[0]["id"], "restore-ip")
        self.assertEqual(TASKS["restore-ip"]["status"], "failed")

    def test_other_restores_and_backups_are_left_to_their_own_sweep(self) -> None:
        TASKS["backup-1"] = _task("backup-1", "running")
        self.in_place("restore-new", parameters={"restore_mode": "new_vm", "target_vm_name": "web01-copy"})
        self.in_place("restore-hv", hypervisor_id="hv-hyperv")
        HYPERVISORS["hv-hyperv"] = {"id": "hv-hyperv", "kind": "hyperv", "metadata": {}}

        with patch("python.srv.plugins.vcenter.vcenter_restore.recover_interrupted_in_place") as recover:
            backup_catalog.fail_interrupted_tasks()

        recover.assert_not_called()

    def test_a_settling_that_fails_is_written_into_the_session_and_left_to_the_next_restore(self) -> None:
        self.in_place("restore-down")

        with (
            patch("python.srv.plugins.vcenter.vcenter_restore.recover_interrupted_in_place", side_effect=RuntimeError("vCenter is not reachable")),
            self.assertLogs(backup_catalog.logger, "ERROR"),
        ):
            backup_catalog.fail_interrupted_tasks()

        messages = [line["message"] for line in TASKS["restore-down"]["logs"]]
        self.assertTrue(any("could not be settled after the server restart (vCenter is not reachable)" in message for message in messages), messages)
        self.assertTrue(any("the next in-place restore of this VM settles it first" in message for message in messages))


class LinkRecordedPointsTests(unittest.TestCase):
    def setUp(self) -> None:
        for store in (BACKUPS, TASKS):
            store.clear()
            self.addCleanup(store.clear)

    def _point(self, task_id: str, point_id: str = "point-1") -> None:
        BACKUPS[point_id] = {
            "id": point_id,
            "chain_id": "chain-1",
            "created_at": "2026-12-23T12:00:00+00:00",
            "origin": {"task_id": task_id},
        }

    def test_a_completed_backup_without_its_point_is_linked_to_it(self) -> None:
        TASKS["task-a"] = {
            **_task("task-a", "completed"),
            "result": {"progress": 100, "finished_at": "2026-12-23T12:00:00+00:00"},
            "logs": [],
        }
        self._point("task-a")

        self.assertEqual(backup_catalog.link_recorded_points(), 1)

        task = TASKS["task-a"]
        self.assertEqual(
            (task["status"], task["result"]["restore_point_id"], task["result"]["backup_id"]), ("completed", "point-1", "chain-1")
        )
        self.assertEqual(task["logs"], [])

    def test_a_backup_left_running_after_its_point_was_recorded_is_completed(self) -> None:
        TASKS["task-a"] = {**_task("task-a", "running"), "result": {"progress": 90}, "logs": []}
        self._point("task-a")

        self.assertEqual(backup_catalog.link_recorded_points(), 1)
        self.assertEqual(backup_catalog.fail_interrupted_tasks(), 0)

        task = TASKS["task-a"]
        self.assertEqual((task["status"], task["result"]["restore_point_id"]), ("completed", "point-1"))
        self.assertEqual((task["result"]["progress"], task["result"]["finished_at"]), (100, "2026-12-23T12:00:00+00:00"))
        self.assertIn("restore point of this backup was recorded", task["logs"][-1]["message"])

    def test_other_sessions_stay_as_they_are(self) -> None:
        TASKS["linked"] = {**_task("linked", "completed"), "result": {"restore_point_id": "point-0", "backup_id": "chain-0"}}
        TASKS["failed"] = {**_task("failed", "failed"), "result": {"message": "boom"}}
        TASKS["restore"] = {**_task("restore", "completed"), "task_type": "restore", "result": {}}
        TASKS["running"] = {**_task("running", "running"), "result": {}}
        TASKS["recovered"] = {**_task("recovered", "completed"), "result": {"recovered": True, "point_id": "point-recovered"}}
        for task_id in ("linked", "failed", "restore", "recovered"):
            self._point(task_id, point_id=f"point-{task_id}")
        before = {task_id: dict(task) for task_id, task in TASKS.items()}

        self.assertEqual(backup_catalog.link_recorded_points(), 0)

        self.assertEqual(TASKS, before)
