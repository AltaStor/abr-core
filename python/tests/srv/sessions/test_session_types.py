# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Listing sessions by type: the runs of every kind of job can be asked for on their own."""

from __future__ import annotations

import unittest

from python.srv.core.mongo_db_wrapper import TASKS
from python.srv.services.engine import constants, session_records


def _run_of(job_type: str) -> dict:
    """A finished run of a job of the type, as the catalog holds it."""
    # A backup copy runs as a backup task marked as a copy
    is_copy = job_type == "backup-copy"
    return {
        "id": f"run-of-{job_type}",
        "task_type": "backup" if is_copy else job_type,
        "status": "completed",
        "parameters": {"copy_job": True} if is_copy else {},
        "result": {"progress": 100},
        "created_at": "2026-12-16T02:00:00+00:00",
    }


class SessionTypeFilterTests(unittest.TestCase):
    def setUp(self) -> None:
        TASKS.clear()
        self.addCleanup(TASKS.clear)
        for job_type in constants.JOB_TYPES:
            TASKS[f"run-of-{job_type}"] = _run_of(job_type)

    def test_the_runs_of_every_job_type_are_listed_by_that_type(self) -> None:
        for job_type in constants.JOB_TYPES:
            with self.subTest(job_type=job_type):
                listed = session_records.list_sessions(session_type=job_type, include_logs=False)
                self.assertEqual([(item["id"], item["type"]) for item in listed], [(f"run-of-{job_type}", job_type)])


if __name__ == "__main__":
    unittest.main()
