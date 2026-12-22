# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from python.srv import backup_server
from python.srv.core.mongo_db_wrapper import BACKUPS, JOBS, REPOSITORIES, TASKS
from python.srv.services import notification_detectors, synthetic_full
from python.srv.services.api_errors import ApiError
from python.srv.services.engine import (
    chain_verify,
    point_records,
    repository_admin,
    session_records,
)
from python.tests.srv.backup.test_verify_marks import _Catalog, _point

WAIT_SECONDS = 10
STOPPED = "The server was stopped while this session ran: Verification stopped after 0 artifact(s)"

# Its check of a backup reads until it is told to stop, and it notes both.
DISK_TOOL = """#!/bin/sh
case "$1" in
  list) printf "Backups in 'repo':\\n  01-disk.vmdk\\n";;
  verify)
    trap 'echo ended >> "{log}"; exit 1' TERM
    echo started >> "{log}"
    while [ ! -e "{finish}" ]; do sleep 0.05; done
    echo '{{"intact": true}}';;
esac
"""


class VerifyServerStopTests(_Catalog):
    """The server is stopped while it verifies backups."""

    def setUp(self) -> None:
        super().setUp()
        folder = Path(
            self.enterContext(tempfile.TemporaryDirectory(prefix="abr-verify-stop-"))
        )
        self.log, self.finish = folder / "tool.log", folder / "finish"
        self.log.touch()
        tool = folder / "disk-tool.sh"
        tool.write_text(DISK_TOOL.format(log=self.log, finish=self.finish))
        tool.chmod(0o755)
        self.enterContext(
            patch.dict(os.environ, {"ALTASTOR_DISK_TOOL_PATH": str(tool)})
        )
        self.addCleanup(
            self.wait_for, lambda: not chain_verify.RUNNING_CHECKS._sessions
        )
        self.addCleanup(self.finish.touch)
        self.notify = self.enterContext(patch.object(notification_detectors, "notify"))
        os.chmod(self.root, 0o750)

    def wait_for(self, condition) -> None:
        deadline = time.monotonic() + WAIT_SECONDS
        while not condition():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)

    def tools(self, what: str) -> int:
        return self.log.read_text().split().count(what)

    def begin(self) -> str:
        """Verify the newest full backup and what builds on it, four backups, three at a time."""
        self.store(
            *(
                _point(name, parent=parent, day=day)
                for name, parent, day in (
                    ("f", None, 1),
                    ("i1", "f", 2),
                    ("i2", "i1", 3),
                    ("i3", "i2", 4),
                )
            )
        )
        session_id = chain_verify.verify_backup_chain_request(
            BACKUPS["f"]["chain_id"], wait=False
        )["session_id"]
        self.wait_for(lambda: self.tools("started") == 3)
        return session_id

    def stop_server(self, seconds: float = WAIT_SECONDS) -> bool:
        began = time.monotonic()
        ended = chain_verify.RUNNING_CHECKS.stop_with_server(seconds)
        self.took = time.monotonic() - began
        return ended

    def test_the_session_ends_its_tools_and_names_the_reason(self) -> None:
        session_id = self.begin()

        self.assertTrue(self.stop_server())

        session = TASKS[session_id]
        self.assertEqual(
            (session["status"], session["result"]["failure_kind"]),
            ("failed", "server_stopped"),
        )
        self.assertEqual(session["result"]["message"], STOPPED)
        self.assertEqual(session["result"]["verify"]["result"], "canceled")
        self.assertIn(
            "The server is being stopped, so the session stops too",
            [entry["message"] for entry in session["logs"]],
        )
        self.assertEqual((self.tools("started"), self.tools("ended")), (3, 3))
        self.assertLess(self.took, 5)

    def test_backups_left_unchecked_are_not_taken_for_damaged(self) -> None:
        self.begin()
        self.stop_server()
        self.assertEqual(set(self.statuses().values()), {"available"})
        self.notify.assert_not_called()

    def test_a_user_stops_a_verify_at_once_too(self) -> None:
        session_id = self.begin()
        session_records.stop_session(session_id)
        self.wait_for(lambda: TASKS[session_id]["status"] != "stopping")
        self.assertEqual(
            (TASKS[session_id]["status"], self.tools("ended")), ("stopped", 3)
        )

    def test_a_verify_a_user_had_stopped_ends_as_stopped(self) -> None:
        session_id = self.begin()
        session_records.stop_session(session_id)
        self.assertTrue(self.stop_server())
        self.assertEqual(
            TASKS[session_id]["result"]["message"],
            "Verification stopped after 0 artifact(s)",
        )

    def test_a_stop_after_the_last_backup_was_checked_keeps_the_verdict(self) -> None:
        self.store(_point("f", parent=None, day=1))
        stopped = threading.Event()

        def check(_point, _disk, **_options) -> dict:
            stopped.set()
            return {"disk_key": "disk-1", "status": "ok", "message": "Verified"}

        with patch.object(chain_verify, "_verify_disk_artifact", check):
            report = chain_verify.verify_backup_chain(
                BACKUPS["f"]["chain_id"], should_cancel=stopped.is_set
            )
        self.assertEqual((report["result"], report["checked_artifacts"]), ("valid", 1))

    def test_a_run_of_a_job_does_not_go_on_with_the_next_vm(self) -> None:
        self.store(_point("f", parent=None, day=1))
        other = {
            key: value
            for key, value in _point("other", parent=None, day=2).items()
            if key != "chain_id"
        }
        self.store(
            point_records.normalize_backup_point(
                {**other, "vm_id": "vm-2", "vm_name": "VM-2"}
            )
        )
        chain_verify.run_job_verify("job-1")
        self.wait_for(lambda: self.tools("started") == 1)

        self.assertTrue(self.stop_server())

        [session] = TASKS.values()
        self.assertEqual(session["result"]["failure_kind"], "server_stopped")
        last = JOBS["job-1"]["last_verify"]
        self.assertEqual(
            (last["result"], last["session_ids"], bool(last["finished_at"])),
            ("stopped", [session["id"]], True),
        )
        self.assertFalse(chain_verify.job_verify_running("job-1"))

    def test_a_session_that_begins_while_the_server_stops_ends_too(self) -> None:
        self.store(_point("f", parent=None, day=1))
        chain_verify.RUNNING_CHECKS.ask_to_stop()
        report = chain_verify.verify_backup_chain_request(
            BACKUPS["f"]["chain_id"], wait=True
        )
        self.assertTrue(self.stop_server())
        self.assertEqual(
            (
                report["result"],
                TASKS[report["session_id"]]["result"]["message"],
                self.tools("started"),
            ),
            ("canceled", STOPPED, 0),
        )

    def test_a_check_of_a_repository_ends_without_a_verdict(self) -> None:
        self.store(_point("f", parent=None, day=1))
        before = {
            "status": "success",
            "message": "Repository is available",
            "checked_at": "2026-06-01T12:00:00+00:00",
        }
        REPOSITORIES["repo-1"]["last_verify"] = before
        refused: list[ApiError] = []

        def check() -> None:
            try:
                repository_admin.verify_repository("repo-1")
            except ApiError as exc:
                refused.append(exc)

        request = threading.Thread(target=check)
        request.start()
        self.wait_for(lambda: self.tools("started") == 1)
        self.assertTrue(self.stop_server())
        request.join(WAIT_SECONDS)

        self.assertEqual(
            [(exc.status_code, exc.code) for exc in refused], [(503, "server_stopping")]
        )
        self.assertEqual(
            (REPOSITORIES["repo-1"]["last_verify"], self.tools("ended")), (before, 1)
        )
        self.notify.assert_not_called()

    def test_a_check_that_does_not_end_in_time_does_not_hold_the_server(self) -> None:
        with chain_verify.RUNNING_CHECKS.running():
            self.assertFalse(self.stop_server(seconds=0.1))
        self.assertLess(self.took, 2)

    def test_verifications_run_again_after_the_next_start(self) -> None:
        self.begin()
        self.stop_server()
        self.finish.touch()
        report = chain_verify.verify_backup_chain_request(
            BACKUPS["f"]["chain_id"], wait=True
        )
        self.assertEqual((report["result"], report["checked_artifacts"]), ("valid", 4))

    def test_a_synthetic_full_does_not_check_its_chain_once_it_is_stopped(self) -> None:
        self.chain()
        TASKS["session-1"] = {
            "id": "session-1",
            "task_type": "backup",
            "status": "stopping",
            "cancel_requested": True,
        }
        note = synthetic_full.damaged_chain_note(
            [BACKUPS["full-b"], BACKUPS["inc-b1"]], "session-1"
        )
        self.assertIn(
            "The session was stopped before the chain was verified; check it with abr backup verify --id",
            note,
        )
        self.assertEqual(self.tools("started"), 0)

    def test_the_server_ends_a_verify_when_it_stops(self) -> None:
        repository = dict(REPOSITORIES["repo-1"])
        with TestClient(backup_server.app):
            # The start loads the catalog, which is empty here
            REPOSITORIES["repo-1"] = repository
            session_id = self.begin()
        self.assertEqual(
            (TASKS[session_id]["result"]["message"], self.tools("ended")), (STOPPED, 3)
        )


if __name__ == "__main__":
    unittest.main()
