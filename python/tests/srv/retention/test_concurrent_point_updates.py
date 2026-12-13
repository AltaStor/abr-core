# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import unittest
from unittest.mock import patch

from python.srv.core.mongo_db_wrapper import BACKUPS
from python.srv.services import session_lock
from python.srv.services.engine import (
    chain_deletion,
    chain_retention,
    point_records,
    point_storage,
)
from python.srv.services.engine import point_records as engine_point_records
from python.tests.srv.retention.test_min_fulls import MinFullsCase, _job, _point

LOCKED = {"state": "locked", "locked_at": "2026-12-08T17:11:15+00:00", "items": 5, "seconds": 0.0}


class RetentionKeepsWhatOthersRecordedTests(MinFullsCase):
    def race(self, point_id: str):
        apply_marks = engine_point_records._apply_gfs_marks

        def marks_while_the_lock_pass_records(points, gfs, **options):
            apply_marks(points, gfs, **options)
            session_lock._record(point_id, dict(LOCKED))

        return patch.object(point_records, "_apply_gfs_marks", marks_while_the_lock_pass_records)

    def test_a_session_lock_recorded_while_retention_runs_stays_on_the_point(self) -> None:
        self.store(_point("full-a", 2, full=True), _point("incr-a", 1, full=False, parent="full-a"))

        with self.race("incr-a"):
            self.retain(_job())

        self.assertEqual(BACKUPS["incr-a"]["session_lock"], LOCKED)
        self.assertEqual(BACKUPS["incr-a"]["gfs_marks"], {"weekly": False, "monthly": False, "yearly": False})
        self.assertIn("full-a", BACKUPS)

    def test_new_gfs_marks_are_still_written_onto_the_current_record(self) -> None:
        self.store(_point("full-a", 2, full=True), _point("incr-a", 1, full=False, parent="full-a"))

        with self.race("full-a"):
            self.retain(_job(gfs={"enabled": True, "weekly": 1}))

        self.assertEqual(BACKUPS["full-a"]["session_lock"], LOCKED)
        self.assertTrue(BACKUPS["full-a"]["gfs_marks"]["weekly"])
        self.assertTrue(BACKUPS["full-a"]["gfs_protected"])

    def test_a_point_whose_delete_failed_is_back_to_its_status_and_tried_again(self) -> None:
        self.store(_point("full-a", 40, full=True), _point("incr-a", 39, full=False, parent="full-a"))

        with patch.object(point_storage, "_delete_backup_artifacts_from_point", return_value=False) as deleter, self.assertLogs(
            "python.srv.services.abr_v41", "ERROR"
        ):
            first = self.retain(_job())
            second = self.retain(_job())

        self.assertEqual(first["failed"], ["incr-a"])
        self.assertEqual(second["failed"], ["incr-a"])
        self.assertEqual(deleter.call_count, 2)
        self.assertEqual(BACKUPS["incr-a"]["status"], "available")
        self.assertIsNone(BACKUPS["incr-a"]["deletion_requested_at"])
        self.assertEqual(BACKUPS["full-a"]["status"], "available")

    def test_unchanged_marks_write_nothing(self) -> None:
        self.store(_point("full-a", 2, full=True))
        self.retain(_job())

        with patch.object(chain_retention, "persist_backup") as persisted, patch.object(chain_deletion, "persist_backup") as marked:
            self.retain(_job())

        persisted.assert_not_called()
        marked.assert_not_called()

    def test_a_dry_run_writes_nothing(self) -> None:
        self.store(_point("full-a", 2, full=True))
        before = dict(BACKUPS["full-a"])

        with patch.object(chain_retention, "persist_backup") as persisted, patch.object(chain_deletion, "persist_backup") as marked:
            self.retain(_job(gfs={"enabled": True, "weekly": 1}), dry_run=True)

        persisted.assert_not_called()
        marked.assert_not_called()
        self.assertEqual(BACKUPS["full-a"], before)


if __name__ == "__main__":
    unittest.main()
