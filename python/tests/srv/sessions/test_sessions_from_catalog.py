# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import copy
import unittest
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from functools import partial
from itertools import product
from typing import Any
from unittest.mock import patch

from python.srv.core import mongo_db_wrapper as catalog
from python.srv.core import task_catalog, task_history
from python.srv.plugins.pve import pve_backup, pve_restore
from python.srv.services import history_retention
from python.srv.services.engine import chain_deletion, replica_changes, session_records
from python.tests.srv.fake_catalog import FakeCatalog

START = datetime(2026, 11, 1, tzinfo=timezone.utc)
STATUSES = ("completed", "failed", "stopped", "completed_with_warnings", "cancelled", "canceled", "running", "queued")
TYPES = ("backup", "backup", "verify", "restore", "replication", "delete")
LEFT = {"backup_snapshot": {"name": "abr"}}


def _session(number: int) -> dict[str, Any]:
    status = STATUSES[number % len(STATUSES)] if number % 5 == 0 else "completed"
    created = START + timedelta(hours=number // 2)
    job_id = None if number % 11 == 0 else ("job-web", "job-db", "job-gone")[number % 3]
    parameters: dict[str, Any] = {"vm_name": f"vm{number % 4}", "repository_id": "repo-1"}
    if number % 7 == 0:
        parameters["copy_job"] = True
    if number % 2:
        parameters["job_name"] = {"job-web": "Web", "job-db": "Databases"}.get(str(job_id), "Gone")
    result: dict[str, Any] = {"progress": 100, "finished_at": (created + timedelta(minutes=9)).isoformat()}
    if number % 4:
        result["message"] = f"end of {number}"
    if number % 13 == 0:
        result.update(LEFT)
    if number % 5 == 1:
        result["pve_run"] = {
            "vmid": str(100 + number % 4) if number % 2 else 100 + number % 4,
            "vzdump_ok": True,
            "finished_at": result["finished_at"],
            "target_vmid": str(100 + number % 4),
            "original_config": {"name": f"old{number}"},
        }
    lines = [f"Backing up for job 'Old {job_id}'", f"end of {number}"]
    if status in ("stopped", "cancelled"):
        lines.append("Session stopped before execution started")
    return {
        "id": f"s{number:03}",
        "job_id": job_id,
        "run_id": f"run-{number // 3}" if number % 4 else None,
        "task_type": TYPES[number // 3 % len(TYPES)],
        "hypervisor_id": "h1",
        "resource_external_id": f"vm-{number % 4}",
        "status": status,
        "parameters": parameters,
        "result": result,
        "logs": [{"timestamp": created.isoformat(), "level": "info", "message": line} for line in lines],
        "created_at": created.isoformat(),
        "updated_at": result["finished_at"],
    }


SESSIONS = [_session(number) for number in range(1, 151)]


class SessionsTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.db: FakeCatalog | None = None
        for target, name, value in (
            (catalog, "get_database", lambda: self.db),
            (catalog, "RECENT_SESSIONS_KEPT", 10),
            (task_catalog, "RECENT_SESSIONS_KEPT", 10),
        ):
            patch.object(target, name, value).start()
        self.addCleanup(patch.stopall)
        for store in (catalog.JOBS, catalog.TASKS):
            store.clear()
            self.addCleanup(store.clear)
        catalog.JOBS["job-web"] = {"id": "job-web", "name": "Web"}
        catalog.JOBS["job-db"] = {"id": "job-db", "name": "Databases"}

    def without_database(self) -> None:
        self.db = None
        catalog.TASKS.clear()
        catalog.TASKS.update((record["id"], copy.deepcopy(record)) for record in SESSIONS)

    def with_database(self) -> FakeCatalog:
        self.db = FakeCatalog(*SESSIONS)
        catalog.load_tasks()
        return self.db

    def same_answer(self, *questions: Callable[[], Any]) -> list[Any]:
        self.without_database()
        before = [ask() for ask in questions]
        self.with_database()
        for place, ask in enumerate(questions):
            with self.subTest(place=place):
                self.assertEqual(ask(), before[place])
        return before


class SameAnswersTests(SessionsTestCase):
    def test_most_sessions_are_not_in_the_memory(self) -> None:
        self.with_database()

        self.assertLess(len(catalog.TASKS.all_known()), len(SESSIONS) // 2)

    def test_each_page_and_filter(self) -> None:
        since = (START + timedelta(hours=30)).isoformat()
        asked = product(
            (None, "web", "Databases", "nobody"), (None, "backup", "backup-copy", "restore"), (None, "run-7"), (None, since), ((None, 0), (7, 0), (20, 100), (5, 500))
        )
        filters = [
            {"job_name": job_name, "session_type": session_type, "run_id": run_id, "since": since, "limit": limit, "offset": offset}
            for job_name, session_type, run_id, since, (limit, offset) in asked
        ]
        pages = self.same_answer(*(partial(session_records.list_sessions_page, **chosen) for chosen in filters))
        self.assertGreater(sum(bool(page["items"]) for page in pages), 40)

    def test_the_whole_list_with_logs(self) -> None:
        self.assertEqual(len(self.same_answer(session_records.list_sessions)[0]), len(SESSIONS))

    def test_each_session_and_its_log(self) -> None:
        ids = [record["id"] for record in SESSIONS]
        self.same_answer(*(partial(session_records.get_session, task_id) for task_id in ids))
        logs = self.same_answer(*(partial(session_records.get_session_log, task_id) for task_id in ids))
        self.assertEqual([len(log["logs"]) for log in logs], [len(record["logs"]) for record in SESSIONS])

    def test_stop_of_an_ended_session(self) -> None:
        self.same_answer(*(partial(session_records.stop_session, f"s{number:03}") for number in (1, 5, 10, 15, 20, 100)))

    def test_the_sessions_the_history_clean_up_removes(self) -> None:
        def removed(days: int, count: int) -> list[str]:
            cutoff = START + timedelta(days=days) if days else None
            sessions = task_history.candidates({}, history_retention._OVERVIEW_FIELDS)
            return sorted(history_retention.sessions_to_remove(sessions, cutoff, count))

        limits = ((3, 0), (0, 40), (2, 60), (400, 0))
        self.assertTrue(all(self.same_answer(*(partial(removed, days, count) for days, count in limits))))

    def test_the_vzdump_runs_of_a_vm_whether_its_id_was_noted_as_text_or_number(self) -> None:
        vmids = ("100", "102", "999")
        found = self.same_answer(*(partial(pve_backup.last_vzdump_task, "h1", vmid, "s150") for vmid in vmids))
        self.assertEqual([bool(task_id) for task_id in found], [True, True, False])
        found = self.same_answer(*(partial(pve_restore.earlier_saved_config, "h1", vmid) for vmid in vmids))
        self.assertEqual([bool(config) for config in found], [True, True, False])

    def test_the_run_and_the_previous_replication(self) -> None:
        def of_run(number: int) -> list[str]:
            return [task["id"] for task in task_history.of_run(f"run-{number}")]

        def previous_replication(job_id: str) -> str:
            return (replica_changes._previous_session(job_id, "s150") or {}).get("id") or ""

        self.assertTrue(all(self.same_answer(*(partial(of_run, number) for number in range(50)))))
        previous = self.same_answer(*(partial(previous_replication, job_id) for job_id in ("job-web", "job-db", "job-gone")))
        self.assertTrue(all(previous))

    def test_what_interrupted_sessions_of_a_chain_left(self) -> None:
        repository = {"id": "repo-1", "storage_type": "s3"}

        def left(job_id: str, vm: int) -> list[str]:
            return sorted(task["id"] for task in chain_deletion._chain_leftover_sessions(job_id, f"vm-{vm}", repository))

        with patch("python.srv.services.engine.chain_deletion.is_s3_repository", return_value=True):
            for record in SESSIONS[::5]:
                record["result"]["failure_kind"] = "interrupted"
                self.addCleanup(record["result"].pop, "failure_kind")
            found = self.same_answer(*(partial(left, job_id, vm) for job_id, vm in product(("job-web", "job-db"), range(4))))
        self.assertTrue(any(found))

    def test_a_job_name_kept_on_its_sessions(self) -> None:
        def renamed() -> list[tuple]:
            session_records._keep_job_name_on_sessions({"id": "job-gone", "name": "Kept"})
            return [(record["id"], catalog.TASKS[record["id"]]["parameters"].get("job_name"), len(catalog.TASKS[record["id"]]["logs"])) for record in SESSIONS]

        names = self.same_answer(renamed)[0]
        self.assertIn("Kept", {name for _id, name, _lines in names})
        self.assertTrue(all(task["parameters"]["job_name"] == "Kept" for task in catalog.TASKS.all_known() if task["job_id"] == "job-gone"))


class DatabaseAwayTests(SessionsTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.with_database().away = True

    def test_the_list_shows_what_the_memory_holds(self) -> None:
        page = session_records.list_sessions_page(limit=3)

        self.assertEqual([item["id"] for item in page["items"]], ["s150", "s149", "s148"])
        self.assertEqual(page["total"], len(catalog.TASKS.all_known()))

    def test_open_sessions_are_shown_and_old_ones_are_not_called_missing(self) -> None:
        self.assertEqual(session_records.get_session("s030")["state"], "running")
        with self.assertRaisesRegex(Exception, "refused"):
            session_records.get_session("s001")

    def test_the_run_and_the_previous_replication_are_still_known(self) -> None:
        self.assertEqual([task["id"] for task in task_history.of_run("run-50")], ["s150"])
        self.assertEqual(replica_changes._previous_session("job-web", "s150")["id"], "s138")

    def test_a_saved_configuration_is_taken_from_the_memory(self) -> None:
        self.assertTrue(pve_restore.earlier_saved_config("h1", "100"))

    def test_the_bitmap_check_does_not_guess(self) -> None:
        with self.assertRaisesRegex(Exception, "refused"):
            pve_backup.last_vzdump_task("h1", "100", "now")

    def test_the_history_clean_up_removes_nothing(self) -> None:
        with self.assertRaisesRegex(Exception, "refused"):
            history_retention.sessions_to_remove(task_history.candidates({}), START + timedelta(days=5), 0)


class ListedRecordTests(SessionsTestCase):
    def test_a_session_that_ends_while_the_page_is_read_is_shown_ended(self) -> None:
        db = self.with_database()
        stale = copy.deepcopy(db.tasks["s030"])
        catalog.persist_task({**catalog.TASKS["s030"], "status": "completed"})

        self.assertEqual(task_history._readable({name: value for name, value in stale.items() if name != "logs"})["status"], "completed")

    def test_a_page_reads_no_logs_and_asks_for_the_page_alone(self) -> None:
        db = self.with_database()
        with patch.object(db, "stream", wraps=db.stream) as stream:
            session_records.list_sessions_page(limit=5, offset=20)

        self.assertEqual([(call.kwargs["skip"], call.kwargs["limit"], call.kwargs["fields"]["logs"]) for call in stream.call_args_list if "sort" in call.kwargs], [(20, 5, 0)])


if __name__ == "__main__":
    unittest.main()
