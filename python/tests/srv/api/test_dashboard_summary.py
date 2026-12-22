# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from python.srv.core.mongo_db_wrapper import BACKUPS, HYPERVISORS, JOBS, REPOSITORIES, RESOURCES_BY_HV, TASKS, delete_backup
from python.srv.api import dashboard
from python.srv.api.dashboard import get_dashboard_summary
from python.srv.services.engine import repository_health, repository_records


class _CleanCatalog(unittest.TestCase):
    def setUp(self) -> None:
        JOBS.clear()
        REPOSITORIES.clear()
        TASKS.clear()
        HYPERVISORS.clear()
        RESOURCES_BY_HV.clear()
        BACKUPS.clear()

    def tearDown(self) -> None:
        JOBS.clear()
        REPOSITORIES.clear()
        TASKS.clear()
        HYPERVISORS.clear()
        RESOURCES_BY_HV.clear()
        BACKUPS.clear()


class DashboardSummaryTests(_CleanCatalog):
    def protected_vms(self) -> int:
        return int(get_dashboard_summary().protected_vms)

    def test_protected_vms_count_available_backups_not_jobs(self) -> None:
        JOBS["job-1"] = {
            "id": "job-1",
            "name": "Backup job",
            "inventory_id": "inv-1",
            "vm_ids": ["vm-1"],
        }
        self.assertEqual(self.protected_vms(), 0)

        BACKUPS["rp-failed"] = {
            "id": "rp-failed",
            "status": "failed",
            "inventory_id": "inv-1",
            "vm_id": "vm-1",
            "vm_name": "vm-one",
        }
        self.assertEqual(self.protected_vms(), 0)

        BACKUPS["rp-ok"] = {
            "id": "rp-ok",
            "status": "available",
            "inventory_id": "inv-1",
            "vm_id": "vm-1",
            "vm_name": "vm-one",
        }
        self.assertEqual(self.protected_vms(), 1)

        delete_backup("rp-ok")
        self.assertEqual(self.protected_vms(), 0)


def _ago(**delta) -> str:
    return (datetime.now(timezone.utc) - timedelta(**delta)).isoformat()


class DashboardRecentTimeTests(_CleanCatalog):
    def _session(self, task_id: str, finished: str | None, started: str, status: str = "completed") -> None:
        TASKS[task_id] = {
            "id": task_id,
            "task_type": "backup",
            "status": status,
            "created_at": started,
            "updated_at": finished or started,
            "result": {"finished_at": finished} if finished else {},
        }

    def test_each_recent_session_says_how_long_ago_it_finished(self) -> None:
        self._session("s-now", _ago(seconds=20), _ago(minutes=1))
        self._session("s-min", _ago(minutes=25), _ago(minutes=30))
        self._session("s-hour", _ago(hours=1, minutes=5), _ago(hours=2))
        self._session("s-days", _ago(days=3), _ago(days=3, minutes=10))

        items = {item.id: item for item in get_dashboard_summary().recent_jobs}

        self.assertEqual(items["s-now"].time, "Just now")
        self.assertEqual(items["s-min"].time, "25 minutes ago")
        self.assertEqual(items["s-hour"].time, "1 hour ago")
        self.assertEqual(items["s-days"].time, "3 days ago")
        self.assertEqual(items["s-min"].finished_at, TASKS["s-min"]["result"]["finished_at"])
        self.assertEqual(items["s-min"].started_at, TASKS["s-min"]["created_at"])

    def test_a_running_session_counts_from_its_start(self) -> None:
        self._session("s-run", None, _ago(minutes=7), status="running")

        item = get_dashboard_summary().recent_jobs[0]

        self.assertEqual((item.time, item.finished_at), ("7 minutes ago", None))

    def test_the_last_started_sessions_are_shown_newest_first(self) -> None:
        for name, minutes in (("s-3", 3), ("s-9", 9), ("s-1", 1), ("s-5", 5), ("s-7", 7)):
            self._session(name, None, _ago(minutes=minutes), status="running")

        self.assertEqual([item.id for item in get_dashboard_summary().recent_jobs], ["s-1", "s-3", "s-5", "s-7"])


class DashboardRecentSizeTests(_CleanCatalog):
    def test_an_empty_catalog_reports_no_recent_backups(self) -> None:
        summary = get_dashboard_summary()
        self.assertEqual((summary.recent_backups_size_tb, summary.recent_backups_size_bytes), (0.0, 0))

    def test_only_available_backups_of_the_last_24_hours_are_added_up(self) -> None:
        BACKUPS["fresh-1"] = {"id": "fresh-1", "status": "available", "created_at": _ago(hours=2), "size_bytes": 1_500_000_000_000}
        BACKUPS["fresh-2"] = {"id": "fresh-2", "status": "available", "created_at": _ago(hours=23), "size_bytes": 250_000_000}
        BACKUPS["old"] = {"id": "old", "status": "available", "created_at": _ago(hours=25), "size_bytes": 9_000_000_000_000}
        BACKUPS["failed"] = {"id": "failed", "status": "failed", "created_at": _ago(hours=1), "size_bytes": 7_000_000_000_000}
        BACKUPS["unsized"] = {"id": "unsized", "status": "available", "created_at": _ago(hours=1), "size_bytes": None}

        summary = get_dashboard_summary()

        self.assertEqual(summary.recent_backups_size_bytes, 1_500_250_000_000)
        self.assertEqual(summary.recent_backups_size_tb, 1.50025)


class DashboardProblemTests(_CleanCatalog):
    def setUp(self) -> None:
        super().setUp()
        self.health = repository_health.RepositoryHealth()
        for target, name, value in (
            (dashboard, "REPOSITORY_HEALTH", self.health),
            (repository_health, "CHECK_EVERY_SECONDS", 0),
        ):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def problems(self) -> dict[str, str]:
        return {item.id: item.message for item in get_dashboard_summary().problem_areas}

    def run_of(self, *states: str, **fields) -> None:
        """A job of one VM per state, whose last run ended so."""
        sessions = [f"s-{number}" for number in range(len(states))]
        for session_id, state in zip(sessions, states):
            TASKS[session_id] = {
                "id": session_id,
                "job_id": "job-1",
                "task_type": "backup",
                "status": state,
                "resource_external_id": f"vm-{session_id}",
                "created_at": _ago(hours=1),
                "result": {"message": "Disk 1: the read failed"},
            }
        JOBS["job-1"] = {
            "id": "job-1",
            "name": "Nightly",
            "enabled": True,
            "last_run": {"id": "run-1", "trigger": "schedule", "started_at": _ago(hours=1), "session_ids": sessions},
            **fields,
        }

    def test_a_job_is_named_while_its_last_run_is_a_failed_one(self) -> None:
        self.run_of("completed", "failed", "completed")
        self.assertEqual(self.problems(), {"job_job-1": "Job 'Nightly' failed on its last run (1 of 3 VMs)"})

        self.run_of("completed", "completed", "completed")
        self.assertEqual(self.problems(), {})

    def test_a_run_that_could_not_begin_is_named_with_its_reason(self) -> None:
        self.run_of(last_run={"id": "run-1", "session_ids": [], "error": "No source of the copy job is left"})
        self.assertEqual(self.problems(), {"job_job-1": "Job 'Nightly' failed on its last run: No source of the copy job is left"})

    def test_a_running_or_disabled_job_is_no_problem(self) -> None:
        self.run_of("failed", "running")
        self.assertEqual(self.problems(), {})

        self.run_of("failed", enabled=False)
        self.assertEqual(self.problems(), {})

    def test_a_job_that_does_not_run_as_scheduled_is_named(self) -> None:
        self.run_of("completed", schedule={"kind": "cron", "expression": "0 2 * * mon#1"}, last_scheduler_error="Hypervisor not found")
        self.assertEqual(
            self.problems(),
            {
                "job_job-1_schedule": "Job 'Nightly' does not run by its schedule, which is not valid: give it anew.",
                "job_job-1_scheduler": "Job 'Nightly' could not be run by its schedule: Hypervisor not found",
            },
        )

    def test_a_repository_is_named_while_its_folder_is_missing(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "repo"
            REPOSITORIES["repo-1"] = {"id": "repo-1", "name": "Main", "type": "local", "path": str(path)}
            problems = self.problems()
            self.assertEqual(list(problems), ["repo_repo-1"])
            self.assertIn("Repository 'Main' is unavailable: ", problems["repo_repo-1"])
            self.assertIn("does not exist, so its disk may not be mounted", problems["repo_repo-1"])

            path.mkdir()
            self.assertEqual(self.problems(), {})

    def test_a_storage_that_does_not_answer_is_named_and_holds_no_request(self) -> None:
        REPOSITORIES["repo-1"] = {"id": "repo-1", "name": "Main", "type": "local", "path": "/mnt/share"}
        answers = threading.Event()
        self.addCleanup(answers.set)
        normalize = repository_records.normalize_repository_record

        def wait_for_storage(record: dict, **catalog) -> dict:
            answers.wait(10)
            return {**normalize(record, **catalog), "storage": {"available": True, "error": None}}

        with (
            patch.object(repository_records, "normalize_repository_record", wait_for_storage),
            patch.object(repository_health, "WAIT_SECONDS", 0.05),
            patch.object(repository_health, "NO_ANSWER_SECONDS", 0),
        ):
            started = datetime.now()
            self.assertEqual(self.problems(), {"repo_repo-1": "Repository 'Main' is unavailable: its storage does not answer"})
            self.assertLess((datetime.now() - started).total_seconds(), 2)

            answers.set()
            self.health._check.join(5)
            self.assertEqual(self.problems(), {})

    def test_the_storage_is_not_asked_for_every_request(self) -> None:
        REPOSITORIES["repo-1"] = {"id": "repo-1", "name": "Main", "type": "local", "path": "/nonexistent/repo"}
        with (
            patch.object(repository_health, "CHECK_EVERY_SECONDS", 60),
            patch.object(repository_records, "normalize_repository_record", wraps=repository_records.normalize_repository_record) as asked,
        ):
            self.assertEqual(self.problems(), self.problems())
        self.assertEqual(asked.call_count, 1)


if __name__ == "__main__":
    unittest.main()
