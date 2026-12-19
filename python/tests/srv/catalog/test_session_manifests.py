# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from python.srv.core.mongo_db_wrapper import BACKUPS, JOBS, REPOSITORIES
from python.srv.core.storage_tool import StorageToolError
from python.srv.services import session_manifests
from python.srv.services.engine import repository_admin
from python.tests.srv.backup.disk_tool_fake import FakeDiskTool


class _Repository(unittest.TestCase):
    def setUp(self) -> None:
        BACKUPS.clear()
        REPOSITORIES.clear()
        self.addCleanup(BACKUPS.clear)
        self.addCleanup(REPOSITORIES.clear)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repository = {"id": "repo-1", "name": "Local", "type": "local", "path": str(self.root)}
        REPOSITORIES["repo-1"] = self.repository
        self.tool = self.enterContext(FakeDiskTool(bucket_root=self.root / "bucket").installed())

    def session(self, name: str, *, abrm: dict | None = None, legacy: dict | str | None = None) -> Path:
        folder = self.root / "job-1" / "vm-1" / name
        folder.mkdir(parents=True)
        (folder / "scsi0.abri").write_bytes(b"index")
        if abrm is not None:
            (folder / "manifest.abrm").write_text(json.dumps(abrm), encoding="utf-8")
        if legacy is not None:
            (folder / "manifest.json").write_text(legacy if isinstance(legacy, str) else json.dumps(legacy), encoding="utf-8")
        return folder

    def point(self, point_id: str, folder: Path, **extra) -> dict:
        point = {
            "id": point_id,
            "repository_id": "repo-1",
            "artifact": {"backup_root": str(folder), "disks": [{"abr_path": str(folder), "abr_backup_name": "scsi0"}]},
            **extra,
        }
        BACKUPS[point_id] = point
        return point


class ReadingOrderTests(_Repository):
    def test_manifest_abrm_is_read_first_and_manifest_json_is_left_alone(self) -> None:
        folder = self.session("t1", abrm={"format_version": 2, "vm_name": "from-abrm"}, legacy={"vm_name": "edited by hand"})

        manifest = session_manifests.load_repository_manifest(self.repository, str(folder))

        self.assertEqual(manifest["vm_name"], "from-abrm")

    def test_manifest_json_is_read_only_when_the_tool_finds_no_manifest_abrm(self) -> None:
        folder = self.session("t1", legacy={"format_version": 1, "vm_name": "old"})

        manifest = session_manifests.load_repository_manifest(self.repository, str(folder))

        self.assertEqual(manifest["vm_name"], "old")
        self.assertEqual(self.tool.loaded, [str(folder / "manifest.abrm")])
        self.assertEqual(sorted(path.name for path in folder.iterdir()), ["manifest.json", "scsi0.abri"])

    def test_a_manifest_abrm_that_cannot_be_read_is_an_error_and_never_answered_with_manifest_json(self) -> None:
        folder = self.session("t1", legacy={"vm_name": "old"})
        refused = StorageToolError("failed to open file 'manifest.abrm': Permission denied")

        with patch.object(self.tool, "load", side_effect=refused):
            with self.assertRaises(session_manifests.ManifestUnreadable) as raised:
                session_manifests.load_repository_manifest(self.repository, str(folder))

        self.assertIn("Permission denied", str(raised.exception))

    def test_a_session_with_neither_is_not_found(self) -> None:
        folder = self.session("t1")

        with self.assertRaises(session_manifests.ManifestNotFound):
            session_manifests.load_repository_manifest(self.repository, str(folder))


class CatalogCopyTests(_Repository):
    def test_the_work_of_the_server_reads_the_catalogs_copy_and_never_the_repository(self) -> None:
        folder = self.session("t1", abrm={"vm_name": "in the repository"})
        point = self.point("p1", folder)
        session_manifests.store_manifest("p1", {"vm_name": "in the catalog"})
        self.addCleanup(session_manifests.drop_manifest, "p1")

        self.assertEqual(session_manifests.point_manifest(point)["vm_name"], "in the catalog")
        self.assertEqual(self.tool.loaded, [])

    def test_a_restore_reads_the_repository_and_takes_the_catalogs_copy_only_when_the_repository_has_none(self) -> None:
        with_abrm = self.point("p1", self.session("t1", abrm={"vm_name": "in the repository"}))
        without = self.point("p2", self.session("t2"))
        for point_id in ("p1", "p2"):
            session_manifests.store_manifest(point_id, {"vm_name": "in the catalog"})
            self.addCleanup(session_manifests.drop_manifest, point_id)

        self.assertEqual(session_manifests.restore_manifest(with_abrm)["vm_name"], "in the repository")
        self.assertEqual(session_manifests.restore_manifest(without)["vm_name"], "in the catalog")

    def test_a_deleted_point_takes_its_catalog_copy_with_it(self) -> None:
        from python.srv.core.mongo_db_wrapper import delete_backup

        self.point("p1", self.session("t1"))
        session_manifests.store_manifest("p1", {"vm_name": "x"})

        delete_backup("p1")

        self.assertIsNone(session_manifests.stored_manifest("p1"))


class WritingTests(_Repository):
    def setUp(self) -> None:
        super().setUp()
        JOBS["job-1"] = {"id": "job-1", "name": "Nightly", "job_type": "backup"}
        self.addCleanup(JOBS.pop, "job-1", None)

    def test_a_new_session_gets_a_format_2_manifest_that_names_its_point_session_parent_and_server(self) -> None:
        parent_folder = self.session("t1", abrm={})
        parent = self.point("p-parent", parent_folder)
        folder = self.root / "job-1" / "vm-1" / "t2"
        folder.mkdir()
        task = {"id": "t2", "job_id": "job-1", "parameters": {"encryption_key_id": 2, "encryption_key": "secret-key"}}

        manifest = session_manifests.complete_manifest(
            {"vm_external_id": "vm-1", "manifest_path": "/x/manifest.json", "parent_manifest_path": "/x/p/manifest.json"},
            task=task,
            repository=self.repository,
            abr_path=str(folder),
            point_id="p-new",
            parent=parent,
        )

        self.assertEqual(manifest["format_version"], 2)
        self.assertEqual(
            (manifest["point_id"], manifest["task_id"], manifest["session"], manifest["parent_session"]),
            ("p-new", "t2", "job-1/vm-1/t2", "job-1/vm-1/t1"),
        )
        self.assertEqual((manifest["job_id"], manifest["job_name"], manifest["repository_name"]), ("job-1", "Nightly", "Local"))
        self.assertEqual(manifest["encryption_key_id"], 2)
        self.assertTrue(manifest["server_id"])
        self.assertNotIn("manifest_path", manifest)
        self.assertNotIn("parent_manifest_path", manifest)
        self.assertNotIn("secret-key", json.dumps(manifest))

    def test_the_manifest_goes_to_the_tool_and_the_catalog_and_no_file_is_written_by_the_server(self) -> None:
        folder = self.root / "job-1" / "vm-1" / "t1"
        folder.mkdir(parents=True)
        written: list[str] = []

        with patch.object(self.tool, "save", wraps=self.tool.save) as save:
            state = session_manifests.write_session_manifest(self.repository, str(folder), {"point_id": "p1"}, written)

        self.addCleanup(session_manifests.drop_manifest, "p1")
        self.assertEqual(state, {})
        self.assertEqual(written, ["manifest"])
        self.assertEqual(save.call_args.args[1:3], (str(folder), "manifest"))
        self.assertEqual(session_manifests.stored_manifest("p1"), {"point_id": "p1"})

    def test_a_manifest_the_repository_does_not_take_is_pending_and_saved_again_later(self) -> None:
        folder = self.session("t1")
        refused = StorageToolError("bucket unreachable")
        with patch.object(self.tool, "save", side_effect=refused) as save:
            state = session_manifests.write_session_manifest(self.repository, str(folder), {"point_id": "p1"}, [])
        self.addCleanup(session_manifests.drop_manifest, "p1")
        self.assertEqual(save.call_count, 3)
        self.assertEqual(state, {"manifest_pending": True, "manifest_error": "bucket unreachable"})
        self.point("p1", folder, manifest_pending=True)

        saved = session_manifests.save_pending_manifests(self.repository)

        self.assertEqual(saved["saved"], ["p1"])
        self.assertNotIn("manifest_pending", BACKUPS["p1"])
        self.assertEqual(json.loads((folder / "manifest.abrm").read_text()), {"point_id": "p1"})

    def test_a_saved_manifest_is_no_longer_pending_in_the_catalog_database(self) -> None:
        stored: dict[str, dict] = {}

        class Database:
            def upsert(self, collection, id_field, document, *, unset=()):
                record = stored.setdefault(document[id_field], {})
                record.update(document)
                for field in unset:
                    record.pop(field, None)

        folder = self.session("t1")
        with patch.object(self.tool, "save", side_effect=StorageToolError("bucket unreachable")):
            session_manifests.write_session_manifest(self.repository, str(folder), {"point_id": "p1"}, [])
        self.addCleanup(session_manifests.drop_manifest, "p1")
        stored["p1"] = dict(self.point("p1", folder, manifest_pending=True, manifest_error="bucket unreachable"))

        with patch("python.srv.core.mongo_db_wrapper.get_database", return_value=Database()):
            session_manifests.save_pending_manifests(self.repository)

        self.assertNotIn("manifest_pending", stored["p1"])
        self.assertNotIn("manifest_error", stored["p1"])
        self.assertEqual(stored["p1"]["repository_id"], "repo-1")

    def test_a_verify_answers_which_manifests_it_saved(self) -> None:
        folder = self.session("t1")
        with patch.object(self.tool, "save", side_effect=StorageToolError("bucket unreachable")):
            session_manifests.write_session_manifest(self.repository, str(folder), {"point_id": "p1"}, [])
        self.addCleanup(session_manifests.drop_manifest, "p1")
        self.point("p1", folder, manifest_pending=True)

        result = repository_admin.verify_repository("repo-1")

        self.assertEqual(result["pending_manifests"], {"saved": ["p1"], "failed": []})
        self.assertNotIn("pending_manifests", repository_admin.verify_repository("repo-1"))

    def test_a_session_folder_that_is_gone_fails_the_session(self) -> None:
        with self.assertRaises(FileNotFoundError):
            session_manifests.write_session_manifest(self.repository, str(self.root / "gone"), {"point_id": "p1"}, [])


class SessionFolderTests(unittest.TestCase):
    def test_a_session_is_named_relative_to_its_repository(self) -> None:
        local = {"type": "local", "path": "/srv/repo"}
        s3 = {"type": "s3", "s3": {"bucket": "b", "prefix": "/lab/"}}

        self.assertEqual(session_manifests.relative_session(local, "/srv/repo/job/vm/t1"), "job/vm/t1")
        self.assertEqual(session_manifests.relative_session(local, "/elsewhere/t1"), "")
        self.assertEqual(session_manifests.relative_session(s3, "lab/job/vm/t1"), "job/vm/t1")
        self.assertEqual(session_manifests.storage_session(s3, "job/vm/t1"), "lab/job/vm/t1")
        self.assertEqual(session_manifests.storage_session(local, "job/vm/t1"), "/srv/repo/job/vm/t1")

    def test_a_disk_named_by_the_folder_of_another_server_is_found_where_the_point_lies(self) -> None:
        point = {"repository_id": "none", "artifact": {"backup_root": "/new/job/vm/t1", "disks": []}}
        manifest = {"backup_root": "/old/job/vm/t1", "storage_mode": "local"}

        self.assertEqual(session_manifests.relocated_disk_folder(manifest, point, "/old/job/vm/t1"), "/new/job/vm/t1")
        self.assertEqual(session_manifests.relocated_disk_folder(manifest, point, "/other"), "/other")

    def s3_point(self) -> tuple[dict, dict]:
        REPOSITORIES["b"] = {"id": "b", "name": "B", "type": "s3", "metadata": {"s3": {"bucket": "lab", "prefix": "prefix-b"}}}
        self.addCleanup(REPOSITORIES.pop, "b", None)
        point = {
            "repository_id": "b",
            "repository_type": "s3",
            "artifact": {"session": "job/vm/t2", "disks": [{"abr_path": "prefix-b/job/vm/t2", "abr_backup_name": "scsi0"}]},
        }
        manifest = {"storage_mode": "s3", "session": "job/vm/t2", "repository_storage_path": "prefix-a/job/vm/t2"}
        return point, manifest

    def test_an_s3_session_copied_under_another_prefix_is_read_where_the_point_lies(self) -> None:
        point, manifest = self.s3_point()

        for recorded in ("prefix-a/job/vm/t2", "prefix-a/job/vm/t2/", "/prefix-a/job/vm/t2"):
            with self.subTest(recorded=recorded):
                self.assertEqual(session_manifests.relocated_disk_folder(manifest, point, recorded), "prefix-b/job/vm/t2")
        self.assertEqual(
            session_manifests.relocated_disk_folder(manifest, point, "prefix-a/job/vm/t2", REPOSITORIES["b"]), "prefix-b/job/vm/t2"
        )

    def test_an_s3_disk_in_another_session_or_a_read_from_another_repository_keeps_its_folder(self) -> None:
        point, manifest = self.s3_point()
        copy = {"id": "copy", "name": "Copy", "type": "s3", "metadata": {"s3": {"bucket": "lab", "prefix": "prefix-c"}}}

        self.assertEqual(session_manifests.relocated_disk_folder(manifest, point, "prefix-a/job/vm/t1"), "prefix-a/job/vm/t1")
        self.assertEqual(session_manifests.relocated_disk_folder(manifest, point, "prefix-a/job/vm/t2", copy), "prefix-a/job/vm/t2")
        self.assertEqual(session_manifests.relocated_disk_folder(manifest, point, ""), "")


if __name__ == "__main__":
    unittest.main()
