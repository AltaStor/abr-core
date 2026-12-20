# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import sys
import threading
import time
from typing import Any, Callable

import requests

from .api.client import AltaStorApiClient
from .errors import CliStructuredError, CommandStopped
from .exit_codes import WATCH_LOST

TERMINAL_SESSION_STATES = {"completed", "failed", "stopped", "canceled"}
SUCCESSFUL_SESSION_STATES = {"completed"}


def session_watch_succeeded(session: dict[str, Any]) -> bool:
    return str(session.get("state") or "") in SUCCESSFUL_SESSION_STATES


_WAIT_STOPPED = "Stopped waiting for the server; a request it already received still runs to the end there."
_BAR_WIDTH = 30
_PLAIN_PRINT_INTERVAL_SECONDS = 5.0

# How long a watch goes on without an answer: longer than a restart of the server takes
_LOST_AFTER_SECONDS = 120.0
_LONGEST_PAUSE_SECONDS = 15.0
_UNAVAILABLE_STATUSES = {502, 503, 504}


def _format_bar(progress: Any) -> str:
    try:
        percent = max(0, min(100, int(progress)))
    except (TypeError, ValueError):
        return "[" + "?" * _BAR_WIDTH + "]  --%"
    filled = int(_BAR_WIDTH * percent / 100)
    return f"[{'#' * filled}{'-' * (_BAR_WIDTH - filled)}] {percent:3d}%"


def _latest_message(session: dict[str, Any]) -> str:
    live_message = session.get("message")
    if live_message:
        return str(live_message)
    
    logs = session.get("logs")
    if isinstance(logs, list) and logs:
        last = logs[-1]
        if isinstance(last, dict) and last.get("message"):
            return str(last["message"])
        
    return str(session.get("state") or "")


def watch_session(
    api_client: AltaStorApiClient,
    session_id: str,
    *,
    poll_seconds: float = 1.0,
    stream: Any = None,
) -> dict[str, Any]:
    if stream is None:
        stream = sys.stderr
    is_tty = bool(getattr(stream, "isatty", lambda: False)())

    try:
        return _follow_session(api_client, session_id, poll_seconds, stream, is_tty)
    except KeyboardInterrupt:
        if is_tty:
            stream.write("\n")
            stream.flush()
        raise CommandStopped(
            f"Stopped following session {session_id}, which still runs on the server; "
            f"abr session stop --id {session_id} stops it."
        ) from None


def _may_answer_later(exc: requests.RequestException) -> bool:
    return exc.response is None or exc.response.status_code in _UNAVAILABLE_STATUSES


def _poll_session(api_client: AltaStorApiClient, session_id: str, stream: Any, is_tty: bool) -> dict[str, Any]:
    """Reads the session. A server that does not answer is asked again with growing pauses, since the session runs on
    there without the CLI."""
    lost_at: float | None = None
    pause = 1.0
    while True:
        try:
            return api_client.get(f"api/v1/sessions/{session_id}", refresh=True)
        except requests.RequestException as exc:
            if not _may_answer_later(exc):
                raise
            now = time.monotonic()
            if lost_at is None:
                lost_at = now
                stream.write(("\n" if is_tty else "") + "The server does not answer; trying again.\n")
                stream.flush()
            elif now - lost_at >= _LOST_AFTER_SECONDS:
                raise CliStructuredError(
                    code="session_watch_lost",
                    message=(
                        f"The server has not answered for {int(now - lost_at)} s while this command followed session "
                        f"{session_id}, which may still be running there ({exc}). Follow it again with: "
                        f"abr session info --id {session_id} --watch"
                    ),
                    exit_code=WATCH_LOST,
                    details={"session_id": session_id},
                ) from exc
            time.sleep(pause)
            pause = min(pause * 2, _LONGEST_PAUSE_SECONDS)


def _follow_session(api_client: AltaStorApiClient, session_id: str, poll_seconds: float, stream: Any, is_tty: bool) -> dict[str, Any]:
    session: dict[str, Any] = {}
    last_line_length = 0
    last_plain_print = 0.0
    while True:
        session = _poll_session(api_client, session_id, stream, is_tty)
        state = str(session.get("state") or "")
        line = f"{_format_bar(session.get('progress'))} {_latest_message(session)}"

        if is_tty:
            stream.write("\r" + line.ljust(last_line_length))
            stream.flush()
            last_line_length = len(line)
        else:
            now = time.monotonic()
            if state in TERMINAL_SESSION_STATES or now - last_plain_print >= _PLAIN_PRINT_INTERVAL_SECONDS:
                stream.write(line + "\n")
                stream.flush()
                last_plain_print = now

        if state in TERMINAL_SESSION_STATES:
            if is_tty:
                stream.write("\n")
                stream.flush()
            return session

        time.sleep(poll_seconds)


def run_with_elapsed_indicator(
    fn: Callable[[], Any],
    *,
    label: str = "Working",
    stream: Any = None,
) -> Any:
    if stream is None:
        stream = sys.stderr
    if not bool(getattr(stream, "isatty", lambda: False)()):
        try:
            return fn()
        except KeyboardInterrupt:
            raise CommandStopped(_WAIT_STOPPED) from None

    done = threading.Event()
    outcome: dict[str, Any] = {}

    def _run() -> None:
        try:
            outcome["value"] = fn()
        except BaseException as exc:
            outcome["error"] = exc
        finally:
            done.set()

    worker = threading.Thread(target=_run, daemon=True)
    start = time.monotonic()
    worker.start()
    line_length = 0
    try:
        while not done.wait(timeout=0.2):
            line = f"{label}... {int(time.monotonic() - start)}s elapsed"
            stream.write("\r" + line.ljust(line_length))
            stream.flush()
            line_length = len(line)
    except KeyboardInterrupt:
        stream.write("\r" + " " * line_length + "\r")
        stream.flush()
        raise CommandStopped(_WAIT_STOPPED) from None
    worker.join()
    stream.write("\r" + " " * line_length + "\r")
    stream.flush()

    if "error" in outcome:
        raise outcome["error"]
    return outcome["value"]
