# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import copy
import json
import threading
import time
import unittest
from unittest.mock import patch

from python.srv.core import mongo_db_wrapper, secure_archive, task_pool
from python.srv.core.mongo_db_wrapper import CATALOG_LOCK, JOBS, TASK_LOCK, TASKS, persist_task, snapshot_catalog
from python.srv.services import backup_catalog
from python.srv.services.engine import session_records

PASSWORD = "Passw0rd-1"


def _session(task_id: str, status: str) -> dict:
    return {
        "id": task_id,
        "job_id": "job-1",
        "task_type": "backup",
        "status": status,
        "created_at": "2026-12-22T01:00:00+00:00",
        "parameters": {"vm_name": "web01"},
        "result": {"progress": 10, "message": "Copying"},
        "warnings": [],
        "logs": [{"level": "info", "message": "Started"}],
    }


class SnapshotTests(unittest.TestCase):
    """The snapshot shares its records with the catalog, so what happens to a session later must not reach it."""

    def setUp(self) -> None:
        for records in (TASKS, JOBS):
            records.clear()
            self.addCleanup(records.clear)
        self.enterContext(patch.object(mongo_db_wrapper, "get_database", return_value=None))
        self.pool = task_pool.TaskProcessPool(worker_count=1)

    def _changes(self) -> dict[str, tuple[str, object]]:
        """Each way a session changes, by the state it has before."""
        report = self.pool._report_progress
        return {
            "it reports progress": ("running", lambda: report("s", {"progress": 50, "message": "Half", "log_level": "warn"})),
            "it reports a warning": ("running", lambda: report("s", {"warning": {"message": "Slow"}})),
            "a user stops it": ("running", lambda: session_records.stop_session("s")),
            "the server stops": ("running", lambda: session_records.stop_with_server("s")),
            "a worker takes it": ("queued", lambda: mongo_db_wrapper.claim_task("s")["parameters"].clear()),
            "a verification reports": ("running", lambda: session_records._update_session_result("s", {"message": "Checked"}, status="completed")),
            "a clean-up adds a line": ("failed", lambda: backup_catalog.forget_task_access_lock("s", released_message="Lifted")),
        }

    def test_a_session_that_goes_on_does_not_change_it(self) -> None:
        for label, (status, change) in self._changes().items():
            with self.subTest(label):
                persist_task(_session("s", status))
                before = copy.deepcopy(TASKS["s"])
                snapshot = snapshot_catalog()
                change()
                self.assertEqual(snapshot["tasks"], {"s": before})
                self.assertNotEqual(TASKS["s"], before)

    def test_a_session_that_goes_on_while_the_database_is_away_does_not_change_it_either(self) -> None:
        persist_task(_session("s", "running"))
        snapshot = snapshot_catalog()
        with patch.object(task_pool, "save_progress", side_effect=OSError("away")):
            self.pool._report_progress("s", {"progress": 50, "message": "Half"})
        self.assertEqual((snapshot["tasks"]["s"]["result"]["progress"], TASKS["s"]["result"]["progress"]), (10, 50))

    def test_what_is_added_or_removed_later_is_not_in_it(self) -> None:
        persist_task(_session("s", "completed"))
        snapshot = snapshot_catalog()
        persist_task(_session("later", "queued"))
        TASKS.pop("s")
        self.assertEqual(list(snapshot["tasks"]), ["s"])


class ExportOfALargeHistoryTests(unittest.TestCase):
    def test_every_session_is_encoded_by_itself(self) -> None:
        sessions = {f"s{number}": _session(f"s{number}", "completed") for number in range(50)}
        payload = {"manifest": {"counts": {"tasks": 50}}, "catalog": {"tasks": sessions, "resources": {"hv-1": [{"id": "vm-1"}]}}}

        pieces = list(secure_archive._json_pieces(payload))

        self.assertEqual("".join(pieces), json.dumps(payload))
        self.assertEqual(max(map(len, pieces)), max(len(json.dumps(session)) for session in sessions.values()))

    def test_unusual_values_come_back_as_from_one_piece(self) -> None:
        payload = {"empty": {}, "list": [{}], "none": None, "nested": {"a": {"b": {"c": {"d": "é\u2028\"\\"}}}}, "numbers": {"n": {1: "one"}}}
        blob = secure_archive.encrypt_payload(payload, PASSWORD, iterations=1)
        self.assertEqual(secure_archive.decrypt_payload(blob, PASSWORD), json.loads(json.dumps(payload)))

    def test_sessions_are_saved_while_the_export_is_encoded(self) -> None:
        reached, go_on = threading.Event(), threading.Event()
        self.addCleanup(go_on.set)
        self.addCleanup(TASKS.clear)
        TASKS["s"] = _session("s", "running")
        real = secure_archive._compressed_json

        def slow(payload: dict) -> bytes:
            reached.set()
            go_on.wait(10)
            return real(payload)

        from python.srv.services.engine import catalog_snapshots

        with patch.object(secure_archive, "_compressed_json", slow):
            export = threading.Thread(target=catalog_snapshots.catalog_snapshot_archive, args=(PASSWORD,))
            export.start()
            self.assertTrue(reached.wait(10))
            started = time.monotonic()
            with TASK_LOCK, CATALOG_LOCK:
                waited = time.monotonic() - started
            go_on.set()
            export.join()
        self.assertLess(waited, 0.5)
