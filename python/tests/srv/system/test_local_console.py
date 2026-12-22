# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from python.srv import backup_server
from python.srv.core import broker_client
from python.srv.core.console_protocol import CLOCK_CONFIRM, CLOCK_STATUS, SOCKET_ENV
from python.srv.core.mongo_db_wrapper import SYSTEM_STATE
from python.srv.services import audit_service, clock_guard, local_console, rbac

ROOT = Path(__file__).resolve().parents[4]


def block_retention() -> None:
    """The clock of the running server jumps 400 days ahead."""
    clock_guard.load()
    with (
        patch.object(clock_guard, "_now", return_value=datetime.now(timezone.utc) + timedelta(days=400)),
        patch.object(clock_guard, "LOGGER"),
    ):
        clock_guard.tick()


def run_command(*arguments: str) -> subprocess.CompletedProcess[str]:
    """Runs the command of the menu item as the console does, in a process of its own."""
    return subprocess.run(
        [sys.executable, "-m", "python.srv.appliance_action", *arguments],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


class ConsoleCase(unittest.TestCase):
    def setUp(self) -> None:
        SYSTEM_STATE.clear()
        clock_guard.forget()
        self.addCleanup(SYSTEM_STATE.clear)
        self.addCleanup(clock_guard.forget)
        folder = tempfile.TemporaryDirectory(prefix="abr-console-")
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "console.sock"
        self.enterContext(patch.dict(os.environ, {SOCKET_ENV: str(self.path)}))
        self.records: list[dict] = []
        self.enterContext(patch.object(audit_service, "append_audit_record", self.records.append))

    def start_console(self) -> local_console.LocalConsole:
        console = local_console.LocalConsole()
        console.start()
        self.addCleanup(console.stop)
        return console


class MenuItemTests(ConsoleCase):
    def test_a_blocked_clock_is_reset_from_the_console(self) -> None:
        block_retention()
        self.start_console()

        check = run_command("clock-status")
        self.assertEqual((check.returncode, json.loads(check.stdout)), (0, {"needed": True}), check.stderr)
        self.assertIsNotNone(clock_guard.retention_block(), "the check alone must not reset anything")

        reset = run_command("clock-confirm")
        self.assertEqual(reset.returncode, 0, reset.stderr)
        answer = json.loads(reset.stdout)
        self.assertTrue(answer["ok"])
        self.assertIn("Time shift protection is reset", answer["message"])
        self.assertLessEqual(len(answer["message"]), 200, "the console cuts a longer message")

        self.assertIsNone(clock_guard.retention_block())
        self.assertFalse(SYSTEM_STATE["clock"]["blocked"], "the reset has to survive a restart of the server")
        self.assertEqual(json.loads(run_command("clock-status").stdout), {"needed": False})

    def test_without_a_jump_there_is_nothing_to_reset(self) -> None:
        clock_guard.load()
        self.start_console()

        self.assertEqual(json.loads(run_command("clock-status").stdout), {"needed": False})
        answer = json.loads(run_command("clock-confirm").stdout)
        self.assertEqual(
            answer, {"ok": True, "message": "Time shift protection was not active. Nothing had to be reset."}
        )

    def test_a_stopped_server_is_named_as_the_reason(self) -> None:
        for operation in ("clock-status", "clock-confirm"):
            with self.subTest(operation=operation):
                done = run_command(operation)
                self.assertEqual((done.returncode, done.stdout), (1, ""))
                self.assertIn("The backup server cannot be reached", done.stderr.splitlines()[-1])

    def test_an_unknown_operation_is_a_usage_error(self) -> None:
        self.assertEqual(run_command("reboot").returncode, 2)


class AuditTests(ConsoleCase):
    def test_the_reset_is_audited_under_the_name_of_the_console(self) -> None:
        block_retention()
        self.start_console()

        broker_client.call(str(self.path), CLOCK_CONFIRM, {}, timeout=5)

        [record] = self.records
        self.assertEqual(
            (record["function_id"], record["result"], record["user"], record["interface"]),
            ("system.clock_confirm", "allowed", "altastor (Appliance console)", "console"),
        )
        self.assertTrue(record["details"]["was_blocked"])
        self.assertIn(record["function_id"], rbac.FUNCTIONS_BY_ID)
        self.assertEqual(clock_guard.status()["confirmed_by"], "altastor (Appliance console)")

    def test_the_check_leaves_no_record(self) -> None:
        clock_guard.load()
        self.start_console()

        broker_client.call(str(self.path), CLOCK_STATUS, {}, timeout=5)

        self.assertEqual(self.records, [])


class SocketTests(ConsoleCase):
    def refused(self, line: bytes) -> dict:
        with (
            self.assertLogs(local_console.LOGGER, level="WARNING"),
            socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection,
        ):
            connection.settimeout(5)
            connection.connect(str(self.path))
            connection.sendall(line)
            reply = json.loads(connection.makefile("rb").readline())
        self.assertFalse(reply["ok"])
        return reply

    def test_only_its_owner_may_open_the_socket(self) -> None:
        previous = os.umask(0o007)
        self.addCleanup(os.umask, previous)

        self.start_console()

        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_another_user_is_refused(self) -> None:
        block_retention()
        self.start_console()

        with patch.object(local_console, "_peer_uid", return_value=os.geteuid() + 1):
            reply = self.refused(b'{"operation": "clock-confirm", "arguments": {}}\n')

        self.assertIn("may not use the socket", reply["message"])
        self.assertIsNotNone(clock_guard.retention_block())

    def test_only_the_listed_operations_run(self) -> None:
        block_retention()
        self.start_console()

        for line in (
            b'{"operation": "users-list", "arguments": {}}\n',
            b'{"operation": "clock-confirm", "arguments": {"user": "admin"}}\n',
            b'{"operation": ["clock-confirm"], "arguments": {}}\n',
            b'{"operation": "clock-confirm"}\n',
            b"clock-confirm\n",
            b"[]\n",
            b"x" * (local_console.MAX_REQUEST_BYTES + 1),
        ):
            with self.subTest(line=line[:40]):
                self.refused(line)
        self.assertIsNotNone(clock_guard.retention_block())
        self.assertEqual(self.records, [])

    def test_a_silent_client_does_not_hold_the_socket(self) -> None:
        clock_guard.load()
        with patch.object(local_console._RequestHandler, "timeout", 0.2):
            self.start_console()
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as silent:
                with self.assertLogs(local_console.LOGGER, level="WARNING"):
                    silent.connect(str(self.path))
                    result = broker_client.call(str(self.path), CLOCK_STATUS, {}, timeout=5)

        self.assertFalse(result["blocked"])

    def test_a_socket_left_by_a_killed_server_is_replaced(self) -> None:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as left_behind:
            left_behind.bind(str(self.path))
        clock_guard.load()

        self.start_console()

        self.assertFalse(broker_client.call(str(self.path), CLOCK_STATUS, {}, timeout=5)["blocked"])

    def test_a_file_in_place_of_the_socket_is_kept(self) -> None:
        self.path.write_text("not a socket", encoding="utf-8")

        with self.assertLogs(local_console.LOGGER, level="WARNING"):
            self.start_console()

        self.assertEqual(self.path.read_text(encoding="utf-8"), "not a socket")

    def test_without_its_folder_the_console_stays_off(self) -> None:
        with patch.dict(os.environ, {SOCKET_ENV: "/nonexistent/abr-tests/console.sock"}):
            self.start_console().stop()


class ServerTests(ConsoleCase):
    def test_the_socket_lives_as_long_as_the_server(self) -> None:
        with TestClient(backup_server.app):
            self.assertFalse(broker_client.call(str(self.path), CLOCK_STATUS, {}, timeout=5)["blocked"])

        self.assertFalse(self.path.exists())


class CommandImportTests(unittest.TestCase):
    def test_the_command_loads_no_part_of_the_server_it_does_not_need(self) -> None:
        script = (
            "import sys, python.srv.appliance_action;"
            "print(*sorted(name for name in sys.modules if name.startswith('python.srv.')))"
        )
        done = subprocess.run(
            [sys.executable, "-c", script], cwd=ROOT, capture_output=True, text=True, timeout=60, check=True
        )
        self.assertEqual(
            done.stdout.split(),
            [
                "python.srv.appliance_action",
                "python.srv.core",
                "python.srv.core.broker_client",
                "python.srv.core.console_protocol",
            ],
        )


if __name__ == "__main__":
    unittest.main()
