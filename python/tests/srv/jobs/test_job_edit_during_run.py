# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""An edit of a job and a run of it that is just starting or ending: both have to stay in the job's record."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from python.srv.core.job_scheduler import JobScheduler
from python.srv.core.mongo_db_wrapper import (
    BACKUPS,
    HYPERVISORS,
    JOBS,
    REPOSITORIES,
    RESOURCES_BY_HV,
    TASKS,
    update_job,
)
from python.srv.services import backup_keys
from python.srv.services.api_errors import ApiError
from python.srv.services.engine import job_admin, job_records, job_start

HOURLY = {"kind": "periodic", "every": "1h", "interval_minutes": 60, "timezone": "UTC", "enabled": True}
NIGHTLY = {"type": "daily", "time": "03:00", "timezone": "UTC", "enabled": True}


def _ago(**span) -> str:
    return (datetime.now(timezone.utc) - timedelta(**span)).isoformat()


class JobEditDuringRunTests(unittest.TestCase):
    def setUp(self) -> None:
        for store in (BACKUPS, HYPERVISORS, JOBS, REPOSITORIES, RESOURCES_BY_HV, TASKS):
            store.clear()
            self.addCleanup(store.clear)
        self.scheduler = JobScheduler(poll_interval_seconds=0.1)
        HYPERVISORS["hv-1"] = {"id": "hv-1", "kind": "mock"}
        REPOSITORIES["repo-1"] = {"id": "repo-1", "name": "Repo", "type": "local", "path": "/tmp/repo-1"}
        RESOURCES_BY_HV["hv-1"] = {}
        self.add_job("job-1", "vm-1", created_at=_ago(hours=3))

    def add_job(self, job_id: str, vm_id: str, created_at: str) -> None:
        """A job that runs every hour and has been due for a minute."""
        RESOURCES_BY_HV["hv-1"][("virtual_machine", vm_id)] = {
            "resource_type": "virtual_machine",
            "external_id": vm_id,
            "name": f"demo-{vm_id}",
            "payload": {},
            "discovered_at": _ago(minutes=5),
        }
        JOBS[job_id] = job_records.normalize_job_record(
            {
                "id": job_id,
                "name": f"hourly-{job_id}",
                "job_type": "backup",
                "inventory_id": "hv-1",
                "hypervisor_id": "hv-1",
                "repo_id": "repo-1",
                "vm_ids": [vm_id],
                "vm_names": [f"demo-{vm_id}"],
                "schedule": HOURLY,
                "next_incremental_run_at": _ago(minutes=1),
                "enabled": True,
                "created_at": created_at,
            }
        )

    def while_starting(self, action):
        """Runs action once the scheduler has read the job and is creating its sessions."""
        create = self.scheduler._create_scheduled_tasks

        def create_after_action(*args, **kwargs):
            action()
            return create(*args, **kwargs)

        return patch.object(self.scheduler, "_create_scheduled_tasks", create_after_action)

    def test_an_edit_made_while_a_run_starts_is_kept_with_the_run(self) -> None:
        with self.while_starting(lambda: job_admin.edit_job_record("job-1", {"name": "web", "description": "Web servers"})):
            self.scheduler._dispatch_due_jobs()

        [session] = TASKS.values()
        job = JOBS["job-1"]
        self.assertEqual((job["name"], job["description"]), ("web", "Web servers"))
        self.assertEqual((job["last_session_id"], job["last_run"]["session_ids"]), (session["id"], [session["id"]]))
        self.assertGreater(job["next_incremental_run_at"], datetime.now(timezone.utc).isoformat())

    def test_a_schedule_given_while_a_run_starts_sets_the_next_run(self) -> None:
        with self.while_starting(lambda: job_admin.edit_job_record("job-1", {"schedule": NIGHTLY})):
            self.scheduler._dispatch_due_jobs()

        job = JOBS["job-1"]
        self.assertEqual(job["schedule"]["time"], "03:00")
        self.assertEqual(datetime.fromisoformat(job["next_incremental_run_at"]).strftime("%H:%M"), "03:00")

    def test_a_job_disabled_while_a_run_starts_stays_disabled(self) -> None:
        with self.while_starting(lambda: job_admin.edit_job_record("job-1", {"enabled": False})):
            self.scheduler._dispatch_due_jobs()

        job = JOBS["job-1"]
        self.assertEqual((job["enabled"], job["status"], job["next_incremental_run_at"]), (False, "disabled", None))

    def test_a_job_removed_while_a_run_starts_does_not_come_back(self) -> None:
        with self.while_starting(lambda: JOBS.pop("job-1")):
            self.scheduler._dispatch_due_jobs()

        self.assertEqual(JOBS, {})

    def test_a_job_disabled_while_the_jobs_before_it_start_is_not_started(self) -> None:
        self.add_job("job-2", "vm-2", created_at=_ago(hours=2))
        started = []

        def disable_the_second() -> None:
            if not started:
                started.append(True)
                job_admin.edit_job_record("job-2", {"enabled": False})

        with self.while_starting(disable_the_second):
            self.scheduler._dispatch_due_jobs()

        self.assertEqual([session["job_id"] for session in TASKS.values()], ["job-1"])

    def test_a_manual_start_keeps_an_edit_made_meanwhile(self) -> None:
        create = job_start._create_backup_session

        def create_after_edit(*args, **kwargs):
            job_admin.edit_job_record("job-1", {"description": "web"})
            return create(*args, **kwargs)

        with patch.object(job_start, "_create_backup_session", create_after_edit):
            answer = job_start.start_job_record("job-1")

        job = JOBS["job-1"]
        self.assertEqual(job["description"], "web")
        self.assertEqual(job["last_session_id"], answer["items"][0]["id"])

    def while_editing(self, action):
        """Runs action once the edit has read the job and before it saves it."""
        summary = job_admin.schedules._render_schedule_summary
        done = []

        def after_action(schedule):
            if not done:
                done.append(True)
                action()
            return summary(schedule)

        return patch.object(job_admin.schedules, "_render_schedule_summary", after_action)

    def test_a_run_that_started_during_an_edit_is_kept(self) -> None:
        with self.while_editing(self.scheduler._dispatch_due_jobs):
            job_admin.edit_job_record("job-1", {"description": "web"})

        [session] = TASKS.values()
        job = JOBS["job-1"]
        self.assertEqual((job["description"], job["last_session_id"]), ("web", session["id"]))
        self.assertGreater(job["next_incremental_run_at"], datetime.now(timezone.utc).isoformat())

    def test_an_encryption_key_added_during_an_edit_of_the_same_settings_is_kept(self) -> None:
        point = {"job_id": "job-1", "encryption_key_id": 3}
        with self.while_editing(lambda: backup_keys._note_job_key(point, "an earlier key")):
            job_admin.edit_job_record("job-1", {"task_parameters": {"compression_level": 5}})

        parameters = JOBS["job-1"]["task_parameters"]
        self.assertEqual(parameters["compression_level"], 5)
        self.assertIn({"key_id": 3, "key": "an earlier key"}, parameters["encryption_keys"])

    def test_two_edits_of_different_settings_at_once_are_both_kept(self) -> None:
        with self.while_editing(lambda: job_admin.edit_job_record("job-1", {"name": "web"})):
            job_admin.edit_job_record("job-1", {"description": "Web servers"})

        self.assertEqual((JOBS["job-1"]["name"], JOBS["job-1"]["description"]), ("web", "Web servers"))

    def test_an_edit_of_a_job_removed_meanwhile_says_so_and_does_not_bring_it_back(self) -> None:
        with self.while_editing(lambda: JOBS.pop("job-1")):
            with self.assertRaises(ApiError) as refused:
                job_admin.edit_job_record("job-1", {"description": "web"})

        self.assertEqual((refused.exception.status_code, refused.exception.code), (404, "job_not_found"))
        self.assertEqual(JOBS, {})


class UpdateJobTests(unittest.TestCase):
    def setUp(self) -> None:
        JOBS.clear()
        self.addCleanup(JOBS.clear)

    def test_the_change_is_made_on_the_stored_job(self) -> None:
        JOBS["job-1"] = {"id": "job-1", "name": "web"}

        saved = update_job("job-1", lambda job: {**job, "last_run_at": "now"})

        self.assertEqual(saved, {"id": "job-1", "name": "web", "last_run_at": "now"})
        self.assertEqual(JOBS["job-1"], saved)

    def test_nothing_is_saved_for_a_job_that_is_gone_or_a_change_that_declines(self) -> None:
        JOBS["job-1"] = {"id": "job-1"}

        self.assertIsNone(update_job("job-2", lambda job: {**job, "id": "job-2"}))
        self.assertIsNone(update_job("job-1", lambda job: None))
        self.assertEqual(JOBS, {"job-1": {"id": "job-1"}})


if __name__ == "__main__":
    unittest.main()
