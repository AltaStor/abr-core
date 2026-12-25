# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from python.srv.api.auth_guard import require_session
from python.srv.backup_server import app
from python.srv.core.mongo_db_wrapper import BACKUPS, REPOSITORIES
from python.srv.core.storage_tool import StorageToolError
from python.srv.services import session_manifests
from python.srv.services.api_errors import ApiError
from python.srv.services.engine import chain_import, point_records, repository_admin
from python.srv.services.engine import chain_import as engine_chain_import
from python.tests.srv.backup.disk_tool_fake import FakeDiskTool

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
        self.tool = self.enterContext(FakeDiskTool().installed())

    def _session(self, vm: str, name: str, created_at: str, parent: str | None = None, *, under: Path | None = None) -> Path:
        """A session of 26.11 and earlier: its disk backup and a manifest.json, no manifest.abrm."""
        session = (under or self.root / "job-1" / vm) / name
        session.mkdir(parents=True)
        (session / "01-disk.vmdk.abri").write_bytes(b"index")
        (session / "01-disk.vmdk.abrd").write_bytes(b"data")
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
        found = [point for point in point_records.normalized_backup_points() if point["vm_id"] == vm]
        return sorted(found, key=lambda point: point["created_at"])

    def test_the_repository_root_imports_every_session_oldest_first_into_one_chain_per_vm(self) -> None:
        self._two_vms()

        result = engine_chain_import.import_backup_request(path_value=str(self.root), repo_id="new")

        self.assertEqual((result["sessions_found"], result["imported"], result["already_imported"], result["failed"]), (6, 6, 0, 0))
        for vm in ("vm-a", "vm-b"):
            full, inc1, inc2 = self._points(vm)
            self.assertEqual([point["execution_type"] for point in (full, inc1, inc2)], ["ActiveFull", "Incremental", "Incremental"])
            self.assertEqual((inc1["parent_point_id"], inc2["parent_point_id"]), (full["id"], inc1["id"]))
            self.assertEqual({full["chain_id"], inc1["chain_id"], inc2["chain_id"]}, {full["chain_id"]})
        self.assertEqual(len(result["backup_ids"]), 2)
        self.assertTrue(all(entry["result"] == "imported" and entry["restore_point_id"] and entry["backup_id"] for entry in result["sessions"]))
        self.assertEqual([Path(entry["path"]).name for entry in result["sessions"][:2]], ["z-full", "z-full"])
        # One run of the tool looked for every manifest.abrm, and none of these sessions has one to load again
        self.assertEqual((self.tool.trees, self.tool.loaded), ([("meta_load", str(self.root))], []))

    def test_a_tool_that_reads_one_blob_a_run_imports_the_same_sessions(self) -> None:
        self._two_vms()
        self.tool.recursive = False

        result = engine_chain_import.import_backup_request(path_value=str(self.root), repo_id="new")

        self.assertEqual(result["imported"], 6)
        self.assertEqual((self.tool.trees, len(self.tool.loaded)), ([], 6))

    def test_a_vm_folder_imports_that_vm_only(self) -> None:
        self._two_vms()

        result = engine_chain_import.import_backup_request(path_value=str(self.root / "job-1" / "vm-a"), repo_id="new")

        self.assertEqual(result["imported"], 3)
        self.assertEqual(len(self._points("vm-a")), 3)
        self.assertEqual(self._points("vm-b"), [])

    def test_a_second_run_adds_nothing_and_says_the_sessions_are_already_there(self) -> None:
        self._two_vms()
        engine_chain_import.import_backup_request(path_value=str(self.root), repo_id="new")

        again = engine_chain_import.import_backup_request(path_value=str(self.root), repo_id="new")

        self.assertEqual((again["imported"], again["already_imported"], again["failed"]), (0, 6, 0))
        self.assertEqual(len(point_records.normalized_backup_points()), 6)
        self.assertTrue(all(entry["backup_id"] for entry in again["sessions"]))

    def test_a_session_that_cannot_be_imported_is_named_and_the_others_still_are(self) -> None:
        self._session("vm-a", "s1", FULL)
        self._session("vm-a", "s2", INC1, "s1")
        orphan = self._session("vm-b", "s2", INC1, "gone")
        broken = self.root / "job-1" / "vm-c" / "s1"
        broken.mkdir(parents=True)
        (broken / "01-disk.vmdk.abri").write_bytes(b"index")
        (broken / "manifest.json").write_text("{not json", encoding="utf-8")

        result = engine_chain_import.import_backup_request(path_value=str(self.root), repo_id="new")

        self.assertEqual((result["imported"], result["failed"]), (2, 2))
        failed = {entry["path"]: entry["message"] for entry in result["sessions"] if entry["result"] == "failed"}
        self.assertEqual(set(failed), {str(orphan), str(broken)})
        self.assertIn("valid JSON", failed[str(broken)])
        self.assertEqual(len(self._points("vm-a")), 2)

    def test_a_folder_without_any_session_is_refused(self) -> None:
        (self.root / "empty").mkdir()

        with self.assertRaises(ApiError) as raised:
            engine_chain_import.import_backup_request(path_value=str(self.root / "empty"), repo_id="new")

        self.assertEqual((raised.exception.status_code, raised.exception.code), (422, "invalid_import"))
        self.assertIn("No backup session is found", raised.exception.message)

    def test_a_session_folder_still_imports_that_session_as_before(self) -> None:
        session = self._session("vm-a", "s1", FULL)

        result = engine_chain_import.import_backup_request(path_value=str(session), repo_id="new")

        self.assertNotIn("sessions", result)
        self.assertEqual(result["restore_point_count"], 1)
        with self.assertRaises(ApiError) as raised:
            engine_chain_import.import_backup_request(path_value=str(session / "manifest.json"), repo_id="new")
        self.assertEqual(raised.exception.code, "import_already_done")
        # The sessions were found and read through the tool, and the manifest of a session of 26.11 from its
        # manifest.json only because the tool found no manifest.abrm
        self.assertTrue(self.tool.listed)
        self.assertIn(str(session / "manifest.abrm"), self.tool.loaded)

    def test_a_missing_path_is_still_not_found(self) -> None:
        with self.assertRaises(ApiError) as raised:
            engine_chain_import.import_backup_request(path_value=str(self.root / "nowhere"), repo_id="new")

        self.assertEqual((raised.exception.status_code, raised.exception.code), (404, "import_path_not_found"))

    def test_a_session_with_a_manifest_abrm_is_read_from_it_and_the_server_metadata_is_not_a_session(self) -> None:
        session = self.root / "job-2" / "vm-n" / "t1"
        session.mkdir(parents=True)
        (session / "scsi0.abri").write_bytes(b"index")
        manifest = {
            "format_version": 2,
            "point_id": "p-original",
            "session": "job-2/vm-n/t1",
            "vm_name": "vm-n",
            "vm_external_id": "vm-n",
            "created_at": FULL,
            "resolved_backup_type": "ActiveFull",
            "disks": [{"index": 1, "abr_path": "/another/server/job-2/vm-n/t1", "abr_backup_name": "scsi0", "store_mode": "full"}],
        }
        (session / "manifest.abrm").write_text(json.dumps(manifest), encoding="utf-8")
        (session / "manifest.json").write_text("{not read while manifest.abrm is there", encoding="utf-8")
        (self.root / "abr-config-backup.abrm").write_text("{}", encoding="utf-8")
        probe = self.root / "abr-lock-check-0a1b" / "job" / "vm" / "session"
        probe.mkdir(parents=True)
        (probe / "probe.abri").write_bytes(b"index")

        result = engine_chain_import.import_backup_request(path_value=str(self.root), repo_id="new")

        self.assertEqual((result["sessions_found"], result["imported"]), (1, 1))
        point = BACKUPS[result["sessions"][0]["restore_point_id"]]
        self.assertEqual(point["artifact"]["session"], "job-2/vm-n/t1")
        self.assertEqual(point["artifact"]["manifest_path"], "")
        self.assertEqual(point["artifact"]["disks"][0]["abr_path"], str(session))
        self.assertEqual(session_manifests.stored_manifest(point["id"])["point_id"], "p-original")

    def test_rescan_counts_the_sessions_the_catalog_does_not_know(self) -> None:
        self._two_vms()
        self.assertEqual(len(engine_chain_import.sessions_not_in_catalog(REPOSITORIES["new"])), 6)

        engine_chain_import.import_backup_request(path_value=str(self.root / "job-1" / "vm-a"), repo_id="new")

        self.assertEqual(len(engine_chain_import.sessions_not_in_catalog(REPOSITORIES["new"])), 3)
        engine_chain_import.import_backup_request(path_value=str(self.root), repo_id="new")
        self.assertEqual(engine_chain_import.sessions_not_in_catalog(REPOSITORIES["new"]), [])

    def test_rescan_says_how_many_and_how_to_register_them(self) -> None:
        self._two_vms()

        result = repository_admin.rescan_repository("new")

        self.assertEqual(result["sessions_not_in_catalog"], 6)
        self.assertIn('abr repo rebuild --name "New"', result["import_hint"])
        self.assertEqual(result["catalog"]["restore_points"], 0)

        engine_chain_import.import_backup_request(path_value=str(self.root), repo_id="new")
        after = repository_admin.rescan_repository("new")
        self.assertNotIn("sessions_not_in_catalog", after)
        self.assertNotIn("import_hint", after)

    def test_rescan_says_why_it_could_not_list_the_sessions(self) -> None:
        self._two_vms()
        refusal = StorageToolError(f"Directory '{self.root}' has permissions 755, expected 750 or stricter!")

        with patch.object(chain_import, "list_repository_names", side_effect=refusal):
            result = repository_admin.rescan_repository("new")

        self.assertEqual(result["status"], "available")
        self.assertNotIn("sessions_not_in_catalog", result)
        self.assertIn("were not counted", result["warnings"][-1])
        self.assertIn("expected 750 or stricter", result["warnings"][-1])

    def test_an_imported_point_names_the_repository_and_the_chain_it_is_in_now(self) -> None:
        full = self._session("vm-a", "z-full", FULL)
        inc = self._session("vm-a", "a-inc1", INC1, "z-full")
        for folder in (full, inc):
            path = folder / "manifest.json"
            manifest = json.loads(path.read_text(encoding="utf-8"))
            manifest.update(
                {
                    "format_version": 2,
                    "repository_id": "old",
                    "repository_name": "Old",
                    "repository_type": "s3",
                    "chain_id": "backup::job-1::vm-a::old",
                }
            )
            path.write_text(json.dumps(manifest), encoding="utf-8")

        engine_chain_import.import_backup_request(path_value=str(self.root), repo_id="new")

        points = self._points("vm-a")
        self.assertEqual(len(points), 2)
        for point in points:
            self.assertEqual(point["details"]["repository"], {"id": "new", "name": "New", "type": "local"})
            self.assertEqual(point["details"]["chain_id"], point["chain_id"])
            self.assertFalse(point["chain_id"].endswith("::old"))

    def test_a_point_built_from_a_manifest_of_another_repository_names_the_one_it_is_found_in(self) -> None:
        from python.srv.services import catalog_rebuild

        manifest = {
            "format_version": 2,
            "vm_name": "vm-a",
            "vm_external_id": "vm-a",
            "created_at": FULL,
            "resolved_backup_type": "ActiveFull",
            "repository_id": "old",
            "repository_name": "Old",
            "repository_type": "s3",
            "chain_id": "backup::job-1::vm-a::old",
            "disks": [{"index": 1, "abr_path": "old-prefix/job-1/vm-a/t1", "abr_backup_name": "01-disk.vmdk", "store_mode": "full"}],
        }

        point = catalog_rebuild.point_from_manifest(
            manifest, repository=REPOSITORIES["new"], session_abr_path=str(self.root / "job-1" / "vm-a" / "t1"),
            point_id="p1", task_id="t1", parent=None,
        )

        self.assertEqual(point["details"]["repository"], {"id": "new", "name": "New", "type": "local"})
        self.assertEqual(point["details"]["chain_id"], point["chain_id"])
        self.assertTrue(point["chain_id"].endswith("::new"))

    def test_a_point_without_details_is_left_without_them(self) -> None:
        from python.srv.services import catalog_rebuild

        point = {"id": "p1", "chain_id": "backup::job::vm::new"}
        catalog_rebuild.place_details(point, REPOSITORIES["new"])

        self.assertNotIn("details", point)

    def _s3_sessions(self) -> None:
        bucket = self.root / "bucket"
        self.tool.bucket_root = bucket
        REPOSITORIES["s3"] = {"id": "s3", "name": "S3", "type": "s3", "s3": {"bucket": "abr", "prefix": "lab"}}
        for name, created_at, parent in (("t1", FULL, None), ("t2", INC1, "job-1/vm-s/t1")):
            session = bucket / "lab" / "job-1" / "vm-s" / name
            session.mkdir(parents=True)
            (session / "scsi0.abri").write_bytes(b"index")
            manifest = {
                "format_version": 2,
                "session": f"job-1/vm-s/{name}",
                "parent_session": parent,
                "vm_external_id": "vm-s",
                "created_at": created_at,
                "storage_mode": "s3",
                "resolved_backup_type": "Incremental" if parent else "ActiveFull",
                "disks": [{"index": 1, "abr_path": f"lab/job-1/vm-s/{name}", "abr_backup_name": "scsi0"}],
            }
            (session / "manifest.abrm").write_text(json.dumps(manifest), encoding="utf-8")

    def _s3_points(self) -> list[dict]:
        return sorted((point for point in BACKUPS.values() if point["repository_id"] == "s3"), key=lambda point: point["created_at"])

    def _locked(self) -> None:
        self._s3_sessions()
        self.tool.object_lock = "governance"
        self.tool.infos["job-1/vm-s/t1/scsi0"] = {"retention_till": "2027-01-01T00:00:00Z"}
        self.tool.infos["job-1/vm-s/t2/scsi0"] = {"retention_till": "2027-01-02T00:00:00Z"}

    def test_an_s3_repository_is_imported_and_counted_through_the_tool_as_well(self) -> None:
        self._s3_sessions()
        self.assertEqual(len(engine_chain_import.sessions_not_in_catalog(REPOSITORIES["s3"])), 2)
        result = engine_chain_import.import_backup_request(path_value="", repo_id="s3")

        self.assertEqual((result["sessions_found"], result["imported"], result["failed"]), (2, 2, 0))
        full, incremental = sorted(
            (point for point in BACKUPS.values() if point["repository_id"] == "s3"), key=lambda point: point["created_at"]
        )
        self.assertEqual(incremental["parent_point_id"], full["id"])
        self.assertEqual(incremental["artifact"]["disks"][0]["abr_path"], "lab/job-1/vm-s/t2")
        self.assertEqual(result["path"], "s3://abr/lab")
        self.assertEqual(engine_chain_import.sessions_not_in_catalog(REPOSITORIES["s3"]), [])

    def test_points_imported_from_a_locked_s3_repository_learn_until_when_they_are_held(self) -> None:
        self._locked()

        engine_chain_import.import_backup_request(path_value="", repo_id="s3")

        self.assertEqual(
            [point["immutability_expires_at"] for point in self._s3_points()],
            ["2027-01-01T00:00:00+00:00", "2027-01-02T00:00:00+00:00"],
        )
        self.assertEqual([tree for tree in self.tool.trees if tree[0] == "info"], [("info", str(self.root / "bucket" / "lab"))])

    def test_a_second_import_asks_no_lock_for_the_sessions_it_already_holds(self) -> None:
        self._locked()
        engine_chain_import.import_backup_request(path_value="", repo_id="s3")

        again = engine_chain_import.import_backup_request(path_value="", repo_id="s3")

        self.assertEqual(again["already_imported"], 2)
        self.assertEqual(len([tree for tree in self.tool.trees if tree[0] == "info"]), 1)

    def test_one_session_imported_alone_learns_its_own_lock(self) -> None:
        self._locked()
        self.tool.infos["scsi0"] = {"retention_till": "2027-01-01T00:00:00Z"}

        engine_chain_import.import_backup_request(path_value="job-1/vm-s/t1", repo_id="s3")

        (point,) = self._s3_points()
        self.assertEqual(point["immutability_expires_at"], "2027-01-01T00:00:00+00:00")

    def test_a_backup_held_under_several_dates_is_held_until_the_first_ends(self) -> None:
        self._locked()
        (self.root / "bucket" / "lab" / "job-1" / "vm-s" / "t1" / "scsi1.abri").write_bytes(b"index")
        path = self.root / "bucket" / "lab" / "job-1" / "vm-s" / "t1" / "manifest.abrm"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        manifest["disks"].append({"index": 2, "abr_path": "lab/job-1/vm-s/t1", "abr_backup_name": "scsi1"})
        path.write_text(json.dumps(manifest), encoding="utf-8")
        self.tool.infos["scsi0"] = {"retention_till": "2027-01-01T00:00:00Z"}
        self.tool.infos["scsi1"] = {"retention_till": "2026-12-31T00:00:00Z"}

        engine_chain_import.import_backup_request(path_value="job-1/vm-s/t1", repo_id="s3")

        (point,) = self._s3_points()
        self.assertEqual(point["immutability_expires_at"], "2026-12-31T00:00:00+00:00")

    def test_a_repository_without_object_lock_is_not_asked_about_locks(self) -> None:
        self._s3_sessions()
        self.tool.infos["job-1/vm-s/t1/scsi0"] = {"retention_till": "2027-01-01T00:00:00Z"}

        engine_chain_import.import_backup_request(path_value="", repo_id="s3")

        self.assertEqual([point.get("immutability_expires_at") for point in self._s3_points()], [None, None])
        self.assertNotIn("info", [tree[0] for tree in self.tool.trees])

    def test_the_import_goes_on_when_the_locks_cannot_be_read(self) -> None:
        self._locked()
        refusal = StorageToolError("Access Denied")

        with (
            patch.object(chain_import, "read_backup_info_tree", side_effect=refusal),
            self.assertLogs("python.srv.services.engine.chain_import", level="WARNING") as logged,
        ):
            result = engine_chain_import.import_backup_request(path_value="", repo_id="s3")

        self.assertEqual(result["imported"], 2)
        self.assertEqual([point.get("immutability_expires_at") for point in self._s3_points()], [None, None])
        self.assertIn("Access Denied", logged.output[0])

    def test_a_tool_without_recursive_reads_imports_without_the_locks(self) -> None:
        self._locked()
        self.tool.recursive = False

        result = engine_chain_import.import_backup_request(path_value="", repo_id="s3")

        self.assertEqual(result["imported"], 2)
        self.assertEqual([point.get("immutability_expires_at") for point in self._s3_points()], [None, None])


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
        self.enterContext(FakeDiskTool().installed())
        (session / "01-disk.vmdk.abri").write_bytes(b"index")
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
