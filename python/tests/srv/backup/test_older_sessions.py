# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Sessions written by 26.11 and earlier: their manifest.abrm, their session folders and the pending manifests."""

from __future__ import annotations

import json
import shutil
import unittest
from pathlib import Path
from typing import Any

from python.srv.api import dashboard
from python.srv.core.mongo_db_wrapper import BACKUPS, REPOSITORIES
from python.srv.plugins.vcenter import vcenter_backup
from python.srv.services import backup_catalog, session_manifests
from python.srv.services.engine import backup_tree, point_records, point_storage, repository_records
from python.tests.srv.backup.disk_tool_fake import FakeDiskTool
from python.tests.srv.backup.test_repository_rebuild import JOB_DAILY, _Rebuild
from python.tests.srv.s3_keys import S3_KEYS


class _Older(_Rebuild):
    def older_point(self, task_id: str = "t1", **artifact: Any) -> Path:
        """A point of 26.11: its session holds manifest.json alone, and the record names that file."""
        folder = self.session(JOB_DAILY, task_id, "2026-11-01T01:00:00+00:00", manifest_format=1)
        BACKUPS[f"p-{task_id}"] = {
            "id": f"p-{task_id}",
            "repository_id": "repo",
            "job_id": JOB_DAILY,
            "status": "available",
            "artifact": {
                "manifest_path": str(folder / "manifest.json"),
                "backup_root": str(folder),
                "disks": [{"abr_path": str(folder), "abr_backup_name": "scsi0"}],
                **artifact,
            },
        }
        return folder

    def migrate(self) -> dict[str, Any]:
        return session_manifests.migrate_legacy_manifests(REPOSITORIES["repo"])


class MigrationTests(_Older):
    def test_the_tool_stores_manifest_abrm_and_the_json_stays(self) -> None:
        folder = self.older_point()
        before = (folder / "manifest.json").read_bytes()

        outcome = self.migrate()

        self.assertEqual(outcome, {"saved": ["p-t1"], "failed": []})
        self.assertEqual(json.loads((folder / "manifest.abrm").read_text(encoding="utf-8")), json.loads(before))
        self.assertEqual((folder / "manifest.json").read_bytes(), before)
        self.assertTrue(BACKUPS["p-t1"]["artifact"]["manifest_object"])

    def test_a_second_pass_has_nothing_to_do(self) -> None:
        self.older_point()
        self.migrate()
        self.tool.saved.clear()

        self.assertEqual(self.migrate(), {"saved": [], "failed": []})
        self.assertEqual(self.tool.saved, {})

    def test_a_session_that_has_the_object_is_only_noted(self) -> None:
        folder = self.older_point()
        (folder / "manifest.abrm").write_text("{}", encoding="utf-8")

        self.assertEqual(self.migrate(), {"saved": [], "failed": []})
        self.assertEqual(self.tool.saved, {})
        self.assertTrue(BACKUPS["p-t1"]["artifact"]["manifest_object"])

    def test_a_session_without_any_manifest_is_named(self) -> None:
        folder = self.older_point()
        (folder / "manifest.json").unlink()

        outcome = self.migrate()

        self.assertEqual([item["session"] for item in outcome["failed"]], [f"{JOB_DAILY}/9500/t1"])

    def test_a_folder_outside_the_repository_is_left_alone(self) -> None:
        folder = self.older_point()
        elsewhere = self.root.parent / "other" / "t1"
        shutil.copytree(folder, elsewhere)
        BACKUPS["p-t1"]["artifact"].update(
            {"backup_root": str(elsewhere), "manifest_path": str(elsewhere / "manifest.json")}
        )

        self.assertEqual(self.migrate(), {"saved": [], "failed": []})
        self.assertFalse((elsewhere / "manifest.abrm").exists())

    def test_an_s3_session_the_bucket_never_took_gets_the_copy_the_server_kept(self) -> None:
        bucket = self.root.parent / "bucket"
        cached = self.root.parent / "cache" / "t1" / "manifest.json"
        cached.parent.mkdir(parents=True)
        cached.write_text(json.dumps({"vm_name": "web-01"}), encoding="utf-8")
        REPOSITORIES["s3"] = {
            "id": "s3",
            "name": "Bucket",
            "type": "s3",
            "metadata": {"s3": {"bucket": "b", **S3_KEYS, "prefix": "abr"}},
        }
        BACKUPS["p-s3"] = {
            "id": "p-s3",
            "repository_id": "s3",
            "status": "available",
            "artifact": {
                "manifest_path": str(cached),
                "backup_root": str(cached.parent),
                "disks": [{"abr_path": "abr/job/vm/t1", "abr_backup_name": "scsi0"}],
            },
        }

        with FakeDiskTool(bucket).installed():
            outcome = session_manifests.migrate_legacy_manifests(REPOSITORIES["s3"])

        self.assertEqual(outcome, {"saved": ["p-s3"], "failed": []})
        stored = json.loads((bucket / "abr/job/vm/t1/manifest.abrm").read_text(encoding="utf-8"))
        self.assertEqual(stored, {"vm_name": "web-01"})


class SessionFolderTests(_Older):
    def test_older_points_get_their_session_folder_once(self) -> None:
        self.older_point()

        self.assertEqual(backup_catalog.backfill_point_sessions(), 1)
        self.assertEqual(backup_catalog.backfill_point_sessions(), 0)
        self.assertEqual(BACKUPS["p-t1"]["artifact"]["session"], f"{JOB_DAILY}/9500/t1")

    def test_a_moved_repository_still_finds_its_sessions(self) -> None:
        folder = self.older_point()
        backup_catalog.backfill_point_sessions()
        moved = self.root.parent / "moved"
        shutil.move(self.root, moved)
        REPOSITORIES["repo"]["path"] = str(moved)

        found = session_manifests.point_storage_folder(BACKUPS["p-t1"], REPOSITORIES["repo"])

        self.assertEqual(found, str(moved / folder.relative_to(self.root)))
        self.assertEqual(vcenter_backup._point_chain_folder(BACKUPS["p-t1"]), Path(JOB_DAILY) / "9500")
        self.assertEqual(
            point_storage._point_session_folder(BACKUPS["p-t1"], REPOSITORIES["repo"]), moved / folder.relative_to(self.root)
        )

    def test_a_point_without_a_session_folder_never_stands_for_the_repository(self) -> None:
        for session in ("", ".", "../elsewhere"):
            point = {"repository_id": "repo", "artifact": {"session": session if session != "." else ""}}

            self.assertIsNone(point_storage._point_session_folder(point, REPOSITORIES["repo"]), session)


class PendingManifestTests(_Older):
    def test_the_point_and_the_repository_counts_name_it(self) -> None:
        self.older_point()
        BACKUPS["p-t1"].update({"manifest_pending": True, "manifest_error": "read-only file system"})

        point = point_records.restore_point_to_dto(BACKUPS["p-t1"])

        self.assertEqual((point["manifest_pending"], point["manifest_error"]), (True, "read-only file system"))
        # The web UI takes every restore point from the chains (ABR-852).
        listed = backup_tree.backup_chain_to_dto([{**BACKUPS["p-t1"], "chain_id": "c1"}])["restore_points"][0]
        self.assertEqual((listed["manifest_pending"], listed["manifest_error"]), (True, "read-only file system"))
        self.assertEqual(repository_records.repository_catalog_summary("repo")["pending_manifests"], 1)
        warnings = {item.id: item.message for item in dashboard.get_dashboard_summary().problem_areas}
        self.assertIn("manifest of 1 restore point(s)", warnings["repo_repo_manifests"])


if __name__ == "__main__":
    unittest.main()
