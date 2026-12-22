# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import unittest
from unittest.mock import patch

from python.srv.core.mongo_db_wrapper import JOBS, TASKS
from python.srv.services.engine import session_records


def _session(number: int, job_id: str) -> dict:
    return {
        "id": f"s{number:02}",
        "job_id": job_id,
        "task_type": "backup",
        "status": "completed",
        "parameters": {"vm_name": "web"},
        "result": {"progress": 100},
        "logs": [],
        "created_at": f"2026-12-{number:02}T07:00:00+00:00",
        "updated_at": f"2026-12-{number:02}T07:05:00+00:00",
    }


class SessionListTests(unittest.TestCase):
    def setUp(self) -> None:
        for store in (JOBS, TASKS):
            store.clear()
            self.addCleanup(store.clear)
        JOBS["job-web"] = {"id": "job-web", "name": "Web"}
        JOBS["job-db"] = {"id": "job-db", "name": "Databases"}
        for number in range(1, 21):
            TASKS[f"s{number:02}"] = _session(number, "job-web" if number % 2 else "job-db")

    def test_a_page_builds_only_the_sessions_it_shows(self) -> None:
        with patch.object(session_records, "session_to_dto", wraps=session_records.session_to_dto) as build:
            page = session_records.list_sessions_page(limit=3, offset=2)

        self.assertEqual([item["id"] for item in page["items"]], ["s18", "s17", "s16"])
        self.assertEqual(build.call_count, 3)

    def test_the_sessions_of_a_job_are_found_by_its_name_in_any_case(self) -> None:
        sessions = session_records.list_sessions(job_name="WEB")

        self.assertEqual([item["id"] for item in sessions[:2]], ["s19", "s17"])
        self.assertEqual({item["job"]["name"] for item in sessions}, {"Web"})

    def test_a_deleted_job_no_longer_matches_by_name_and_its_sessions_say_it_is_deleted(self) -> None:
        del JOBS["job-web"]

        self.assertEqual(session_records.list_sessions(job_name="Web"), [])
        self.assertTrue(session_records.list_sessions()[1]["job"]["deleted"])

    def test_a_job_with_an_invalid_schedule_does_not_break_the_list(self) -> None:
        JOBS["job-db"]["schedule"] = {"kind": "no such kind"}

        self.assertEqual(len(session_records.list_sessions()), 20)


if __name__ == "__main__":
    unittest.main()
