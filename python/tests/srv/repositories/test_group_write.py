# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The folder of an SMB repository an admin shares by hand keeps the group's write for the hosts, and the disk tool is
told to open it all the same. The folders of its backups, and every other repository, are opened as before."""

from __future__ import annotations

import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from python.srv.core import storage_tool
from python.srv.core.mongo_db_wrapper import BACKUPS
from python.srv.services.engine import repository_checks, repository_records

HAND_SHARE = {
    "id": "hand",
    "type": "smb",
    "path": "/srv/share/backups",
    "metadata": {"server": "nas.example.test", "share": "backups"},
}
OWN_SHARE = {
    "id": "own",
    "type": "smb",
    "path": "/var/lib/altastor-backup/repo",
    "metadata": {"support_hyperv": True, "share": "abr-1a2b3c4d$"},
}
LOCAL = {"id": "local", "type": "local", "path": "/srv/backups"}


def tool_takes_group_write(takes: bool = True):
    return patch.object(storage_tool, "disk_tool_takes_group_write", return_value=takes)


class GroupWriteArgumentTests(unittest.TestCase):
    def args(self, repository: dict, *, takes: bool = True, **options) -> list[str]:
        with tool_takes_group_write(takes):
            return storage_tool.disk_tool_storage_args(repository, **options)

    def test_a_folder_shared_by_hand_is_opened_with_the_group_write(self) -> None:
        self.assertEqual(self.args(HAND_SHARE), ["--mode", "file", "--folder", "/srv/share/backups", "--group-write"])

    def test_the_repository_folder_that_is_created_gets_both_options(self) -> None:
        args = self.args(HAND_SHARE, abr_path="/srv/share/backups/", create_folder=True)

        self.assertEqual(args[-2:], ["--create-folder", "--group-write"])

    def test_the_folder_of_a_backup_is_opened_as_before(self) -> None:
        args = self.args(HAND_SHARE, abr_path="/srv/share/backups/job/vm/session", create_folder=True)

        self.assertNotIn("--group-write", args)

    def test_an_older_tool_is_not_given_the_option(self) -> None:
        self.assertNotIn("--group-write", self.args(HAND_SHARE, takes=False))

    def test_other_repositories_are_opened_as_before(self) -> None:
        for repository in (LOCAL, OWN_SHARE):
            with self.subTest(repository=repository["id"]):
                self.assertNotIn("--group-write", self.args(repository))

    def test_a_copy_never_reads_its_chain_with_the_option(self) -> None:
        for folder in ("/srv/share/backups/job/vm", "/srv/share/backups"):
            with self.subTest(folder=folder), tool_takes_group_write():
                args = storage_tool.disk_tool_source_storage_args(HAND_SHARE, abr_path=folder)

                self.assertEqual(args, ["--source-mode", "file", "--source-folder", folder, "--source-path", ""])


class GroupWriteProbeTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        storage_tool._tool_help_answers.clear()
        self.addCleanup(storage_tool._tool_help_answers.clear)

    def launcher(self, help_text: str) -> Path:
        launcher = self.folder / "abr-vmdk-tool.sh"
        launcher.write_text(f"#!/bin/sh\necho '{help_text}'\n", encoding="utf-8")
        launcher.chmod(launcher.stat().st_mode | stat.S_IXUSR)
        return launcher

    def test_a_tool_whose_help_names_the_option_takes_it(self) -> None:
        launcher = self.launcher("--group-write Accept a storage folder its group may write into")

        self.assertTrue(storage_tool.disk_tool_takes_group_write(launcher))

    def test_an_older_tool_does_not(self) -> None:
        self.assertFalse(storage_tool.disk_tool_takes_group_write(self.launcher("--create-folder Create the folder")))


class GroupWriteFolderModeTests(unittest.TestCase):
    def setUp(self) -> None:
        BACKUPS.clear()
        self.addCleanup(BACKUPS.clear)
        self.root = Path(tempfile.mkdtemp(prefix="abr-group-write-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def folder(self, name: str, mode: int) -> Path:
        path = self.root / name
        path.mkdir(parents=True, exist_ok=True)
        os.chmod(path, mode)
        return path

    def test_the_reader_takes_the_group_write_only_when_it_is_told_to(self) -> None:
        refuses = repository_records._reader_refuses_folder_mode
        self.assertTrue(refuses(0o770))
        self.assertFalse(refuses(0o770, group_write=True))
        self.assertFalse(refuses(0o2770, group_write=True))
        self.assertTrue(refuses(0o771, group_write=True))
        self.assertTrue(refuses(0o775, group_write=True))

    def warnings(self, path: Path, *, group_write: bool) -> list[str]:
        permissions = repository_records._local_path_permissions(path)
        return repository_records._local_repository_permission_warnings(path, permissions, group_write=group_write)

    def test_a_folder_shared_by_hand_is_not_warned_of_when_the_tool_opens_it(self) -> None:
        path = self.folder("by-hand", 0o2770)

        self.assertEqual(self.warnings(path, group_write=True), [])
        self.assertIn("which abr-vmdk-tool refuses", self.warnings(path, group_write=False)[0])

    def test_verify_still_names_a_backup_folder_the_hosts_may_write_into(self) -> None:
        path = self.folder("share", 0o2770)
        record = {**HAND_SHARE, "path": str(path)}
        session = self.folder("share/job/vm/session", 0o2770)
        BACKUPS["p1"] = {
            "id": "p1",
            "repository_id": record["id"],
            "artifact": {"disks": [{"abr_path": str(session), "abr_backup_name": "disk"}]},
        }

        # The NBD plugin reads the folders of backups and takes nothing but 750, whatever the disk tool takes.
        for takes in (True, False):
            with self.subTest(tool_takes_the_option=takes), tool_takes_group_write(takes):
                self.assertIn(f"{session} (0770)", repository_checks._backup_folder_mode_problem(record, path))

    def test_narrowing_a_folder_shared_by_hand_says_what_the_reader_needs(self) -> None:
        path = self.folder("by-hand-open", 0o775)

        note = repository_checks.narrow_repository_folder({**HAND_SHARE, "path": str(path)})

        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o770)
        self.assertIn("had mode 0775 and has 0770 now", note)
        self.assertTrue(note.endswith("only when others have no access to it"))


if __name__ == "__main__":
    unittest.main()
