# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""S3 repositories sign in with their access key and secret key only.

Earlier versions also took an AWS profile, or no key at all, and then signed in with what the server's host had.
A repository they left without keys stays in the catalog, says what it needs, and is used by nothing until it has it."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from python.cli.commands import repository_commands
from python.cli.parsing.parser_builder import AltaStorParserBuilder
from python.srv.core.mongo_db_wrapper import BACKUPS, JOBS, REPOSITORIES
from python.srv.core.storage_tool import (
    StorageToolError,
    disk_tool_source_storage_args,
    disk_tool_storage_args,
    missing_s3_keys,
)
from python.srv.plugins.vcenter import vcenter_backup
from python.srv.services import notification_detectors
from python.srv.services.api_errors import ApiError
from python.srv.services.engine import (
    chain_retention,
    point_storage,
    repository_admin,
    repository_records,
    restore_start,
)
from python.srv.services.restore_chains import RestoreChainError, _s3_parameters
from python.srv.services.share_mount import ShareNotMountedError
from python.tests.srv.s3_keys import S3_KEYS

SETTINGS = {"bucket": "backups", "prefix": "lab", "region": "us-east-1"}
NEEDS_KEYS = "S3 repository Cloud has no access key and secret key"


def _repository(**s3: object) -> dict:
    return {
        "id": "repo-1",
        "name": "Cloud",
        "type": "s3",
        "path": "s3://backups/lab",
        "status": "available",
        "metadata": {"description": None, "s3": {**SETTINGS, "path_style": False, "verify_tls": True, **s3}},
    }


class _Catalog(unittest.TestCase):
    def setUp(self) -> None:
        for store in (BACKUPS, JOBS, REPOSITORIES):
            store.clear()
            self.addCleanup(store.clear)
        self.tool = self.enterContext(patch("python.srv.core.storage_tool.run_disk_tool"))
        self.enterContext(patch("python.srv.services.engine.s3_probes.s3_bucket_open_error", return_value=None))
        self.enterContext(patch("python.srv.services.repository_catalog.look_before_adding", return_value=(None, [])))
        self.enterContext(patch("python.srv.services.repository_catalog.mark_repository", return_value=[]))

    def refused(self, call, *args: object) -> ApiError:
        with self.assertRaises(ApiError) as caught:
            call(*args)
        return caught.exception


class ToolArgumentTests(unittest.TestCase):
    def test_the_disk_tools_and_the_restore_plugin_get_the_keys_and_never_a_profile(self) -> None:
        repository = _repository(**S3_KEYS, profile="backup")

        args = disk_tool_storage_args(repository)
        source = disk_tool_source_storage_args(repository)
        parameters, secrets = _s3_parameters(repository)

        self.assertEqual(args[args.index("--access-key") + 1], S3_KEYS["access_key"])
        self.assertEqual(args[args.index("--secret-key") + 1], S3_KEYS["secret_key"])
        self.assertEqual(source[source.index("--source-access-key") + 1], S3_KEYS["access_key"])
        self.assertIn(f"access-key={S3_KEYS['access_key']}", parameters)
        self.assertEqual(secrets, {"secret-key": S3_KEYS["secret_key"]})
        self.assertNotIn("profile", " ".join([*args, *source, *parameters]))

    def test_no_tool_is_started_without_both_keys(self) -> None:
        for keys in ({}, {"profile": "backup"}, {"access_key": "AKIAEXAMPLE"}, {"secret_key": "example-secret"}):
            with self.subTest(keys=keys):
                with self.assertRaisesRegex(StorageToolError, NEEDS_KEYS):
                    disk_tool_storage_args(_repository(**keys))
                with self.assertRaisesRegex(RestoreChainError, NEEDS_KEYS):
                    _s3_parameters(_repository(**keys))

    def test_the_reason_names_the_command_that_gives_the_keys(self) -> None:
        self.assertIn('abr repo edit --name "Cloud" --access-key <key> --secret-key', missing_s3_keys(_repository()))
        self.assertIsNone(missing_s3_keys(_repository(**S3_KEYS)))
        self.assertIsNone(missing_s3_keys({"id": "repo-2", "name": "Folder", "type": "local", "path": "/srv/backups"}))


class NewRepositoryTests(_Catalog):
    def add(self, **s3: object) -> dict:
        return repository_admin.create_repository_record({"name": "Cloud", "type": "s3", "s3": {**SETTINGS, **s3}})

    def test_both_keys_are_required(self) -> None:
        for keys in ({}, {"access_key": "AKIAEXAMPLE"}, {"secret_key": "example-secret"}):
            with self.subTest(keys=keys):
                refusal = self.refused(lambda keys=keys: self.add(**keys))
                self.assertEqual((refusal.status_code, refusal.code), (422, "invalid_repository"))
                self.assertEqual(refusal.message, "S3 repositories require access_key and secret_key")
        self.assertEqual(REPOSITORIES, {})

    def test_a_profile_is_refused_also_beside_the_keys(self) -> None:
        for keys in ({}, S3_KEYS):
            with self.subTest(keys=keys):
                refusal = self.refused(lambda keys=keys: self.add(profile="backup", **keys))
                self.assertEqual(refusal.status_code, 422)
                self.assertIn("in place of the AWS profile", refusal.message)

    def test_the_empty_profile_of_an_earlier_web_console_is_accepted(self) -> None:
        created = self.add(profile="", **S3_KEYS)

        self.assertTrue(created["storage"]["available"])
        self.assertNotIn("profile", created["s3"])
        self.assertNotIn("profile", REPOSITORIES[created["id"]]["metadata"]["s3"])


class RepositoryLeftWithoutKeysTests(_Catalog):
    def setUp(self) -> None:
        super().setUp()
        REPOSITORIES["repo-1"] = _repository(access_key=None, secret_key=None, profile="backup")

    def listed(self) -> dict:
        return repository_records.normalize_repository_record(REPOSITORIES["repo-1"])

    def test_it_is_listed_as_unavailable_with_the_reason(self) -> None:
        for last_verify in (None, {"status": "success"}, {"status": "error", "message": "profile backup not found"}):
            with self.subTest(last_verify=last_verify):
                REPOSITORIES["repo-1"]["last_verify"] = last_verify
                shown = self.listed()
                self.assertEqual((shown["status"], shown["health"]), ("unavailable", "unavailable"))
                self.assertIn(NEEDS_KEYS, shown["storage"]["error"])
                self.assertNotIn("profile", shown["s3"])

    def test_a_verify_reports_the_credentials_and_asks_no_storage(self) -> None:
        result = repository_admin.verify_repository("repo-1")

        self.assertEqual(result["status"], "error")
        self.assertEqual([(check["name"], check["status"]) for check in result["checks"]], [("credentials", "failed")])
        self.assertIn(NEEDS_KEYS, result["message"])
        self.tool.assert_not_called()

    def test_requests_are_refused_before_they_start(self) -> None:
        refusal = self.refused(point_storage._ensure_share_mounted, REPOSITORIES["repo-1"])
        self.assertEqual((refusal.status_code, refusal.code), (409, "repository_without_keys"))

        rescan = self.refused(repository_admin.rescan_repository, "repo-1")
        self.assertEqual(rescan.code, "repository_without_keys")

        point = {"id": "point-1", "repository_id": "repo-1", "status": "available"}
        with patch.object(
            restore_start.point_records, "_resolve_restore_source_point", return_value=point
        ), patch.object(restore_start, "ensure_restore_point_available"):
            restore = self.refused(restore_start.plan_restore_session, {"point_id": "point-1"})
        self.assertEqual(restore.code, "repository_without_keys")

    def test_a_backup_ends_before_its_vm_is_touched(self) -> None:
        with self.assertRaisesRegex(ShareNotMountedError, NEEDS_KEYS):
            vcenter_backup._resolve_backup_storage_layout(
                task={"id": "task-1"}, vm_name="web01", parameters={}, repository=REPOSITORIES["repo-1"]
            )

    def test_a_verify_of_its_backups_is_refused_and_marks_none_of_them(self) -> None:
        BACKUPS["point-1"] = {"id": "point-1", "repository_id": "repo-1", "status": "available"}

        with patch.object(notification_detectors, "notify") as notify:
            refusal = self.refused(chain_retention.ensure_points_mounted, [BACKUPS["point-1"]])
            notification_detectors.verify_refused({"id": "s"}, "chain-1", refusal.code, refusal.message)

        self.assertEqual(refusal.code, "repository_without_keys")
        self.assertEqual(notify.call_args.args[0], "backup.verify_failed")
        self.assertIn(NEEDS_KEYS, notify.call_args.args[2])
        self.assertEqual(BACKUPS["point-1"]["status"], "available")

    def test_it_can_still_be_renamed_and_described(self) -> None:
        renamed = repository_admin.edit_repository_record("repo-1", {"name": "Archive", "description": "Old bucket"})

        self.assertEqual((renamed["name"], renamed["description"]), ("Archive", "Old bucket"))
        self.assertEqual(renamed["status"], "unavailable")
        self.tool.assert_not_called()

    def test_every_other_edit_needs_the_keys(self) -> None:
        locked = {"mode": "governance", "retention_days": 7}
        for edit in ({"s3": {"prefix": "other"}}, {"s3": {"access_key": "AKIAEXAMPLE"}}, {"immutability": locked}):
            with self.subTest(edit=edit):
                refusal = self.refused(repository_admin.edit_repository_record, "repo-1", edit)
                self.assertEqual(refusal.message, "S3 repositories require access_key and secret_key")

    def test_the_keys_bring_it_back(self) -> None:
        BACKUPS["point-1"] = {"id": "point-1", "repository_id": "repo-1", "vm_id": "vm-1", "status": "available"}

        edited = repository_admin.edit_repository_record("repo-1", {"s3": dict(S3_KEYS)})

        self.assertEqual((edited["status"], edited["storage"]["error"]), ("available", None))
        self.assertEqual(edited["restore_point_count"], 1)
        self.assertNotIn("profile", REPOSITORIES["repo-1"]["metadata"]["s3"])
        point_storage._ensure_share_mounted(REPOSITORIES["repo-1"])

    def test_a_repository_with_keys_cannot_lose_them(self) -> None:
        REPOSITORIES["repo-1"] = _repository(**S3_KEYS)

        for edit in ({"access_key": "", "secret_key": ""}, {"secret_key": ""}):
            with self.subTest(edit=edit):
                refusal = self.refused(repository_admin.edit_repository_record, "repo-1", {"s3": edit})
                self.assertEqual(refusal.message, "S3 repositories require access_key and secret_key")


class CommandLineTests(unittest.TestCase):
    ADD = ["repo", "add", "--name", "Cloud", "--type", "s3", "--bucket", "backups", "--region", "us-east-1"]

    def test_adding_a_repository_takes_both_keys(self) -> None:
        parser = AltaStorParserBuilder().build()
        for given in ([], ["--access-key", "AKIAEXAMPLE"], ["--secret-key", "example-secret"]):
            with self.subTest(given=given), self.assertRaisesRegex(ValueError, "require --access-key and --secret-key"):
                repository_commands._validate_create_args(parser.parse_args([*self.ADD, *given]))

        both = parser.parse_args([*self.ADD, "--access-key", "AKIAEXAMPLE", "--secret-key", "example-secret"])
        repository_commands._validate_create_args(both)

    def test_there_is_no_profile_option(self) -> None:
        parser = AltaStorParserBuilder().build()
        for command in (self.ADD, ["repo", "edit", "--name", "Cloud"]):
            with self.subTest(command=command[1]), patch("sys.stderr"), self.assertRaises(SystemExit):
                parser.parse_args([*command, "--profile", "backup"])


if __name__ == "__main__":
    unittest.main()
