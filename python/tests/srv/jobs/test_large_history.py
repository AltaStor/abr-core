# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The scheduler, the retries and the job list look at the whole history once, however many jobs there are."""

from __future__ import annotations

import random
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from python.srv.core.mongo_db_wrapper import JOBS, TASKS, catalog_records, persist_task
from python.srv.services import backup_retries
from python.srv.services.engine import job_views, session_records
from python.tests.srv.jobs.test_invalid_schedule import _Jobs

STATES = ("queued", "running", "stopping", "completed", "failed", "stopped", "canceled", "pending", "cancelled", "done")


class OpenSessionsTests(_Jobs):
    def session(self, session_id: str, job_id: str, status: str, **fields) -> None:
        now = datetime.now(timezone.utc).isoformat()
        persist_task({
            "id": session_id, "job_id": job_id, "task_type": "backup", "status": status, "hypervisor_id": "hv-1",
            "resource_external_id": "vm-1", "created_at": now, "updated_at": now, "logs": [], **fields,
        })

    def looks(self, module, call) -> int:
        """How often the call goes through all sessions."""
        with patch.object(module, "catalog_records", side_effect=catalog_records) as records:
            call()
        return sum(1 for look in records.call_args_list if look.args[0] is TASKS)

    def test_they_are_grouped_by_job_whatever_older_versions_called_the_state(self) -> None:
        for state in STATES:
            self.session(state, "job-1", state)
        self.session("other", "job-2", "running")
        self.session("no job", None, "running")

        found = {job_id: sorted(task["id"] for task in tasks) for job_id, tasks in session_records.open_sessions_by_job().items()}

        self.assertEqual(found, {"job-1": ["pending", "queued", "running", "stopping"], "job-2": ["other"], "": ["no job"]})
        self.assertEqual(
            session_records._active_sessions_for_job("job-1"),
            [{"id": "pending", "state": "queued"}, {"id": "queued", "state": "queued"}, {"id": "running", "state": "running"}, {"id": "stopping", "state": "stopping"}],
        )

    def test_a_pass_with_nothing_due_and_the_job_list_look_once(self) -> None:
        later = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        for number in range(1, 21):
            self.job(number, next_incremental_run_at=later)
        self.session("s1", "job-1", "running")

        self.assertEqual(self.looks(session_records, self.scheduler._dispatch_due_jobs), 1)
        self.assertEqual(self.looks(session_records, job_views.list_jobs), 1)
        self.assertEqual([job["id"] for job in job_views.list_jobs() if job["active_sessions"]], ["job-1"])

    def test_a_job_started_by_hand_during_the_pass_is_not_started_twice(self) -> None:
        self.job(1)
        self.job(2)
        real = self.scheduler._create_scheduled_tasks

        def start_the_second_by_hand(job, **fields):
            self.session("by hand", "job-2", "queued")
            return real(job, **fields)

        with patch.object(self.scheduler, "_create_scheduled_tasks", side_effect=start_the_second_by_hand):
            self.scheduler._dispatch_due_jobs()
        self.assertEqual(self.started_jobs(), ["job-1", "job-2"])
        self.assertIn("by hand", TASKS)

    def test_a_session_that_ended_during_the_pass_does_not_hold_its_job(self) -> None:
        self.job(1)
        self.job(2)
        self.session("last night", "job-2", "running")
        real = self.scheduler._create_scheduled_tasks

        def the_other_session_ends(job, **fields):
            persist_task({**TASKS["last night"], "status": "completed"})
            return real(job, **fields)

        with patch.object(self.scheduler, "_create_scheduled_tasks", side_effect=the_other_session_ends):
            self.scheduler._dispatch_due_jobs()
        self.assertEqual(self.started_jobs(), ["job-1", "job-2", "job-2"])


class DueRetriesTests(unittest.TestCase):
    def setUp(self) -> None:
        for records in (JOBS, TASKS):
            records.clear()
            self.addCleanup(records.clear)
        self.now = datetime(2026, 12, 22, 12, tzinfo=timezone.utc)
        for number in range(3):
            JOBS[f"job-{number}"] = {"id": f"job-{number}", "name": f"job-{number}", "job_type": "backup", "retry_count": 3, "retry_interval_minutes": 10}

    def test_the_same_backups_are_due_as_when_each_is_looked_up_by_itself(self) -> None:
        chance = random.Random(980)
        for number in range(400):
            created = (self.now - timedelta(minutes=chance.randrange(5000))).isoformat()
            task_id = f"s{number}"
            TASKS[task_id] = {
                "id": task_id, "job_id": f"job-{chance.randrange(3)}", "resource_external_id": f"vm-{chance.randrange(30)}",
                "task_type": chance.choice(("backup", "backup", "restore")), "status": chance.choice(("failed", "failed", "completed", "queued")),
                "created_at": created, "result": {"finished_at": created}, "parameters": {},
            }
        newest = backup_retries._newest_backups()
        alone = {task_id for task_id, task in TASKS.items() if backup_retries.retry_due_at(task)}
        together = {task_id for task_id, task in TASKS.items() if backup_retries.retry_due_at(task, newest)}
        self.assertEqual(together, alone)
        self.assertGreater(len(alone), 20)

        self.assertEqual({retry["parameters"]["retry_of"] for retry in backup_retries.start_due_retries(self.now)}, {
            task_id for task_id in alone if backup_retries._parse(TASKS[task_id]["created_at"]) <= self.now - timedelta(minutes=10)
        })
        self.assertEqual(backup_retries.start_due_retries(self.now), [])
