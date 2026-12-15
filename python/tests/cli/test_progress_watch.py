# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import io
import threading
import types
import unittest
from unittest.mock import MagicMock, patch

from python.cli.errors import CommandStopped
from python.cli.progress_watch import run_with_elapsed_indicator, session_watch_succeeded, watch_session


class _FakeStream(io.StringIO):
    def __init__(self, tty: bool) -> None:
        super().__init__()
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


class WatchSessionTests(unittest.TestCase):
    def test_polls_until_terminal_state_and_returns_final_payload(self) -> None:
        responses = [
            {"state": "running", "progress": 10, "logs": [{"message": "Creating backup snapshot"}]},
            {"state": "running", "progress": 55, "logs": [{"message": "Backing up disk 1/1: 55%"}]},
            {"state": "completed", "progress": 100, "logs": [{"message": "Task completed"}]},
        ]
        api_client = MagicMock()
        api_client.get.side_effect = responses

        stream = _FakeStream(tty=False)
        result = watch_session(api_client, "sess-1", poll_seconds=0, stream=stream)

        self.assertEqual(result["state"], "completed")
        self.assertEqual(api_client.get.call_count, 3)
        api_client.get.assert_called_with("api/v1/sessions/sess-1", refresh=True)

    def test_stops_on_every_terminal_state(self) -> None:
        for terminal_state in ("completed", "failed", "stopped", "canceled"):
            api_client = MagicMock()
            api_client.get.return_value = {"state": terminal_state, "progress": None, "logs": []}
            result = watch_session(api_client, "sess-1", poll_seconds=0, stream=_FakeStream(tty=False))
            self.assertEqual(result["state"], terminal_state)
            self.assertEqual(api_client.get.call_count, 1)

    def test_tty_stream_redraws_a_single_line(self) -> None:
        responses = [
            {"state": "running", "progress": 20, "logs": [{"message": "step one"}]},
            {"state": "completed", "progress": 100, "logs": [{"message": "done"}]},
        ]
        api_client = MagicMock()
        api_client.get.side_effect = responses
        stream = _FakeStream(tty=True)

        watch_session(api_client, "sess-1", poll_seconds=0, stream=stream)

        output = stream.getvalue()
        self.assertGreaterEqual(output.count("\r"), 2)
        self.assertIn(" 20%", output)
        self.assertIn("100%", output)
        self.assertIn("step one", output)
        self.assertIn("done", output)

    def test_non_tty_stream_prints_newline_separated_updates_on_terminal_state(self) -> None:
        api_client = MagicMock()
        api_client.get.return_value = {"state": "failed", "progress": 40, "logs": [{"message": "boom"}]}
        stream = _FakeStream(tty=False)

        watch_session(api_client, "sess-1", poll_seconds=0, stream=stream)

        self.assertIn(" 40%", stream.getvalue())
        self.assertIn("boom", stream.getvalue())
        self.assertTrue(stream.getvalue().endswith("\n"))

    def test_live_message_field_is_shown_instead_of_the_stale_last_log_line(self) -> None:
        api_client = MagicMock()
        api_client.get.side_effect = [
            {
                "state": "running",
                "progress": 61,
                "message": "Restoring disk 1/1: 61%",
                "logs": [{"message": "Preparing VM restore for demo-vm"}],
            },
            {"state": "completed", "progress": 100, "logs": []},
        ]
        stream = _FakeStream(tty=True)

        watch_session(api_client, "sess-1", poll_seconds=0, stream=stream)
        self.assertIn("Restoring disk 1/1: 61%", stream.getvalue())

    def test_missing_or_non_numeric_progress_renders_placeholder_not_a_crash(self) -> None:
        api_client = MagicMock()
        api_client.get.return_value = {"state": "completed", "progress": None, "logs": []}
        result = watch_session(api_client, "sess-1", poll_seconds=0, stream=_FakeStream(tty=False))
        self.assertEqual(result["state"], "completed")


    def test_ctrl_c_ends_the_bar_line_and_says_the_session_still_runs_and_how_to_stop_it(self) -> None:
        api_client = MagicMock()
        api_client.get.side_effect = [{"state": "running", "progress": 40, "message": "Backing up disk 1/1: 40%"}, KeyboardInterrupt]
        stream = _FakeStream(tty=True)

        with self.assertRaises(CommandStopped) as stopped:
            watch_session(api_client, "sess-9", poll_seconds=0, stream=stream)

        self.assertEqual(
            str(stopped.exception),
            "Stopped following session sess-9, which still runs on the server; abr session stop --id sess-9 stops it.",
        )
        self.assertTrue(stream.getvalue().endswith("40%\n"))


class SessionWatchSucceededTests(unittest.TestCase):
    def test_completed_is_the_only_successful_state(self) -> None:
        self.assertTrue(session_watch_succeeded({"state": "completed"}))

    def test_every_other_terminal_state_is_unsuccessful(self) -> None:
        for state in ("failed", "stopped", "canceled"):
            self.assertFalse(session_watch_succeeded({"state": state}), state)

    def test_missing_state_is_unsuccessful(self) -> None:
        self.assertFalse(session_watch_succeeded({}))


class RunWithElapsedIndicatorTests(unittest.TestCase):
    def test_non_tty_stream_just_calls_fn_directly(self) -> None:
        calls: list[str] = []

        def fn():
            calls.append("ran")
            return "value"

        result = run_with_elapsed_indicator(fn, stream=_FakeStream(tty=False))
        self.assertEqual(result, "value")
        self.assertEqual(calls, ["ran"])

    def test_tty_stream_still_returns_the_function_result(self) -> None:
        result = run_with_elapsed_indicator(lambda: 42, label="Working", stream=_FakeStream(tty=True))
        self.assertEqual(result, 42)

    def test_exception_from_fn_propagates_unchanged(self) -> None:
        def boom():
            raise ValueError("kaboom")

        with self.assertRaises(ValueError):
            run_with_elapsed_indicator(boom, stream=_FakeStream(tty=True))

    def test_ctrl_c_without_a_terminal_says_the_server_still_finishes_the_request(self) -> None:
        def interrupted():
            raise KeyboardInterrupt

        with self.assertRaises(CommandStopped) as stopped:
            run_with_elapsed_indicator(interrupted, stream=_FakeStream(tty=False))

        self.assertEqual(
            str(stopped.exception), "Stopped waiting for the server; a request it already received still runs to the end there."
        )

    def test_ctrl_c_on_a_terminal_clears_the_elapsed_line_first(self) -> None:
        class Interrupted:
            def __init__(self) -> None:
                self.waits = 0

            def wait(self, timeout: float) -> bool:
                self.waits += 1
                if self.waits > 1:
                    raise KeyboardInterrupt
                return False

            def set(self) -> None:
                pass

        stream = _FakeStream(tty=True)
        threads = types.SimpleNamespace(Thread=threading.Thread, Event=Interrupted)
        with patch("python.cli.progress_watch.threading", threads), self.assertRaises(CommandStopped):
            run_with_elapsed_indicator(lambda: None, label="Rescanning", stream=stream)

        self.assertTrue(stream.getvalue().endswith("\r" + " " * len("Rescanning... 0s elapsed") + "\r"))

    def test_tty_stream_writes_an_elapsed_time_indicator(self) -> None:
        import time

        stream = _FakeStream(tty=True)
        run_with_elapsed_indicator(lambda: time.sleep(0.3), stream=stream)
        self.assertIn("elapsed", stream.getvalue())


if __name__ == "__main__":
    unittest.main()
