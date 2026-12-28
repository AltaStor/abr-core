# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""A stop that comes while the task pool reads the queue, claims the session or prepares it: it always counts."""

from __future__ import annotations

import copy
import threading
import unittest
from unittest.mock import patch

from python.srv.core import mongo_db_wrapper
from python.srv.core.mongo_db_wrapper import JOBS, TASKS, claim_task, load_queued_tasks
from python.srv.core.task_executor import TaskStopRequested
from python.srv.core.task_pool import TaskProcessPool
from python.srv.services.engine import session_records


def _session(status: str, **fields) -> dict:
    return {
        "id": "s1",
        "task_type": "backup",
        "status": status,
        "resource_type": "virtual_machine",
        "resource_external_id": "vm-1",
        "parameters": {"vm_name": "web"},
        "result": {"progress": 0},
        "logs": [{"level": "info", "message": "Queued backup session for web"}],
        "created_at": "2026-12-22T07:00:00+00:00",
        "updated_at": "2026-12-22T07:00:00+00:00",
        **fields,
    }


class FakeDatabase:
    """A catalog database with one session, which calls while_reading and while_claiming in the middle of a request."""

    def __init__(self, task: dict) -> None:
        self.task = task
        self.while_reading = lambda: None
        self.while_claiming = lambda: None

    def get_queued_tasks(self, limit=None) -> list[dict]:
        found = [copy.deepcopy(self.task)] if self.task["status"] == "queued" else []
        self.while_reading()
        return found

    def claim_task(self, task_id: str) -> dict | None:
        if self.task["status"] != "queued":
            return None
        self.while_claiming()
        self.task["status"] = "running"
        return copy.deepcopy(self.task)

    def upsert(self, _collection: str, _key: str, record: dict) -> None:
        self.task = copy.deepcopy(record)

    def get(self, _collection: str, _key: str, task_id: str) -> dict | None:
        return copy.deepcopy(self.task) if self.task["id"] == task_id else None


class StopRaceTests(unittest.TestCase):
    def setUp(self) -> None:
        for store in (JOBS, TASKS):
            store.clear()
            self.addCleanup(store.clear)

    def with_database(self) -> FakeDatabase:
        database = FakeDatabase(copy.deepcopy(TASKS["s1"]))
        self.enterContext(patch.object(mongo_db_wrapper, "get_database", return_value=database))
        return database

    def test_a_session_stopped_while_the_queue_is_read_is_not_started(self) -> None:
        TASKS["s1"] = _session("queued")
        database = self.with_database()
        database.while_reading = lambda: session_records.stop_session("s1")

        self.assertEqual(load_queued_tasks(), [])

        self.assertIsNone(claim_task("s1"))
        self.assertEqual((TASKS["s1"]["status"], database.task["status"]), ("stopped", "stopped"))

    def test_a_stop_during_the_claim_waits_for_it_and_stops_the_running_session(self) -> None:
        TASKS["s1"] = _session("queued")
        database = self.with_database()
        stop = threading.Thread(target=session_records.stop_session, args=("s1",))

        def request_a_stop() -> None:
            stop.start()
            stop.join(0.2)
            self.assertTrue(stop.is_alive(), "the stop did not wait for the claim")

        database.while_claiming = request_a_stop
        claimed = claim_task("s1")
        stop.join(5)

        self.assertEqual(claimed["status"], "running")
        self.assertEqual((TASKS["s1"]["status"], TASKS["s1"]["cancel_requested"]), ("stopping", True))

    def test_a_stop_between_the_claim_and_the_start_survives_the_backup_decision(self) -> None:
        TASKS["s1"] = _session("running")
        prepared = copy.deepcopy(TASKS["s1"])
        prepared["logs"].append({"level": "info", "message": "This session takes a full backup"})
        session_records.stop_session("s1")

        session_records.save_claimed_task(prepared)

        self.assertEqual((TASKS["s1"]["status"], TASKS["s1"]["cancel_requested"]), ("stopping", True))
        self.assertEqual(
            [entry["message"] for entry in TASKS["s1"]["logs"]],
            ["Queued backup session for web", "This session takes a full backup", "Stop requested for running session"],
        )

    def test_a_stop_counts_while_the_database_does_not_answer(self) -> None:
        TASKS["s1"] = _session("running")

        with patch.object(session_records, "persist_task", side_effect=ConnectionError("no database")):
            with self.assertRaises(ConnectionError):
                session_records.stop_session("s1")

        self.assertTrue(TASKS["s1"]["cancel_requested"])

    def test_a_progress_report_does_not_make_a_stopping_session_running_again(self) -> None:
        TASKS["s1"] = _session("running", cancel_requested=True)

        with self.assertRaises(TaskStopRequested):
            TaskProcessPool(worker_count=1)._report_progress("s1", {"stage": "backup", "progress": 40, "message": "Backing up"})

        self.assertEqual(TASKS["s1"]["status"], "stopping")

    def test_a_queued_session_whose_pve_task_still_runs_starts_once_more_to_end_it(self) -> None:
        TASKS["s1"] = _session("queued", result={"pve_run": {"upid": "UPID:node1:1", "node": "node1"}})

        answer = session_records.stop_session("s1")

        self.assertEqual(answer["state"], "queued")
        self.assertEqual((TASKS["s1"]["status"], TASKS["s1"]["cancel_requested"]), ("queued", True))


if __name__ == "__main__":
    unittest.main()
