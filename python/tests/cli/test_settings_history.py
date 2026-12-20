# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import contextlib
import io
import json
import re
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import requests

from python.cli import abr_cli
from python.cli.exit_codes import INVALID_USAGE, NOT_FOUND, PERMISSION_DENIED

DEFAULTS = {"session_days": 90, "session_count": 10_000, "audit_days": 365, "audit_count": 500_000}
VIEW = {
    **DEFAULTS,
    "session_days": 30,
    "defaults": DEFAULTS,
    "is_default": False,
    "collections": {
        "sessions": {"records": 2198, "oldest_at": "2026-06-01T10:00:00+00:00", "last_sweep_at": "2026-12-03T15:00:00+00:00", "last_removed": 12},
        "audit": {"records": 48745, "oldest_at": "2025-12-01T10:00:00.000000Z", "last_sweep_at": "2026-12-03T15:00:00+00:00", "last_removed": 0},
        "login_sessions": {"records": 3, "oldest_at": "2026-12-03T09:00:00+00:00", "last_sweep_at": "2026-12-03T15:00:00+00:00", "last_removed": 4},
    },
}


def _error(out: str, err: str) -> dict:
    text = out if out.lstrip().startswith("{") else err
    return json.loads(text[text.index("{"):])["error"]


def _response(status_code: int, payload: dict) -> requests.Response:
    response = requests.Response()
    response.status_code = status_code
    response._content = json.dumps(payload).encode("utf-8")
    response.headers["Content-Type"] = "application/json"
    return response


class _Cli(unittest.TestCase):
    def setUp(self) -> None:
        self.calls: list[tuple[str, str, object, object]] = []
        self.replies: list[requests.Response] = []
        self.to_remove = {"sessions": 1240, "audit": 35000, "login_sessions": 2}

        def request(method, url, **kwargs):
            self.calls.append((method, url.split("/api/v1/")[-1], kwargs.get("json"), kwargs.get("params")))
            if self.replies:
                return self.replies.pop(0)
            dry = bool(kwargs.get("params"))
            return _response(200, {**VIEW, "dry_run": dry, "to_remove": self.to_remove})

        self.enterContext(patch("python.cli.api.client.requests.Session.request", side_effect=request))

    def run_cli(self, *argv: str, tty: bool = False, answer: str = "") -> tuple[int, str, str, list[str]]:
        out, err = io.StringIO(), io.StringIO()
        stdin = SimpleNamespace(isatty=lambda: tty, readline=lambda: f"{answer}\n" if answer else "")
        with (
            patch("sys.stdin", stdin),
            patch("builtins.input", side_effect=AssertionError("the question goes to stderr")),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            try:
                code = abr_cli.main(["--base-url", "http://example.test", *argv])
            except SystemExit as exc:
                code = exc.code
        asked = re.findall(r"[^\n]*Continue\? \[y/N\] ", err.getvalue())
        return code, out.getvalue(), err.getvalue(), asked

    def puts(self) -> list[tuple[object, object]]:
        return [(body, params) for method, path, body, params in self.calls if method == "PUT" and path == "system/history"]


class HistoryShowTests(_Cli):
    def test_the_table_has_the_limits_the_defaults_and_the_counts(self) -> None:
        code, out, _err, _asked = self.run_cli("settings", "history", "show")

        self.assertEqual(code, 0)
        self.assertEqual(self.calls[0][:2], ("GET", "system/history"))
        lines = out.splitlines()
        self.assertIn("HISTORY", lines[0])
        self.assertIn("LAST REMOVED", lines[0])
        sessions = next(line for line in lines if line.startswith("sessions"))
        self.assertIn("30 ", sessions)
        self.assertNotIn("30 (default)", sessions)
        self.assertIn("10,000 (default)", sessions)
        self.assertIn("2,198", sessions)
        self.assertIn("2026-06-01T10:00:00Z", sessions)
        audit_line = next(line for line in lines if line.startswith("audit records"))
        self.assertIn("2025-12-01T10:00:00Z", audit_line)
        audit = next(line for line in lines if line.startswith("audit records"))
        self.assertIn("365 (default)", audit)
        self.assertIn("500,000 (default)", audit)
        self.assertTrue(any(line.startswith("login sessions") and "until they expire" in line for line in lines))

    def test_a_limit_turned_off_reads_off(self) -> None:
        self.replies = [_response(200, {**VIEW, "audit_days": 0, "audit_count": 0})]

        _code, out, _err, _asked = self.run_cli("settings", "history", "show")

        audit = next(line for line in out.splitlines() if line.startswith("audit records"))
        self.assertEqual(audit.split()[2:4], ["off", "off"])

    def test_json_is_the_server_payload(self) -> None:
        self.replies = [_response(200, VIEW)]

        code, out, _err, _asked = self.run_cli("--output", "json", "settings", "history", "show")

        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), VIEW)


class HistorySetTests(_Cli):
    def test_only_the_limits_given_are_sent(self) -> None:
        code, _out, _err, _asked = self.run_cli("settings", "history", "set", "--audit-keep-count", "20000", "--yes")

        self.assertEqual(code, 0)
        self.assertEqual(self.puts(), [({"audit_count": 20000}, None)])

    def test_each_option_names_its_field(self) -> None:
        self.run_cli(
            "settings", "history", "set", "--sessions-keep-days", "30", "--sessions-keep-count", "0",
            "--audit-keep-days", "0", "--audit-keep-count", "0", "--yes",
        )

        self.assertEqual(self.puts(), [({"session_days": 30, "session_count": 0, "audit_days": 0, "audit_count": 0}, None)])

    def test_no_option_is_invalid_and_sends_nothing(self) -> None:
        code, out, err, _asked = self.run_cli("--output", "json", "settings", "history", "set")

        self.assertEqual(code, INVALID_USAGE)
        self.assertEqual(_error(out, err)["code"], "invalid_argument")
        self.assertEqual(self.calls, [])

    def test_defaults_alone_go_back_and_with_limits_are_refused(self) -> None:
        self.assertEqual(self.run_cli("settings", "history", "set", "--defaults", "--yes")[0], 0)
        self.assertEqual(self.puts(), [({"use_defaults": True}, None)])
        self.calls.clear()

        code, _out, _err, _asked = self.run_cli("settings", "history", "set", "--defaults", "--sessions-keep-days", "30", "--yes")

        self.assertEqual(code, INVALID_USAGE)
        self.assertEqual(self.calls, [])

    def test_a_value_that_is_not_a_number_is_refused_by_the_parser(self) -> None:
        code, _out, _err, _asked = self.run_cli("settings", "history", "set", "--sessions-keep-days", "ten")

        self.assertEqual(code, INVALID_USAGE)
        self.assertEqual(self.calls, [])

    def test_lowering_a_limit_asks_with_the_dry_run_counts(self) -> None:
        code, _out, _err, asked = self.run_cli("settings", "history", "set", "--sessions-keep-days", "30", tty=True, answer="y")

        self.assertEqual(code, 0)
        self.assertEqual(asked, ["1,240 sessions and 35,000 audit records will be deleted now. Continue? [y/N] "])
        self.assertEqual(self.puts(), [({"session_days": 30}, {"dry_run": "true"}), ({"session_days": 30}, None)])

    def test_any_other_answer_changes_nothing(self) -> None:
        code, _out, _err, _asked = self.run_cli("settings", "history", "set", "--sessions-keep-days", "30", tty=True, answer="")

        self.assertEqual(code, INVALID_USAGE)
        self.assertEqual(self.puts(), [({"session_days": 30}, {"dry_run": "true"})])

    def test_without_a_terminal_it_needs_yes(self) -> None:
        code, out, err, asked = self.run_cli("--output", "json", "settings", "history", "set", "--sessions-keep-days", "30")

        self.assertEqual(code, INVALID_USAGE)
        self.assertEqual(asked, [])
        error = _error(out, err)
        self.assertEqual(error["code"], "confirmation_required")
        self.assertIn("1,240 sessions and 35,000 audit records would be deleted now. Add --yes", error["message"])
        self.assertEqual(self.puts(), [({"session_days": 30}, {"dry_run": "true"})])

    def test_yes_skips_the_dry_run_and_the_question(self) -> None:
        code, _out, _err, asked = self.run_cli("settings", "history", "set", "--sessions-keep-days", "30", "--yes")

        self.assertEqual((code, asked), (0, []))
        self.assertEqual(self.puts(), [({"session_days": 30}, None)])

    def test_nothing_to_delete_saves_without_asking(self) -> None:
        self.to_remove = {"sessions": 0, "audit": 0, "login_sessions": 5}

        code, _out, _err, asked = self.run_cli("settings", "history", "set", "--sessions-keep-days", "120")

        self.assertEqual((code, asked), (0, []))
        self.assertEqual(len(self.puts()), 2)

    def test_dry_run_prints_the_counts_and_changes_nothing(self) -> None:
        code, out, _err, asked = self.run_cli("settings", "history", "set", "--sessions-keep-days", "30", "--dry-run")

        self.assertEqual((code, asked), (0, []))
        self.assertEqual(out, "1,240 sessions, 35,000 audit records and 2 expired login sessions would be deleted now. Nothing was changed.\n")
        self.assertEqual(self.puts(), [({"session_days": 30}, {"dry_run": "true"})])

    def test_one_record_is_singular(self) -> None:
        self.to_remove = {"sessions": 1, "audit": 1, "login_sessions": 1}

        _code, out, _err, _asked = self.run_cli("settings", "history", "set", "--sessions-keep-days", "30", "--dry-run")

        self.assertIn("1 session, 1 audit record and 1 expired login session would be deleted now.", out)

    def test_dry_run_with_defaults_and_yes_only_reports(self) -> None:
        code, _out, _err, asked = self.run_cli("settings", "history", "set", "--defaults", "--dry-run", "--yes")

        self.assertEqual((code, asked), (0, []))
        self.assertEqual(self.puts(), [({"use_defaults": True}, {"dry_run": "true"})])

    def test_a_saved_change_says_what_is_being_deleted(self) -> None:
        code, out, _err, _asked = self.run_cli("settings", "history", "set", "--sessions-keep-days", "30", "--yes")

        self.assertEqual(code, 0)
        self.assertTrue(out.endswith("1,240 sessions and 35,000 audit records are being deleted now.\n"))

    def test_the_question_keeps_json_output_clean(self) -> None:
        code, out, _err, asked = self.run_cli("--output", "json", "settings", "history", "set", "--sessions-keep-days", "30", tty=True, answer="yes")

        self.assertEqual(code, 0)
        self.assertEqual(len(asked), 1)
        self.assertEqual(json.loads(out)["session_days"], 30)
        self.assertNotIn("Continue?", out)

    def test_a_failing_save_after_yes_prints_no_result(self) -> None:
        self.replies = [
            _response(200, {**VIEW, "dry_run": True, "to_remove": self.to_remove}),
            _response(500, {"error": {"code": "internal_error", "message": "boom"}}),
        ]

        code, out, _err, _asked = self.run_cli("settings", "history", "set", "--sessions-keep-days", "30", tty=True, answer="y")

        self.assertEqual(code, 1)
        self.assertEqual(out, "")

    def test_dry_run_json_is_the_server_payload(self) -> None:
        code, out, _err, _asked = self.run_cli("--output", "json", "settings", "history", "set", "--audit-keep-days", "30", "--dry-run")

        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["to_remove"], self.to_remove)

    def test_the_core_refusal_of_a_range_is_printed(self) -> None:
        message = "audit_days must be 0 or a whole number from 30 to 3,650: the days an audit record is kept, 0 turns this limit off"
        self.replies = [_response(422, {"error": {"code": "invalid_history_settings", "message": message, "details": {"fields": {"audit_days": 10}}}})]

        code, out, err, _asked = self.run_cli("--output", "json", "settings", "history", "set", "--audit-keep-days", "10")

        self.assertEqual(code, INVALID_USAGE)
        self.assertEqual(_error(out, err), {"code": "invalid_history_settings", "message": message, "details": {"fields": {"audit_days": 10}}})

    def test_a_role_without_the_function_gets_the_core_refusal(self) -> None:
        self.replies = [_response(403, {"error": {"code": "permission_denied", "message": "Your role does not allow system.history"}})]

        code, _out, _err, _asked = self.run_cli("settings", "history", "set", "--sessions-keep-days", "30", tty=True, answer="y")

        self.assertEqual(code, PERMISSION_DENIED)
        self.assertEqual(len(self.puts()), 1)


class UnknownSessionTests(_Cli):
    def test_info_and_log_of_an_unknown_session_point_to_the_history_limits(self) -> None:
        for command in ("info", "log"):
            self.replies = [_response(404, {"error": {"code": "session_not_found", "message": "Session not found: gone-1", "details": {"record_id": "gone-1"}}})]

            code, out, err, _asked = self.run_cli("--output", "json", "session", command, "--id", "gone-1")

            self.assertEqual(code, NOT_FOUND, command)
            error = _error(out, err)
            self.assertEqual(error["code"], "session_not_found")
            self.assertEqual(
                error["message"],
                "Session not found: gone-1. Sessions past the history limits are removed (abr settings history show).",
            )

    def test_a_server_message_ending_with_a_period_gets_no_second_one(self) -> None:
        self.replies = [_response(404, {"error": {"code": "session_not_found", "message": "Session not found: gone-1."}})]

        _code, out, err, _asked = self.run_cli("--output", "json", "session", "info", "--id", "gone-1")

        self.assertTrue(_error(out, err)["message"].startswith("Session not found: gone-1. Sessions past"))

    def test_watch_of_an_unknown_session_gets_the_hint(self) -> None:
        self.replies = [_response(404, {"error": {"code": "session_not_found", "message": "Session not found: gone-1"}})]

        code, out, err, _asked = self.run_cli("--output", "json", "session", "info", "--id", "gone-1", "--watch")

        self.assertEqual(code, NOT_FOUND)
        self.assertIn("abr settings history show", _error(out, err)["message"])

    def test_a_404_body_that_is_not_an_object_keeps_the_usual_mapping(self) -> None:
        for body in (["x"], "Not Found"):
            self.replies = [_response(404, body)]

            code, out, err, _asked = self.run_cli("--output", "json", "session", "info", "--id", "x")

            self.assertEqual(code, NOT_FOUND, body)
            self.assertNotIn("history limits", out + err)

    def test_other_errors_are_left_as_they_are(self) -> None:
        self.replies = [_response(404, {"error": {"code": "not_found", "message": "Not Found"}})]

        code, out, err, _asked = self.run_cli("--output", "json", "session", "info", "--id", "x")

        self.assertEqual(code, NOT_FOUND)
        self.assertNotIn("history limits", out + err)


if __name__ == "__main__":
    unittest.main()
