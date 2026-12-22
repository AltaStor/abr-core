# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from python.srv.api.dashboard import get_dashboard_summary
from python.srv.core import job_scheduler
from python.srv.core.job_scheduler import JobScheduler
from python.srv.core.mongo_db_wrapper import BACKUPS, HYPERVISORS, JOBS, REPOSITORIES, RESOURCES_BY_HV, TASKS
from python.srv.services.api_errors import ApiError
from python.srv.services.engine import job_admin, job_records, job_views, repository_records, schedules

REFUSED = {"kind": "cron", "expression": "0 2 * * mon#1", "timezone": "UTC", "enabled": True}
FULL = {"kind": "weekly", "weekdays": ["Sun"], "time": "01:00", "timezone": "UTC", "enabled": True}


class _Jobs(unittest.TestCase):
    def setUp(self) -> None:
        for store in (HYPERVISORS, JOBS, RESOURCES_BY_HV, TASKS, BACKUPS, REPOSITORIES):
            store.clear()
            self.addCleanup(store.clear)
        self.scheduler = JobScheduler(poll_interval_seconds=0.1)
        HYPERVISORS["hv-1"] = {"id": "hv-1", "name": "Mock", "kind": "mock"}
        RESOURCES_BY_HV["hv-1"] = {
            ("virtual_machine", vm_id): {"resource_type": "virtual_machine", "external_id": vm_id, "name": vm_id, "payload": {}}
            for vm_id in ("vm-1", "vm-2", "vm-3")
        }
        REPOSITORIES["repo-1"] = {"id": "repo-1", "name": "Repo", "type": "local", "path": "/nonexistent/repo-1"}

    def job(self, number: int, **fields) -> dict:
        """A stored job, due a minute ago; the number gives its place in the order of creation."""
        job_id = f"job-{number}"
        due = datetime.now(timezone.utc) - timedelta(minutes=1)
        JOBS[job_id] = {
            "id": job_id,
            "name": job_id,
            "job_type": "backup",
            "inventory_id": "hv-1",
            "hypervisor_id": "hv-1",
            "repo_id": "repo-1",
            "vm_ids": [f"vm-{number}"],
            "vm_names": [f"vm-{number}"],
            "enabled": True,
            "schedule": {"kind": "daily", "time": due.strftime("%H:%M"), "timezone": "UTC", "enabled": True},
            "active_full_schedule": dict(FULL),
            "active_full_next_run_at": (due + timedelta(days=3)).isoformat(),
            "next_incremental_run_at": due.isoformat(),
            "created_at": (due - timedelta(days=30 - number)).isoformat(),
            **fields,
        }
        return JOBS[job_id]

    @staticmethod
    def started_jobs() -> list[str]:
        return sorted(str(task["job_id"]) for task in TASKS.values())


class RefusedScheduleTests(_Jobs):
    def test_the_other_jobs_run_and_every_list_answers(self) -> None:
        self.job(1)
        self.job(2, schedule=dict(REFUSED))
        self.job(3)

        self.scheduler._dispatch_due_jobs()

        self.assertEqual(self.started_jobs(), ["job-1", "job-3"])
        self.assertEqual([job["id"] for job in job_views.list_jobs()], ["job-1", "job-2", "job-3"])
        self.assertEqual(repository_records.list_repository_records()[0]["jobs_count"], 3)
        self.assertEqual(get_dashboard_summary().total_jobs, 3)

    def test_the_job_says_which_schedule_is_refused_and_why(self) -> None:
        job = job_views.job_to_dto(self.job(1, schedule=dict(REFUSED)))

        self.assertEqual((job["schedule"], job["schedule_state"]), (None, "invalid"))
        [entry] = job["invalid_schedules"]
        self.assertEqual((entry["schedule"], entry["value"]), ("schedule", REFUSED))
        self.assertIn("Cron field value", entry["message"])
        self.assertEqual(job_views.job_to_dto(self.job(2))["invalid_schedules"], None)

    def test_each_schedule_of_a_job_stands_alone(self) -> None:
        for key in ("active_full_schedule", "synthetic_full_schedule", "verify_schedule"):
            with self.subTest(key):
                job = job_views.job_to_dto(self.job(1, **{key: dict(REFUSED)}))
                self.assertEqual([entry["schedule"] for entry in job["invalid_schedules"]], [key])
                self.assertIsNone(job[key])
                self.assertEqual(job["schedule"]["type"], "daily")

    def test_the_refused_schedule_stays_until_an_edit_replaces_or_removes_it(self) -> None:
        self.job(1, schedule=dict(REFUSED))

        job_admin.edit_job_record("job-1", {"description": "Web servers"})
        self.assertEqual(JOBS["job-1"]["invalid_schedules"]["schedule"]["value"], REFUSED)

        edited = job_admin.edit_job_record("job-1", {"schedule": {"type": "daily", "time": "02:00", "timezone": "UTC"}})
        self.assertEqual((edited["schedule_state"], edited["invalid_schedules"]), ("enabled", None))
        self.assertNotIn("invalid_schedules", JOBS["job-1"])

        self.job(2, schedule=dict(REFUSED))
        removed = job_admin.edit_job_record("job-2", {"schedule": None})
        self.assertEqual((removed["schedule_state"], removed["invalid_schedules"]), ("manual", None))

    def test_a_refused_full_schedule_is_replaced_by_days_too(self) -> None:
        self.job(1, active_full_schedule=dict(REFUSED), active_full_days=[])

        edited = job_admin.edit_job_record("job-1", {"active_full_days": ["sat"]})

        self.assertEqual((edited["active_full_schedule"]["days"], edited["invalid_schedules"]), (["saturday"], None))

    def test_the_job_can_be_deleted(self) -> None:
        self.job(1, schedule=dict(REFUSED))
        self.assertTrue(job_admin.delete_job_record("job-1")["deleted"])

    def test_a_schedule_the_server_accepts_again_runs_again(self) -> None:
        self.job(1, schedule=dict(REFUSED))
        saved = job_records._persist_canonical_job(JOBS["job-1"])
        self.assertIsNone(saved["schedule"])

        with patch.object(schedules, "validate_cron_expression"):
            self.assertEqual(job_records.normalize_job_record(saved)["schedule"], REFUSED)

    def test_a_request_with_such_a_schedule_is_still_refused(self) -> None:
        self.job(1)
        with self.assertRaises(ApiError):
            job_admin.edit_job_record("job-1", {"schedule": {"type": "cron", "expression": "0 2 * * mon#1"}})


class FailingJobTests(_Jobs):
    def setUp(self) -> None:
        super().setUp()
        for number in (1, 2, 3):
            self.job(number)
        self.failing = True
        create = self.scheduler._create_scheduled_tasks

        def create_or_fail(job: dict, **kwargs) -> list[dict]:
            if self.failing and job["id"] == "job-1":
                raise RuntimeError("the inventory of this job is broken")
            return create(job, **kwargs)

        patcher = patch.object(self.scheduler, "_create_scheduled_tasks", create_or_fail)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_an_error_in_one_job_does_not_keep_the_others_from_running(self) -> None:
        with self.assertLogs(job_scheduler.logger, "ERROR") as logged:
            self.scheduler._dispatch_due_jobs()
            self.scheduler._dispatch_due_jobs()

        self.assertEqual(self.started_jobs(), ["job-2", "job-3"])
        self.assertEqual(len(logged.records), 1)
        self.assertEqual(job_views.job_to_dto(JOBS["job-1"])["last_scheduler_error"], "the inventory of this job is broken")

    def test_the_error_is_gone_once_the_job_runs(self) -> None:
        with self.assertLogs(job_scheduler.logger, "ERROR"):
            self.scheduler._dispatch_due_jobs()
        self.failing = False
        self.scheduler._dispatch_due_jobs()

        self.assertEqual(self.started_jobs(), ["job-1", "job-2", "job-3"])
        self.assertIsNone(job_views.job_to_dto(JOBS["job-1"])["last_scheduler_error"])


class RareCronTests(_Jobs):
    LEAP_DAY = {"kind": "cron", "expression": "30 3 29 2 *", "timezone": "Europe/Kyiv", "enabled": True}

    def test_a_schedule_for_the_leap_day_finds_the_next_one(self) -> None:
        for after, expected in ((2026, "2028-02-29T01:30:00+00:00"), (2096, "2104-02-29T01:30:00+00:00")):
            with self.subTest(after):
                next_run = schedules.schedule_next_run(self.LEAP_DAY, after=datetime(after, 3, 1, tzinfo=timezone.utc))
                self.assertEqual(next_run.isoformat(), expected)

    def test_a_run_that_leaves_no_next_one_is_not_started_again(self) -> None:
        never = {"kind": "cron", "expression": "0 0 31 2 *", "timezone": "UTC", "enabled": True}
        self.job(1, schedule=never)
        self.scheduler._dispatch_due_jobs()
        self.assertEqual(self.started_jobs(), ["job-1"])
        self.assertIsNone(JOBS["job-1"]["next_incremental_run_at"])

        for task in TASKS.values():
            task["status"] = "completed"
        started = time.monotonic()
        with self.assertLogs(job_scheduler.logger, "WARNING") as logged:
            self.scheduler._dispatch_due_jobs()
            self.scheduler._dispatch_due_jobs()
        self.assertEqual(self.started_jobs(), ["job-1"])
        self.assertEqual([record.getMessage() for record in logged.records], ["Skipping schedule of job 'job-1': Unable to compute next cron run"])
        self.assertLess(time.monotonic() - started, 1)


if __name__ == "__main__":
    unittest.main()
