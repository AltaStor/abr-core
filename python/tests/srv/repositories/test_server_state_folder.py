# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from python.srv.core.mongo_db_wrapper import BACKUPS, JOBS, REPOSITORIES
from python.srv.services import repository_shares
from python.srv.services.api_errors import ApiError
from python.srv.services.engine import (
    repository_admin,
    repository_checks,
    repository_records,
)


class ServerStateFolderTests(unittest.TestCase):
    def setUp(self) -> None:
        for catalog in (BACKUPS, JOBS, REPOSITORIES):
            catalog.clear()
        self.root = Path(tempfile.mkdtemp(prefix="abr-state-folder-")).resolve()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.addCleanup(lambda: [catalog.clear() for catalog in (BACKUPS, JOBS, REPOSITORIES)])
        os.chmod(self.root, 0o750)
        self.state = self.folder("state")
        (self.state / "credentials.key").write_text("key")
        self.home = self.folder("home/service")
        self.patch(repository_records, "_dev_tls_dir", lambda: self.state)
        self.patch(repository_records, "shipped_default", lambda _name: None)
        self.patch(repository_records, "_server_account_home", lambda: str(self.home))
        environment = patch.dict(os.environ, {repository_records.KEY_FILE_ENV: ""})
        environment.start()
        self.addCleanup(environment.stop)

    def patch(self, target, name, value) -> None:
        patcher = patch.object(target, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def folder(self, name: str, mode: int = 0o750) -> Path:
        path = self.root / name
        path.mkdir(parents=True, exist_ok=True)
        os.chmod(path, mode)
        return path

    def add(self, name: str, path: Path) -> dict:
        return repository_admin.create_repository_record({"name": name, "type": "local", "path": str(path)})

    def refused(self, call) -> ApiError:
        with self.assertRaises(ApiError) as caught:
            call()
        self.assertEqual((caught.exception.status_code, caught.exception.code), (422, "repository_path_in_server_state"))
        return caught.exception

    def test_repo_add_refuses_the_state_folder_with_no_other_repository_there(self) -> None:
        os.chmod(self.state, 0o775)

        error = self.refused(lambda: self.add("State", self.state))

        self.assertIn(f"{self.state} is the server's state folder, with its credentials key and catalog identity", error.message)
        self.assertIn("a repository is never placed there", error.message)
        self.assertEqual(error.details["state_folder"], str(self.state))
        self.assertEqual(REPOSITORIES, {})
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o775)
        self.assertEqual(sorted(item.name for item in self.state.iterdir()), ["credentials.key"])

    def test_repo_add_refuses_every_folder_above_the_state_folder(self) -> None:
        error = self.refused(lambda: self.add("Above", self.root))

        self.assertIn(f"{self.root} holds {self.state}, the server's state folder", error.message)
        self.assertEqual(REPOSITORIES, {})

    def test_a_folder_inside_the_state_folder_is_still_a_repository(self) -> None:
        inside = self.folder("state/repository")

        self.assertEqual(self.add("Inside", inside)["path"], str(inside))

    def test_a_symbolic_link_to_the_state_folder_is_refused(self) -> None:
        link = self.root / "link"
        link.symlink_to(self.state)

        self.assertIn(f"{link} is the server's state folder", self.refused(lambda: self.add("Link", link)).message)

    def test_the_configured_key_folder_is_refused_when_the_server_uses_another(self) -> None:
        configured = self.folder("configured")
        with patch.dict(os.environ, {repository_records.KEY_FILE_ENV: str(configured / "credentials.key")}):
            self.assertIn(f"{configured} is the server's state folder", self.refused(lambda: self.add("Configured", configured)).message)

    def test_the_shipped_key_folder_is_refused_when_the_environment_names_another(self) -> None:
        shipped = self.folder("shipped")
        with patch.object(repository_records, "shipped_default", lambda name: str(shipped / "credentials.key") if name == repository_records.KEY_FILE_ENV else None):
            self.assertIn(f"{shipped} is the server's state folder", self.refused(lambda: self.add("Shipped", shipped)).message)

    def test_the_check_reads_no_key_and_writes_nothing(self) -> None:
        with patch.object(repository_records, "_dev_tls_dir", lambda: self.root / "absent"), patch.dict(
            os.environ, {repository_records.KEY_FILE_ENV: str(self.root / "configured-absent" / "credentials.key")}
        ):
            self.assertIsNone(repository_records.server_state_folder(self.folder("elsewhere")))

        self.assertFalse((self.root / "absent").exists())
        self.assertFalse((self.root / "configured-absent").exists())

    def test_a_share_made_on_the_state_folder_before_is_named_by_the_share_check(self) -> None:
        record = {"type": "smb", "path": str(self.state), "metadata": {"support_hyperv": True, "share": "abr-k3j9x2qa$", "username": "abr-smb-p4m8z1wt"}}
        with patch.object(repository_shares, "is_shared", return_value=True), patch.object(repository_shares, "network_path", return_value="\\\\appliance\\abr-k3j9x2qa$"):
            problem = repository_shares.samba_serving_problem(record)

        self.assertIn(f"Samba serves {self.state} through", problem)
        self.assertIn(f"but {self.state} is the server's state folder", problem)
        self.assertIn("abr repo share del", problem)

    def test_a_share_inside_the_state_folder_is_not_named(self) -> None:
        inside = self.folder("state/repository")
        record = {"type": "smb", "path": str(inside), "metadata": {"support_hyperv": True, "share": "abr-k3j9x2qa$", "username": "abr-smb-p4m8z1wt"}}
        with patch.object(repository_shares, "is_shared", return_value=True), patch.object(repository_shares, "include_problem", return_value=None), patch.object(
            repository_shares, "_read_configured_shares", return_value={"abr-k3j9x2qa$"}
        ):
            self.assertIsNone(repository_shares.samba_serving_problem(record))

    def test_the_home_folder_of_the_servers_account_and_the_folders_above_it_are_refused(self) -> None:
        self.assertIn("is the home folder of the server's account", self.refused(lambda: self.add("Home", self.home)).message)
        self.assertIn(f"holds {self.home}", self.refused(lambda: self.add("HomeAbove", self.home.parent)).message)
        self.assertEqual(REPOSITORIES, {})

    def test_repo_edit_refuses_to_move_a_repository_to_the_state_folder(self) -> None:
        start = self.folder("start")
        record = self.add("Moving", start)

        self.refused(lambda: repository_admin.edit_repository_record(record["id"], {"path": str(self.state)}))

        self.assertEqual(REPOSITORIES[record["id"]]["path"], str(start))

    def test_an_edit_that_keeps_the_path_is_not_checked_again(self) -> None:
        start = self.folder("kept")
        record = self.add("Kept", start)

        with patch.object(repository_checks, "_refuse_server_state_folder") as check:
            updated = repository_admin.edit_repository_record(record["id"], {"path": str(start), "description": "same"})

        check.assert_not_called()
        self.assertEqual(updated["description"], "same")


if __name__ == "__main__":
    unittest.main()
