# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import unittest
from unittest.mock import patch

from pymongo.errors import ServerSelectionTimeoutError

from python.srv.core import mongo_db_wrapper as catalog
from python.srv.core import task_catalog
from python.srv.core.task_catalog import TaskCatalog, stays_whole, stays_whole_query
from python.srv.services.api_errors import ApiError
from python.tests.srv.fake_catalog import FakeCatalog, matches


def session(number: int, status: str = "completed", **fields) -> dict:
    return {
        "id": f"s-{number:04}",
        "job_id": "job-1",
        "task_type": "backup",
        "resource_external_id": "vm-1",
        "status": status,
        "parameters": {},
        "result": {"message": f"session {number}"},
        "logs": [{"message": f"line of {number}"}],
        "created_at": f"2026-12-01T00:00:00.{number:06}+00:00",
        "updated_at": f"2026-12-01T01:00:00.{number:06}+00:00",
        **fields,
    }


LEFTOVERS = (
    {"access_lock": {"host": "node1"}},
    {"result": {"backup_snapshot": {"name": "snap"}}},
    {"result": {"backup_reference": {"id": "ref"}}},
    {"result": {"left_session_data": {"path": "/repo/x"}}},
    {"result": {"swap_plan": {"vm": "x"}}},
    {"result": {"staging_vm_id": "vm-9"}},
)


class WhatStaysInMemoryTests(unittest.TestCase):
    def test_open_sessions_and_those_that_left_something_stay_whole(self) -> None:
        for status in ("queued", "running", "stopping", "waiting", "canceled", ""):
            with self.subTest(status=status):
                self.assertTrue(stays_whole(session(1, status)))
        for left in LEFTOVERS:
            for status in task_catalog.ENDED_STATUSES:
                with self.subTest(left=left, status=status):
                    self.assertTrue(stays_whole(session(1, status, **left)))

    def test_ended_sessions_do_not(self) -> None:
        for status in task_catalog.ENDED_STATUSES:
            for result in (None, {}, {"backup_snapshot": None, "swap_plan": {}, "staging_vm_id": ""}):
                with self.subTest(status=status, result=result):
                    self.assertFalse(stays_whole(session(1, status, result=result, access_lock=None)))

    def test_the_query_finds_every_session_that_stays_whole(self) -> None:
        records = [session(1, status) for status in ("queued", "running", "canceled", "completed", "failed")]
        records += [session(1, "failed", **left) for left in LEFTOVERS]
        for record in records:
            with self.subTest(record=record):
                self.assertEqual(matches(record, stays_whole_query()), stays_whole(record))


class TaskCatalogTests(unittest.TestCase):
    def setUp(self) -> None:
        self.stored: dict[str, dict] = {}
        self.tasks = TaskCatalog(self.stored.get)
        for name, value in (("RECENT_SESSIONS_KEPT", 3), ("TRIM_SLACK", 1)):
            patch.object(task_catalog, name, value).start()
        self.addCleanup(patch.stopall)
        self.tasks._trim_above = 3

    def end(self, record: dict) -> None:
        self.stored[record["id"]] = record
        self.tasks[record["id"]] = record
        self.tasks.settle(record["id"], record)

    def test_an_ended_session_is_no_longer_walked_but_still_found_whole(self) -> None:
        self.end(session(1))

        self.assertEqual((len(self.tasks), list(self.tasks.values())), (0, []))
        self.assertIsNone(self.tasks.in_memory("s-0001"))
        self.assertIn("s-0001", self.tasks)
        self.assertEqual(self.tasks["s-0001"]["logs"], [{"message": "line of 1"}])
        self.assertEqual(self.tasks.get("s-0001"), self.stored["s-0001"])

    def test_the_memory_keeps_it_without_its_log(self) -> None:
        self.end(session(1))

        self.assertNotIn("logs", self.tasks.known("s-0001"))
        self.assertEqual([task["id"] for task in self.tasks.all_known()], ["s-0001"])

    def test_a_session_changed_after_the_save_stays(self) -> None:
        saved = session(1)
        self.tasks["s-0001"] = saved
        self.tasks["s-0001"] = newer = {**saved, "status": "running"}
        self.tasks.settle("s-0001", saved)

        self.assertIs(self.tasks.in_memory("s-0001"), newer)

    def test_a_session_nobody_has_is_not_found(self) -> None:
        self.assertNotIn("s-0009", self.tasks)
        self.assertNotIn("", self.tasks)
        self.assertIsNone(self.tasks.get("s-0009"))
        with self.assertRaises(KeyError):
            self.tasks["s-0009"]

    def test_a_database_that_does_not_answer_is_not_a_missing_session(self) -> None:
        def away(_task_id: str) -> None:
            raise ServerSelectionTimeoutError("refused")

        tasks = TaskCatalog(away)
        tasks["s-0001"] = session(1, "running")
        self.assertIn("s-0001", tasks)
        with self.assertRaises(ServerSelectionTimeoutError):
            tasks.get("s-0002")

    def test_the_newest_are_kept_and_the_newest_of_each_vm_of_a_job(self) -> None:
        self.end(session(1, resource_external_id="vm-old"))
        self.end(session(2, job_id=None, resource_external_id="vm-without-job"))
        self.end(session(3, task_type="verify"))
        for number in range(4, 12):
            self.end(session(number))
        self.tasks._trim_above = 0
        self.tasks._trim()

        self.assertEqual(sorted(self.tasks._recent), ["s-0001", "s-0003", "s-0009", "s-0010", "s-0011"])
        self.assertEqual(self.tasks["s-0002"]["id"], "s-0002")

    def test_the_memory_does_not_grow_with_the_sessions(self) -> None:
        for number in range(1, 200):
            self.end(session(number))
            self.assertLessEqual(len(self.tasks._recent), 5)

    def test_a_removed_session_is_forgotten(self) -> None:
        self.end(session(1))
        self.tasks["s-0002"] = session(2, "running")
        self.stored.clear()
        self.tasks.forget(["s-0001", "s-0002"])

        self.assertEqual(self.tasks.all_known(), [])
        self.assertNotIn("s-0001", self.tasks)


class CatalogWithADatabaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FakeCatalog()
        patch.object(catalog, "get_database", lambda: self.db).start()
        self.addCleanup(patch.stopall)
        self.addCleanup(catalog.TASKS.clear)
        catalog.TASKS.clear()

    def test_a_session_leaves_the_memory_once_its_end_is_saved(self) -> None:
        catalog.persist_task(session(1, "running"))
        self.assertIsNotNone(catalog.TASKS.in_memory("s-0001"))
        catalog.persist_task(session(1, "completed"))

        self.assertIsNone(catalog.TASKS.in_memory("s-0001"))
        self.assertEqual(self.db.tasks["s-0001"]["status"], "completed")
        self.assertEqual(catalog.TASKS["s-0001"]["logs"], [{"message": "line of 1"}])

    def test_one_that_left_something_leaves_once_that_is_gone(self) -> None:
        catalog.persist_task(session(1, "failed", result={"backup_snapshot": {"name": "snap"}}))
        self.assertIsNotNone(catalog.TASKS.in_memory("s-0001"))
        catalog.persist_task(session(1, "failed", result={"backup_snapshot": None}))
        self.assertIsNone(catalog.TASKS.in_memory("s-0001"))

    def test_an_end_that_could_not_be_saved_stays_whole(self) -> None:
        catalog.persist_task(session(1, "running"))
        self.db.away = True
        with self.assertRaises(ApiError):
            catalog.persist_task(session(1, "completed"))
        catalog.TASKS["s-0001"] = session(1, "completed")

        self.assertEqual(catalog.TASKS["s-0001"]["status"], "completed")
        self.assertEqual(catalog.TASKS["s-0001"]["logs"], [{"message": "line of 1"}])

    def test_a_start_reads_the_open_the_recent_and_the_newest_of_each_vm(self) -> None:
        stored = [session(1, resource_external_id="vm-old"), session(2, "queued"), session(3, "failed", access_lock={"host": "n"})]
        stored += [session(number) for number in range(4, 20)]
        self.db = FakeCatalog(*stored)
        with patch.object(catalog, "RECENT_SESSIONS_KEPT", 4):
            catalog.load_tasks()

        self.assertEqual(sorted(catalog.TASKS), ["s-0002", "s-0003"])
        self.assertEqual(sorted(catalog.TASKS._recent), ["s-0001", "s-0016", "s-0017", "s-0018", "s-0019"])
        self.assertTrue(all("logs" not in task for task in catalog.TASKS._recent.values()))
        self.assertEqual(catalog.TASKS["s-0007"]["result"]["message"], "session 7")

    def test_a_start_reads_the_newest_ended_one_of_a_vm_whose_next_is_queued(self) -> None:
        stored = [session(1, "failed", job_id="job-2"), session(9, "queued", job_id="job-2"), *map(session, range(2, 8))]
        self.db = FakeCatalog(*stored)
        with patch.object(catalog, "RECENT_SESSIONS_KEPT", 3):
            catalog.load_tasks()

        self.assertIn("s-0001", {task["id"] for task in catalog.TASKS.all_known()})

    def test_a_session_stopped_while_the_queue_was_read_is_not_started(self) -> None:
        catalog.persist_task(session(1, "queued"))
        queued = self.db.get_queued_tasks

        def stopped_meanwhile(limit=None):
            found = queued(limit)
            catalog.persist_task(session(1, "stopped"))
            return found

        with patch.object(self.db, "get_queued_tasks", stopped_meanwhile):
            self.assertEqual(catalog.load_queued_tasks(), [])
        self.assertIsNone(catalog.TASKS.in_memory("s-0001"))

    def test_removal_takes_sessions_from_both_unless_they_changed(self) -> None:
        for number in (1, 2):
            catalog.persist_task(session(number))
        chosen = {task_id: catalog.TASKS[task_id] for task_id in ("s-0001", "s-0002")}
        catalog.persist_task(session(2, warnings=[{"message": "new"}]))

        self.assertEqual(catalog.remove_tasks(chosen), 1)
        self.assertEqual(sorted(self.db.tasks), ["s-0002"])
        self.assertEqual([task["id"] for task in catalog.TASKS.all_known()], ["s-0002"])

    def test_the_export_holds_every_session_with_its_log(self) -> None:
        catalog.persist_task(session(1))
        catalog.persist_task(session(2, "running"))
        exported = catalog.snapshot_catalog()["tasks"]

        self.assertEqual(len(exported), 2)
        self.assertEqual({task_id: task["logs"] for task_id, task in exported.items()}, {
            "s-0001": [{"message": "line of 1"}], "s-0002": [{"message": "line of 2"}],
        })


class CatalogWithoutADatabaseTests(unittest.TestCase):
    def test_every_session_stays_as_before(self) -> None:
        catalog.TASKS.clear()
        self.addCleanup(catalog.TASKS.clear)
        with patch.object(catalog, "get_database", lambda: None):
            catalog.persist_task(session(1))
            self.assertEqual(list(catalog.TASKS), ["s-0001"])
            self.assertEqual(catalog.TASKS["s-0001"]["logs"], [{"message": "line of 1"}])
            self.assertEqual(len(catalog.snapshot_catalog()["tasks"]), 1)


if __name__ == "__main__":
    unittest.main()
