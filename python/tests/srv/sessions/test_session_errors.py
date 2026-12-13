# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import unittest
from unittest.mock import patch

from python.srv.core.mongo_db_wrapper import JOBS, TASKS
from python.srv.services.engine import session_records


def _task(status: str, message: str | None, **result) -> dict:
    return {
        "id": f"s-{status}",
        "job_id": None,
        "task_type": "backup",
        "status": status,
        "created_at": "2026-12-02T00:11:27+00:00",
        "parameters": {},
        "result": {"message": message, **result},
        "logs": [],
    }


class SessionErrorsTests(unittest.TestCase):
    def setUp(self) -> None:
        for mapping in (JOBS, TASKS):
            patcher = patch.dict(mapping, {}, clear=True)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_only_a_failed_session_lists_its_message_as_an_error(self) -> None:
        cases = {
            "queued": "Waiting for a free slot",
            "running": "drive-scsi0: 20%",
            "stopping": "Stop requested",
            "stopped": "Session stop requested",
            "canceled": "Stopped before execution started",
            "completed": "Backup completed",
        }
        for status, message in cases.items():
            with self.subTest(status=status):
                dto = session_records.session_to_dto(_task(status, message))
                self.assertEqual(dto["errors"], [])
                self.assertEqual(dto["message"], message)

    def test_a_failed_session_names_its_failure(self) -> None:
        dto = session_records.session_to_dto(_task("failed", "vzdump of VM 103 failed: job errors", detail="ERROR: write failed"))

        self.assertEqual(dto["errors"], [{"message": "vzdump of VM 103 failed: job errors", "detail": "ERROR: write failed"}])

    def test_a_failed_session_without_a_message_has_no_empty_error(self) -> None:
        self.assertEqual(session_records.session_to_dto(_task("failed", None))["errors"], [])

    def test_warnings_stay_as_the_run_recorded_them(self) -> None:
        task = _task("completed", None)
        task["warnings"] = [{"message": "The provider warned: fleecing image left"}]

        self.assertEqual(session_records.session_to_dto(task)["warnings"], task["warnings"])


if __name__ == "__main__":
    unittest.main()
