# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from python.srv.core.credential_encryption import decrypt_secret
from python.srv.core.mongo_db_wrapper import REPOSITORIES
from python.srv.core.s3_diagnosis import S3Reply
from python.srv.core.storage_tool import ProbeStepError, StorageToolError, with_smb_type
from python.srv.services import share_mount
from python.srv.services.api_errors import ApiError
from python.srv.services.engine import (
    common,
    object_lock,
    point_storage,
    repository_admin,
    repository_checks,
    repository_records,
    s3_probes,
)
from python.srv.services.engine import repository_checks as engine_repository_checks

S3_PAYLOAD = {
    "name": "ObjectRepo",
    "type": "s3",
    "s3": {
        "bucket": "altastor-backups",
        "prefix": "lab",
        "region": "us-east-1",
        "endpoint_url": "http://minio.local:9000",
        "access_key": "MINIOACCESS",
        "secret_key": "super-secret-key",
        "path_style": True,
        "verify_tls": False,
    },
}

NO_RESPONSE_BODY = (
    "S3 bucket 'altastor-backups' is not accessible at endpoint http://minio.local:9000: No response body.. Create the "
    "bucket or enable bucket auto-creation.\nFailed to initialize backup manager!"
)


def _reachable_endpoint():
    return patch.object(s3_probes, "s3_endpoint_connect_error", return_value=None)


class S3RegistrationValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        REPOSITORIES.clear()
        self._reachable = _reachable_endpoint()
        self._reachable.start()
        self.addCleanup(self._reachable.stop)
        self._bucket = patch.object(s3_probes, "s3_bucket_open_error", return_value=None)
        self._bucket.start()
        self.addCleanup(self._bucket.stop)
        self._ask = patch("python.srv.core.s3_diagnosis.ask_bucket", return_value=None)
        self._ask.start()
        self.addCleanup(self._ask.stop)
        self._lock = patch.object(object_lock, "_s3_immutability_checks", return_value=([], None))
        self._lock.start()
        self.addCleanup(self._lock.stop)

    def tearDown(self) -> None:
        REPOSITORIES.clear()

    def test_an_unreachable_endpoint_is_refused_before_anything_is_written(self) -> None:
        self._reachable.stop()
        self.addCleanup(self._reachable.start)
        with patch.object(
            s3_probes, "s3_endpoint_connect_error", return_value="connection refused"
        ), patch.object(s3_probes, "probe_repository_access") as probe:
            with self.assertRaises(ApiError) as caught:
                repository_admin.create_repository_record(dict(S3_PAYLOAD))

        self.assertEqual(caught.exception.code, "repository_validation_failed")
        self.assertIn("not reachable", caught.exception.message)
        probe.assert_not_called()
        self.assertEqual(list(REPOSITORIES), [])

    def test_an_unusable_target_is_refused_and_nothing_is_created(self) -> None:
        with patch.object(
            s3_probes, "probe_repository_access", side_effect=StorageToolError("InvalidAccessKeyId")
        ):
            with self.assertRaises(ApiError) as caught:
                repository_admin.create_repository_record(dict(S3_PAYLOAD))

        self.assertEqual(caught.exception.status_code, 422)
        self.assertEqual(caught.exception.code, "repository_validation_failed")
        self.assertEqual(list(REPOSITORIES), [])

    def test_the_refusal_names_the_check_that_failed(self) -> None:
        with patch.object(
            s3_probes, "probe_repository_access", side_effect=StorageToolError("InvalidAccessKeyId")
        ):
            with self.assertRaises(ApiError) as caught:
                repository_admin.create_repository_record(dict(S3_PAYLOAD))

        checks = caught.exception.details.get("checks") or []
        failed = [check for check in checks if check.get("status") == "failed"]
        self.assertTrue(failed)
        self.assertIn("does not know the access key 'MINIOACCESS'", str(failed[-1].get("message")))
        self.assertEqual(failed[-1].get("name"), "credentials")
        self.assertEqual(caught.exception.message, failed[-1].get("message"))

    def test_a_usable_target_is_created_and_records_the_check(self) -> None:
        with patch.object(s3_probes, "probe_repository_access"):
            repository = repository_admin.create_repository_record(dict(S3_PAYLOAD))

        self.assertEqual(repository["status"], "available")
        self.assertTrue(repository["storage"]["available"])
        self.assertIsNone(repository["storage"]["error"])
        stored = REPOSITORIES[repository["id"]]
        self.assertEqual(stored["last_verify"]["status"], "success")

    def test_a_failed_verify_is_remembered_on_the_record(self) -> None:
        with patch.object(s3_probes, "probe_repository_access"):
            repository = repository_admin.create_repository_record(dict(S3_PAYLOAD))

        with patch.object(
            s3_probes, "probe_repository_access", side_effect=StorageToolError("connection refused")
        ):
            verified = repository_admin.verify_repository(repository["id"])

        self.assertEqual(verified["status"], "error")
        again = repository_records.resolve_repository(record_id=repository["id"])
        self.assertEqual(again["status"], "unavailable")
        self.assertFalse(again["storage"]["available"])
        self.assertIn("connection refused", str(again["storage"]["error"]))

    def test_a_repository_that_recovers_goes_back_to_available(self) -> None:
        with patch.object(s3_probes, "probe_repository_access"):
            repository = repository_admin.create_repository_record(dict(S3_PAYLOAD))
        with patch.object(
            s3_probes, "probe_repository_access", side_effect=StorageToolError("connection refused")
        ):
            repository_admin.verify_repository(repository["id"])
        with patch.object(s3_probes, "probe_repository_access"):
            repository_admin.verify_repository(repository["id"])

        again = repository_records.resolve_repository(record_id=repository["id"])
        self.assertEqual(again["status"], "available")
        self.assertTrue(again["storage"]["available"])
        self.assertIsNone(again["storage"]["error"])

    def test_editing_onto_a_broken_target_is_refused(self) -> None:
        with patch.object(s3_probes, "probe_repository_access"):
            repository = repository_admin.create_repository_record(dict(S3_PAYLOAD))

        with patch.object(
            s3_probes, "probe_repository_access", side_effect=StorageToolError("NoSuchBucket")
        ):
            with self.assertRaises(ApiError) as caught:
                repository_admin.edit_repository_record(repository["id"], {"bucket": "gone"})

        self.assertEqual(caught.exception.code, "repository_validation_failed")
        self.assertEqual(REPOSITORIES[repository["id"]]["metadata"]["s3"]["bucket"], "altastor-backups")

    def test_editing_a_description_does_not_reprobe_the_storage(self) -> None:
        with patch.object(s3_probes, "probe_repository_access"):
            repository = repository_admin.create_repository_record(dict(S3_PAYLOAD))

        with patch.object(s3_probes, "probe_repository_access") as probe:
            repository_admin.edit_repository_record(repository["id"], {"description": "renamed"})

        probe.assert_not_called()


class S3IdempotentEditTests(unittest.TestCase):
    setUp = S3RegistrationValidationTests.setUp
    tearDown = S3RegistrationValidationTests.tearDown

    def _repository(self) -> dict:
        payload = {**S3_PAYLOAD, "s3": {**S3_PAYLOAD["s3"], "description": "kept"}}
        with patch.object(s3_probes, "probe_repository_access"):
            return repository_admin.create_repository_record(payload)

    def test_an_option_given_with_its_current_value_is_an_edit_that_changes_nothing(self) -> None:
        repository = self._repository()
        current = REPOSITORIES[repository["id"]]["metadata"]["s3"]
        for field in ("bucket", "prefix", "region", "endpoint_url", "access_key", "path_style", "description"):
            for payload in ({field: current[field]}, {"s3": {field: current[field]}}):
                with self.subTest(payload=payload), patch.object(s3_probes, "probe_repository_access") as probe:
                    before = common._json_clone(REPOSITORIES[repository["id"]])
                    repository_admin.edit_repository_record(repository["id"], payload)

                    probe.assert_not_called()
                    after = REPOSITORIES[repository["id"]]
                    self.assertEqual((after["path"], after["metadata"]), (before["path"], before["metadata"]))

    def test_the_whole_current_state_given_at_once_is_taken(self) -> None:
        repository = self._repository()
        current = REPOSITORIES[repository["id"]]["metadata"]["s3"]
        payload = {field: current[field] for field in ("bucket", "prefix", "region", "endpoint_url", "access_key", "path_style", "description")}
        with patch.object(s3_probes, "probe_repository_access"):
            self.assertEqual(repository_admin.edit_repository_record(repository["id"], payload)["name"], repository["name"])

    def test_no_option_at_all_is_still_refused(self) -> None:
        repository = self._repository()
        for payload in ({}, {"s3": {}}):
            with self.subTest(payload=payload), self.assertRaises(ApiError) as caught:
                repository_admin.edit_repository_record(repository["id"], payload)
            self.assertEqual(caught.exception.message, "repo edit requires at least one editable option")


class S3OverlapTests(unittest.TestCase):
    setUp = S3RegistrationValidationTests.setUp
    tearDown = S3RegistrationValidationTests.tearDown

    def _add(self, name: str, **s3) -> dict:
        payload = {**S3_PAYLOAD, "name": name, "s3": {**S3_PAYLOAD["s3"], **s3}}
        with patch.object(s3_probes, "probe_repository_access"):
            return repository_admin.create_repository_record(payload)

    def _refused(self, call) -> ApiError:
        with self.assertRaises(ApiError) as caught:
            call()
        return caught.exception

    def test_a_bucket_and_prefix_equal_inside_or_around_another_are_refused(self) -> None:
        self._add("A", prefix="x/a")
        for prefix in ("x/a", "x/a/", "/x/a", "x/a/b", "x", ""):
            with self.subTest(prefix=prefix):
                error = self._refused(lambda prefix=prefix: self._add("B", prefix=prefix))

                self.assertEqual((error.status_code, error.code), (409, "repository_path_overlaps"))
                self.assertIn("repository A", error.message)
        self.assertEqual(sorted(record["name"] for record in REPOSITORIES.values()), ["A"])

    def test_siblings_other_buckets_and_other_endpoints_are_taken(self) -> None:
        self._add("A", prefix="x/a")
        for name, s3 in (
            ("sibling", {"prefix": "x/c"}),
            ("not a path prefix", {"prefix": "x/ab"}),
            ("other bucket", {"bucket": "other-bucket", "prefix": "x/a"}),
            ("other endpoint", {"endpoint_url": "http://minio-2.local:9000", "prefix": "x/a"}),
        ):
            with self.subTest(name=name):
                self.assertEqual(self._add(name, **s3)["name"], name)

    def test_an_edit_onto_another_repository_is_refused_and_keeps_the_prefix(self) -> None:
        self._add("A", prefix="x/a")
        moved = self._add("B", prefix="y")

        with patch.object(s3_probes, "probe_repository_access"):
            error = self._refused(lambda: repository_admin.edit_repository_record(moved["id"], {"prefix": "x/a/inner"}))
            repository_admin.edit_repository_record(moved["id"], {"description": "kept"})

        self.assertEqual(error.code, "repository_path_overlaps")
        self.assertEqual(REPOSITORIES[moved["id"]]["metadata"]["s3"]["prefix"], "y")


class NetworkAddressOverlapTests(unittest.TestCase):
    def setUp(self) -> None:
        REPOSITORIES.clear()
        self.addCleanup(REPOSITORIES.clear)
        self.root = Path(tempfile.mkdtemp(prefix="abr-overlap."))
        self.addCleanup(shutil.rmtree, self.root, True)
        (self.root / "local" / "work").mkdir(parents=True)
        REPOSITORIES["local"] = {"id": "local", "name": "Local", "type": "local", "path": str(self.root / "local")}
        REPOSITORIES["nfs"] = {"id": "nfs", "name": "Nfs", "type": "nfs", "path": "nas:/exports/archive"}
        REPOSITORIES["s3"] = {"id": "s3", "name": "S3", "type": "s3", "path": "s3://bucket/prefix"}
        cwd = Path.cwd()
        self.addCleanup(os.chdir, cwd)
        os.chdir(self.root / "local" / "work")

    def _overlap(self, path: str, repository_type: str = "nfs") -> str | None:
        return (point_storage._find_overlapping_repository(path, repository_type=repository_type) or {}).get("name")

    def test_an_nfs_repository_is_refused_with_what_to_do_instead(self) -> None:
        with self.assertRaises(ApiError) as refused:
            repository_admin.create_repository_record({"name": "Archive", "type": "nfs", "address": "nas3:/exports/a"})

        self.assertEqual((refused.exception.status_code, refused.exception.code), (422, "invalid_repository"))
        self.assertIn("mount the export on this server and add its folder as a local repository", refused.exception.message)
        self.assertNotIn("Archive", [record["name"] for record in REPOSITORIES.values()])

    def test_an_nfs_repository_added_before_verifies_as_unsupported(self) -> None:
        result = engine_repository_checks._repository_verification_result(REPOSITORIES["nfs"])

        self.assertEqual(result["status"], "error")
        self.assertIn("NFS repositories are not supported", result["message"])

    def test_an_nfs_export_meets_the_same_or_a_nested_export_of_its_server(self) -> None:
        for path in ("nas:/exports/archive", "NAS:/exports/archive/", "nas:/exports/archive/sub", "nas:/exports"):
            with self.subTest(path=path):
                self.assertEqual(self._overlap(path), "Nfs")
        for path in ("nas:/exports/archive-2", "nas2:/exports/archive"):
            with self.subTest(path=path):
                self.assertIsNone(self._overlap(path))

    def test_an_nfs_server_named_s3_does_not_meet_an_s3_repository(self) -> None:
        self.assertIsNone(self._overlap("s3://bucket/prefix"))

    def test_a_local_folder_meets_local_folders_only(self) -> None:
        (self.root / "other" / "work").mkdir(parents=True)
        os.chdir(self.root / "other" / "work")

        self.assertEqual(self._overlap(str(self.root), "local"), "Local")
        self.assertIsNone(self._overlap(str(self.root / "other"), "local"))
        self.assertIsNone(self._overlap(str(self.root / "elsewhere"), "local"))

    def test_a_local_path_with_a_colon_stays_a_local_path(self) -> None:
        os.chdir(self.root / "local")

        self.assertEqual(self._overlap("nas:/exports/archive", "local"), "Local")


class BucketProvisioningTests(unittest.TestCase):
    def setUp(self) -> None:
        REPOSITORIES.clear()
        self._reachable = _reachable_endpoint()
        self._reachable.start()
        self.addCleanup(self._reachable.stop)

    def tearDown(self) -> None:
        REPOSITORIES.clear()

    def test_a_missing_bucket_is_refused_without_the_flag(self) -> None:
        with patch.object(s3_probes, "s3_bucket_open_error", return_value=NO_RESPONSE_BODY), patch(
            "python.srv.core.s3_diagnosis.ask_bucket", return_value=S3Reply(404, "NoSuchBucket", "", "")
        ), patch.object(s3_probes, "probe_repository_access") as probe:
            with self.assertRaises(ApiError) as caught:
                repository_admin.create_repository_record(dict(S3_PAYLOAD))

        self.assertEqual(caught.exception.code, "repository_validation_failed")
        self.assertIn("S3 bucket 'altastor-backups' does not exist", caught.exception.message)
        failed = [check["name"] for check in caught.exception.details["checks"] if check["status"] == "failed"]
        self.assertEqual(failed, ["bucket_exists"])
        self.assertIn("--create-bucket", caught.exception.message)
        self.assertNotIn("AltaStor", caught.exception.message)
        probe.assert_not_called()
        self.assertEqual(list(REPOSITORIES), [])

    def test_a_storage_that_refuses_to_create_the_bucket_is_quoted(self) -> None:
        refused = ProbeStepError(
            "write",
            "repo-probe-0123",
            StorageToolError(
                "Failed to create S3 bucket 'altastor-backups' at endpoint http://minio.local:9000: not entitled\n"
                "Failed to initialize backup manager!"
            ),
        )
        with patch.object(s3_probes, "s3_bucket_is_reachable", return_value=False), patch.object(
            s3_probes, "probe_repository_access", side_effect=refused
        ), patch("python.srv.core.s3_diagnosis.ask_bucket", return_value=S3Reply(404, "NoSuchBucket", "", "")):
            with self.assertRaises(ApiError) as caught:
                repository_admin.create_repository_record(dict(S3_PAYLOAD, create_bucket=True))

        self.assertEqual(caught.exception.code, "repository_validation_failed")
        self.assertIn("the access key 'MINIOACCESS' may not create it: not entitled", caught.exception.message)
        self.assertNotIn("pass --create-bucket", caught.exception.message)
        self.assertEqual(list(REPOSITORIES), [])

    def test_the_flag_provisions_the_bucket_and_says_so(self) -> None:
        with patch.object(s3_probes, "s3_bucket_is_reachable", return_value=False), patch.object(
            s3_probes, "probe_repository_access"
        ) as probe, patch.object(object_lock, "_s3_immutability_checks", return_value=([], None)):
            repository = repository_admin.create_repository_record(dict(S3_PAYLOAD, create_bucket=True))

        self.assertEqual(probe.call_args.kwargs["create_folder"], True)
        self.assertEqual(repository["status"], "available")
        self.assertTrue(any("did not exist and was created" in w for w in repository["warnings"]))
        self.assertTrue(any("immutable backups" in w for w in repository["warnings"]))

    def test_an_existing_bucket_is_not_announced_as_created(self) -> None:
        with patch.object(s3_probes, "s3_bucket_is_reachable", return_value=True), patch.object(
            s3_probes, "probe_repository_access"
        ), patch.object(object_lock, "_s3_immutability_checks", return_value=([], None)):
            repository = repository_admin.create_repository_record(dict(S3_PAYLOAD, create_bucket=True))

        self.assertEqual(repository["warnings"], [])

    def test_the_flag_is_refused_together_with_immutability(self) -> None:
        payload = dict(S3_PAYLOAD, create_bucket=True)
        payload["s3"] = dict(payload["s3"], immutability={"mode": "governance", "retention_days": 30})

        with patch.object(s3_probes, "probe_repository_access") as probe:
            with self.assertRaises(ApiError) as caught:
                repository_admin.create_repository_record(payload)

        self.assertEqual(caught.exception.code, "repository_bucket_cannot_be_created")
        self.assertIn("Object Lock can only be turned on", caught.exception.message)
        self.assertNotIn("AltaStor", caught.exception.message)
        probe.assert_not_called()
        self.assertEqual(list(REPOSITORIES), [])

    def test_a_backup_never_provisions_the_bucket_behind_the_check(self) -> None:
        from python.srv.core.storage_tool import disk_tool_storage_args

        repository = {"type": "s3", "s3": dict(S3_PAYLOAD["s3"])}
        args = disk_tool_storage_args(repository, abr_path="vm-1/task-1", create_folder=False)

        self.assertNotIn("--create-folder", args)

    def test_a_local_backup_still_creates_its_task_folder(self) -> None:
        from python.srv.core.storage_tool import disk_tool_storage_args

        args = disk_tool_storage_args(
            {"type": "local", "path": "/srv/backups"}, abr_path="/srv/backups/vm-1/task-1", create_folder=True
        )

        self.assertIn("--create-folder", args)


class _FolderCase(unittest.TestCase):
    def setUp(self) -> None:
        REPOSITORIES.clear()
        self._root = tempfile.mkdtemp(prefix="abr-repo-validation-")

    def tearDown(self) -> None:
        REPOSITORIES.clear()
        shutil.rmtree(self._root, ignore_errors=True)

    def _path(self, name: str) -> str:
        path = Path(self._root) / name
        path.mkdir(parents=True, exist_ok=True)
        path.chmod(0o750)
        return str(path)


class LocalRegistrationValidationTests(_FolderCase):
    def test_a_usable_path_is_created(self) -> None:
        repository = repository_admin.create_repository_record(
            {"name": "LocalRepo", "type": "local", "path": self._path("good")}
        )

        self.assertEqual(repository["status"], "available")
        self.assertEqual(REPOSITORIES[repository["id"]]["last_verify"]["status"], "success")

    def test_a_path_that_does_not_exist_is_refused(self) -> None:
        missing = str(Path(self._root) / "missing")

        with self.assertRaises(ApiError) as caught:
            repository_admin.create_repository_record({"name": "LocalRepo", "type": "local", "path": missing})

        self.assertEqual(caught.exception.status_code, 422)
        self.assertEqual(list(REPOSITORIES), [])

    def test_a_path_that_cannot_be_written_is_refused(self) -> None:
        path = Path(self._path("readonly"))
        path.chmod(0o550)
        try:
            with self.assertRaises(ApiError) as caught:
                repository_admin.create_repository_record(
                    {"name": "LocalRepo", "type": "local", "path": str(path)}
                )
        finally:
            path.chmod(0o750)

        self.assertEqual(caught.exception.code, "repository_validation_failed")
        self.assertEqual(list(REPOSITORIES), [])

    def test_a_local_repository_takes_no_share(self) -> None:
        with self.assertRaises(ApiError) as caught:
            repository_admin.create_repository_record(
                {"name": "LocalRepo", "type": "local", "path": self._path("hv"), "server": "backup01", "share": "hv"}
            )

        self.assertIn("SMB repository", caught.exception.message)
        self.assertEqual(list(REPOSITORIES), [])


class SmbRegistrationValidationTests(_FolderCase):
    def setUp(self) -> None:
        super().setUp()
        mounted = patch.object(
            repository_checks, "share_mount_check", return_value={"name": "share_mount", "status": "ok", "message": "mounted"}
        )
        self.share_check = mounted.start()
        self.addCleanup(mounted.stop)
        account = patch(
            "python.srv.plugins.hyperv.hyperv.check_share_account",
            return_value={"name": "share_account", "status": "ok", "message": "opened"},
        )
        account.start()
        self.addCleanup(account.stop)

    def test_a_folder_on_the_local_disk_with_a_made_up_share_is_refused(self) -> None:
        with patch.object(repository_checks, "share_mount_check", wraps=share_mount.share_mount_check), patch.object(
            share_mount, "is_this_appliance", return_value=False
        ), self.assertRaises(ApiError) as caught:
            repository_admin.create_repository_record(
                {"name": "SmbFake", "type": "smb", "path": self._path("fake"), "address": r"\\192.0.2.99\nosuchshare"}
            )

        self.assertEqual(caught.exception.status_code, 422)
        self.assertIn("is not the share \\\\192.0.2.99\\nosuchshare", caught.exception.message)
        self.assertEqual(list(REPOSITORIES), [])

    def test_the_test_connection_runs_the_same_check_and_saves_nothing(self) -> None:
        with patch.object(repository_checks, "share_mount_check", wraps=share_mount.share_mount_check), patch.object(
            share_mount, "is_this_appliance", return_value=False
        ):
            result = engine_repository_checks.test_smb_connection(
                {"type": "smb", "path": self._path("fake"), "address": r"\\192.0.2.99\nosuchshare"}
            )

        self.assertEqual(result["status"], "error")
        self.assertIn("is not the share", result["message"])
        self.assertIn("share_mount", [check["name"] for check in result["checks"]])
        self.assertEqual(list(REPOSITORIES), [])

    def test_the_test_connection_passes_a_mounted_share(self) -> None:
        result = engine_repository_checks.test_smb_connection({"type": "smb", "path": self._path("hv"), "server": "backup01", "share": "hv"})

        self.assertEqual(result["status"], "success")
        self.assertEqual(result["message"], "SMB folder and share match")
        self.assertEqual(list(REPOSITORIES), [])

    def test_the_share_and_the_folder_it_is_mounted_at_are_kept(self) -> None:
        mount = self._path("hv")
        repository = repository_admin.create_repository_record(
            {"name": "SmbRepo", "type": "smb", "path": mount, "address": r"\\backup01\hv\altastor"}
        )

        self.assertEqual((repository["type"], repository["path"]), ("smb", mount))
        self.assertEqual((repository["server"], repository["share"]), ("backup01", "hv/altastor"))
        self.assertEqual(REPOSITORIES[repository["id"]]["last_verify"]["status"], "success")

    def test_a_share_without_the_folder_it_is_mounted_at_is_refused(self) -> None:
        for path in (None, r"\\backup01\hv"):
            with self.subTest(path=path), self.assertRaises(ApiError) as caught:
                repository_admin.create_repository_record(
                    {"name": "SmbRepo", "type": "smb", "path": path, "server": "backup01", "share": "hv"}
                )
            self.assertEqual(caught.exception.status_code, 422)
        self.assertEqual(list(REPOSITORIES), [])

    def test_an_smb_repository_cannot_lose_its_share(self) -> None:
        repository = repository_admin.create_repository_record(
            {"name": "SmbRepo", "type": "smb", "path": self._path("hv"), "server": "backup01", "share": "hv"}
        )

        with self.assertRaises(ApiError):
            repository_admin.edit_repository_record(repository["id"], {"server": "", "share": ""})

    def test_removing_the_account_drops_its_password(self) -> None:
        repository = repository_admin.create_repository_record(
            {
                "name": "SmbRepo",
                "type": "smb",
                "path": self._path("hv"),
                "server": "backup01",
                "share": "hv",
                "username": "CORP\\backupsvc",
                "password": "s3cret",
            }
        )

        repository_admin.edit_repository_record(repository["id"], {"username": ""})

        metadata = REPOSITORIES[repository["id"]]["metadata"]
        self.assertEqual((metadata["username"], metadata["password"]), (None, None))

    def _with_account(self) -> dict:
        return repository_admin.create_repository_record(
            {
                "name": "SmbRepo",
                "type": "smb",
                "path": self._path("hv"),
                "server": "backup01",
                "share": "hv",
                "username": "CORP\\backupsvc",
                "password": "s3cret",
            }
        )

    def test_a_new_account_without_its_password_is_refused_and_the_old_one_kept(self) -> None:
        repository = self._with_account()
        before = dict(REPOSITORIES[repository["id"]]["metadata"])

        with self.assertRaises(ApiError) as caught:
            repository_admin.edit_repository_record(repository["id"], {"username": "CORP\\other"})

        self.assertEqual(caught.exception.status_code, 422)
        self.assertIn("The account CORP\\other needs its own password", caught.exception.message)
        metadata = REPOSITORIES[repository["id"]]["metadata"]
        self.assertEqual((metadata["username"], metadata["password"]), (before["username"], before["password"]))

    def test_a_new_account_with_its_password_and_a_new_password_alone_are_taken(self) -> None:
        repository = self._with_account()

        repository_admin.edit_repository_record(repository["id"], {"username": "CORP\\other", "password": "n3w"})
        after_account = REPOSITORIES[repository["id"]]["metadata"]["password"]
        repository_admin.edit_repository_record(repository["id"], {"password": "n3wer"})

        metadata = REPOSITORIES[repository["id"]]["metadata"]
        self.assertEqual(metadata["username"], "CORP\\other")
        self.assertNotEqual(metadata["password"], after_account)
        self.assertEqual(decrypt_secret(metadata["password"]), "n3wer")

    def test_the_same_account_sent_again_keeps_its_password(self) -> None:
        repository = self._with_account()
        stored = REPOSITORIES[repository["id"]]["metadata"]["password"]

        repository_admin.edit_repository_record(repository["id"], {"username": "CORP\\backupsvc", "description": "edited"})

        self.assertEqual(REPOSITORIES[repository["id"]]["metadata"]["password"], stored)

    def test_an_empty_password_for_the_account_is_still_refused(self) -> None:
        repository = self._with_account()

        with self.assertRaises(ApiError) as caught:
            repository_admin.edit_repository_record(repository["id"], {"password": ""})

        self.assertIn("needs password with username", caught.exception.message)

    def test_a_password_without_an_account_is_refused_on_create_and_on_edit(self) -> None:
        with self.assertRaises(ApiError) as created:
            repository_admin.create_repository_record(
                {"name": "SmbRepo", "type": "smb", "path": self._path("hv"), "server": "backup01", "share": "hv", "password": "s3cret"}
            )
        self.assertEqual(created.exception.status_code, 422)
        self.assertIn("password needs the account it belongs to", created.exception.message)
        self.assertEqual(list(REPOSITORIES), [])

        repository = self._with_account()
        with self.assertRaises(ApiError) as edited:
            repository_admin.edit_repository_record(repository["id"], {"username": "", "password": "n3w"})
        self.assertIn("password needs the account it belongs to", edited.exception.message)
        self.assertEqual(REPOSITORIES[repository["id"]]["metadata"]["username"], "CORP\\backupsvc")

    def test_the_path_may_change_while_empty_but_never_onto_another_repository_or_under_backups(self) -> None:
        repository = self._with_account()
        other = repository_admin.create_repository_record(
            {"name": "SmbOther", "type": "smb", "path": self._path("parent/other"), "server": "backup01", "share": "hv2"}
        )

        moved = repository_admin.edit_repository_record(repository["id"], {"path": self._path("moved")})
        self.assertEqual(moved["path"], self._path("moved"))

        with self.assertRaises(ApiError) as overlap:
            repository_admin.edit_repository_record(repository["id"], {"path": self._path("parent")})
        self.assertEqual((overlap.exception.status_code, overlap.exception.code), (409, "repository_path_overlaps"))

        from python.srv.core.mongo_db_wrapper import BACKUPS

        BACKUPS["point-1"] = {"id": "point-1", "repository_id": repository["id"], "job_id": "job-1", "vm_id": "vm-1", "created_at": "2026-01-01T00:00:00Z"}
        self.addCleanup(BACKUPS.pop, "point-1", None)
        with self.assertRaises(ApiError) as held:
            repository_admin.edit_repository_record(repository["id"], {"path": self._path("again")})
        self.assertEqual((held.exception.status_code, held.exception.code), (409, "repository_has_backups"))
        self.assertIn(other["id"], REPOSITORIES)

    def test_a_local_repository_with_a_share_from_before_becomes_an_smb_repository(self) -> None:
        local = {"id": "r1", "type": "local", "path": "/srv/hv", "metadata": {"server": "backup01", "share": "hv"}}
        plain = {"id": "r2", "type": "local", "path": "/srv/x", "metadata": {"server": None, "share": None}}

        self.assertTrue(with_smb_type(local))
        self.assertFalse(with_smb_type(plain))
        self.assertEqual((local["type"], plain["type"]), ("smb", "local"))


class S3FailureNamingTests(unittest.TestCase):
    def setUp(self) -> None:
        REPOSITORIES.clear()
        for patcher in (
            _reachable_endpoint(),
            patch("python.srv.core.s3_diagnosis.ask_bucket", return_value=None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self) -> None:
        REPOSITORIES.clear()

    def _test(self, **s3) -> dict:
        return engine_repository_checks.test_s3_connection({"type": "s3", "s3": dict(S3_PAYLOAD["s3"], **s3)})

    def _add_refusal(self, payload: dict) -> ApiError:
        with self.assertRaises(ApiError) as caught:
            repository_admin.create_repository_record(payload)
        return caught.exception

    def test_test_and_add_name_the_same_check_for_the_same_cause(self) -> None:
        refusal = "Failed to create S3 bucket 'altastor-backups': The request signature we calculated does not match"
        with patch.object(s3_probes, "s3_bucket_open_error", return_value=refusal):
            tested = self._test()
            refused = self._add_refusal(dict(S3_PAYLOAD))

        tested_failed = [c["name"] for c in tested["checks"] if c["status"] == "failed"]
        added_failed = [c["name"] for c in refused.details["checks"] if c["status"] == "failed"]
        self.assertEqual(tested_failed, ["credentials"])
        self.assertEqual(added_failed, ["credentials"])
        self.assertEqual(tested["message"], refused.message)
        self.assertNotIn("create", tested["message"].lower())

    def test_test_connection_never_creates_the_bucket(self) -> None:
        with patch.object(s3_probes, "s3_bucket_open_error", return_value=None) as opened, patch.object(
            s3_probes, "probe_repository_access"
        ) as probe:
            result = self._test()

        opened.assert_called_once()
        self.assertEqual(probe.call_args.kwargs["create_folder"], False)
        self.assertEqual(result["status"], "success")

    def test_a_verify_never_creates_a_bucket_that_disappeared(self) -> None:
        with patch.object(s3_probes, "s3_bucket_open_error", return_value=None), patch.object(
            s3_probes, "probe_repository_access"
        ):
            repository = repository_admin.create_repository_record(dict(S3_PAYLOAD))
        with patch.object(s3_probes, "s3_bucket_open_error", return_value="NoSuchBucket"), patch.object(
            s3_probes, "probe_repository_access"
        ) as probe:
            verified = repository_admin.verify_repository(repository["id"])

        probe.assert_not_called()
        self.assertEqual(verified["status"], "error")
        self.assertEqual([c["name"] for c in verified["checks"] if c["status"] == "failed"], ["bucket_exists"])
        self.assertIn("is not on http://minio.local:9000 any more", verified["message"])
        self.assertIn("Nothing was created", verified["message"])
        self.assertNotIn("--create-bucket", verified["message"])
        self.assertEqual(repository_records.resolve_repository(record_id=repository["id"])["status"], "unavailable")

    def test_a_verify_of_a_present_bucket_writes_without_bucket_creation(self) -> None:
        with patch.object(s3_probes, "s3_bucket_open_error", return_value=None), patch.object(
            s3_probes, "probe_repository_access"
        ):
            repository = repository_admin.create_repository_record(dict(S3_PAYLOAD))
        with patch.object(s3_probes, "s3_bucket_open_error", return_value=None), patch.object(
            s3_probes, "probe_repository_access"
        ) as probe:
            verified = repository_admin.verify_repository(repository["id"])

        self.assertEqual(verified["status"], "success")
        self.assertEqual(probe.call_args.kwargs["create_folder"], False)

    def test_region_and_bucket_say_ok_only_once_the_server_took_them(self) -> None:
        with patch.object(s3_probes, "s3_bucket_open_error", return_value=None), patch.object(
            s3_probes, "probe_repository_access"
        ):
            passed = self._test()
        with patch.object(s3_probes, "s3_bucket_open_error", return_value="AuthorizationHeaderMalformed expecting 'garage'"):
            refused = self._test()

        statuses = {c["name"]: c["status"] for c in passed["checks"]}
        self.assertEqual((statuses["region"], statuses["bucket"]), ("ok", "ok"))
        self.assertIn("accepted by the S3 server", next(c["message"] for c in passed["checks"] if c["name"] == "region"))
        self.assertEqual([(c["name"], c["status"]) for c in refused["checks"] if c["name"] in ("region", "bucket")], [("region", "failed")])
        self.assertIn("it expects 'garage'", refused["message"])

    def test_a_refused_delete_of_the_probe_is_named(self) -> None:
        from python.srv.core.storage_tool import ProbeStepError

        error = ProbeStepError("delete", "repo-probe-1", StorageToolError("Error: deleteObject: AccessDenied: Access Denied"))
        with patch.object(s3_probes, "s3_bucket_open_error", return_value=None), patch.object(
            s3_probes, "probe_repository_access", side_effect=error
        ):
            refused = self._add_refusal(dict(S3_PAYLOAD))

        self.assertEqual([c["name"] for c in refused.details["checks"] if c["status"] == "failed"], ["delete_permission"])
        self.assertEqual(list(REPOSITORIES), [])

    def test_an_immutable_add_with_wrong_credentials_names_them(self) -> None:
        payload = dict(S3_PAYLOAD)
        payload["s3"] = dict(payload["s3"], immutability={"mode": "governance", "retention_days": 1})
        with patch.object(
            object_lock, "_s3_object_lock_snapshot", side_effect=StorageToolError("InvalidAccessKeyId: no such key")
        ):
            refused = self._add_refusal(payload)

        self.assertEqual(refused.code, "repository_validation_failed")
        self.assertEqual([c["name"] for c in refused.details["checks"] if c["status"] == "failed"], ["credentials"])

    def test_an_immutable_add_on_a_bucket_without_object_lock_keeps_its_code(self) -> None:
        payload = dict(S3_PAYLOAD)
        payload["s3"] = dict(payload["s3"], immutability={"mode": "governance", "retention_days": 1})
        with patch.object(object_lock, "_s3_object_lock_snapshot", side_effect=StorageToolError("curlCode: 28, Timeout was reached")):
            refused = self._add_refusal(payload)

        self.assertEqual(refused.code, "repository_immutability_unsupported")
        self.assertEqual([c["name"] for c in refused.details["checks"] if c["status"] == "failed"], ["object_lock"])


class S3NameRuleTests(unittest.TestCase):
    def setUp(self) -> None:
        REPOSITORIES.clear()
        for patcher in (
            _reachable_endpoint(),
            patch.object(s3_probes, "s3_bucket_open_error", return_value=None),
            patch.object(s3_probes, "probe_repository_access"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self) -> None:
        REPOSITORIES.clear()

    def test_bucket_names_outside_the_s3_rules_are_refused_before_any_call(self) -> None:
        for name in ("UPPER_case!", "ab", "-start", "end-", "two..dots", "192.168.13.132", "a" * 64):
            with self.subTest(name=name), patch.object(s3_probes, "s3_bucket_open_error") as opened:
                with self.assertRaises(ApiError) as caught:
                    engine_repository_checks.test_s3_connection({"type": "s3", "s3": dict(S3_PAYLOAD["s3"], bucket=name)})
                self.assertEqual(caught.exception.status_code, 422)
                self.assertIn("does not follow the S3 naming rules", caught.exception.message)
                opened.assert_not_called()

    def test_valid_bucket_names_pass(self) -> None:
        for name in ("abc", "my.bucket-01", "a" * 63, "manual-s3-test"):
            with self.subTest(name=name):
                self.assertIsNone(repository_records.s3_bucket_name_problem(name))

    def test_prefixes_with_empty_or_dot_parts_are_refused(self) -> None:
        for prefix in ("a//b", "a/./b", "../b"):
            with self.subTest(prefix=prefix):
                with self.assertRaises(ApiError) as caught:
                    repository_admin.create_repository_record(dict(S3_PAYLOAD, s3=dict(S3_PAYLOAD["s3"], prefix=prefix)))
                self.assertIn("has an empty, '.' or '..' part", caught.exception.message)

    def test_outer_slashes_of_a_prefix_are_still_dropped(self) -> None:
        repository = repository_admin.create_repository_record(dict(S3_PAYLOAD, s3=dict(S3_PAYLOAD["s3"], prefix="/lead/")))

        self.assertEqual(repository_records.resolve_repository(record_id=repository["id"])["s3"]["prefix"], "lead")

    def test_an_existing_repository_with_an_old_name_can_still_be_edited(self) -> None:
        repository = repository_admin.create_repository_record(dict(S3_PAYLOAD))
        REPOSITORIES[repository["id"]]["metadata"]["s3"]["bucket"] = "Legacy_Bucket"

        edited = repository_admin.edit_repository_record(repository["id"], {"description": "kept"})

        self.assertEqual(edited["s3"]["bucket"], "Legacy_Bucket")

    def test_an_edit_to_a_bad_name_is_refused(self) -> None:
        repository = repository_admin.create_repository_record(dict(S3_PAYLOAD))

        with self.assertRaises(ApiError) as caught:
            repository_admin.edit_repository_record(repository["id"], {"s3": {"bucket": "Bad_Name"}})

        self.assertIn("does not follow the S3 naming rules", caught.exception.message)


if __name__ == "__main__":
    unittest.main()
