# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import logging
import os
import socket
import threading
from collections.abc import Callable, Sequence

LOGGER = logging.getLogger(__name__)

WAITING = "Waiting for the catalog database"
UNAVAILABLE = "The catalog database is unavailable"
MISSING = "The catalog database is missing. Restore it"
MARKER_UNREADABLE = "The catalog marker of the server cannot be read"
ALL_WELL = ""
STATUS_TEXTS = frozenset({ALL_WELL, WAITING, UNAVAILABLE, MISSING, MARKER_UNREADABLE})
CHECK_SECONDS = 10.0
NOTIFY_SOCKET_ENV = "NOTIFY_SOCKET"
SERVER_MODULE = "python.srv.backup_server"

_LOCK = threading.Lock()
_reported: str | None = None
_send_failed = False


def notifying() -> bool:
    return bool(os.environ.get(NOTIFY_SOCKET_ENV))


def sd_notify(message: str) -> bool:
    global _send_failed
    address = os.environ.get(NOTIFY_SOCKET_ENV, "")
    if address.startswith("@"):
        address = "\0" + address[1:]
    elif not address.startswith("/"):
        return False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM | socket.SOCK_CLOEXEC) as sock:
            sock.connect(address)
            sock.sendall(message.encode("utf-8"))
    except OSError as exc:
        if not _send_failed:
            LOGGER.warning("Could not tell systemd the server's state through %s: %s", NOTIFY_SOCKET_ENV, exc)
        _send_failed = True
        return False
    _send_failed = False
    return True


def report(text: str) -> None:
    global _reported
    if text not in STATUS_TEXTS:
        raise ValueError(f"Not a status text the console knows: {text!r}")
    if not notifying():
        return
    with _LOCK:
        if text == _reported:
            return
        if sd_notify(f"STATUS={text}"):
            _reported = text


def reported() -> str | None:
    return _reported


def report_server_start(argv: Sequence[str]) -> None:
    arguments = list(argv)
    for index, argument in enumerate(arguments[:-1]):
        if argument == "-m" and arguments[index + 1] == SERVER_MODULE:
            report(WAITING)
            return


class DatabaseWatch:
    def __init__(self, answers: Callable[[], bool], interval: float = CHECK_SECONDS) -> None:
        self._answers = answers
        self._interval = interval
        self._stop: threading.Event | None = None
        self._thread: threading.Thread | None = None
        self._answered = True

    def start(self) -> None:
        if not notifying() or self._thread is not None:
            return
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, args=(self._stop,), name="catalog-database-watch", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        if self._stop is not None:
            self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self._interval + 5)
        self._stop = None
        self._thread = None

    def check(self) -> None:
        answers = self._answers()
        if answers != self._answered:
            if answers:
                LOGGER.info("The catalog database answers again; systemd's status of the server is cleared")
            else:
                LOGGER.warning("The catalog database does not answer; systemd's status of the server says so")
            self._answered = answers
        report(ALL_WELL if answers else UNAVAILABLE)

    def _run(self, stop: threading.Event) -> None:
        while not stop.wait(self._interval):
            try:
                self.check()
            except Exception:
                LOGGER.exception("The check of the catalog database for systemd's status failed")
