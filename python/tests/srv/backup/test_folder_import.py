# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from python.srv.api.auth_guard import require_session
from python.srv.backup_server import app
from python.srv.core.mongo_db_wrapper import BACKUPS, REPOSITORIES
from python.srv.services import abr_v41
from python.srv.services.api_errors import ApiError

FULL = "2026-11-01T01:00:00+00:00"
INC1 = "2026-11-02T01:00:00+00:00"
INC2 = "2026-11-03T01:00:00+00:00"


class FolderImportTests(unittest.TestCase):
    def setUp(self) -> None:
        BACKUPS.clear()
        REPOSITORIES.clear()
        self.addCleanup(BACKUPS.clear)
        self.addCleanup(REPOSITORIES.clear)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name) / "repo"
        self.root.mkdir()
        REPOSITORIES["new"] = {"id": "new", "name": "New", "type": "local", "path": str(self.root)}

    def _session(self, vm: str, name: str, created_at: str, parent: str | None = None, *, under: Path | None = None) -> Path:
        session = (under or self.root / "job-1" / vm) / name
        session.mkdir(parents=True)
        disk = {"index": 1, "abr_path": str(session), "abr_backup_name": "01-disk.vmdk", "store_mode": "incremental" if parent else "full"}
        if parent:
            disk["parent_manifest_path"] = str(session.parent / parent / "manifest.json")
        manifest = {
            "vm_name": vm,
            "vm_external_id": vm,
            "created_at": created_at,
            "resolved_backup_type": "Incremental" if parent else "ActiveFull",
            "resolved_backup_reason": "StandardIncremental" if parent else "FirstRun",
            "backup_mode": "incremental" if parent else "full",
            "disks": [disk],
        }
        (session / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        return session

    def _two_vms(self) -> None:
        for vm in ("vm-a", "vm-b"):
            self._session(vm, "z-full", FULL)
            self._session(vm, "a-inc1", INC1, "z-full")
            self._session(vm, "m-inc2", INC2, "a-inc1")

    def _points(self, vm: str) -> list[dict]:
        found = [point for point in abr_v41.normalized_backup_points() if point["vm_id"] == vm]
        return sorted(found, key=lambda point: point["created_at"])

    def test_the_repository_root_imports_every_session_oldest_first_into_one_chain_per_vm(self) -> None:
        self._two_vms()

        result = abr_v41.import_backup_request(path_value=str(self.root), repo_id="new")

        self.assertEqual((result["sessions_found"], result["imported"], result["already_imported"], result["failed"]), (6, 6, 0, 0))
        for vm in ("vm-a", "vm-b"):
            full, inc1, inc2 = self._points(vm)
            self.assertEqual([point["execution_type"] for point in (full, inc1, inc2)], ["ActiveFull", "Incremental", "Incremental"])
            self.assertEqual((inc1["parent_point_id"], inc2["parent_point_id"]), (full["id"], inc1["id"]))
            self.assertEqual({full["chain_id"], inc1["chain_id"], inc2["chain_id"]}, {full["chain_id"]})
        self.assertEqual(len(result["backup_ids"]), 2)
        self.assertTrue(all(entry["result"] == "imported" and entry["restore_point_id"] and entry["backup_id"] for entry in result["sessions"]))
        self.assertEqual([Path(entry["path"]).name for entry in result["sessions"][:2]], ["z-full", "z-full"])

    def test_a_vm_folder_imports_that_vm_only(self) -> None:
        self._two_vms()

        result = abr_v41.import_backup_request(path_value=str(self.root / "job-1" / "vm-a"), repo_id="new")

        self.assertEqual(result["imported"], 3)
        self.assertEqual(len(self._points("vm-a")), 3)
        self.assertEqual(self._points("vm-b"), [])

    def test_a_second_run_adds_nothing_and_says_the_sessions_are_already_there(self) -> None:
        self._two_vms()
        abr_v41.import_backup_request(path_value=str(self.root), repo_id="new")

        again = abr_v41.import_backup_request(path_value=str(self.root), repo_id="new")

        self.assertEqual((again["imported"], again["already_imported"], again["failed"]), (0, 6, 0))
        self.assertEqual(len(abr_v41.normalized_backup_points()), 6)
        self.assertTrue(all(entry["backup_id"] for entry in again["sessions"]))

    def test_a_session_that_cannot_be_imported_is_named_and_the_others_still_are(self) -> None:
        self._session("vm-a", "s1", FULL)
        self._session("vm-a", "s2", INC1, "s1")
        orphan = self._session("vm-b", "s2", INC1, "gone")
        broken = self.root / "job-1" / "vm-c" / "s1"
        broken.mkdir(parents=True)
        (broken / "manifest.json").write_text("{not json", encoding="utf-8")

        result = abr_v41.import_backup_request(path_value=str(self.root), repo_id="new")

        self.assertEqual((result["imported"], result["failed"]), (2, 2))
        failed = {entry["path"]: entry["message"] for entry in result["sessions"] if entry["result"] == "failed"}
        self.assertEqual(set(failed), {str(orphan), str(broken)})
        self.assertIn("valid JSON", failed[str(broken)])
        self.assertEqual(len(self._points("vm-a")), 2)

    def test_a_folder_without_any_session_is_refused(self) -> None:
        (self.root / "empty").mkdir()

        with self.assertRaises(ApiError) as raised:
            abr_v41.import_backup_request(path_value=str(self.root / "empty"), repo_id="new")

        self.assertEqual((raised.exception.status_code, raised.exception.code), (422, "invalid_import"))
        self.assertIn("No backup session is found", raised.exception.message)

    def test_a_session_folder_still_imports_that_session_as_before(self) -> None:
        session = self._session("vm-a", "s1", FULL)

        result = abr_v41.import_backup_request(path_value=str(session), repo_id="new")

        self.assertNotIn("sessions", result)
        self.assertEqual(result["restore_point_count"], 1)
        with self.assertRaises(ApiError) as raised:
            abr_v41.import_backup_request(path_value=str(session / "manifest.json"), repo_id="new")
        self.assertEqual(raised.exception.code, "import_already_done")

    def test_a_missing_path_is_still_not_found(self) -> None:
        with self.assertRaises(ApiError) as raised:
            abr_v41.import_backup_request(path_value=str(self.root / "nowhere"), repo_id="new")

        self.assertEqual((raised.exception.status_code, raised.exception.code), (404, "import_path_not_found"))

    def test_the_search_stops_five_levels_down_and_does_not_follow_links(self) -> None:
        self._session("vm-a", "s1", FULL, under=self.root / "1" / "2" / "3" / "4")
        self._session("vm-a", "s1", FULL, under=self.root / "1" / "2" / "3" / "4" / "5")
        outside = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, outside, True)
        self._session("vm-l", "s1", FULL, under=outside)
        (self.root / "link").symlink_to(outside, target_is_directory=True)

        found = abr_v41.backup_session_folders(self.root)

        self.assertEqual(found, [self.root / "1" / "2" / "3" / "4" / "s1"])

    def test_rescan_counts_the_sessions_the_catalog_does_not_know(self) -> None:
        self._two_vms()
        self.assertEqual(len(abr_v41.sessions_not_in_catalog(REPOSITORIES["new"])), 6)

        abr_v41.import_backup_request(path_value=str(self.root / "job-1" / "vm-a"), repo_id="new")

        self.assertEqual(len(abr_v41.sessions_not_in_catalog(REPOSITORIES["new"])), 3)
        abr_v41.import_backup_request(path_value=str(self.root), repo_id="new")
        self.assertEqual(abr_v41.sessions_not_in_catalog(REPOSITORIES["new"]), [])

    def test_rescan_says_how_many_and_how_to_register_them(self) -> None:
        self._two_vms()

        result = abr_v41.rescan_repository("new")

        self.assertEqual(result["sessions_not_in_catalog"], 6)
        self.assertIn(f'abr backup import --path {self.root} --repo "New"', result["import_hint"])
        self.assertEqual(result["catalog"]["restore_points"], 0)

        abr_v41.import_backup_request(path_value=str(self.root), repo_id="new")
        after = abr_v41.rescan_repository("new")
        self.assertNotIn("sessions_not_in_catalog", after)
        self.assertNotIn("import_hint", after)

    def test_an_s3_repository_gets_no_folder_count(self) -> None:
        self.assertEqual(abr_v41.sessions_not_in_catalog({"id": "s3", "type": "s3", "path": str(self.root)}), [])


class FolderImportApiTests(unittest.TestCase):
    def setUp(self) -> None:
        BACKUPS.clear()
        REPOSITORIES.clear()
        self.addCleanup(BACKUPS.clear)
        self.addCleanup(REPOSITORIES.clear)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        REPOSITORIES["new"] = {"id": "new", "name": "New", "type": "local", "path": str(self.root)}
        session = self.root / "job-1" / "vm-a" / "s1"
        session.mkdir(parents=True)
        (session / "manifest.json").write_text(
            json.dumps({"vm_external_id": "vm-a", "created_at": FULL, "resolved_backup_type": "ActiveFull", "disks": []}),
            encoding="utf-8",
        )
        self.session = session
        app.dependency_overrides[require_session] = lambda: {"user_id": "u", "user_name": "admin", "role": "administrator"}
        self.addCleanup(app.dependency_overrides.pop, require_session, None)
        self.client = self.enterContext(TestClient(app))
        BACKUPS.clear()
        REPOSITORIES.clear()
        REPOSITORIES["new"] = {"id": "new", "name": "New", "type": "local", "path": str(self.root)}

    def test_a_folder_answers_with_its_sessions(self) -> None:
        response = self.client.post("/api/v1/backups/import", json={"path": str(self.root), "repo": "New"})

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual((body["sessions_found"], body["imported"], body["failed"]), (1, 1, 0))
        self.assertEqual(body["sessions"][0]["result"], "imported")

    def test_a_session_folder_answers_with_its_chain_as_before(self) -> None:
        response = self.client.post("/api/v1/backups/import", json={"path": str(self.session), "repo": "New"})

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertNotIn("sessions", body)
        self.assertEqual(body["restore_point_count"], 1)


if __name__ == "__main__":
    unittest.main()
