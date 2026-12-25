# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import contextlib
import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from python.srv.core.mongo_db_wrapper import (
    BACKUPS,
    HYPERVISORS,
    JOBS,
    REPOSITORIES,
    RESOURCES_BY_HV,
    TASKS,
)
from python.srv.services import repository_shares, share_mount
from python.srv.services.api_errors import ApiError
from python.srv.services.engine import (
    repository_admin,
    repository_checks,
    repository_records,
)
from python.srv.services.engine import repository_checks as engine_repository_checks
from python.srv.services.engine import repository_records as engine_repository_records


class LocalRepositoryPathPermissionTests(unittest.TestCase):
    def setUp(self) -> None:
        for catalog in (BACKUPS, HYPERVISORS, JOBS, REPOSITORIES, RESOURCES_BY_HV, TASKS):
            catalog.clear()
        self._root = tempfile.mkdtemp(prefix="abr-repo-perms-")
        os.chmod(self._root, 0o755)

    def tearDown(self) -> None:
        for catalog in (BACKUPS, HYPERVISORS, JOBS, REPOSITORIES, RESOURCES_BY_HV, TASKS):
            catalog.clear()
        shutil.rmtree(self._root, ignore_errors=True)

    def _dir(self, name: str, mode: int) -> Path:
        path = Path(self._root) / name
        path.mkdir(parents=True, exist_ok=True)
        os.chmod(path, mode)
        return path

    def _add(self, name: str, path: Path) -> dict:
        return repository_admin.create_repository_record({"name": name, "type": "local", "path": str(path)})

    def test_repo_add_refuses_a_world_writable_directory_and_names_the_mode(self) -> None:
        path = self._dir("world-writable", 0o777)

        with self.assertRaises(ApiError) as ctx:
            self._add("Probe", path)

        self.assertEqual(ctx.exception.status_code, 422)
        self.assertEqual(ctx.exception.code, "insecure_repository_path")
        self.assertIn("world-writable", ctx.exception.message)
        self.assertIn("0777", ctx.exception.message)
        self.assertIn(str(path), ctx.exception.message)
        self.assertEqual(ctx.exception.details["mode"], "0777")
        self.assertEqual(REPOSITORIES, {})

    def test_a_refused_path_keeps_the_mode_it_had(self) -> None:
        path = self._dir("untouched", 0o777)

        with self.assertRaises(ApiError):
            self._add("Probe", path)

        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o777)

    def test_the_message_points_at_the_mode_the_product_uses_for_its_own_storage(self) -> None:
        path = self._dir("hint", 0o777)

        with self.assertRaises(ApiError) as ctx:
            self._add("Probe", path)

        self.assertIn("chmod 750", ctx.exception.message)

    def test_a_sticky_world_writable_directory_is_refused_with_accurate_wording(self) -> None:
        path = self._dir("sticky", 0o1777)

        with self.assertRaises(ApiError) as ctx:
            self._add("Probe", path)

        self.assertEqual(ctx.exception.code, "insecure_repository_path")
        self.assertIn("1777", ctx.exception.message)
        self.assertIn("sticky bit", ctx.exception.message)

    def test_a_group_readable_directory_at_the_product_standard_is_accepted_quietly(self) -> None:
        path = self._dir("healthy", 0o750)

        record = self._add("Healthy", path)

        self.assertEqual(record["status"], "available")
        self.assertEqual(record["warnings"], [])
        self.assertEqual(record["storage"]["permissions"]["mode"], "0750")
        self.assertFalse(record["storage"]["permissions"]["world_writable"])

    def test_a_group_writable_directory_is_accepted_and_narrowed(self) -> None:
        path = self._dir("group-writable", 0o770)

        record = self._add("GroupShared", path)

        self.assertEqual(record["status"], "available")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o750)
        self.assertEqual(len(record["warnings"]), 1)
        self.assertIn("had mode 0770 and has 0750 now", record["warnings"][0])

    def test_repo_add_narrows_a_directory_made_with_the_usual_umask(self) -> None:
        path = self._dir("usual", 0o755)

        record = self._add("Usual", path)

        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o750)
        self.assertEqual(record["storage"]["permissions"]["mode"], "0750")
        self.assertEqual(len(record["warnings"]), 1)
        self.assertIn("had mode 0755 and has 0750 now", record["warnings"][0])

    def test_narrowing_keeps_the_setgid_bit(self) -> None:
        path = self._dir("setgid", 0o2775)

        self._add("Setgid", path)

        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o2750)

    def test_a_directory_shared_by_hand_keeps_the_group_write_its_hosts_may_need(self) -> None:
        path = self._dir("by-hand", 0o775)

        engine_repository_checks.narrow_repository_folder({"type": "smb", "path": str(path), "metadata": {"share": "backups"}})

        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o770)

    def test_a_directory_this_server_shares_is_narrowed_like_a_local_one(self) -> None:
        path = self._dir("shared-here", 0o775)

        engine_repository_checks.narrow_repository_folder({"type": "smb", "path": str(path), "metadata": {repository_shares.SHARE_MARK: True}})

        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o750)

    def test_a_directory_the_server_may_not_change_is_kept_and_warned_of(self) -> None:
        path = self._dir("foreign", 0o755)

        with patch.object(repository_checks.os, "chmod", side_effect=PermissionError(1, "Operation not permitted")):
            record = self._add("Foreign", path)

        self.assertEqual(record["status"], "available")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o755)
        self.assertEqual(len(record["warnings"]), 1)
        self.assertIn("configuration backups, rescan and rebuild", record["warnings"][0])
        self.assertIn(f"chmod 750 {path}", record["warnings"][0])

    def test_repo_verify_narrows_a_directory_opened_since_it_was_added(self) -> None:
        path = self._dir("opened", 0o750)
        record = self._add("Opened", path)
        os.chmod(path, 0o755)

        result = repository_admin.verify_repository(record["id"])

        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o750)
        permissions_check = next(check for check in result["checks"] if check["name"] == "permissions")
        self.assertEqual(permissions_check["status"], "ok")
        self.assertIn("had mode 0755", result["warnings"][0])

    def test_repo_rescan_narrows_a_directory_opened_since_it_was_added(self) -> None:
        path = self._dir("rescanned", 0o750)
        record = self._add("Rescanned", path)
        os.chmod(path, 0o755)

        result = repository_admin.rescan_repository(record["id"])

        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o750)
        self.assertIn("had mode 0755", result["warnings"][0])

    def test_repo_edit_narrows_the_directory_the_repository_moves_to(self) -> None:
        record = self._add("Moving", self._dir("from", 0o750))
        destination = self._dir("to", 0o755)

        updated = repository_admin.edit_repository_record(record["id"], {"path": str(destination)})

        self.assertEqual(stat.S_IMODE(destination.stat().st_mode), 0o750)
        self.assertIn("had mode 0755", updated["warnings"][0])

    @unittest.skipIf(os.geteuid() == 0, "root bypasses directory permission checks")
    def test_a_directory_the_service_account_cannot_write_is_refused(self) -> None:
        path = self._dir("read-only", 0o555)

        with self.assertRaises(ApiError) as ctx:
            self._add("ReadOnly", path)

        self.assertEqual(ctx.exception.code, "repository_validation_failed")
        self.assertIn("not readable and writable", ctx.exception.message)
        self.assertEqual(list(REPOSITORIES), [])

    def test_a_world_writable_parent_is_warned_about_but_not_refused(self) -> None:
        parent = self._dir("open-parent", 0o777)
        path = parent / "repo"
        path.mkdir()
        os.chmod(path, 0o750)

        record = self._add("UnderOpenParent", path)

        self.assertEqual(record["status"], "available")
        self.assertEqual(len(record["warnings"]), 1)
        self.assertIn("world-writable parent", record["warnings"][0])
        self.assertIn(str(parent), record["warnings"][0])

    def test_repo_edit_refuses_to_repoint_a_repository_at_a_world_writable_directory(self) -> None:
        record = self._add("Movable", self._dir("start", 0o750))
        loose = self._dir("destination", 0o777)

        with self.assertRaises(ApiError) as ctx:
            repository_admin.edit_repository_record(record["id"], {"path": str(loose)})

        self.assertEqual(ctx.exception.code, "insecure_repository_path")

    def test_an_unrelated_edit_of_an_already_loose_repository_still_works(self) -> None:
        path = self._dir("drifts", 0o750)
        record = self._add("Drifted", path)
        os.chmod(path, 0o777)

        updated = repository_admin.edit_repository_record(record["id"], {"description": "still editable"})

        self.assertEqual(updated["description"], "still editable")
        self.assertTrue(any("world-writable" in warning for warning in updated["warnings"]))

    def test_re_supplying_the_unchanged_path_is_not_treated_as_a_repoint(self) -> None:
        path = self._dir("unchanged", 0o750)
        record = self._add("Unchanged", path)
        os.chmod(path, 0o777)

        updated = repository_admin.edit_repository_record(
            record["id"], {"path": str(path), "description": "same path"}
        )

        self.assertEqual(updated["path"], str(path))

    def test_repo_list_reports_the_mode_of_a_repository_that_drifted_open(self) -> None:
        path = self._dir("listed", 0o750)
        self._add("Listed", path)
        os.chmod(path, 0o777)

        listed = next(item for item in engine_repository_records.list_repository_records() if item["name"] == "Listed")

        self.assertEqual(listed["storage"]["permissions"]["mode"], "0777")
        self.assertTrue(listed["storage"]["permissions"]["world_writable"])
        self.assertTrue(any("world-writable" in warning for warning in listed["warnings"]))

    def test_repo_verify_reports_the_mode_without_failing_the_repository(self) -> None:
        path = self._dir("verified-loose", 0o750)
        record = self._add("VerifyLoose", path)
        os.chmod(path, 0o777)

        result = repository_admin.verify_repository(record["id"])

        self.assertEqual(result["status"], "success")
        permissions_check = next(check for check in result["checks"] if check["name"] == "permissions")
        self.assertEqual(permissions_check["status"], "warning")
        self.assertTrue(result["message"].startswith("Repository is available. Warning: "))
        self.assertIn("0777", result["message"])

    def test_repo_verify_of_a_healthy_repository_is_unchanged(self) -> None:
        record = self._add("VerifyHealthy", self._dir("verified-healthy", 0o750))

        result = repository_admin.verify_repository(record["id"])

        self.assertEqual(result["status"], "success")
        self.assertEqual(result["message"], "Repository is available")
        permissions_check = next(check for check in result["checks"] if check["name"] == "permissions")
        self.assertEqual(permissions_check["status"], "ok")
        self.assertIn("0750", permissions_check["message"])

    def _point_in(self, record: dict, folder: Path, point_id: str = "p1") -> None:
        BACKUPS[point_id] = {
            "id": point_id,
            "repository_id": record["id"],
            "status": "available",
            "artifact": {"disks": [{"abr_path": str(folder), "abr_backup_name": "disk.vmdk"}]},
        }

    @contextlib.contextmanager
    def _on_smb_mount(self, point: Path):
        mounts = [share_mount.Mount(point, "cifs", "//nas.example.test/backups")]
        with patch.object(repository_checks, "read_mounts", return_value=mounts), patch.object(repository_records, "read_mounts", return_value=mounts):
            yield

    def _permissions_check(self, record: dict) -> dict:
        result = repository_admin.verify_repository(record["id"])
        return next(check for check in result["checks"] if check["name"] == "permissions")

    def test_repo_verify_fails_the_permissions_check_for_a_backup_folder_the_reader_refuses(self) -> None:
        for mode in (0o770, 0o755):
            with self.subTest(mode=oct(mode)):
                record = self._add(f"Loose{mode:o}", self._dir(f"loose-{mode:o}", 0o750))
                folder = self._dir(f"loose-{mode:o}/job/vm/session", mode)
                self._point_in(record, folder, point_id=f"p{mode:o}")

                result = repository_admin.verify_repository(record["id"])

                permissions_check = next(check for check in result["checks"] if check["name"] == "permissions")
                self.assertEqual((result["status"], permissions_check["status"]), ("error", "failed"))
                self.assertIn(f"{folder} ({mode:04o})", result["message"])
                self.assertIn("0750 or stricter", result["message"])
                self.assertIn("-exec chmod 750", result["message"])

    def test_backup_folders_the_reader_takes_pass(self) -> None:
        for mode in (0o750, 0o700, 0o2750):
            with self.subTest(mode=oct(mode)):
                record = self._add(f"Tight{mode:o}", self._dir(f"tight-{mode:o}", 0o750))
                self._point_in(record, self._dir(f"tight-{mode:o}/job/vm/session", mode), point_id=f"t{mode:o}")

                self.assertEqual(self._permissions_check(record)["status"], "ok")

    def test_a_loose_root_of_a_local_repository_is_not_what_the_reader_checks(self) -> None:
        record = self._add("LooseRoot", self._dir("loose-root", 0o775))
        self._point_in(record, self._dir("loose-root/job/vm/session", 0o750))

        self.assertEqual(self._permissions_check(record)["status"], "ok")

    def test_backup_folders_of_other_repositories_are_not_counted(self) -> None:
        record = self._add("Mine", self._dir("mine", 0o750))
        other = self._add("Other", self._dir("other", 0o750))
        self._point_in(other, self._dir("other/job/vm/session", 0o770))

        self.assertEqual(repository_admin.verify_repository(record["id"])["status"], "success")

    def test_repo_add_refuses_an_smb_mount_whose_folders_the_reader_refuses(self) -> None:
        path = self._dir("cifs-0770", 0o2770)

        with self._on_smb_mount(path), self.assertRaises(ApiError) as ctx:
            self._add("Cifs", path)

        self.assertEqual((ctx.exception.status_code, ctx.exception.code), (422, "repository_folder_mode"))
        self.assertIn("mode 0770 from the mount (dir_mode)", ctx.exception.message)
        self.assertIn("dir_mode=0750", ctx.exception.message)
        self.assertEqual(REPOSITORIES, {})

    def test_an_smb_mount_with_dir_mode_0750_is_accepted(self) -> None:
        path = self._dir("cifs-0750", 0o750)

        with self._on_smb_mount(path):
            record = self._add("Cifs", path)

        self.assertEqual(record["status"], "available")

    def test_a_group_writable_folder_on_another_filesystem_is_still_accepted(self) -> None:
        path = self._dir("nfs-0770", 0o770)

        mounts = [share_mount.Mount(path, "nfs4", "nas:/backups")]
        with patch.object(repository_checks, "read_mounts", return_value=mounts), patch.object(repository_records, "read_mounts", return_value=mounts):
            record = self._add("Nfs", path)

        self.assertEqual(record["status"], "available")

    def test_a_share_the_server_mounts_itself_is_not_held_to_the_mount_mode_check(self) -> None:
        path = self._dir("managed", 0o755)

        with self._on_smb_mount(path):
            record = repository_admin.create_repository_record(
                {"name": "Managed", "type": "local", "path": str(path)}, metadata_flags={"managed_mount": True}
            )
            permissions = self._permissions_check(record)

        self.assertEqual((record["status"], permissions["status"]), ("available", "ok"))

    def test_repo_edit_refuses_to_repoint_at_such_an_smb_mount_and_repo_verify_names_it(self) -> None:
        record = self._add("Movable", self._dir("start", 0o750))
        loose = self._dir("cifs-dest", 0o770)

        with self._on_smb_mount(loose), self.assertRaises(ApiError) as ctx:
            repository_admin.edit_repository_record(record["id"], {"path": str(loose)})
        self.assertEqual(ctx.exception.code, "repository_folder_mode")

        start = Path(self._root) / "start"
        os.chmod(start, 0o770)
        with self._on_smb_mount(start):
            result = repository_admin.verify_repository(record["id"])
        self.assertEqual(result["status"], "error")
        self.assertIn("Mount the share with dir_mode=0750", result["message"])

    def test_a_path_that_disappears_after_registration_does_not_break_listing(self) -> None:
        path = self._dir("vanishes", 0o750)
        self._add("Vanishes", path)
        shutil.rmtree(path)

        listed = next(item for item in engine_repository_records.list_repository_records() if item["name"] == "Vanishes")

        self.assertIsNone(listed["storage"]["permissions"])
        self.assertEqual(listed["warnings"], [])
        self.assertEqual(listed["status"], "unavailable")

    def test_the_missing_and_not_a_directory_errors_still_come_first(self) -> None:
        missing = Path(self._root) / "never-created"
        with self.assertRaises(ApiError) as missing_ctx:
            self._add("Missing", missing)
        self.assertIn("does not exist", missing_ctx.exception.message)
        self.assertEqual(missing_ctx.exception.details["checks"], [{"name": "exists", "status": "failed"}])

        a_file = Path(self._root) / "a-file"
        a_file.write_text("not a directory")
        os.chmod(a_file, 0o666)
        with self.assertRaises(ApiError) as file_ctx:
            self._add("AFile", a_file)
        self.assertIn("not a directory", file_ctx.exception.message)

    def test_a_folder_that_cannot_be_reached_is_refused_with_the_check_that_failed(self) -> None:
        path = self._dir("host-down", 0o750)
        for name, stat_result, reason in (
            ("missing", (False, False, None), "Path does not exist"),
            ("unreachable", (False, False, "[Errno 112] Host is down"), "Host is down"),
        ):
            for repo_type, share in (
                ("local", {}),
                ("smb", {"server": "nas.example.test", "share": "Backups", "username": "LAB\\abr", "password": "secret"}),
            ):
                with (
                    self.subTest(name=name, repo_type=repo_type),
                    patch.object(repository_checks, "_stat_operator_path", return_value=stat_result),
                    self.assertRaises(ApiError) as ctx,
                ):
                    repository_admin.create_repository_record({"name": "NAS", "type": repo_type, "path": str(path), **share})
                self.assertEqual((ctx.exception.status_code, ctx.exception.code), (422, "invalid_repository"))
                self.assertIn(reason, ctx.exception.message)
                self.assertEqual(ctx.exception.details["path"], str(path))
                self.assertEqual(ctx.exception.details["checks"], [{"name": "exists", "status": "failed"}])
        self.assertEqual(REPOSITORIES, {})


if __name__ == "__main__":
    unittest.main()
