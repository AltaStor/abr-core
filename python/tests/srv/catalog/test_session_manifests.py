# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from python.srv.core.mongo_db_wrapper import BACKUPS, JOBS, REPOSITORIES
from python.srv.core.storage_tool import StorageToolError
from python.srv.services import session_manifests
from python.srv.services.engine import repository_admin
from python.srv.services.session_manifests import INDEX_SIGNATURE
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

    def test_a_restore_takes_the_catalogs_copy_when_the_repository_has_none_or_a_damaged_or_changed_one(self) -> None:
        same = self.point("p1", self.session("t1", abrm={"vm_name": "in the catalog"}))
        without = self.point("p2", self.session("t2"))
        changed = self.point("p3", self.session("t3", abrm={"vm_name": "changed in the repository"}))
        damaged = self.point("p4", self.session("t4"))
        (self.root / "job-1" / "vm-1" / "t4" / "manifest.abrm").write_text('x\n  "vm_name": "in the catalog"}', encoding="utf-8")
        for point_id in ("p1", "p2", "p3", "p4"):
            session_manifests.store_manifest(point_id, {"vm_name": "in the catalog"})
            self.addCleanup(session_manifests.drop_manifest, point_id)

        with self.assertLogs("python.srv.services.session_manifests", "WARNING") as logged:
            manifests = [session_manifests.restore_manifest(point)["vm_name"] for point in (same, without, changed, damaged)]

        self.assertEqual(manifests, ["in the catalog"] * 4)
        self.assertEqual(len(self.tool.loaded), 4)
        self.assertEqual(len(logged.output), 2)
        self.assertIn("p3 uses the catalog's copy of its manifest: the repository's differs", logged.output[0])
        self.assertIn("not valid JSON", logged.output[1])

    def test_a_manifest_the_tool_cannot_fetch_still_fails_the_restore(self) -> None:
        point = self.point("p1", self.session("t1", abrm={"vm_name": "in the repository"}))
        session_manifests.store_manifest("p1", {"vm_name": "in the catalog"})
        self.addCleanup(session_manifests.drop_manifest, "p1")

        with patch.object(self.tool, "load", side_effect=StorageToolError("Access Denied")):
            with self.assertRaises(session_manifests.ManifestUnreadable) as raised:
                session_manifests.restore_manifest(point)

        self.assertIn("Access Denied", str(raised.exception))

    def test_a_damaged_manifest_without_a_catalog_copy_still_fails_the_restore(self) -> None:
        folder = self.session("t1")
        (folder / "manifest.abrm").write_text("x", encoding="utf-8")
        point = self.point("p1", folder)

        with self.assertRaises(session_manifests.ManifestUnreadable):
            session_manifests.restore_manifest(point)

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


GOOD = {"point_id": "p1", "vm_name": "VM-1", "vm_config": {"memory_mb": 2048, "guest_id": "debian12_64Guest"}}


class ManifestCheckTests(_Repository):
    def checked(self, text: str | None, *, stored: dict | None = GOOD, **extra) -> tuple[Path, tuple[list, list]]:
        folder = self.session("t1")
        if text is not None:
            (folder / "manifest.abrm").write_text(text, encoding="utf-8")
        self.point("p1", folder, **extra)
        if stored is not None:
            session_manifests.store_manifest("p1", stored)
        self.addCleanup(session_manifests.drop_manifest, "p1")
        return folder, session_manifests.manifest_findings([BACKUPS["p1"]])

    def test_a_good_manifest_says_nothing_and_is_not_written(self) -> None:
        _folder, found = self.checked(session_manifests.manifest_text(GOOD))

        self.assertEqual(found, ([], []))
        self.assertEqual(self.tool.saved, {})

    def test_a_damaged_manifest_is_written_again_from_the_catalogs_copy(self) -> None:
        text = session_manifests.manifest_text(GOOD)
        folder, (errors, warnings) = self.checked("x" + text[1:])

        self.assertEqual(errors, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("The manifest of restore point p1 in the repository cannot be read", warnings[0]["message"])
        self.assertIn("it was written again from the catalog's copy", warnings[0]["message"])
        self.assertEqual((folder / "manifest.abrm").read_text(), text)

    def test_a_changed_value_that_is_still_json_is_found_and_written_back(self) -> None:
        text = session_manifests.manifest_text(GOOD)
        folder, (errors, warnings) = self.checked(text.replace('"memory_mb": 2048', '"memory_mb": 1048'))

        self.assertEqual(errors, [])
        self.assertIn("differs from the copy the catalog kept of it; it was written again", warnings[0]["message"])
        self.assertEqual((folder / "manifest.abrm").read_text(), text)

    def test_a_deleted_manifest_is_written_back_while_the_disk_backups_are_there(self) -> None:
        folder, (_errors, warnings) = self.checked(None)

        self.assertIn("in the repository is not there; it was written again", warnings[0]["message"])
        self.assertEqual(json.loads((folder / "manifest.abrm").read_text()), GOOD)

    def test_a_session_whose_disk_backups_are_gone_gets_no_manifest(self) -> None:
        folder = self.session("t1")
        (folder / "scsi0.abri").unlink()
        self.point("p1", folder)
        session_manifests.store_manifest("p1", GOOD)
        self.addCleanup(session_manifests.drop_manifest, "p1")

        self.assertEqual(session_manifests.manifest_findings([BACKUPS["p1"]]), ([], []))
        self.assertFalse((folder / "manifest.abrm").exists())

    def test_without_a_catalog_copy_a_damaged_or_missing_manifest_is_an_error(self) -> None:
        _folder, (errors, warnings) = self.checked("x", stored=None)

        self.assertEqual(warnings, [])
        self.assertIn("cannot be read", errors[0]["message"])
        self.assertIn("the catalog holds no copy of it, so the restore point cannot be restored", errors[0]["message"])
        self.assertEqual(self.tool.saved, {})
        (_folder / "manifest.abrm").unlink()
        self.assertIn("No manifest of restore point p1", session_manifests.manifest_findings([BACKUPS["p1"]])[0][0]["message"])

    def test_a_manifest_that_cannot_be_written_back_leaves_the_point_pending(self) -> None:
        self.tool.full.add("repo-1")

        folder, (_errors, warnings) = self.checked("x")

        self.assertIn("writing it again from the catalog's copy failed (Failed to write metadata", warnings[0]["message"])
        self.assertIn("a restore uses the catalog's copy, and repo verify and repo rescan write it again", warnings[0]["message"])
        self.assertTrue(BACKUPS["p1"]["manifest_pending"])
        self.assertEqual((folder / "manifest.abrm").read_text(), "x")

    def test_a_read_only_repository_is_not_written(self) -> None:
        with patch.object(session_manifests, "read_only_now", return_value=True):
            folder, (_errors, warnings) = self.checked("x")

        self.assertIn("cannot be read", warnings[0]["message"])
        self.assertTrue(warnings[0]["message"].endswith("; a restore uses the catalog's copy of it"))
        self.assertEqual((folder / "manifest.abrm").read_text(), "x")

    def test_a_manifest_the_tool_cannot_read_is_a_warning_and_nothing_is_written(self) -> None:
        with patch.object(self.tool, "load", side_effect=StorageToolError("connection refused")):
            _folder, (errors, warnings) = self.checked(session_manifests.manifest_text(GOOD))

        self.assertEqual(errors, [])
        self.assertIn("could not be read to check it", warnings[0]["message"])
        self.assertIn("connection refused", warnings[0]["message"])
        self.assertEqual(self.tool.saved, {})
        self.assertNotIn("manifest_pending", BACKUPS["p1"])

    def test_what_a_rebuild_added_to_the_catalogs_copy_is_no_change_but_a_changed_value_still_is(self) -> None:
        held = {"point_id": "p1", "vm_config": {"memory_mb": 2048}, "disks": [{"abr_backup_name": "scsi0", "capacity_gb": 1.0}]}
        stored = {**held, "disks": [{"abr_backup_name": "scsi0", "capacity_gb": 1.0, "capacity_bytes": 1 << 30}]}

        folder, found = self.checked(session_manifests.manifest_text(held), stored=stored, recovered={"by": "rebuild"})

        self.assertEqual(found, ([], []))
        self.assertEqual(self.tool.saved, {})
        self.assertEqual(session_manifests.restore_manifest(BACKUPS["p1"])["disks"][0]["capacity_bytes"], 1 << 30)
        (folder / "manifest.abrm").write_text(session_manifests.manifest_text({**held, "vm_config": {"memory_mb": 1048}}))
        self.assertIn("differs from the copy", session_manifests.manifest_findings([BACKUPS["p1"]])[1][0]["message"])

    def test_a_key_the_repository_lost_or_one_more_disk_is_a_change_for_a_rebuilt_point_too(self) -> None:
        held = {"point_id": "p1", "vm_config": {"memory_mb": 2048}, "disks": [{"abr_backup_name": "scsi0"}]}
        changes = (
            {**held, "vm_config": {}},
            {**held, "vm_config": {"memory_mb": 0}},
            {**held, "disks": [{"abr_backup_name": "scsi0"}, {"abr_backup_name": "scsi1"}]},
            {**held, "disks": [{"abr_backup_name": "scsi0", "capacity_bytes": 1 << 30}]},
        )
        for changed in changes:
            self.assertFalse(session_manifests._same_manifest({"recovered": {"by": "rebuild"}}, changed, held))
            self.assertFalse(session_manifests._same_manifest({"recovered": {"by": "rebuild"}}, changed, {**held, "disks": [{"abr_backup_name": "scsi0", "capacity_bytes": 1 << 31}]}))

    def test_only_what_the_way_of_recovery_adds_is_no_change(self) -> None:
        held = {"point_id": "p1", "vm_id": "vm-1", "disks": [{"abr_backup_name": "scsi0", "capacity_bytes": ""}]}
        sized = {**held, "disks": [{"abr_backup_name": "scsi0", "capacity_bytes": 1 << 30}]}
        named = {**held, "vm_name": "vm1"}

        self.assertTrue(session_manifests._same_manifest({"recovered": {"by": "rebuild"}}, held, sized))
        self.assertFalse(session_manifests._same_manifest({"recovered": {"by": "import"}}, held, sized))
        self.assertTrue(session_manifests._same_manifest({"recovered": {"by": "import"}}, held, named))
        self.assertFalse(session_manifests._same_manifest({"recovered": {"by": "rebuild"}}, held, named))
        self.assertFalse(session_manifests._same_manifest({"recovered": {"by": "import"}}, held, {**held, "vm_external_id": "vm-2"}))
        configured = {**held, "disks": [{"abr_backup_name": "scsi0", "configured_bytes": 1 << 30}]}
        self.assertFalse(session_manifests._same_manifest({"recovered": {"by": "rebuild"}}, configured, {**configured, "disks": [{**configured["disks"][0], "capacity_bytes": 1 << 30}]}))

    def test_a_point_this_server_wrote_has_to_match_its_copy_exactly(self) -> None:
        held = {"point_id": "p1", "disks": [{"abr_backup_name": "scsi0"}]}
        stored = {**held, "disks": [{"abr_backup_name": "scsi0", "capacity_bytes": 1 << 30}]}

        _folder, (_errors, warnings) = self.checked(session_manifests.manifest_text(held), stored=stored)

        self.assertIn("differs from the copy", warnings[0]["message"])

    def test_a_restore_point_that_changed_meanwhile_is_not_written(self) -> None:
        folder = self.session("t1")
        (folder / "manifest.abrm").write_text("x", encoding="utf-8")
        point = self.point("p1", folder)
        session_manifests.store_manifest("p1", GOOD)
        self.addCleanup(session_manifests.drop_manifest, "p1")
        BACKUPS["p1"] = {**point, "status": "deleting"}

        _errors, warnings = session_manifests.manifest_findings([point])

        self.assertIn("the restore point changed meanwhile, so it was left as it is", warnings[0]["message"])
        self.assertEqual((folder / "manifest.abrm").read_text(), "x")

    def test_a_check_that_breaks_is_a_warning_and_the_next_point_is_still_checked(self) -> None:
        self.point("p0", self.session("t0"))
        folder = self.session("t1")
        (folder / "manifest.abrm").write_text("x", encoding="utf-8")
        self.point("p1", folder)
        with patch.object(session_manifests, "stored_manifest", side_effect=[RuntimeError("database gone"), GOOD]):
            found = session_manifests.manifest_findings([BACKUPS["p0"], BACKUPS["p1"]])

        self.assertEqual(found[0], [])
        self.assertEqual(found[1][0]["message"], "The manifest of restore point p0 could not be checked: database gone")
        self.assertIn("it was written again from the catalog's copy", found[1][1]["message"])

    def test_a_written_back_manifest_is_held_as_long_as_the_point_and_no_longer(self) -> None:
        held = "2030-01-01T00:00:00+00:00"
        with (
            patch.object(session_manifests, "is_s3_repository", return_value=True),
            patch.object(session_manifests, "apply_repository_immutability") as hold,
        ):
            _folder, (_errors, warnings) = self.checked("x", immutability_expires_at=held)

        self.assertIn("it was written again", warnings[0]["message"])
        self.assertEqual(hold.call_count, 1)
        self.assertEqual(hold.call_args.kwargs["retention_till"], session_manifests.retention_till_text(session_manifests.datetime.fromisoformat(held)))

    def test_an_empty_name_an_import_filled_in_is_no_change_either(self) -> None:
        held = {"point_id": "p1", "vm_name": "", "vm_config": {"memory_mb": 2048}}

        _folder, found = self.checked(session_manifests.manifest_text(held), stored={**held, "vm_name": "t1"}, recovered={"by": "import"})

        self.assertEqual(found, ([], []))

    def test_the_names_an_import_gave_a_manifest_without_them_are_no_change(self) -> None:
        held = {"point_id": "p1", "vm_config": {"memory_mb": 2048}}
        stored = {**held, "vm_name": "t1", "vm_external_id": "imported-1"}

        _folder, found = self.checked(session_manifests.manifest_text(held), stored=stored, recovered={"by": "import"})

        self.assertEqual(found, ([], []))
        self.assertEqual(self.tool.saved, {})

    def test_a_pending_point_is_checked_too_and_is_no_longer_pending_once_written(self) -> None:
        folder, (_errors, warnings) = self.checked("x", manifest_pending=True, manifest_error="bucket unreachable")

        self.assertIn("it was written again from the catalog's copy", warnings[0]["message"])
        self.assertEqual(json.loads((folder / "manifest.abrm").read_text()), GOOD)
        self.assertNotIn("manifest_pending", BACKUPS["p1"])
        self.assertNotIn("manifest_error", BACKUPS["p1"])

    def test_points_without_disk_backups_of_the_tool_are_not_checked(self) -> None:
        folder = self.session("t1")
        (folder / "manifest.abrm").write_text("x", encoding="utf-8")
        self.point("p1", folder)
        BACKUPS["p1"] = {**BACKUPS["p1"], "artifact": {"disks": [{"destination_path": "/x/01.vmdk"}]}}

        self.assertEqual(session_manifests.manifest_findings([BACKUPS["p1"]]), ([], []))
        self.assertEqual(self.tool.loaded, [])

    def test_the_repo_verify_check_names_the_first_problem_and_how_many_more(self) -> None:
        self.assertEqual(session_manifests.manifest_check([])["status"], "ok")
        _folder, _found = self.checked("x", stored=None)
        second = self.session("t2")
        self.point("p2", second)

        check = session_manifests.manifest_check([BACKUPS["p1"], BACKUPS["p2"]])

        self.assertEqual((check["name"], check["status"]), ("manifests", "failed"))
        self.assertTrue(check["message"].endswith("(1 more like it)"))
        self.assertEqual([error["point_id"] for error in check["errors"]], ["p1", "p2"])


class VerifyReadsTheManifestTests(_Repository):
    def setUp(self) -> None:
        super().setUp()
        from python.srv.services.engine import chain_verify, point_records

        self.chain_verify = chain_verify
        folder = self.session("t1", abrm={"point_id": "p1", "vm_config": {"memory_mb": 2048}})
        self.folder = folder
        BACKUPS["p1"] = point_records.normalize_backup_point(
            {
                "id": "p1",
                "chain_id": "chain-1",
                "job_id": "job-1",
                "vm_id": "vm-1",
                "repository_id": "repo-1",
                "repository_type": "local",
                "execution_type": "ActiveFull",
                "full_backup": True,
                "status": "available",
                "created_at": "2026-06-01T12:00:00+00:00",
                "artifact": {"session": "job-1/vm-1/t1", "disks": [{"disk_key": "d1", "abr_path": str(folder), "abr_backup_name": "scsi0"}]},
            }
        )
        session_manifests.store_manifest("p1", {"point_id": "p1", "vm_config": {"memory_mb": 2048}})
        self.addCleanup(session_manifests.drop_manifest, "p1")
        verified = {"disk_key": "d1", "status": "ok", "message": "Verified"}
        self.enterContext(patch.object(chain_verify, "_verify_disk_artifact", return_value=verified))

    def test_a_chain_with_a_changed_manifest_is_a_warning_and_the_manifest_is_good_again(self) -> None:
        (self.folder / "manifest.abrm").write_text('{"point_id": "p1", "vm_config": {"memory_mb": 1048}}', encoding="utf-8")

        report = self.chain_verify.verify_backup_chain(BACKUPS["p1"]["chain_id"])

        self.assertEqual(report["result"], "warning")
        self.assertIn("it was written again from the catalog's copy", report["warnings"][0]["message"])
        self.assertEqual(json.loads((self.folder / "manifest.abrm").read_text())["vm_config"]["memory_mb"], 2048)
        self.assertEqual(self.chain_verify.verify_backup_chain(BACKUPS["p1"]["chain_id"])["result"], "valid")

    def test_a_chain_whose_manifest_no_restore_could_use_is_invalid(self) -> None:
        (self.folder / "manifest.abrm").write_text("x", encoding="utf-8")
        session_manifests.drop_manifest("p1")

        report = self.chain_verify.verify_backup_chain(BACKUPS["p1"]["chain_id"])

        self.assertEqual(report["result"], "invalid")
        self.assertEqual(report["errors"][0]["point_id"], "p1")
        self.assertEqual(
            self.chain_verify._verify_report_summary(report), "The manifest of 1 restore point(s) cannot be used by a restore"
        )

    def test_repo_verify_lists_the_manifests_check_and_fails_on_a_manifest_no_restore_could_use(self) -> None:
        from python.srv.services.engine import repository_checks

        health = {"status": "ok", "message": "Verified 1 backup artifact(s)", "errors": []}
        checks: list[dict] = []
        warning = {"name": "manifests", "status": "warning", "message": "written again"}
        self.assertEqual(repository_checks._backup_checks(checks, {**health, "manifest_check": warning}), (None, "written again"))
        self.assertEqual([check["name"] for check in checks], ["block_consistency", "manifests"])
        failed = {"name": "manifests", "status": "failed", "message": "cannot be restored"}

        failure, _ = repository_checks._backup_checks([], {**health, "manifest_check": failed})

        self.assertEqual(failure, "Backup integrity check failed: cannot be restored")


class ForeignDiskFilesTests(_Repository):
    def setUp(self) -> None:
        super().setUp()
        from python.srv.services.engine import chain_verify, point_records

        self.chain_verify = chain_verify
        self.point_records = point_records
        self.enterContext(patch.object(chain_verify, "list_disk_tool_backups", return_value=["scsi0"]))
        self.enterContext(patch.object(chain_verify, "verify_disk_tool_backup", return_value=None))
        self.first = self.written("p1", "t1", b"first", execution_type="ActiveFull")
        self.second = self.written("p2", "t2", b"second", execution_type="ActiveFull")

    def written(self, point_id: str, session: str, data: bytes, *, parent: str | None = None, **extra) -> Path:
        folder = self.root / "job-1" / "vm-1" / session
        folder.mkdir(parents=True)
        (folder / "scsi0.abri").write_bytes(INDEX_SIGNATURE + data.ljust(4088, b"\0") + b"records of " + data)
        (folder / "scsi0.abrd").write_bytes(data * 100)
        disk = {"disk_key": "d1", "disk_label": "Hard disk 1", "abr_path": str(folder), "abr_backup_name": "scsi0"}
        session_manifests.write_session_manifest(self.repository, str(folder), {"point_id": point_id, "disks": [dict(disk)]}, [])
        self.addCleanup(session_manifests.drop_manifest, point_id)
        BACKUPS[point_id] = self.point_records.normalize_backup_point(
            {
                "id": point_id,
                "chain_id": "chain-1",
                "job_id": "job-1",
                "vm_id": "vm-1",
                "repository_id": "repo-1",
                "repository_type": "local",
                "full_backup": parent is None,
                "parent_point_id": parent,
                "status": "available",
                "created_at": f"2026-06-0{len(BACKUPS) + 1}T12:00:00+00:00",
                "artifact": {"session": f"job-1/vm-1/{session}", "disks": [disk]},
                **extra,
            }
        )
        return folder

    def swap(self, source: Path, target: Path) -> None:
        for suffix in (".abri", ".abrd"):
            shutil.copy2(source / f"scsi0{suffix}", target / f"scsi0{suffix}")

    def test_a_new_manifest_records_the_fingerprint_of_each_disks_index_header(self) -> None:
        header = (self.second / "scsi0.abri").read_bytes()[:4096]
        disk = session_manifests.stored_manifest("p2")["disks"][0]
        self.assertEqual(disk["index_sha256"], hashlib.sha256(header).hexdigest())
        held = json.loads((self.second / "manifest.abrm").read_text())
        self.assertEqual(held["disks"][0]["index_sha256"], disk["index_sha256"])

    def test_a_copied_disk_entry_gets_the_fingerprint_of_its_own_files_and_s3_or_a_missing_index_gets_none(self) -> None:
        stale = {"abr_path": str(self.second), "abr_backup_name": "scsi0", "index_sha256": "from-the-source"}
        manifest = {"point_id": "p9", "disks": [stale]}
        session_manifests._record_disk_fingerprints(self.repository, str(self.second), manifest)
        own = session_manifests.stored_manifest("p2")["disks"][0]["index_sha256"]
        self.assertEqual(manifest["disks"][0]["index_sha256"], own)
        self.assertEqual(stale["index_sha256"], "from-the-source")
        s3 = {"id": "repo-s3", "type": "s3"}
        manifest = {"disks": [dict(stale)]}
        session_manifests._record_disk_fingerprints(s3, "prefix/t2", manifest)
        self.assertNotIn("index_sha256", manifest["disks"][0])
        manifest = {"disks": [{"abr_path": str(self.second), "abr_backup_name": "gone"}]}
        with self.assertLogs("python.srv.services.session_manifests", "WARNING"):
            session_manifests._record_disk_fingerprints(self.repository, str(self.second), manifest)
        self.assertNotIn("index_sha256", manifest["disks"][0])

    def entry(self, folder: Path) -> dict:
        manifest = {"disks": [{"abr_path": str(folder), "abr_backup_name": "scsi0"}]}
        session_manifests._record_disk_fingerprints(self.repository, str(folder), manifest)
        return manifest["disks"][0]

    def test_an_index_an_smb_client_still_knows_as_empty_is_looked_up_before_it_is_read(self) -> None:
        index = self.second / "scsi0.abri"
        looked_up: list[Path] = []
        real_stat = os.stat

        def stat(path, *args, **kwargs):
            looked_up.append(Path(path))
            return real_stat(path, *args, **kwargs)

        def read(path, mode):
            return io.BytesIO(index.read_bytes() if index in looked_up else bytes(6144))

        with patch.object(session_manifests.os, "stat", stat), patch.object(session_manifests, "open", read, create=True), patch.object(
            session_manifests.time, "sleep"
        ) as sleep:
            entry = self.entry(self.second)

        self.assertEqual(entry["index_sha256"], hashlib.sha256(index.read_bytes()[:4096]).hexdigest())
        sleep.assert_not_called()

    def test_an_index_that_reads_as_zeros_at_first_is_read_again(self) -> None:
        index = self.second / "scsi0.abri"
        header = index.read_bytes()
        own = hashlib.sha256(header[:4096]).hexdigest()
        header_alone = session_manifests.RecordedIndex(header=own)
        for first in (bytes(6144), b""):
            with self.subTest(first=len(first)), patch.object(session_manifests.time, "sleep") as sleep:
                with patch.object(session_manifests, "open", create=True) as opened:
                    opened.side_effect = [io.BytesIO(first), io.BytesIO(header)]
                    self.assertEqual(self.entry(self.second)["index_sha256"], own)
                    sleep.assert_called_once()
                    opened.side_effect = [io.BytesIO(first), io.BytesIO(header)]
                    self.assertFalse(session_manifests.foreign_disk_files(self.repository, str(self.second), "scsi0", header_alone))

    def test_a_header_without_the_signature_of_an_index_is_not_recorded(self) -> None:
        for header in (bytes(6144), b"x" * 6144):
            (self.second / "scsi0.abri").write_bytes(header)
            with patch.object(session_manifests.time, "sleep"), self.assertLogs(
                "python.srv.services.session_manifests", "WARNING"
            ) as logs:
                self.assertNotIn("index_sha256", self.entry(self.second))
            self.assertIn("so its manifest records no fingerprint", logs.output[0])

    def test_an_index_whose_header_was_overwritten_is_still_found(self) -> None:
        (self.second / "scsi0.abri").write_bytes(bytes(6144))
        with patch.object(session_manifests.time, "sleep"):
            report = self.chain_verify.verify_backup_chain("chain-1")
        self.assertEqual([error["point_id"] for error in report["errors"]], ["p2"])
        self.assertEqual(BACKUPS["p2"]["status"], "corrupt")

    def test_a_point_whose_manifest_holds_the_fingerprint_of_an_unread_index_can_be_restored_and_loses_its_mark(self) -> None:
        from python.srv.services.engine import restore_start

        self.written("p3", "t3", b"third", parent="p2", execution_type="Incremental")
        manifest = session_manifests.stored_manifest("p2")
        manifest["disks"][0]["index_sha256"] = hashlib.sha256(bytes(4096)).hexdigest()
        session_manifests.store_manifest("p2", manifest)
        (self.second / "manifest.abrm").write_text(json.dumps(manifest))
        self.assertEqual(session_manifests.foreign_chain_files([BACKUPS["p2"], BACKUPS["p3"]]), [])
        restore_start.ensure_restore_point_available(BACKUPS["p3"])
        mark = {"kind": "damaged", "foreign_files": True, "message": "not the ones restore point p2 wrote"}
        BACKUPS["p2"] = {**BACKUPS["p2"], "status": "corrupt", "corruption": mark}
        BACKUPS["p3"] = {
            **BACKUPS["p3"], "status": "corrupt", "corruption": {"kind": "dependent", "damaged_point_id": "p2"}
        }

        self.assertEqual(self.chain_verify.verify_backup_chain("chain-1")["errors"], [])

        self.assertEqual([BACKUPS[point]["status"] for point in ("p2", "p3")], ["available", "available"])

    def test_verify_marks_a_point_that_holds_another_fulls_files_and_clears_it_once_they_are_back(self) -> None:
        kept = self.root / "kept"
        kept.mkdir()
        self.swap(self.second, kept)
        self.swap(self.first, self.second)

        report = self.chain_verify.verify_backup_chain("chain-1")

        self.assertEqual(report["result"], "invalid")
        self.assertEqual([error["point_id"] for error in report["errors"]], ["p2"])
        self.assertIn(
            f"The backup files of disk Hard disk 1 (scsi0.abri and .abrd in {self.second}) are not the ones restore point "
            "p2 wrote", report["errors"][0]["message"],
        )
        self.assertTrue(report["errors"][0]["damaged"])
        marked = BACKUPS["p2"]
        self.assertEqual((marked["status"], marked["corruption"]["foreign_files"]), ("corrupt", True))
        from python.srv.services.engine import backup_tree, restore_start

        self.assertIn("backup verify on ", backup_tree.corrupt_point_message(marked))
        refusal = backup_tree.corrupt_point_message(marked)
        self.assertIn("found a changed index, or the files of another backup, in its place. The backup files of disk Hard disk 1", refusal)
        self.assertIn("found a changed index, or the files of another backup, in its place", restore_start._unavailable_reason(marked))
        self.assertEqual(BACKUPS["p1"]["status"], "available")

        self.swap(kept, self.second)
        self.assertEqual(self.chain_verify.verify_backup_chain("chain-1")["result"], "valid")
        self.assertEqual(BACKUPS["p2"]["status"], "available")

    def test_an_incremental_whose_catalog_disk_carries_its_parents_fingerprint_is_judged_by_its_own_manifest(self) -> None:
        from python.srv.services.engine import restore_start

        self.written("p3", "t3", b"third", parent="p2", execution_type="Incremental")
        inherited = session_manifests.stored_manifest("p2")["disks"][0]["index_sha256"]
        BACKUPS["p3"]["artifact"]["disks"][0]["index_sha256"] = inherited

        self.assertEqual(self.chain_verify.verify_backup_chain("chain-1")["result"], "valid")
        self.assertEqual(BACKUPS["p3"]["status"], "available")
        restore_start.ensure_restore_point_available(BACKUPS["p3"])

    def test_the_chain_check_names_only_the_points_given_that_hold_another_backups_files(self) -> None:
        self.swap(self.first, self.second)

        found = session_manifests.foreign_chain_files([BACKUPS["p1"], BACKUPS["p2"]])

        self.assertEqual(len(found), 1)
        self.assertIn("are not the ones restore point p2 wrote", found[0])
        self.assertEqual(session_manifests.foreign_chain_files([BACKUPS["p1"]]), [])
        self.assertEqual(session_manifests.foreign_chain_files([]), [])

    def test_repo_verify_finds_the_newest_point_holding_another_fulls_files(self) -> None:
        self.swap(self.first, self.second)
        with self.assertLogs("python.srv.services.engine.verify_marks", "WARNING"):
            health = self.chain_verify._check_repository_backups("repo-1", whole_chains=False)
        self.assertEqual(health["status"], "failed")
        self.assertIn("are not the ones restore point p2 wrote", health["errors"][0]["message"])

    def test_a_restore_of_a_point_whose_chain_holds_another_backups_files_is_refused_naming_the_disk(self) -> None:
        from python.srv.services.api_errors import ApiError
        from python.srv.services.engine import restore_start

        third = self.written("p3", "t3", b"third", parent="p2", execution_type="Incremental")
        restore_start.ensure_restore_point_available(BACKUPS["p3"])
        self.swap(self.first, self.second)

        for point_id in ("p2", "p3"):
            with self.subTest(point_id=point_id), self.assertLogs("python.srv.services.engine.restore_targets", "WARNING"):
                with self.assertRaises(ApiError) as raised:
                    restore_start.ensure_restore_point_available(BACKUPS[point_id])
                self.assertEqual((raised.exception.status_code, raised.exception.code), (409, "restore_point_foreign_files"))
                refusal = raised.exception.message
                self.assertIn("Restore point is not available for restore: The backup files of disk Hard disk 1", refusal)
                self.assertIn("restore point p2 wrote", raised.exception.message)
        restore_start.ensure_restore_point_available(BACKUPS["p1"])
        self.assertTrue(third.is_dir())

    def test_files_with_the_same_index_or_a_point_written_before_fingerprints_are_not_refused(self) -> None:
        from python.srv.services.engine import restore_start

        shutil.copy2(self.second / "scsi0.abri", self.root / "same.abri")
        shutil.copy2(self.root / "same.abri", self.second / "scsi0.abri")
        restore_start.ensure_restore_point_available(BACKUPS["p2"])
        self.swap(self.first, self.second)
        manifest = session_manifests.stored_manifest("p2")
        older = {**manifest, "disks": [{k: v for k, v in manifest["disks"][0].items() if k != "index_sha256"}]}
        session_manifests.store_manifest("p2", older)
        (self.second / "manifest.abrm").write_text(session_manifests.manifest_text(older), encoding="utf-8")
        restore_start.ensure_restore_point_available(BACKUPS["p2"])
        self.assertEqual(self.chain_verify.verify_backup_chain("chain-1")["result"], "valid")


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
