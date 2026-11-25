# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import logging
import unittest
from unittest.mock import patch

from pymongo.errors import ServerSelectionTimeoutError

from python.srv.core import task_pool as tp_mod
from python.srv.services.api_errors import ApiError

DOWN = ServerSelectionTimeoutError("127.0.0.1:27017: [Errno 111] Connection refused")


class PollLoopOutageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.pool = tp_mod.TaskProcessPool(worker_count=1)
        self.enterContext(patch.object(self.pool, "_retry_unrecorded_outcomes"))

    def _poll(self, dispatch: list[BaseException | None], answers: list[bool]) -> list[logging.LogRecord]:
        effects = iter(dispatch)
        replies = iter(answers)
        polls = len(dispatch)

        def run_dispatch() -> None:
            effect = next(effects)
            if effect is not None:
                raise effect

        def wait(_timeout: float) -> bool:
            nonlocal polls
            polls -= 1
            if polls <= 0:
                self.pool._stop_event.set()
            return False

        with (
            patch.object(self.pool, "_dispatch_available_work", side_effect=run_dispatch),
            patch.object(self.pool._stop_event, "wait", side_effect=wait),
            patch.object(tp_mod.db_manager, "catalog_answers", side_effect=lambda: next(replies), create=True),
            self.assertLogs(tp_mod.logger, "DEBUG") as captured,
        ):
            self.pool._poll_loop()
        return [record for record in captured.records if record.levelno >= logging.ERROR]

    def test_an_unreachable_catalog_is_said_once_and_without_a_traceback(self) -> None:
        errors = self._poll([DOWN, DOWN, None, DOWN], [False, False, False, False])

        self.assertEqual(len(errors), 1)
        self.assertIsNone(errors[0].exc_info)
        self.assertIn("catalog database is unreachable (ServerSelectionTimeoutError)", errors[0].getMessage())

    def test_a_catalog_unavailable_refusal_counts_as_the_same_outage(self) -> None:
        errors = self._poll(
            [ApiError(503, "catalog_unavailable", "down"), DOWN],
            [False, False],
        )

        self.assertEqual(len(errors), 1)
        self.assertIn("(ApiError)", errors[0].getMessage())

    def test_a_new_outage_after_the_catalog_answered_is_said_again(self) -> None:
        errors = self._poll([DOWN, DOWN, None, DOWN, DOWN], [False, False, True, False, False])

        self.assertEqual(len(errors), 2)
        self.assertTrue(all(record.exc_info is None for record in errors))

    def test_an_unexpected_error_keeps_its_traceback_every_time(self) -> None:
        errors = self._poll([ValueError("boom"), ValueError("boom")], [True, True])

        self.assertEqual(len(errors), 2)
        self.assertTrue(all(record.exc_info is not None for record in errors))
        self.assertTrue(all("Unexpected error in poll loop" in record.getMessage() for record in errors))

    def test_an_unexpected_error_during_an_outage_still_gets_its_traceback(self) -> None:
        errors = self._poll([DOWN, ValueError("boom"), DOWN], [False, False, False])

        self.assertEqual([record.exc_info is not None for record in errors], [False, True])

    def test_the_catalog_answering_again_is_left_to_the_database_layer(self) -> None:
        records: list[logging.LogRecord] = []
        with patch.object(tp_mod.logger, "info", side_effect=lambda *a, **k: records.append(a)):
            self._poll([DOWN, None], [False, True])

        self.assertEqual(records, [])
        self.assertFalse(self.pool._catalog_outage_reported)


if __name__ == "__main__":
    unittest.main()
