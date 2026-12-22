# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import fcntl
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from python.srv.services import apprise_runner, notification_service
from python.srv.services.apprise_runner import Target
from python.srv.services.notification_events import DeliveryError, Notification
from python.tests.srv.notifications.memory import in_memory

WAIT_SECONDS = 10
FIRST = Target(
    "ntfys://ntfy.example.test/first?token=tk_first",
    "first",
    "the first chat",
    ("tk_first",),
)
SECOND = Target(
    "ntfys://ntfy.example.test/second?token=tk_second",
    "second",
    "the second chat",
    ("tk_second",),
)

# A message for the second chat hangs until the program is ended.
APPRISE = """#!/bin/sh
grep -q second "$HOME/apprise.txt" || exit 0
exec sleep 60
"""


class AppriseServerStopTests(unittest.TestCase):
    """The server is stopped while Apprise sends a message."""

    def setUp(self) -> None:
        in_memory(self)
        folder = Path(
            self.enterContext(tempfile.TemporaryDirectory(prefix="abr-stop-test-"))
        )
        program = folder / "apprise"
        program.write_text(APPRISE)
        program.chmod(0o755)
        self.temp = folder / "tmp"
        self.temp.mkdir()
        self.enterContext(patch.object(tempfile, "tempdir", str(self.temp)))
        self.enterContext(patch.dict(os.environ, {"ABR_APPRISE": str(program)}))
        self.addCleanup(notification_service.resume_waiting)
        notification_service.resume_waiting()

    def folders(self) -> list[Path]:
        return sorted(self.temp.glob("abr-apprise-*"))

    def wait_for(self, condition) -> None:
        deadline = time.monotonic() + WAIT_SECONDS
        while not condition():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)

    def left_folder(self, name: str = "abr-apprise-left") -> Path:
        folder = self.temp / name
        (folder / "plugins").mkdir(parents=True)
        (folder / "apprise.txt").write_text(FIRST.url)
        return folder

    def test_the_run_ends_and_its_folder_with_the_address_goes(self) -> None:
        failures: list[DeliveryError] = []

        def send() -> None:
            try:
                apprise_runner.send(
                    SECOND, service="ntfy", title="Title", body="Body", kind="info"
                )
            except DeliveryError as exc:
                failures.append(exc)

        sending = threading.Thread(target=send)
        sending.start()
        self.wait_for(
            lambda: self.folders() and (self.folders()[0] / "apprise.txt").exists()
        )

        began = time.monotonic()
        apprise_runner.stop()

        self.assertEqual(self.folders(), [])
        self.assertLess(time.monotonic() - began, 3)
        sending.join(WAIT_SECONDS)
        self.assertEqual(
            [(exc.code, exc.retryable) for exc in failures], [("server_stopped", True)]
        )
        self.assertEqual(
            str(failures[0]),
            "The server was stopped before the message to the second chat was sent",
        )

    def test_no_run_begins_while_the_server_stops_and_the_next_start_allows_them(
        self,
    ) -> None:
        apprise_runner.stop()
        with self.assertRaises(DeliveryError) as refused:
            apprise_runner.send(
                FIRST, service="ntfy", title="Title", body="Body", kind="info"
            )
        self.assertEqual(
            (refused.exception.code, self.folders()), ("server_stopped", [])
        )

        apprise_runner.start()
        apprise_runner.send(
            FIRST, service="ntfy", title="Title", body="Body", kind="info"
        )

    def test_the_next_start_sends_to_the_chats_that_did_not_get_it(self) -> None:
        channel = notification_service.NTFY
        self.enterContext(patch.object(channel.module, "wants", return_value=True))
        self.enterContext(
            patch.object(channel.module, "_targets", return_value=[FIRST, SECOND])
        )
        self.enterContext(
            patch.object(
                channel.module, "_recipients", return_value=["first", "second"]
            )
        )
        for subject in ("one", "two"):
            channel.submit(Notification("job.failed", subject, "Body\n", "error", {}))
        self.wait_for(
            lambda: self.folders()
            and "second" in (self.folders()[0] / "apprise.txt").read_text()
        )

        notification_service.stop_with_server()

        two, one = channel.history.items()
        self.assertEqual(
            (one["status"], one["error"]["code"], one["delivered_to"]),
            ("retrying", "server_stopped", ["first"]),
        )
        self.assertEqual((two["status"], two["attempts"]), ("queued", 0))
        self.assertEqual((self.folders(), len(channel.waiting.items())), ([], 2))

    def test_the_start_removes_the_folder_of_a_killed_server(self) -> None:
        folder = self.left_folder()
        apprise_runner.start()
        self.assertFalse(folder.exists())

    def test_the_start_leaves_a_folder_that_another_server_uses(self) -> None:
        folder = self.left_folder()
        lock = os.open(folder, os.O_RDONLY)
        self.addCleanup(os.close, lock)
        fcntl.flock(lock, fcntl.LOCK_EX)
        apprise_runner.start()
        self.assertTrue((folder / "apprise.txt").exists())

    def test_the_start_leaves_what_is_not_its_own(self) -> None:
        elsewhere = self.left_folder("elsewhere")
        (self.temp / "abr-apprise-link").symlink_to(elsewhere)
        apprise_runner.start()
        self.assertTrue((elsewhere / "apprise.txt").exists())

        foreign = self.left_folder()
        with patch.object(apprise_runner.os, "geteuid", return_value=os.geteuid() + 1):
            apprise_runner.start()
        self.assertTrue(foreign.exists())


if __name__ == "__main__":
    unittest.main()
