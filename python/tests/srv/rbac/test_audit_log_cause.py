# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import logging
import unittest
from unittest.mock import patch

from python.srv.services import audit_service
from python.srv.services.api_errors import api_error
from python.srv.services.audit_service import AuditContext


class AuditLogCauseTests(unittest.TestCase):
    def setUp(self) -> None:
        for name in ("append_audit_record",):
            patcher = patch.object(audit_service, name, side_effect=lambda entry: None)
            patcher.start()
            self.addCleanup(patcher.stop)
        detector = patch("python.srv.services.notification_detectors.privileged_action", side_effect=lambda entry: None)
        detector.start()
        self.addCleanup(detector.stop)

    def _request(self, function_id: str, *, status: int, exc: BaseException | None = None) -> tuple[dict, logging.LogRecord]:
        context = AuditContext(function_id, user="alice", user_id="u-1", role="administrator", target={"type": "inventory", "id": "i-1", "name": "pve-a"})
        with self.assertLogs(audit_service.LOGGER, "INFO") as captured:
            entry = audit_service.record_request(
                function_id=function_id,
                context=context,
                headers={"x-client-type": "cli"},
                client="10.0.0.5",
                query={},
                body=b"",
                status=status,
                response_body=b"{}",
                exc=exc,
            )
        [record] = [item for item in captured.records if item.getMessage().startswith("Audit:")]
        return entry, record

    def test_a_refused_change_is_logged_at_warning_with_its_status_code_and_message(self) -> None:
        exc = api_error(422, "inventory_unreachable", "root@node-a:22 refused this password (Authentication failed)")
        entry, record = self._request("inventory.create", status=422, exc=exc)

        self.assertEqual(record.levelno, logging.WARNING)
        self.assertIn(
            "result=failed status=422 error=inventory_unreachable: root@node-a:22 refused this password (Authentication failed)",
            record.getMessage(),
        )
        self.assertEqual(entry["error"]["code"], "inventory_unreachable")

    def test_a_failed_read_keeps_info_and_still_names_the_cause(self) -> None:
        _entry, record = self._request("job.view", status=404, exc=api_error(404, "job_not_found", "Job not found: nightly"))

        self.assertEqual(record.levelno, logging.INFO)
        self.assertIn("status=404 error=job_not_found: Job not found: nightly", record.getMessage())

    def test_a_denied_request_stays_at_warning_and_names_the_denial(self) -> None:
        _entry, record = self._request("inventory.create", status=403, exc=api_error(403, "permission_denied", "Role auditor may not add inventories"))

        self.assertEqual(record.levelno, logging.WARNING)
        self.assertIn("result=denied status=403 error=permission_denied: Role auditor may not add inventories", record.getMessage())

    def test_an_allowed_request_has_no_error_part(self) -> None:
        _entry, record = self._request("inventory.create", status=201)

        self.assertEqual(record.levelno, logging.INFO)
        self.assertNotIn("error=", record.getMessage())
        self.assertNotIn("status=", record.getMessage())

    def test_credentials_in_the_message_are_masked(self) -> None:
        exc = api_error(422, "invalid_repository", "Could not reach https://admin:s3cr3t@minio.example:9000/bucket")
        entry, record = self._request("repository.create", status=422, exc=exc)

        self.assertNotIn("s3cr3t", record.getMessage())
        self.assertNotIn("s3cr3t", entry["error"]["message"])

    def test_a_secret_on_a_line_of_its_own_is_masked_before_the_lines_are_joined(self) -> None:
        exc = api_error(500, "internal_error", "Server start failed:\nABR_BOOTSTRAP_ADMIN_PASSWORD=Sup3rSecret\nend")
        entry, record = self._request("inventory.create", status=500, exc=exc)

        self.assertNotIn("Sup3rSecret", record.getMessage())
        self.assertNotIn("Sup3rSecret", entry["error"]["message"])
        self.assertNotIn("\n", record.getMessage())

    def test_a_multi_line_error_given_to_record_is_logged_on_one_line(self) -> None:
        with self.assertLogs(audit_service.LOGGER, "INFO") as captured:
            audit_service.record(
                function_id="system.start", result=audit_service.FAILED, user="system", status=500,
                error={"code": "start_failed", "message": "first line\nsecond line"},
            )

        self.assertIn("error=start_failed: first line second line", captured.output[-1])

    def test_a_long_message_is_kept_whole_up_to_its_limit_on_one_line(self) -> None:
        cause = "Datastore 'pve-a' does not have enough free space:\n 4.00 GiB required, 0.50 GiB free. " + "x" * 300
        _entry, record = self._request("restore.start", status=409, exc=api_error(409, "insufficient_datastore_space", cause))

        message = record.getMessage()
        self.assertNotIn("\n", message)
        self.assertIn("free space: 4.00 GiB required, 0.50 GiB free. " + "x" * 300, message)

        _entry, record = self._request("restore.start", status=409, exc=api_error(409, "insufficient_datastore_space", "y" * 2000))
        self.assertIn("… (2000 characters)", record.getMessage())


if __name__ == "__main__":
    unittest.main()
