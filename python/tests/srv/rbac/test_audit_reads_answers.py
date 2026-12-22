# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The audit log reads the answer of a request only for a record that takes something from it."""

from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from python.srv.services import audit_service
from python.srv.services.audit_service import AuditContext

ANSWER = {"id": "new-1", "name": "Nightly", "items": [{"id": "s-1"}, {"id": "s-2"}], "token": "t", "user": {"id": "u-1"}}


class AnswersReadForTheAuditLogTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.object(audit_service, "append_audit_record"))
        self.enterContext(patch("python.srv.services.notification_detectors.privileged_action"))
        self.answers_read = 0

    def request(self, function_id: str, *, target: dict | None = None, refresh: bool = False, method: str = "GET") -> dict | None:
        answer = json.dumps(ANSWER).encode()
        read = audit_service._json_body

        def count(raw: bytes | None) -> dict:
            self.answers_read += raw is answer
            return read(raw)

        with patch.object(audit_service, "_json_body", side_effect=count):
            return audit_service.record_request(
                function_id=function_id,
                context=AuditContext(function_id, user="alice", user_id="u-1", role="administrator", target=target),
                headers={"x-abr-refresh": "1"} if refresh else {},
                client="10.0.0.5",
                query={},
                body=b"",
                status=200,
                response_body=answer,
                exc=None,
                method=method,
            )

    def test_a_background_refresh_is_not_recorded_and_its_answer_not_read(self) -> None:
        self.assertIsNone(self.request("session.view", refresh=True))
        self.assertEqual(self.answers_read, 0)

    def test_the_list_a_user_opens_is_recorded_without_reading_it(self) -> None:
        self.assertEqual(self.request("session.view")["function_id"], "session.view")
        self.assertEqual(self.answers_read, 0)

    def test_a_target_with_its_name_needs_no_answer(self) -> None:
        entry = self.request("job.edit", target={"type": "job", "id": "job-1", "name": "Weekly"}, method="PATCH")

        self.assertEqual(entry["target"]["name"], "Weekly")
        self.assertEqual(self.answers_read, 0)

    def test_a_target_without_a_name_gets_it_from_the_answer(self) -> None:
        entry = self.request("job.edit", target={"type": "job", "id": "job-1", "name": None}, method="PATCH")

        self.assertEqual(entry["target"]["name"], "Nightly")

    def test_something_new_is_named_from_the_answer_read_once(self) -> None:
        entry = self.request("job.create", method="POST")

        self.assertEqual(entry["target"], {"type": "job", "id": "new-1", "name": "Nightly"})
        self.assertEqual(self.answers_read, 1)

    def test_the_sessions_a_request_started_come_from_the_answer(self) -> None:
        entry = self.request("job.start", target={"type": "job", "id": "job-1", "name": "Weekly"}, method="POST")

        self.assertEqual((entry["session_id"], entry["details"]["session_ids"]), ("s-1", ["s-1", "s-2"]))


if __name__ == "__main__":
    unittest.main()
