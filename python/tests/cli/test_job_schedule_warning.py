# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from python.cli.parsing.parser_builder import AltaStorParserBuilder

BASE = {"job_type": "backup", "schedule": None, "schedule_summary": "Cron 0 2 * * mon#1 (UTC)", "last_run": None}
REFUSED = {
    **BASE,
    "id": "job-1",
    "name": "nightly",
    "schedule_state": "invalid",
    "invalid_schedules": [{"schedule": "schedule", "message": "Cron field value must be numeric", "value": {"kind": "cron"}}],
    "last_scheduler_error": None,
}
BROKEN = {
    **BASE,
    "id": "job-2",
    "name": "weekly",
    "schedule_state": "enabled",
    "invalid_schedules": None,
    "last_scheduler_error": "Hypervisor not found",
}
SOUND = {**BROKEN, "id": "job-3", "name": "monthly", "last_scheduler_error": None}

REFUSED_WARNING = (
    "Warning: job 'nightly': its schedule is not valid and does not run: Cron field value must be numeric. "
    "Give it anew with abr job edit"
)
BROKEN_WARNING = "Warning: job 'weekly': the scheduler could not handle it: Hypervisor not found"


class _Answer:
    status_code = 200
    content = b"{}"
    headers: dict[str, str] = {}

    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def json(self) -> dict:
        return self._payload

    def raise_for_status(self) -> None:
        return None


class JobScheduleWarningTests(unittest.TestCase):
    def _run(self, *argv: str, output: str = "table") -> tuple[str, str]:
        jobs = {job["id"]: job for job in (REFUSED, BROKEN, SOUND)}

        def answer(_method, url, **_kwargs):
            return _Answer(jobs.get(url.rsplit("/", 1)[-1]) or {"items": list(jobs.values())})

        args = AltaStorParserBuilder().build().parse_args(["--base-url", "http://example.test", "--output", output, *argv])
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch("python.cli.api.client.requests.Session.request", side_effect=answer),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            self.assertEqual(args.handler(args), 0)
        return stdout.getvalue(), stderr.getvalue()

    def test_the_job_list_warns_of_each_job_that_does_not_run_as_scheduled(self) -> None:
        stdout, stderr = self._run("job", "list")

        rows = {line.split()[1]: line for line in stdout.splitlines() if line.startswith("job-")}
        self.assertIn("invalid", rows["nightly"])
        self.assertEqual(stderr.splitlines(), [REFUSED_WARNING, BROKEN_WARNING])

    def test_job_info_shows_the_problem_as_text(self) -> None:
        stdout, stderr = self._run("job", "info", "--id", "job-1")

        self.assertIn("schedule_warning", stdout)
        self.assertNotIn("invalid_schedules", stdout)
        self.assertEqual(stderr.strip(), REFUSED_WARNING)

    def test_a_sound_job_shows_neither_warning_nor_empty_fields(self) -> None:
        stdout, stderr = self._run("job", "info", "--id", "job-3")

        self.assertNotIn("schedule_warning", stdout)
        self.assertNotIn("last_scheduler_error", stdout)
        self.assertEqual(stderr, "")

    def test_json_keeps_the_fields_as_the_api_gives_them(self) -> None:
        stdout, _stderr = self._run("job", "info", "--id", "job-1", output="json")
        self.assertEqual(json.loads(stdout)["invalid_schedules"], REFUSED["invalid_schedules"])


if __name__ == "__main__":
    unittest.main()
