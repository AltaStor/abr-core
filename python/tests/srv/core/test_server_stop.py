# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import threading
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from python.srv import backup_server
from python.srv.core import task_executor, task_pool
from python.srv.core.mongo_db_wrapper import HYPERVISORS, JOBS, TASKS, persist_task
from python.srv.core.task_executor import TaskStopRequested
from python.srv.services import backup_catalog, backup_retries
from python.srv.services.engine import session_records

WAIT_SECONDS = 10


class FakeHypervisor:
    """Its backup runs until it is asked to stop, then cleans up for as long as the test lets it."""

    def __init__(self) -> None:
        self.running = threading.Event()
        self.may_complete = threading.Event()
        self.cleaning_up = threading.Event()
        self.cleaned_up = threading.Event()
        self.cleaned_up.set()
        self.says = "Session stop requested"
        self.reports: dict = {"progress": 40}

    def backup(self, task, progress_callback=None) -> dict:
        try:
            while not self.may_complete.is_set():
                progress_callback(dict(self.reports))
                self.running.set()
                time.sleep(0.01)
        except TaskStopRequested:
            self.cleaning_up.set()
            self.cleaned_up.wait(WAIT_SECONDS)
            raise TaskStopRequested(self.says) from None
        return {"message": "Backup completed"}

    restore = backup


class ServerStopTests(unittest.TestCase):
    """The server is stopped while it backs up a VM."""

    def setUp(self) -> None:
        for records in (TASKS, JOBS, HYPERVISORS):
            records.clear()
            self.addCleanup(records.clear)
        HYPERVISORS["hv-1"] = {"id": "hv-1", "kind": "vcenter"}
        JOBS["job-1"] = {"id": "job-1", "name": "nightly", "job_type": "backup", "retry_count": 3}
        self.hypervisor = FakeHypervisor()
        self.enterContext(patch.object(task_executor, "build_hypervisor_plugin", lambda _hypervisor: self.hypervisor))
        self.enterContext(patch.object(task_pool, "_refresh_backup_decision", lambda task: task))
        self.enterContext(patch.object(task_pool, "register_backup_from_completed_task", lambda task, on_recorded=None: None))
        self.enterContext(patch.object(task_pool.notification_detectors, "task_finished"))
        self.addCleanup(self.wait_for_the_workers)
        self.addCleanup(self.hypervisor.may_complete.set)
        self.addCleanup(self.hypervisor.cleaned_up.set)

    def queue(self, task_id: str = "session-1", vm_id: str = "vm-1", task_type: str = "backup") -> None:
        persist_task({
            "id": task_id,
            "job_id": "job-1",
            "task_type": task_type,
            "status": "queued",
            "hypervisor_id": "hv-1",
            "resource_type": "virtual_machine",
            "resource_external_id": vm_id,
            "created_at": f"2026-12-22T01:00:0{len(TASKS)}+00:00",
            "parameters": {"vm_name": "web01"},
            "logs": [],
        })

    def wait_for_the_workers(self) -> None:
        """A session a stopped server left behind still writes its record, which the next test would take for its own."""
        deadline = time.monotonic() + WAIT_SECONDS
        while any(task_pool.task_in_flight(task_id) for task_id in ("session-1", "session-2")):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.005)

    def start_server(self) -> task_pool.TaskProcessPool:
        pool = task_pool.TaskProcessPool(worker_count=2, poll_interval_seconds=0.02, max_concurrent_backups=1)
        self.addCleanup(pool.stop)
        pool.start()
        self.assertTrue(self.hypervisor.running.wait(WAIT_SECONDS))
        return pool

    def stop_server(self, pool: task_pool.TaskProcessPool, seconds: float = WAIT_SECONDS) -> set[str]:
        self.began = time.monotonic()
        left = pool.stop_with_server(seconds)
        self.took = time.monotonic() - self.began
        return left

    def start_again(self) -> dict:
        """What the next start makes of the session."""
        with patch.object(backup_catalog, "_start_interrupted_task_sweep"):
            backup_catalog.fail_interrupted_tasks()
        return TASKS["session-1"]

    def test_the_session_stops_cleans_up_and_names_the_reason(self) -> None:
        self.queue()
        self.assertEqual(self.stop_server(self.start_server()), set())

        session = TASKS["session-1"]
        self.assertTrue(self.hypervisor.cleaning_up.is_set())
        self.assertEqual((session["status"], session["result"]["failure_kind"]), ("failed", "server_stopped"))
        self.assertEqual(session["result"]["message"], "The server was stopped while this session ran")
        self.assertIn("The server is being stopped, so the session stops too", [entry["message"] for entry in session["logs"]])
        self.assertLess(self.took, 3)

    def test_the_retry_of_the_job_takes_it_up(self) -> None:
        self.queue()
        self.stop_server(self.start_server())
        self.assertTrue(backup_retries.retry_pending(TASKS["session-1"]))
        self.assertTrue(backup_retries.retry_pending(self.start_again()))

    def test_what_the_session_says_of_its_clean_up_stays(self) -> None:
        for said, message in (
            ("Session stop requested; the restore was undone", "The server was stopped while this session ran; the restore was undone"),
            ("Session stop requested. Object Lock kept 1", "The server was stopped while this session ran. Object Lock kept 1"),
            ("Backup copy cancelled", "The server was stopped while this session ran: Backup copy cancelled"),
        ):
            with self.subTest(said=said):
                TASKS.clear()
                self.hypervisor.running.clear()
                self.hypervisor.says = said
                self.queue()
                self.stop_server(self.start_server())
                self.assertEqual(TASKS["session-1"]["result"]["message"], message)

    def test_a_clean_up_that_takes_too_long_does_not_hold_the_server(self) -> None:
        self.queue()
        self.hypervisor.cleaned_up.clear()
        pool = self.start_server()

        self.assertEqual(self.stop_server(pool, seconds=0.3), {"session-1"})
        self.assertLess(self.took, 2)
        self.assertEqual(TASKS["session-1"]["status"], "stopping")

    def test_the_next_start_ends_such_a_session_as_interrupted_so_it_is_retried(self) -> None:
        self.queue()
        TASKS["session-1"].update(status="running")
        session_records.stop_with_server("session-1")

        session = self.start_again()
        self.assertEqual((session["status"], session["result"]["failure_kind"]), ("failed", "interrupted"))
        self.assertIn("The server stopped while this task was running", session["result"]["message"])
        self.assertTrue(backup_retries.retry_pending(session))

    def test_a_backup_that_follows_a_proxmox_task_is_left_for_the_next_start(self) -> None:
        self.queue()
        self.hypervisor.reports = {"progress": 40, "pve_run": {"node": "pve-1", "upid": "UPID:pve-1:1"}}
        pool = self.start_server()

        self.assertEqual(self.stop_server(pool), {"session-1"})
        self.assertLess(self.took, 2)
        self.assertFalse(self.hypervisor.cleaning_up.is_set())
        self.assertEqual(TASKS["session-1"]["status"], "running")

        self.hypervisor.may_complete.set()
        session = self.start_again()
        self.assertEqual((session["status"], bool(session.get("cancel_requested"))), ("queued", False))

    def test_a_proxmox_task_that_started_while_the_server_stopped_is_followed_too(self) -> None:
        self.queue()
        TASKS["session-1"].update(status="running")
        session_records.stop_with_server("session-1")
        TASKS["session-1"]["result"] = {"pve_run": {"node": "pve-1", "upid": "UPID:pve-1:1"}}

        session = self.start_again()
        self.assertEqual((session["status"], session["cancel_requested"]), ("queued", False))
        self.assertFalse(session_records.stops_with_server(session))

    def test_a_session_a_user_had_stopped_ends_as_stopped(self) -> None:
        self.queue()
        self.hypervisor.cleaned_up.clear()
        pool = self.start_server()
        session_records.stop_session("session-1")
        threading.Timer(0.2, self.hypervisor.cleaned_up.set).start()

        self.assertEqual(self.stop_server(pool), set())
        self.assertEqual((TASKS["session-1"]["status"], TASKS["session-1"]["result"]["message"]), ("stopped", "Session stop requested"))

    def test_a_session_at_its_end_completes(self) -> None:
        self.queue()
        in_retention, storage_answers = threading.Event(), threading.Event()

        def register(_task, on_recorded=None) -> None:
            in_retention.set()
            storage_answers.wait(WAIT_SECONDS)

        with patch.object(task_pool, "register_backup_from_completed_task", register):
            pool = self.start_server()
            self.hypervisor.may_complete.set()
            self.assertTrue(in_retention.wait(WAIT_SECONDS))
            threading.Timer(0.2, storage_answers.set).start()
            self.assertEqual(self.stop_server(pool), set())
        self.assertEqual(TASKS["session-1"]["status"], "completed")
        self.assertGreater(self.took, 0.1)

    def test_a_restore_is_not_retried(self) -> None:
        self.queue(task_type="restore")
        self.stop_server(self.start_server())
        self.assertEqual(TASKS["session-1"]["status"], "failed")
        self.assertFalse(backup_retries.retry_pending(TASKS["session-1"]))

    def test_the_queue_waits_for_the_next_start(self) -> None:
        self.queue()
        self.queue("session-2", vm_id="vm-2")
        self.stop_server(self.start_server())
        self.assertEqual(TASKS["session-2"]["status"], "queued")

    def test_an_error_caused_by_the_stop_names_both(self) -> None:
        result = {"message": "abr-vmdk-tool was terminated by signal 15 (SIGTERM)", "failure_kind": "runtime"}
        session_records.say_server_stopped(result)
        self.assertEqual(
            result["message"], "The server was stopped while this session ran: abr-vmdk-tool was terminated by signal 15 (SIGTERM)"
        )
        refused = {"message": "Wrong password", "failure_kind": "refused"}
        session_records.say_server_stopped(refused)
        self.assertEqual(refused["failure_kind"], "refused")

    def test_the_server_stops_its_sessions_when_it_ends(self) -> None:
        with patch.object(backup_server, "load_registered_hypervisors", lambda: {"hv-1": {"id": "hv-1", "kind": "vcenter"}}):
            with TestClient(backup_server.app):
                self.queue()
                self.assertTrue(self.hypervisor.running.wait(WAIT_SECONDS))
        self.assertEqual(TASKS["session-1"]["result"]["message"], "The server was stopped while this session ran")
