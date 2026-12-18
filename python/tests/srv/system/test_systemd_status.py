# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import ast
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from pymongo import _csot
from pymongo.errors import OperationFailure, ServerSelectionTimeoutError

from python.srv.core import mongo_db_wrapper, systemd_status
from python.srv.core.systemd_status import (
    ALL_WELL,
    MISSING,
    UNAVAILABLE,
    WAITING,
    DatabaseWatch,
)

REPO_ROOT = Path(__file__).resolve().parents[4]
SECRET_URI = "mongodb://abr:s3cret-pass@10.0.0.5:27017/?authSource=admin"


class NotifySocket:
    def __init__(self, test: unittest.TestCase, *, abstract: bool = False) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        test.addCleanup(self.sock.close)
        if abstract:
            name = f"et-test-notify-{os.getpid()}-{id(self)}"
            self.sock.bind("\0" + name)
            address = "@" + name
        else:
            folder = test.enterContext(tempfile.TemporaryDirectory())
            address = str(Path(folder) / "notify")
            self.sock.bind(address)
        self.sock.settimeout(2)
        test.enterContext(patch.dict(os.environ, {systemd_status.NOTIFY_SOCKET_ENV: address}))

    def messages(self) -> list[str]:
        received = []
        self.sock.setblocking(False)
        try:
            while True:
                received.append(self.sock.recv(4096).decode())
        except BlockingIOError:
            pass
        finally:
            self.sock.settimeout(2)
        return received

    def next(self) -> str:
        return self.sock.recv(4096).decode()


class StatusCase(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.object(systemd_status, "_reported", None))
        self.enterContext(patch.object(systemd_status, "_send_failed", False))
        self.enterContext(patch.dict(os.environ))
        os.environ.pop(systemd_status.NOTIFY_SOCKET_ENV, None)


class ReportTests(StatusCase):
    def test_each_text_of_the_table_reaches_systemd_as_status(self) -> None:
        notify = NotifySocket(self)

        for text in (WAITING, UNAVAILABLE, MISSING, ALL_WELL):
            systemd_status.report(text)

        self.assertEqual(notify.messages(), [f"STATUS={text}" for text in (WAITING, UNAVAILABLE, MISSING, ALL_WELL)])

    def test_the_texts_fit_the_console(self) -> None:
        for text in systemd_status.STATUS_TEXTS:
            self.assertLessEqual(len(text), 70, text)
            self.assertNotIn("\n", text)

    def test_an_abstract_socket_is_reached_too(self) -> None:
        notify = NotifySocket(self, abstract=True)

        systemd_status.report(UNAVAILABLE)

        self.assertEqual(notify.next(), f"STATUS={UNAVAILABLE}")

    def test_the_same_text_is_sent_once(self) -> None:
        notify = NotifySocket(self)

        systemd_status.report(UNAVAILABLE)
        systemd_status.report(UNAVAILABLE)
        systemd_status.report(ALL_WELL)

        self.assertEqual(notify.messages(), [f"STATUS={UNAVAILABLE}", "STATUS="])

    def test_a_text_outside_the_table_is_refused_so_no_exception_text_reaches_systemd(self) -> None:
        notify = NotifySocket(self)

        with self.assertRaises(ValueError):
            systemd_status.report(f"The catalog database cannot be reached at {SECRET_URI}")

        self.assertEqual(notify.messages(), [])

    def test_without_a_notify_socket_nothing_is_sent_and_nothing_fails(self) -> None:
        with patch.object(systemd_status.socket, "socket") as opened:
            systemd_status.report(UNAVAILABLE)

        opened.assert_not_called()
        self.assertFalse(systemd_status.sd_notify("STATUS=x"))
        self.assertIsNone(systemd_status.reported())

    def test_a_socket_that_is_gone_is_named_once_and_tried_again_later(self) -> None:
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {systemd_status.NOTIFY_SOCKET_ENV: str(Path(folder) / "gone")}))

        with self.assertLogs(systemd_status.LOGGER, "WARNING") as logs:
            systemd_status.report(UNAVAILABLE)
            systemd_status.report(UNAVAILABLE)

        self.assertEqual(len(logs.output), 1)
        self.assertIn("Could not tell systemd", logs.output[0])
        self.assertIsNone(systemd_status.reported())

        notify = NotifySocket(self)
        systemd_status.report(UNAVAILABLE)
        self.assertEqual(notify.messages(), [f"STATUS={UNAVAILABLE}"])

    def test_a_socket_address_systemd_does_not_give_is_left_alone(self) -> None:
        with patch.dict(os.environ, {systemd_status.NOTIFY_SOCKET_ENV: "vsock:2:1234"}):
            self.assertFalse(systemd_status.sd_notify("STATUS=x"))


class ServerStartTests(StatusCase):
    def test_the_server_module_says_it_waits_from_its_first_moment(self) -> None:
        notify = NotifySocket(self)

        systemd_status.report_server_start(["/usr/bin/python3", "-m", systemd_status.SERVER_MODULE])

        self.assertEqual(notify.messages(), [f"STATUS={WAITING}"])

    def test_other_programs_that_import_the_server_package_send_nothing(self) -> None:
        notify = NotifySocket(self)
        argvs = (
            ["/usr/bin/python3", "-m", "unittest", systemd_status.SERVER_MODULE],
            ["/usr/bin/python3", "-m", "python.srv.services.samba_broker"],
            ["/usr/bin/python3", systemd_status.SERVER_MODULE],
            ["/usr/bin/python3", "-m"],
            [],
        )

        for argv in argvs:
            systemd_status.report_server_start(argv)

        self.assertEqual(notify.messages(), [])

    def test_the_status_module_needs_no_heavy_import(self) -> None:
        loaded = self.python("import sys, python.srv.core.systemd_status; print(sorted({'pymongo', 'fastapi'} & set(sys.modules)))")

        self.assertEqual(loaded.stdout.strip(), "[]")

    def test_the_server_module_says_it_waits_before_any_heavy_import(self) -> None:
        head = self.server_head()

        self.assertEqual(
            [ast.unparse(node) for node in head],
            [
                "from __future__ import annotations",
                "import sys",
                "from python.srv.core import systemd_status",
                "systemd_status.report_server_start(sys.orig_argv)",
            ],
        )

    def test_the_head_of_the_server_module_reaches_systemd(self) -> None:
        notify = NotifySocket(self)
        head = ast.unparse(ast.Module(body=self.server_head(), type_ignores=[]))
        code = "import sys; sys.orig_argv[1:] = ['-m', {module!r}]; exec(compile({head!r}, 'head', 'exec'))"

        self.python(code.format(module=systemd_status.SERVER_MODULE, head=head), notify=True)
        self.python(code.format(module="python.srv.brokers.samba_broker", head=head), notify=True)

        self.assertEqual(notify.messages(), [f"STATUS={WAITING}"])

    @staticmethod
    def server_head() -> list[ast.stmt]:
        body = ast.parse((REPO_ROOT / "python" / "srv" / "backup_server.py").read_text(encoding="utf-8")).body
        first_call = next(index for index, node in enumerate(body) if not isinstance(node, (ast.Import, ast.ImportFrom)))
        return body[: first_call + 1]

    def python(self, code: str, *, notify: bool = False) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        if not notify:
            env.pop(systemd_status.NOTIFY_SOCKET_ENV, None)
        return subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, check=True, cwd=REPO_ROOT, env=env
        )


class DatabaseAnswerTests(StatusCase):
    def test_a_ping_that_fails_or_a_database_never_opened_does_not_answer(self) -> None:
        class Db:
            def __init__(self, failure):
                self.failure = failure

            def ping(self):
                if self.failure:
                    raise self.failure

        cases = (
            (Db(None), True),
            (Db(ServerSelectionTimeoutError(f"{SECRET_URI}: connection refused")), False),
            (Db(OperationFailure("Authentication failed.")), False),
            (None, False),
        )
        for db, answers in cases:
            with self.subTest(db=db and db.failure), patch.object(mongo_db_wrapper, "get_database", return_value=db):
                self.assertIs(mongo_db_wrapper.database_answers(), answers)

    def test_a_database_that_hangs_is_given_up_on_in_time_for_the_next_check(self) -> None:
        budgets = []

        class Db:
            def ping(self):
                budgets.append(_csot.get_timeout())

        with patch.object(mongo_db_wrapper, "get_database", return_value=Db()):
            self.assertTrue(mongo_db_wrapper.database_answers())

        self.assertEqual(len(budgets), 1)
        self.assertIsNotNone(budgets[0])
        self.assertLessEqual(budgets[0] + systemd_status.CHECK_SECONDS, 15)


class DatabaseWatchTests(StatusCase):
    def test_a_lost_database_is_reported_and_cleared_when_it_answers_again(self) -> None:
        notify = NotifySocket(self)
        answers = iter([True, False, False, True])
        watch = DatabaseWatch(answers=lambda: next(answers))

        with self.assertLogs(systemd_status.LOGGER, "INFO") as logs:
            for _ in range(4):
                watch.check()

        self.assertEqual(notify.messages(), ["STATUS=", f"STATUS={UNAVAILABLE}", "STATUS="])
        self.assertEqual(len(logs.output), 2)
        self.assertIn("does not answer", logs.output[0])
        self.assertIn("answers again", logs.output[1])

    def test_the_watch_runs_in_the_background_and_stops(self) -> None:
        notify = NotifySocket(self)
        state = {"answers": True}
        watch = DatabaseWatch(answers=lambda: state["answers"], interval=0.05)
        watch.start()
        self.addCleanup(watch.stop)

        self.assertEqual(notify.next(), "STATUS=")
        state["answers"] = False
        self.assertEqual(notify.next(), f"STATUS={UNAVAILABLE}")
        state["answers"] = True
        self.assertEqual(notify.next(), "STATUS=")

        watch.stop()
        self.assertFalse([thread for thread in threading.enumerate() if thread.name == "catalog-database-watch"])

    def test_without_a_notify_socket_the_watch_does_not_run(self) -> None:
        asked = []
        watch = DatabaseWatch(answers=lambda: asked.append(1) or True, interval=0.01)

        watch.start()
        time.sleep(0.1)
        watch.stop()

        self.assertEqual(asked, [])

    def test_a_watch_started_again_after_a_slow_stop_runs_alone(self) -> None:
        NotifySocket(self)
        release = threading.Event()
        calls = []

        def answers():
            calls.append(threading.current_thread())
            release.wait(5)
            return True

        watch = DatabaseWatch(answers=answers, interval=0.01)
        watch.start()
        self.addCleanup(release.set)
        while not calls:
            time.sleep(0.01)
        first = calls[0]
        with patch.object(watch, "_interval", -4.9):
            watch.stop()
        self.assertTrue(first.is_alive())

        watch.start()
        self.addCleanup(watch.stop)
        release.set()
        first.join(2)

        self.assertFalse(first.is_alive())
        live = [thread for thread in threading.enumerate() if thread.name == "catalog-database-watch"]
        self.assertEqual(len(live), 1)

    def test_a_failing_check_does_not_end_the_watch(self) -> None:
        notify = NotifySocket(self)
        outcomes = iter([RuntimeError("boom"), False])

        def answers():
            outcome = next(outcomes, False)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        watch = DatabaseWatch(answers=answers, interval=0.05)
        with self.assertLogs(systemd_status.LOGGER, "ERROR"):
            watch.start()
            self.addCleanup(watch.stop)
            self.assertEqual(notify.next(), f"STATUS={UNAVAILABLE}")


if __name__ == "__main__":
    unittest.main()
