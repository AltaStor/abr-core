# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from python.srv.core.mongo_db_wrapper import BACKUPS, REPOSITORIES
from python.srv.services.engine import (
    chain_deletion,
    chain_retention,
    constants,
    job_records,
    point_records,
)
from python.srv.services.engine import chain_deletion as engine_chain_deletion

OLD = "2020-01-01T00:00:00+00:00"
NEW = "2099-01-01T00:00:00+00:00"


def _remove_session(point: dict) -> bool:
    shutil.rmtree(point["artifact"]["backup_root"], ignore_errors=True)
    return True


class EmptiedFoldersTests(unittest.TestCase):
    def setUp(self) -> None:
        BACKUPS.clear()
        REPOSITORIES.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve() / "repo"
        self.root.mkdir()
        REPOSITORIES["repo-1"] = {"id": "repo-1", "name": "Local", "type": "local", "path": str(self.root)}
        self.job = {"id": "job-1", "name": "Nightly", "job_type": "backup", "repo_id": "repo-1", "retention_days": 1, "gfs": {}}
        deleting = patch("python.srv.services.engine.point_storage._delete_backup_artifacts_from_point", side_effect=_remove_session)
        deleting.start()
        self.addCleanup(deleting.stop)

    def tearDown(self) -> None:
        BACKUPS.clear()
        REPOSITORIES.clear()
        self.tmp.cleanup()

    def _point(self, point_id: str, chain: str, *, created_at: str = OLD, parent: str | None = None, **extra) -> dict:
        session = self.root / chain / point_id
        session.mkdir(parents=True)
        (session / "manifest.json").write_text("{}", encoding="utf-8")
        point = point_records.normalize_backup_point(
            {
                "id": point_id,
                "job_id": "job-1",
                "vm_id": "vm-1",
                "repository_id": "repo-1",
                "execution_type": "Incremental" if parent else "ActiveFull",
                "parent_point_id": parent,
                "created_at": created_at,
                "artifact": {"backup_root": str(session), "manifest_path": str(session / "manifest.json")},
                **extra,
            }
        )
        BACKUPS[point_id] = point
        return point

    def _retention(self, **kwargs) -> None:
        chain_retention.apply_retention_to_chain(self.job, vm_id="vm-1", repository_id="repo-1", **kwargs)

    def test_retention_removes_a_by_name_folder_its_last_session_left_empty(self) -> None:
        self._point("old-full", "web01")
        self._point("old-incr", "web01", parent="old-full")
        self._point("new-full", "job-1/vm-1", created_at=NEW)

        self._retention()

        self.assertFalse((self.root / "web01").exists())
        self.assertTrue((self.root / "job-1" / "vm-1" / "new-full").is_dir())
        self.assertTrue(self.root.is_dir())

    def test_retention_keeps_a_folder_that_still_holds_a_session(self) -> None:
        self._point("old-full", "job-1/vm-1")
        self._point("new-full", "job-1/vm-1", created_at=NEW)

        self._retention()

        self.assertFalse((self.root / "job-1" / "vm-1" / "old-full").exists())
        self.assertTrue((self.root / "job-1" / "vm-1" / "new-full").is_dir())

    def test_retention_removes_an_emptied_vm_folder_and_its_job_folder_up_to_the_repository_root(self) -> None:
        self._point("old-full", "job-1/vm-1")

        with patch.object(job_records, "stored_retention_min_fulls", return_value=0):
            self._retention()

        self.assertFalse((self.root / "job-1").exists())
        self.assertTrue(self.root.is_dir())

    def test_retention_keeps_a_job_folder_another_vm_still_uses(self) -> None:
        self._point("old-full", "job-1/vm-1")
        (self.root / "job-1" / "vm-2" / "session").mkdir(parents=True)

        with patch.object(job_records, "stored_retention_min_fulls", return_value=0):
            self._retention()

        self.assertFalse((self.root / "job-1" / "vm-1").exists())
        self.assertTrue((self.root / "job-1" / "vm-2" / "session").is_dir())

    def test_a_retention_preview_leaves_every_folder(self) -> None:
        self._point("old-full", "web01")
        self._point("new-full", "job-1/vm-1", created_at=NEW)

        self._retention(dry_run=True)

        self.assertTrue((self.root / "web01" / "old-full").is_dir())

    def test_an_s3_repository_has_no_folders_to_remove(self) -> None:
        REPOSITORIES["repo-1"] = {"id": "repo-1", "name": "Bucket", "type": "s3", "path": str(self.root)}
        self._point("old-full", "web01")
        self._point("new-full", "job-1/vm-1", created_at=NEW)

        with patch.object(chain_deletion, "_remove_empty_chain_folders") as removing:
            self._retention()

        removing.assert_not_called()

    def test_the_sweep_of_points_waiting_for_deletion_removes_the_folder_it_empties(self) -> None:
        self._point("old-full", "web01", status=constants.POINT_DELETING, immutability_expires_at=OLD)
        self._point("new-full", "job-1/vm-1", created_at=NEW)

        self.assertEqual(engine_chain_deletion.retry_pending_deletions(), 1)

        self.assertFalse((self.root / "web01").exists())
        self.assertTrue((self.root / "job-1" / "vm-1" / "new-full").is_dir())

    def test_deleting_the_by_name_segment_of_a_chain_removes_the_folder_it_empties(self) -> None:
        self._point("old-full", "web01", chain_id="chain-1")
        self._point("old-incr", "web01", parent="old-full", chain_id="chain-1")
        self._point("new-full", "job-1/vm-1", created_at=NEW, chain_id="chain-1")

        engine_chain_deletion.delete_backup_chain("chain-1", segment_id="old-full", permanently=True)

        self.assertFalse((self.root / "web01").exists())
        self.assertTrue((self.root / "job-1" / "vm-1" / "new-full").is_dir())


if __name__ == "__main__":
    unittest.main()
