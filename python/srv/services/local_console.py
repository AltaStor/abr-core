# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The local socket of the Appliance console.

The administrator of the host has no session here, so the console cannot use the API.
This socket gives it the few functions it needs, and only root and the server's own user may use it.
A request is one JSON line, {"operation": ..., "arguments": {}}, and so is the answer, as with the brokers.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import socketserver
import stat
import struct
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from python.srv.core.console_protocol import CLOCK_CONFIRM, CLOCK_STATUS, socket_path

from . import audit_service, clock_guard

LOGGER = logging.getLogger(__name__)

# No user of the server can have this name, because brackets are not allowed in one.
CONSOLE_USER = "altastor (Appliance console)"
CONSOLE_INTERFACE = "console"

SOCKET_MODE = 0o600
MAX_REQUEST_BYTES = 4096
READ_TIMEOUT_SECONDS = 5
STOP_POLL_SECONDS = 0.2
PEERCRED_FORMAT = "3i"


class RequestRefused(Exception):
    pass


def _clock_status() -> dict[str, Any]:
    return clock_guard.status()


def _clock_confirm() -> dict[str, Any]:
    result = clock_guard.confirm(CONSOLE_USER)
    audit_service.record(
        function_id="system.clock_confirm",
        result=audit_service.ALLOWED,
        user=CONSOLE_USER,
        interface=CONSOLE_INTERFACE,
        details={"was_blocked": result["was_blocked"], "confirmed_time": result["server_time"]},
    )
    return result


# All that the console may do: system.view for the clock, and system.clock_confirm.
OPERATIONS: dict[str, Callable[[], dict[str, Any]]] = {
    CLOCK_STATUS: _clock_status,
    CLOCK_CONFIRM: _clock_confirm,
}


def _peer_uid(connection: socket.socket) -> int:
    raw = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize(PEERCRED_FORMAT))
    _pid, uid, _gid = struct.unpack(PEERCRED_FORMAT, raw)
    return uid


def _operation_of(line: bytes) -> str:
    if len(line) > MAX_REQUEST_BYTES or not line.endswith(b"\n"):
        raise RequestRefused(f"the request must be one line of at most {MAX_REQUEST_BYTES} bytes")
    try:
        request = json.loads(line)
    except ValueError as exc:
        raise RequestRefused("the request is not JSON") from exc
    if not isinstance(request, dict) or set(request) != {"operation", "arguments"} or request["arguments"] != {}:
        raise RequestRefused("the request must hold an operation and empty arguments")
    operation = request["operation"]
    if not isinstance(operation, str) or operation not in OPERATIONS:
        raise RequestRefused(f"unknown operation, the console may use {', '.join(sorted(OPERATIONS))}")
    return operation


class _RequestHandler(socketserver.StreamRequestHandler):
    timeout = READ_TIMEOUT_SECONDS

    def handle(self) -> None:
        uid = _peer_uid(self.connection)
        try:
            # The line is read also from a user who is refused, or its sender could get a broken pipe and no reason.
            line = self.rfile.readline(MAX_REQUEST_BYTES + 1)
            if uid not in (0, os.geteuid()):
                raise RequestRefused(f"uid {uid} may not use the socket of the console")
            reply = {"ok": True, "result": OPERATIONS[_operation_of(line)]()}
        except TimeoutError:
            LOGGER.warning("A connection to the socket of the console sent no request in %d s", READ_TIMEOUT_SECONDS)
            return
        except RequestRefused as exc:
            LOGGER.warning("Refused a request on the socket of the console: %s", exc)
            reply = {"ok": False, "code": "refused", "message": str(exc)}
        except Exception as exc:
            LOGGER.exception("A request on the socket of the console failed")
            reply = {"ok": False, "code": "failed", "message": f"{type(exc).__name__}: {exc}"}
        self.wfile.write(json.dumps(reply, separators=(",", ":")).encode() + b"\n")


class _Listener(socketserver.UnixStreamServer):
    def server_bind(self) -> None:
        # The mode is set before the socket listens, so nobody can connect in between.
        super().server_bind()
        os.chmod(self.server_address, SOCKET_MODE)

    def handle_error(self, request: Any, client_address: Any) -> None:
        LOGGER.warning("The socket of the console could not answer a request", exc_info=True)


class LocalConsole:
    """Listens while the server runs. Without the folder of the socket, which systemd makes, it stays off."""

    def __init__(self) -> None:
        self._listener: _Listener | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        path = Path(socket_path())
        if self._listener is not None:
            return
        if not path.parent.is_dir():
            LOGGER.info("The Appliance console has no socket: the folder %s does not exist", path.parent)
            return
        try:
            _remove_socket(path)
            self._listener = _Listener(str(path), _RequestHandler)
        except OSError as exc:
            LOGGER.warning("The Appliance console has no socket, %s could not be opened: %s", path, exc)
            return
        self._thread = threading.Thread(
            target=self._listener.serve_forever, args=(STOP_POLL_SECONDS,), name="local-console", daemon=True
        )
        self._thread.start()
        LOGGER.info("The Appliance console is served on %s", path)

    def stop(self) -> None:
        if self._listener is None:
            return
        self._listener.shutdown()
        self._listener.server_close()
        _remove_socket(Path(str(self._listener.server_address)))
        self._listener = None
        self._thread = None


def _remove_socket(path: Path) -> None:
    """Removes a socket that a server which was killed left behind, and nothing else."""
    try:
        if stat.S_ISSOCK(path.lstat().st_mode):
            path.unlink()
    except FileNotFoundError:
        pass
