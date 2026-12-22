# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from python.srv.core.mongo_db_wrapper import BACKUPS, JOBS, REPOSITORIES
from python.srv.core.storage_tool import read_only_now
from python.srv.services import repository_catalog, session_manifests
from python.srv.services.api_errors import ApiError
from python.srv.services.engine import (
    repository_admin,
    repository_checks,
    repository_records,
)

FOUND = {"sessions": 2, "vms": 1, "repository_id": None}


@unittest.skipIf(os.geteuid() == 0, "root writes into any folder")
class ReadOnlyLocationTests(unittest.TestCase):
    def setUp(self) -> None:
        for catalog in (BACKUPS, JOBS, REPOSITORIES):
            catalog.clear()
        self.root = Path(tempfile.mkdtemp(prefix="abr-read-only-")).resolve()
        self.addCleanup(self.cleanup)
        self.folder = self.root / "repo"
        self.folder.mkdir()
        (self.folder / "session").mkdir()
        os.chmod(self.folder, 0o550)
        self.found = FOUND
        self.patch(repository_catalog, "look_before_adding", lambda record, force: (self.found, []))
        self.marked = []
        self.patch(repository_catalog, "mark_repository", lambda record: self.marked.append(record["id"]) or [])
        self.patch(repository_catalog, "ensure_marker", lambda record: self.marked.append(record["id"]))

    def cleanup(self) -> None:
        for path in (self.root, *self.root.rglob("*")):
            if path.is_dir():
                os.chmod(path, 0o750)
        shutil.rmtree(self.root, ignore_errors=True)
        for catalog in (BACKUPS, JOBS, REPOSITORIES):
            catalog.clear()

    def patch(self, target, name, value) -> None:
        patcher = patch.object(target, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def add(self) -> dict:
        return repository_admin.create_repository_record({"name": "Archive", "type": "local", "path": str(self.folder)})

    def test_a_location_holding_sessions_is_added_read_only_with_a_warning(self) -> None:
        added = self.add()

        stored = REPOSITORIES[added["id"]]
        self.assertTrue(stored["metadata"]["read_only"])
        self.assertEqual(stored["last_verify"]["status"], "success")
        self.assertEqual(sorted(item.name for item in self.folder.iterdir()), ["session"])
        self.assertEqual(self.marked, [])
        note = next(warning for warning in added["warnings"] if "cannot be written by the service account" in warning)
        self.assertIn("mode 0550", note)
        self.assertIn("its sessions can be rebuilt, restored and browsed", note)
        self.assertIn("no backups, no manifests for older sessions, no repository marker", note)

    def test_an_empty_location_that_cannot_be_written_is_still_refused(self) -> None:
        for found in (None, {"sessions": 0, "vms": 0}):
            with self.subTest(found=found):
                self.found = found
                with self.assertRaises(ApiError) as caught:
                    self.add()

                self.assertEqual((caught.exception.status_code, caught.exception.code), (422, "repository_validation_failed"))
                self.assertIn(f"Path is not readable and writable: {self.folder}", caught.exception.message)
                self.assertIn("added only when it holds backup sessions", caught.exception.message)
                writable = next(check for check in caught.exception.details["checks"] if check["name"] == "writable")
                self.assertEqual(writable["status"], "failed")
                self.assertEqual(REPOSITORIES, {})

    def test_a_writable_location_is_added_as_before(self) -> None:
        os.chmod(self.folder, 0o750)

        added = self.add()

        self.assertNotIn("read_only", REPOSITORIES[added["id"]]["metadata"])
        self.assertEqual(self.marked, [added["id"]])

    def test_verify_keeps_a_read_only_repository_available(self) -> None:
        added = self.add()

        verified = repository_admin.verify_repository(added["id"])

        self.assertEqual(verified["status"], "success")
        self.assertTrue(REPOSITORIES[added["id"]]["metadata"]["read_only"])
        self.assertEqual(REPOSITORIES[added["id"]]["last_verify"]["status"], "success")
        self.assertEqual(self.marked, [])

    def test_verify_of_a_read_only_repository_that_can_be_written_again_clears_the_mark(self) -> None:
        added = self.add()
        os.chmod(self.folder, 0o750)

        verified = repository_admin.verify_repository(added["id"])

        self.assertEqual(verified["status"], "success")
        self.assertIs(REPOSITORIES[added["id"]]["metadata"]["read_only"], False)
        self.assertIn(f"{self.folder} can be written again, so the repository takes backups again", verified["warnings"])
        self.assertEqual(self.marked, [added["id"]])

    def test_a_repository_that_was_not_added_read_only_still_fails_verify_when_it_cannot_be_written(self) -> None:
        os.chmod(self.folder, 0o750)
        added = self.add()
        os.chmod(self.folder, 0o550)

        verified = repository_admin.verify_repository(added["id"])

        self.assertEqual(verified["status"], "error")
        self.assertIn("Path is not readable and writable", verified["message"])
        self.assertEqual(REPOSITORIES[added["id"]]["last_verify"]["status"], "error")

    def test_a_folder_on_a_read_only_mount_is_named_so(self) -> None:
        with patch.object(repository_records, "_mounted_read_only", return_value=True):
            note = repository_records.read_only_note(self.folder)
            permissions = repository_records._local_path_permissions(self.folder)
            flagged = repository_records._local_repository_permission_warnings(self.folder, permissions, read_only=True)
            unflagged = repository_records._local_repository_permission_warnings(self.folder, permissions)

        self.assertIn(f"Repository path {self.folder} is on a file system mounted read-only", note)
        self.assertIn("no backups, no manifests for older sessions, no repository marker", note)
        self.assertIn(f"{note}.", flagged)
        self.assertFalse(any("so backups into it will fail" in warning for warning in flagged))
        self.assertFalse(any("mounted read-only" in warning for warning in unflagged))
        self.assertTrue(any("so backups into it will fail" in warning for warning in unflagged), unflagged)

    def refused(self) -> ApiError:
        with self.assertRaises(ApiError) as caught:
            self.add()
        self.assertEqual((caught.exception.status_code, caught.exception.code), (422, "repository_validation_failed"))
        self.assertEqual(REPOSITORIES, {})
        return caught.exception

    def test_a_read_only_mount_of_a_mode_the_disk_tool_refuses_is_refused_with_steps_that_work_there(self) -> None:
        (self.folder / "session" / "01-disk.vmdk.abri").write_bytes(b"")
        os.chmod(self.folder, 0o555)
        self.found = None

        with patch.object(repository_records, "_mounted_read_only", return_value=True):
            error = self.refused()

        checks = {check["name"]: check for check in error.details["checks"]}
        self.assertIn(f"Repository path {self.folder} has mode 0555", error.message)
        self.assertIn("abr-vmdk-tool refuses, so any sessions it holds cannot be listed or rebuilt", error.message)
        self.assertIn("it is on a file system mounted read-only, where the server cannot narrow it", error.message)
        self.assertIn(f"Narrow it while its file system can be written (chmod g=rx,o= {self.folder})", error.message)
        self.assertIn("copy the repository into a folder the server can write and add the copy", error.message)
        self.assertEqual((checks["permissions"]["status"], checks["permissions"]["message"]), ("failed", error.message))
        self.assertEqual(checks["writable"], {"name": "writable", "status": "failed"})
        self.assertNotIn("chmod 750", str(error.details))
        self.assertNotIn("can be rebuilt, restored and browsed", str(error.details))
        self.assertEqual(sorted(item.name for item in self.folder.iterdir()), ["session"])

    def test_a_folder_of_a_refused_mode_the_account_may_not_write_is_refused_with_the_command_that_narrows_it(self) -> None:
        (self.folder / "session" / "01-disk.vmdk.abri").write_bytes(b"")
        os.chmod(self.folder, 0o555)
        self.found = None

        with patch.object(repository_records, "_mounted_read_only", return_value=False):
            error = self.refused()

        self.assertIn(f"Repository path {self.folder} has mode 0555", error.message)
        self.assertIn("cannot write into it, so the server does not narrow it", error.message)
        self.assertIn(f"Narrow it: chmod g=rx,o= {self.folder}", error.message)
        self.assertNotIn("mounted read-only", error.message)

    def test_a_folder_of_a_refused_mode_without_backup_files_is_refused_as_holding_no_sessions(self) -> None:
        os.chmod(self.folder, 0o755)
        (self.folder / "session").rename(self.folder / "lost+found")
        os.chmod(self.folder, 0o555)
        self.found = None

        error = self.refused()

        self.assertIn(f"Path is not readable and writable: {self.folder}", error.message)
        self.assertIn("added only when it holds backup sessions", error.message)

    def test_a_folder_the_service_account_reads_as_another_user_is_given_its_group_first(self) -> None:
        with patch.object(repository_records.os, "geteuid", return_value=4242), patch.object(
            repository_records.os, "getegid", return_value=4242
        ), patch.object(repository_records.os, "getgroups", return_value=[4242]):
            command = repository_records._narrow_command(self.folder)

        self.assertRegex(command, rf"^chgrp \S+ {self.folder} && chmod g=rx,o= {self.folder}$")
        self.assertEqual(repository_records._narrow_command(self.folder, group_write=True), f"chmod g=rwx,o= {self.folder}")

    def test_verify_of_a_read_only_repository_whose_folder_turned_to_a_refused_mode_warns(self) -> None:
        added = self.add()
        os.chmod(self.folder, 0o555)

        verified = repository_admin.verify_repository(added["id"])

        self.assertEqual(verified["status"], "success")
        warning = " ".join(verified["warnings"])
        self.assertIn(f"Repository path {self.folder} has mode 0555", warning)
        self.assertIn("which abr-vmdk-tool refuses, so any sessions it holds cannot be listed or rebuilt", warning)
        self.assertNotIn("can be rebuilt, restored and browsed", warning)

    def test_a_folder_the_account_may_not_write_keeps_the_mode_warning(self) -> None:
        permissions = repository_records._local_path_permissions(self.folder)

        warnings = repository_records._local_repository_permission_warnings(self.folder, permissions)

        self.assertTrue(any("is not writable by the service account" in warning for warning in warnings), warnings)

    def test_a_share_whose_server_refuses_writes_is_added_read_only(self) -> None:
        os.chmod(self.folder, 0o750)
        refused = PermissionError(13, "Permission denied")
        self.patch(repository_checks, "_write_probe", lambda path: refused)

        added = self.add()

        self.assertTrue(REPOSITORIES[added["id"]]["metadata"]["read_only"])
        self.assertTrue(
            any(f"Repository path {self.folder} was added read-only, as it refused the server's writes" in warning for warning in added["warnings"]),
            added["warnings"],
        )
        self.assertEqual(self.marked, [])

        verified = repository_admin.verify_repository(added["id"])

        writable = next(check for check in verified["checks"] if check["name"] == "writable")
        self.assertEqual((verified["status"], writable["status"]), ("success", "warning"))
        self.assertIn(f"Repository path {self.folder} refuses the server's writes (Permission denied)", writable["message"])
        self.assertTrue(REPOSITORIES[added["id"]]["metadata"]["read_only"])

    def test_a_write_refusal_still_fails_a_repository_that_was_not_added_read_only(self) -> None:
        os.chmod(self.folder, 0o750)
        added = self.add()
        self.patch(repository_checks, "_write_probe", lambda path: PermissionError(13, "Permission denied"))

        verified = repository_admin.verify_repository(added["id"])

        self.assertEqual(verified["status"], "error")
        self.assertIn("Filesystem probe failed", verified["message"])

    def test_an_edit_of_the_connection_keeps_a_read_only_repository(self) -> None:
        added = self.add()
        self.patch(repository_checks, "_repository_connection_identity", lambda record: (str(record.get("name") or ""),))

        repository_admin.edit_repository_record(added["id"], {"name": "Archive files"})

        self.assertTrue(REPOSITORIES[added["id"]]["metadata"]["read_only"])
        self.assertEqual(REPOSITORIES[added["id"]]["last_verify"]["status"], "success")
        os.chmod(self.folder, 0o750)

        repository_admin.edit_repository_record(added["id"], {"name": "Archive again"})

        self.assertIs(REPOSITORIES[added["id"]]["metadata"]["read_only"], False)

    def test_the_job_definitions_are_not_written_into_a_read_only_repository(self) -> None:
        REPOSITORIES["r1"] = {"id": "r1", "type": "local", "path": str(self.folder), "metadata": {"read_only": True}}
        REPOSITORIES["r2"] = {"id": "r2", "type": "local", "path": str(self.root), "metadata": {}}

        self.assertEqual([repository["id"] for repository in repository_catalog._abr_repositories()], ["r2"])

    def test_no_manifest_is_written_into_a_read_only_repository_until_it_can_be_written(self) -> None:
        repository = {"id": "r1", "type": "local", "path": str(self.folder), "metadata": {"read_only": True}}
        BACKUPS["p1"] = {"id": "p1", "repository_id": "r1", "manifest_pending": True}
        saved = []
        with patch.object(session_manifests, "stored_manifest", return_value={"id": "p1"}), patch.object(
            session_manifests, "point_storage_folder", return_value=str(self.folder / "session")
        ), patch.object(session_manifests, "save_manifest", side_effect=lambda *args, **kwargs: saved.append(args[1])), patch.object(
            session_manifests, "_to_migrate", return_value=[]
        ) as to_migrate, patch.object(session_manifests, "disk_tool_lists_metadata", return_value=True):
            self.assertEqual(session_manifests.save_pending_manifests(repository), {"saved": [], "failed": []})
            self.assertEqual(session_manifests.migrate_legacy_manifests(repository), {"saved": [], "failed": []})
            self.assertEqual(saved, [])
            to_migrate.assert_not_called()

            os.chmod(self.folder, 0o750)
            self.assertEqual(session_manifests.save_pending_manifests(repository)["saved"], ["p1"])
            self.assertEqual(saved, [str(self.folder / "session")])
            session_manifests.migrate_legacy_manifests(repository)
            to_migrate.assert_called()

    def test_a_repository_not_added_read_only_is_not_skipped(self) -> None:
        self.assertFalse(read_only_now({"path": str(self.folder), "metadata": {}}))
        self.assertTrue(read_only_now({"path": str(self.folder), "metadata": {"read_only": True}}))
        os.chmod(self.folder, 0o750)
        self.assertFalse(read_only_now({"path": str(self.folder), "metadata": {"read_only": True}}))
        self.assertEqual([path.name for path in self.folder.iterdir()], ["session"])


if __name__ == "__main__":
    unittest.main()
