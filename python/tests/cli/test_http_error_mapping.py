# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

import requests

from python.cli import abr_cli
from python.cli.errors import CliError


def _response(status_code: int, payload: dict[str, object]) -> requests.Response:
    response = requests.Response()
    response.status_code = status_code
    response._content = json.dumps(payload).encode("utf-8")
    response.headers["Content-Type"] = "application/json"
    return response


class HttpStatusToExitCodeTests(unittest.TestCase):
    @patch("python.cli.api.client.requests.Session.request")
    def test_a_503_from_the_server_maps_to_the_invalid_state_exit_code(
        self, request_mock: object
    ) -> None:
        request_mock.return_value = _response(
            503,
            {
                "error": {
                    "code": "catalog_unavailable",
                    "message": "The catalog database is unavailable; the change was not applied.",
                }
            },
        )

        with self.assertRaises(SystemExit) as ctx:
            abr_cli.main(
                [
                    "--base-url",
                    "http://example.test",
                    "repo",
                    "add",
                    "--name",
                    "outage-probe",
                    "--type",
                    "local",
                    "--path",
                    "/tmp",
                ]
            )

        self.assertEqual(ctx.exception.code, 4)

    @patch("python.cli.api.client.requests.Session.request")
    def test_a_409_from_the_server_still_maps_to_the_same_exit_code(
        self, request_mock: object
    ) -> None:
        request_mock.return_value = _response(
            409,
            {"error": {"code": "repository_path_overlaps", "message": "Repository path overlaps"}},
        )

        with self.assertRaises(SystemExit) as ctx:
            abr_cli.main(
                [
                    "--base-url",
                    "http://example.test",
                    "repo",
                    "add",
                    "--name",
                    "outage-probe",
                    "--type",
                    "local",
                    "--path",
                    "/tmp",
                ]
            )

        self.assertEqual(ctx.exception.code, 4)


class ValidationErrorTextTests(unittest.TestCase):
    def _refused(self, issues: list[dict[str, object]], *argv: str) -> str:
        payload = {"error": {"code": "validation_error", "message": "Request validation failed", "details": {"issues": issues}}}
        stderr = io.StringIO()
        with (
            patch("python.cli.api.client.requests.Session.request", return_value=_response(422, payload)),
            redirect_stderr(stderr),
            self.assertRaises(SystemExit) as ctx,
        ):
            abr_cli.main(["--base-url", "http://example.test", *argv])
        self.assertEqual(ctx.exception.code, 2)
        return stderr.getvalue()

    def test_a_refused_request_names_the_field_and_its_limit(self) -> None:
        issue = {"location": ["query", "limit"], "message": "Input should be less than or equal to 500", "type": "less_than_equal"}

        shown = self._refused([issue], "session", "list", "--limit", "501")

        told = "Request validation failed: limit: Input should be less than or equal to 500"
        self.assertIn(f"Error: {told}\n", shown)
        self.assertIn(f"API Request failed: {told}\n", shown)

    def test_json_output_keeps_the_message_and_the_issues_apart(self) -> None:
        issue = {"location": ["query", "limit"], "message": "Input should be less than or equal to 500", "type": "less_than_equal"}

        shown = self._refused([issue], "--output", "json", "session", "list", "--limit", "501")

        error = json.loads(shown[shown.index("{"):])["error"]
        self.assertEqual((error["message"], error["details"]), ("Request validation failed", {"issues": [issue]}))

    def test_every_field_is_named_and_a_long_list_is_cut(self) -> None:
        issues = [{"location": ["body", "schedule", f"field{number}"], "message": "Field required"} for number in range(7)]

        text = CliError(code="validation_error", message="Refused", exit_code=2, details={"issues": issues}).to_text()

        self.assertEqual(text, "Error: Refused: " + "; ".join(f"schedule.field{number}: Field required" for number in range(5)) + "; and 2 more")

    def test_an_error_without_readable_issues_keeps_its_message(self) -> None:
        for code, details in (
            ("validation_error", {}),
            ("validation_error", {"issues": None}),
            ("validation_error", {"issues": ["text", {}]}),
            ("repository_in_use", {"issues": [{"location": ["body"], "message": "x"}]}),
        ):
            with self.subTest(code=code, details=details):
                self.assertEqual(CliError(code=code, message="Refused", exit_code=2, details=details).to_text(), "Error: Refused")


if __name__ == "__main__":
    unittest.main()
