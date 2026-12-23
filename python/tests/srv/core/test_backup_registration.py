# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import threading
import time
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from python.srv.core import job_scheduler, task_pool
from python.srv.core.mongo_db_wrapper import TASK_LOCK, TASKS
from python.srv.services.engine import session_records

WAIT_SECONDS = 10


def _backup(task_id: str, vm_id: str, status: str = "running", **fields) -> dict:
    return {
        "id": task_id,
        "job_id": "job-1",
        "task_type": "backup",
        "status": status,
        "hypervisor_id": "hv-1",
        "resource_type": "vm",
        "resource_external_id": vm_id,
        "created_at": "2026-12-22T01:00:00+00:00",
        "updated_at": "2026-12-22T01:00:00+00:00",
        "parameters": {"vm_name": vm_id},
        "result": {"progress": 10},
        "logs": [],
        **fields,
    }


class BackupRegistrationTests(unittest.TestCase):
    """What follows a backup, such as retention, waits for the storage. The other sessions do not wait with it."""

    def setUp(self) -> None:
        TASKS.clear()
        self.addCleanup(TASKS.clear)
        self.pool = task_pool.TaskProcessPool(worker_count=4)
        self.pool._executor = task_pool.ThreadPoolExecutor(max_workers=4)
        self.addCleanup(self.pool._executor.shutdown, wait=True)

        self.data_copied = threading.Event()
        self.in_retention = threading.Event()
        self.storage_answers = threading.Event()
        self.addCleanup(self.storage_answers.set)
        self.registering = threading.Event()
        self.point_may_be_recorded = threading.Event()
        self.point_may_be_recorded.set()
        self.addCleanup(self.point_may_be_recorded.set)
        self.notified: list[dict] = []
        for name, replacement in (
            ("run_task", self._run_task),
            ("register_backup_from_completed_task", self._register),
            ("_refresh_backup_decision", lambda task: task),
        ):
            patcher = patch.object(task_pool, name, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(task_pool.notification_detectors, "task_finished", self.notified.append)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run_task(self, task, _seconds, _report) -> dict:
        self.data_copied.wait(WAIT_SECONDS)
        return {"task_id": task["id"], "status": "completed", "result": {"message": "Backup completed"}, "updated_at": "2026-12-22T01:05:00+00:00"}

    def _register(self, task: dict, on_recorded=None) -> dict:
        point = {"id": "point-1", "chain_id": "chain-1"}
        self.registering.set()
        self.point_may_be_recorded.wait(WAIT_SECONDS)
        on_recorded(point)
        self.in_retention.set()
        self.storage_answers.wait(WAIT_SECONDS)
        task["warnings"] = [{"message": "Retention could not remove point-0"}]
        task["logs"].append({"level": "warn", "component": "retention", "message": "Retention could not remove point-0"})
        return point

    def _finish_a_backup_whose_retention_waits(self) -> None:
        TASKS["first"] = _backup("first", "vm-1")
        self.pool._submit_claimed_task(TASKS["first"])
        self.data_copied.set()
        self.assertTrue(self.in_retention.wait(WAIT_SECONDS))

    def _let_retention_end(self) -> None:
        self.storage_answers.set()
        deadline = time.monotonic() + WAIT_SECONDS
        while task_pool.task_in_flight("first") and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertFalse(task_pool.task_in_flight("first"))

    def test_another_session_reports_progress_and_is_stopped_while_retention_waits(self) -> None:
        TASKS["second"] = _backup("second", "vm-2")
        self._finish_a_backup_whose_retention_waits()
        self.assertTrue(TASK_LOCK.acquire(timeout=1), "retention holds the lock of the sessions")
        TASK_LOCK.release()

        self.pool._report_progress("second", {"progress": 40, "message": "Copied 40 %"})
        self.assertEqual(TASKS["second"]["result"]["progress"], 40)

        session_records.stop_session("second")
        with self.assertRaises(task_pool.TaskStopRequested):
            self.pool._report_progress("second", {"progress": 41})
        self.assertFalse(self.storage_answers.is_set())

    def test_the_session_and_its_notification_carry_the_point_and_what_retention_said(self) -> None:
        self._finish_a_backup_whose_retention_waits()
        self.assertEqual(self.notified, [])
        self._let_retention_end()

        session = TASKS["first"]
        self.assertEqual(session["status"], "completed")
        self.assertEqual((session["result"]["restore_point_id"], session["result"]["backup_id"]), ("point-1", "chain-1"))
        self.assertEqual(session["warnings"], [{"message": "Retention could not remove point-0"}])
        self.assertEqual([entry["message"] for entry in session["logs"]], ["Backup completed", "Retention could not remove point-0"])
        self.assertEqual([(task["id"], task["warnings"]) for task in self.notified], [("first", session["warnings"])])

    def test_the_session_reads_completed_with_its_point_while_retention_waits(self) -> None:
        self._finish_a_backup_whose_retention_waits()

        session = TASKS["first"]
        self.assertEqual(session["status"], "completed")
        self.assertEqual((session["result"]["restore_point_id"], session["result"]["backup_id"]), ("point-1", "chain-1"))

    def test_the_session_is_not_completed_before_its_point_is_recorded(self) -> None:
        self.point_may_be_recorded.clear()
        TASKS["first"] = _backup("first", "vm-1")
        self.pool._submit_claimed_task(TASKS["first"])
        self.data_copied.set()
        deadline = time.monotonic() + 0.3
        while time.monotonic() < deadline:
            self.assertNotEqual(TASKS["first"]["status"], "completed")
            time.sleep(0.01)

        self.point_may_be_recorded.set()
        self.assertTrue(self.in_retention.wait(WAIT_SECONDS))
        self.assertEqual(TASKS["first"]["result"]["restore_point_id"], "point-1")

    def test_a_stop_asked_while_the_point_is_recorded_stays_in_the_session(self) -> None:
        self.point_may_be_recorded.clear()
        TASKS["first"] = _backup("first", "vm-1")
        self.pool._submit_claimed_task(TASKS["first"])
        self.data_copied.set()
        self.assertTrue(self.registering.wait(WAIT_SECONDS))
        session_records.stop_session("first")
        stop_lines = [entry for entry in TASKS["first"]["logs"] if "Stop requested" in str(entry.get("message"))]

        self.point_may_be_recorded.set()
        self._let_retention_end()

        session = TASKS["first"]
        self.assertEqual((session["status"], session["result"]["restore_point_id"]), ("completed", "point-1"))
        self.assertTrue(stop_lines)
        self.assertEqual([entry for entry in session["logs"] if entry in stop_lines], stop_lines)

    def test_a_change_of_the_session_made_while_retention_waits_stays(self) -> None:
        self._finish_a_backup_whose_retention_waits()
        with TASK_LOCK:
            TASKS["first"] = {**TASKS["first"], "parameters": {"vm_name": "vm-1", "job_name": "Nightly"}}
        self._let_retention_end()

        self.assertEqual(TASKS["first"]["parameters"]["job_name"], "Nightly")
        self.assertEqual(TASKS["first"]["result"]["restore_point_id"], "point-1")

    def test_the_next_backup_of_the_vm_starts_only_after_retention_ended(self) -> None:
        self._finish_a_backup_whose_retention_waits()
        TASKS["next"] = _backup("next", "vm-1", status="queued")
        self.pool._dispatch_available_work()
        self.assertEqual(TASKS["next"]["status"], "queued")

        self._let_retention_end()
        self.pool._dispatch_available_work()
        self.assertNotEqual(TASKS["next"]["status"], "queued")


class StaleSessionTests(unittest.TestCase):
    """The scheduler gives up a session without progress only while it is still running."""

    NOW = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)

    def setUp(self) -> None:
        TASKS.clear()
        self.addCleanup(TASKS.clear)
        patcher = patch.object(job_scheduler.notification_detectors, "task_finished")
        self.notified = patcher.start()
        self.addCleanup(patcher.stop)
        self.scheduler = job_scheduler.JobScheduler()

    def _give_up(self, listed: dict) -> None:
        self.scheduler._mark_stale_task_failed({"id": "job-1"}, listed, now=self.NOW, reason="No progress for a day")

    def test_a_session_without_progress_fails_and_keeps_its_result(self) -> None:
        TASKS["old"] = _backup("old", "vm-1")
        self._give_up(TASKS["old"])

        self.assertEqual(TASKS["old"]["status"], "failed")
        self.assertEqual(TASKS["old"]["result"], {"progress": 10, "message": "No progress for a day", "finished_at": self.NOW.isoformat()})
        self.notified.assert_called_once()

    def test_a_session_that_finished_in_the_meantime_stays_completed(self) -> None:
        listed = _backup("old", "vm-1")
        TASKS["old"] = {**listed, "status": "completed"}
        self._give_up(listed)

        self.assertEqual(TASKS["old"]["status"], "completed")
        self.notified.assert_not_called()


if __name__ == "__main__":
    unittest.main()
