# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The CLI's config-backup jobs against the real API (in memory)."""

from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from python.cli.parsing.parser_builder import AltaStorParserBuilder
from python.cli.services.job_service import JobService
from python.srv.core.mongo_db_wrapper import JOBS, REPOSITORIES
from python.srv.services import rbac
from python.tests.cli import test_rbac_cli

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

    def test_an_edit_that_names_nothing_is_still_refused(self) -> None:
        code, err = self.cli(NEW_PASSWORD, "job", "edit", "--name", "Catalog")

        self.assertNotEqual(code, 0)
        self.assertIn("at least one editable option", err)
        self.assertEqual(self.job("Catalog")["config_backup"]["encryption_key"], FIRST_PASSWORD)

    def test_a_job_of_another_type_takes_no_password(self) -> None:
        JOBS["job-1"] = {"id": "job-1", "name": "nightly", "job_type": "backup"}

        code, err = self.cli(NEW_PASSWORD, "job", "edit", "--name", "nightly", "--set-password")

        self.assertNotEqual(code, 0)
        self.assertIn("--set-password applies to config-backup jobs only", err)


if __name__ == "__main__":
    unittest.main()
