# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import unittest

from python.cli.commands.job_commands import JobCommands

WITH_FULLS = "By hand, and scheduled full backups"
DAILY = {"type": "daily", "time": "23:00", "enabled": True}
SUSPENDED = {**DAILY, "enabled": False}


def _text(**job: object) -> str:
    return JobCommands._decorate_job({"job_type": "backup", "schedule": None, "schedule_summary": None, **job})["schedule_summary"]


class JobScheduleTextTests(unittest.TestCase):
    def test_a_job_without_a_regular_schedule_says_that_its_fulls_are_scheduled(self) -> None:
        for key in ("active_full_schedule", "synthetic_full_schedule"):
            with self.subTest(schedule=key):
                self.assertEqual(_text(**{key: DAILY}), WITH_FULLS)
                self.assertEqual(_text(**{key: SUSPENDED}), "Manual only")
        self.assertEqual(_text(active_full_schedule=SUSPENDED, synthetic_full_schedule=DAILY), WITH_FULLS)

    def test_a_disabled_job_names_the_schedule_it_has(self) -> None:
        self.assertEqual(_text(status="disabled", enabled=False, schedule_state="disabled", active_full_schedule=DAILY), WITH_FULLS)

    def test_a_job_nothing_starts_is_manual_only(self) -> None:
        self.assertEqual(_text(), "Manual only")
        self.assertEqual(_text(verify_schedule=DAILY), "Manual only")

    def test_a_regular_schedule_and_one_the_server_refuses_are_shown_as_before(self) -> None:
        self.assertEqual(_text(schedule=DAILY, schedule_summary="Daily at 23:00 (UTC)", active_full_schedule=DAILY), "Daily at 23:00 (UTC)")
        refused = [{"schedule": "schedule", "message": "not valid"}]
        self.assertEqual(_text(invalid_schedules=refused, active_full_schedule=DAILY), "Not valid")

    def test_jobs_of_other_types_keep_their_text(self) -> None:
        for job_type in ("backup-copy", "replication", "config-backup"):
            with self.subTest(job_type=job_type):
                self.assertEqual(_text(job_type=job_type, synthetic_full_schedule=DAILY), "Manual only")


if __name__ == "__main__":
    unittest.main()
