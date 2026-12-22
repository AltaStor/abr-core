# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import copy
import threading
import unittest
from typing import Any
from unittest.mock import patch

from pymongo.errors import AutoReconnect

from python.srv.core import mongo_db_wrapper
from python.srv.core.mongo_db_wrapper import TASKS, persist_task
from python.srv.core.task_executor import TaskStopRequested
from python.srv.core.task_pool import TaskProcessPool
from python.srv.services.backup_catalog import forget_task_access_lock
from python.srv.services.engine import session_records


class FakeDatabase:
    """Holds sessions as MongoDB does, and can lose a write or only its answer."""

    def __init__(self) -> None:
        self.sessions: dict[str, dict[str, Any]] = {}
        self.whole = 0
        self.changes: list[tuple[dict[str, Any], dict[str, Any]]] = []
        self.lose: str | None = None
        self.before_write = lambda task_id: None

    def _write(self, task_id: str, apply: Any) -> Any:
        self.before_write(task_id)
        lose, self.lose = self.lose, None
        if lose == "the write":
            raise AutoReconnect("no answer")
        answer = apply()
        if lose == "the answer":
            raise AutoReconnect("no answer")
        return answer

    def upsert(self, _collection: str, _field: str, document: dict[str, Any]) -> None:
        self.whole += 1
        self._write(
            document["id"], lambda: self.sessions.setdefault(document["id"], {}).update(copy.deepcopy(document))
        )

    def update_if(
        self, _collection: str, match: dict[str, Any], fields: dict[str, Any], *, added: dict[str, list]
    ) -> bool:
        def apply() -> bool:
            stored = self.sessions.get(match["id"], {})
            sizes = {name: rule["$size"] for name, rule in match.items() if name != "id"}
            if not stored or any(len(stored[name]) != size for name, size in sizes.items()):
                return False
            stored.update(copy.deepcopy(fields))
            for name, entries in added.items():
                stored[name].extend(copy.deepcopy(entries))
            self.changes.append((fields, added))
            return True

        return self._write(match["id"], apply)


class ProgressSaveTests(unittest.TestCase):
    def setUp(self) -> None:
        for records in (TASKS, mongo_db_wrapper._SAVED_SESSIONS):
            records.clear()
            self.addCleanup(records.clear)
        self.database = FakeDatabase()
        self.enterContext(patch.object(mongo_db_wrapper, "get_database", return_value=self.database))
        self.enterContext(patch.object(mongo_db_wrapper, "encrypt_secret", side_effect=lambda value: f"enc:{value}"))
        self.report = TaskProcessPool(worker_count=1)._report_progress
        self.start("s1")

    def start(self, task_id: str) -> None:
        persist_task(
            {
                "id": task_id,
                "task_type": "backup",
                "status": "running",
                "created_at": "2026-12-22T01:00:00+00:00",
                "parameters": {"vm_name": "web01", "encryption_key": "secret"},
                "result": {"progress": 0},
                "warnings": [],
                "logs": [{"level": "info", "message": "Started"}],
            }
        )
        self.database.whole = 0

    def messages(self, source: dict[str, dict[str, Any]]) -> list[str]:
        return [entry["message"] for entry in source["s1"]["logs"]]

    def assert_saved(self) -> None:
        stored, held = dict(self.database.sessions["s1"]), dict(TASKS["s1"])
        for record in (stored, held):
            record.pop("updated_at", None)
        held["parameters"] = {**held["parameters"], "encryption_key": "enc:secret"}
        self.assertEqual(stored, held)

    def test_an_update_writes_only_what_changed(self) -> None:
        self.report("s1", {"progress": 10, "log_entry": False})
        self.report("s1", {"progress": 20, "message": "Copying disk 1"})
        self.report("s1", {"warning": {"message": "Slow disk"}})

        (first, no_lines), (_second, lines), (_third, warnings) = self.database.changes
        self.assertEqual((first, no_lines), ({"result": {"progress": 10}}, {}))
        self.assertEqual([entry["message"] for entry in lines["logs"]], ["Copying disk 1"])
        self.assertEqual(warnings, {"warnings": [{"message": "Slow disk"}]})
        self.assertEqual(self.database.whole, 0)
        self.assert_saved()

    def test_an_encryption_key_in_an_update_is_stored_encrypted(self) -> None:
        self.report("s1", {"log_entry": False, "source": {"encryption_key": "other"}})

        self.assertEqual(self.database.sessions["s1"]["result"]["source"], {"encryption_key": "enc:other"})
        self.assertEqual(TASKS["s1"]["result"]["source"], {"encryption_key": "other"})

    def test_the_database_holds_the_session_after_everything_that_can_happen_to_it(self) -> None:
        steps = {
            "progress": lambda: self.report("s1", {"progress": 10, "message": "Copying"}),
            "a lock on the VM": lambda: self.report("s1", {"log_entry": False, "access_lock": {"vm_name": "web01"}}),
            "the lock is lifted": lambda: forget_task_access_lock("s1", released_message="Lifted"),
            "a verification": lambda: session_records._update_session_result(
                "s1", {"message": "Checked", "checked": 3}
            ),
            "a stop": lambda: session_records.stop_session("s1"),
            "progress of a stopping session": lambda: self.report("s1", {"progress": 11, "message": "Cleaning up"}),
        }
        for label, step in steps.items():
            with self.subTest(label):
                try:
                    step()
                except TaskStopRequested:
                    pass
                self.assert_saved()

    def test_the_next_update_makes_up_for_one_that_did_not_arrive(self) -> None:
        self.database.lose = "the write"
        self.report("s1", {"progress": 10, "message": "First", "access_lock": {"vm_name": "web01"}})
        self.assertEqual(self.messages(self.database.sessions), ["Started"])

        self.report("s1", {"progress": 20, "message": "Second"})

        self.assertEqual(self.messages(self.database.sessions), ["Started", "First", "Second"])
        self.assert_saved()

    def test_an_update_whose_answer_was_lost_is_not_added_twice(self) -> None:
        self.database.lose = "the answer"
        self.report("s1", {"progress": 10, "message": "First", "access_lock": {"vm_name": "web01"}})
        self.report("s1", {"log_entry": False, "access_lock": None})

        self.assertEqual(self.messages(self.database.sessions), ["Started", "First"])
        self.assert_saved()

    def test_a_field_set_back_after_a_lost_answer_is_written_again(self) -> None:
        self.report("s1", {"log_entry": False, "access_lock": None})
        self.database.lose = "the answer"
        self.report("s1", {"log_entry": False, "access_lock": {"vm_name": "web01"}})
        self.report("s1", {"log_entry": False, "access_lock": None})

        self.assertIsNone(self.database.sessions["s1"]["access_lock"])

    def test_a_session_the_database_lost_is_written_whole_again(self) -> None:
        self.database.sessions.clear()
        self.report("s1", {"progress": 10, "message": "Copying"})

        self.assertEqual(self.database.whole, 1)
        self.assert_saved()

    def test_the_other_sessions_go_on_while_the_database_does_not_answer_one(self) -> None:
        self.start("s2")
        waiting, answer = threading.Event(), threading.Event()
        self.addCleanup(answer.set)

        def hang(task_id: str) -> None:
            if task_id == "s1":
                waiting.set()
                answer.wait(10)

        self.database.before_write = hang
        stuck = threading.Thread(target=self.report, args=("s1", {"progress": 10}))
        stuck.start()
        self.assertTrue(waiting.wait(5))

        others = threading.Thread(
            target=lambda: (self.report("s2", {"progress": 30}), session_records.stop_session("s2"))
        )
        others.start()
        others.join(5)

        self.assertFalse(others.is_alive(), "the other session waited for the first one's save")
        self.assertEqual((TASKS["s2"]["result"]["progress"], TASKS["s2"]["status"]), (30, "stopping"))
        answer.set()
        stuck.join(5)
        self.assertEqual(self.database.sessions["s1"]["result"]["progress"], 10)

    def test_nothing_is_kept_of_a_session_that_ended(self) -> None:
        self.start("s2")
        self.report("s2", {"progress": 10})
        persist_task({**TASKS["s1"], "status": "completed"})
        session_records._update_session_result("s2", {"message": "Verified"}, status="completed")

        self.assertEqual(self.database.sessions["s2"]["status"], "completed")
        self.assertEqual(mongo_db_wrapper._SAVED_SESSIONS, {})


if __name__ == "__main__":
    unittest.main()
