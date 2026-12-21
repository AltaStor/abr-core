# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The CLI's config-backup jobs against the real API (in memory)."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from python.cli.parsing.parser_builder import AltaStorParserBuilder
from python.cli.services.job_service import JobService
from python.srv.core.mongo_db_wrapper import BACKUPS, JOBS, REPOSITORIES
from python.srv.services import config_backup_copies, rbac, server_identity
from python.tests.cli import test_rbac_cli
from python.tests.srv.backup.disk_tool_fake import FakeDiskTool

FIRST_PASSWORD = "the first password"
NEW_PASSWORD = "the second password"


class ConfigBackupJobCliTests(test_rbac_cli.CliApiCase):
    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(REPOSITORIES.clear)
        for repository_id, name in (("r1", "Main"), ("r2", "Offsite")):
            REPOSITORIES[repository_id] = {"id": repository_id, "name": name, "type": "local", "path": f"/nowhere/{name}"}
        self.cli(FIRST_PASSWORD, "job", "create-config-backup", "--name", "Catalog", "--repo", "Main")

    def cli(self, password: str, *argv: str) -> tuple[int, str]:
        with patch.dict(os.environ, {"ABR_EXPORT_PASSWORD": password}):
            code, _out, err = self.run_cli(rbac.ADMINISTRATOR, *argv)
        return code, err

    def job(self, name: str) -> dict:
        return next(job for job in JOBS.values() if job["name"] == name)

    def repositories(self) -> list[str]:
        return self.job("Catalog")["config_backup"]["repository_ids"]

    def test_an_edit_replaces_the_list_with_every_repository_given(self) -> None:
        for options, expected in (
            (("--repo", "Main", "--repo", "Offsite"), ["r1", "r2"]),
            (("--repo", "Offsite"), ["r2"]),
            (("--repo-id", "r2", "--repository-id", "r1"), ["r2", "r1"]),
            (("--repository", "Offsite", "--repo-id", "r1"), ["r2", "r1"]),
        ):
            with self.subTest(options=options):
                code, err = self.cli(FIRST_PASSWORD, "job", "edit", "--name", "Catalog", *options)

                self.assertEqual(code, 0, err)
                self.assertEqual(self.repositories(), expected)

    def test_a_job_with_one_repository_takes_the_last_one_given(self) -> None:
        args = AltaStorParserBuilder().build().parse_args(["job", "edit", "--id", "j", "--repo", "Main", "--repo", "Offsite"])

        payload = JobService(None).build_edit_payload({"id": "j", "job_type": "backup"}, args)

        self.assertEqual((payload["repo"], payload["repo_id"]), ("Offsite", None))
        self.assertNotIn("repos", payload)

    def test_the_password_is_changed_without_any_other_option(self) -> None:
        code, err = self.cli(NEW_PASSWORD, "job", "edit", "--name", "Catalog", "--set-password")

        self.assertEqual(code, 0, err)
        self.assertEqual(self.job("Catalog")["config_backup"]["encryption_key"], NEW_PASSWORD)

    def test_the_number_kept_is_given_on_creation_and_changed_by_an_edit(self) -> None:
        self.cli(FIRST_PASSWORD, "job", "create-config-backup", "--name", "Hourly", "--repo", "Main", "--keep", "72")
        code, err = self.cli(FIRST_PASSWORD, "job", "edit", "--name", "Catalog", "--keep", "30")

        self.assertEqual(code, 0, err)
        self.assertEqual([self.job(name)["config_backup"]["keep"] for name in ("Hourly", "Catalog")], [72, 30])

    def test_an_edit_that_names_nothing_is_still_refused(self) -> None:
        code, err = self.cli(NEW_PASSWORD, "job", "edit", "--name", "Catalog")

        self.assertNotEqual(code, 0)
        self.assertIn("at least one editable option", err)
        self.assertEqual(self.job("Catalog")["config_backup"]["encryption_key"], FIRST_PASSWORD)

    def test_a_job_of_another_type_takes_no_password(self) -> None:
        JOBS["job-1"] = {"id": "job-1", "name": "nightly", "job_type": "backup"}

        code, err = self.cli(NEW_PASSWORD, "job", "edit", "--name", "nightly", "--set-password")

        self.assertNotEqual(code, 0)
        self.assertIn("--set-password applies to config-backup and inventory-backup jobs only", err)


class ExportIntoARepositoryCliTests(test_rbac_cli.CliApiCase):
    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(REPOSITORIES.clear)
        self.addCleanup(BACKUPS.clear)
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        REPOSITORIES["r1"] = {"id": "r1", "name": "Main", "type": "local", "path": str(self.folder)}
        self.enterContext(FakeDiskTool().installed())
        self.enterContext(patch.object(server_identity, "server_name", lambda: "abr-01"))
        config_backup_copies.forget_summaries()

    def abr(self, *argv: str) -> tuple[int, str, str]:
        with patch.dict(os.environ, {"ABR_EXPORT_PASSWORD": FIRST_PASSWORD}):
            return self.run_cli(rbac.ADMINISTRATOR, "system", *argv)

    def test_an_export_says_where_it_went_and_how_many_earlier_ones_stay(self) -> None:
        self.abr("export", "--repo", "Main")
        code, out, err = self.abr("export", "--repo", "Main")

        self.assertEqual(code, 0, err)
        self.assertIn(f"Stored the configuration backup in repository Main as {self.folder}/.abr-catalog/", out)
        self.assertIn("The repository keeps 1 earlier configuration backup(s) of this server", out)

    def test_the_listing_names_the_server_of_each(self) -> None:
        with patch.object(server_identity, "_SERVER_ID", "server-b"):
            self.abr("export", "--repo", "Main")
        with patch.object(server_identity, "_SERVER_ID", "server-a"):
            self.abr("export", "--repo", "Main")
            code, out, err = self.abr("config-backups", "--repo", "Main")

        self.assertEqual(code, 0, err)
        rows = [line for line in out.splitlines() if "config-" in line]
        self.assertIn(" this ", rows[0])
        self.assertTrue(rows[0].startswith("current"), rows)
        self.assertIn("abr-01 (server-b)", rows[1])

    def test_an_import_of_another_servers_backup_needs_its_name(self) -> None:
        with patch.object(server_identity, "_SERVER_ID", "server-b"):
            self.abr("export", "--repo", "Main")
        BACKUPS["p1"] = {"id": "p1", "repository_id": "elsewhere"}
        with patch.object(server_identity, "_SERVER_ID", "server-a"), patch.object(
            server_identity, "persist_system_state"
        ):
            refused, _out, message = self.abr("import", "--repo", "Main")
            code, out, err = self.abr("import", "--repo", "Main", "--from-server", "abr-01")

        self.assertNotEqual(refused, 0)
        self.assertIn("abr-01 (server-b)", message)
        self.assertIn("--from-server", message)
        self.assertEqual(code, 0, err)
        self.assertIn("by server abr-01 (server-b)", out)

    def test_the_options_of_a_repository_do_not_go_with_a_file(self) -> None:
        for options in (("--previous",), ("--backup", "config-20261221T000000Z"), ("--from-server", "abr-01")):
            with self.subTest(options=options):
                code, _out, err = self.abr("import", "--file", "/nowhere/export.enc", *options)

                self.assertNotEqual(code, 0)
                self.assertIn(options[0], err)


if __name__ == "__main__":
    unittest.main()
