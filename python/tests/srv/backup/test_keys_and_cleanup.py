# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Keys given back to encrypted restore points, and the removal of orphaned sessions."""

from __future__ import annotations

import json
import os
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import uuid4

from python.srv.core.mongo_db_wrapper import BACKUPS, JOBS, REPOSITORIES, TASKS
from python.srv.core.storage_tool import StorageToolError
from python.srv.services import backup_keys, orphan_cleanup
from python.srv.services.api_errors import ApiError
from python.tests.srv.backup.test_repository_rebuild import JOB_DAILY, OLD_SERVER, _Rebuild

FIRST_KEY = "first-Key-2026"
SECOND_KEY = "second-Key-2026"


class KeyTests(_Rebuild):
    def setUp(self) -> None:
        super().setUp()
        # The key each disk backup was written with, or None for one that stored nothing
        self.written: dict[str, str | None] = {}
        self.enterContext(patch.object(backup_keys, "disk_tool_checks_keys", lambda: True))
        self.enterContext(patch.object(backup_keys, "check_backup_key", self._check))
        self.enterContext(patch.object(backup_keys, "credential_key_problem", lambda: None))

    def _check(self, repository: dict[str, Any], abr_path: str, name: str, key: str) -> bool | None:
        session = Path(abr_path).name
        if session == "broken":
            raise StorageToolError("failed to open data file")
        written = self.written[session]
        return None if written is None else written == key

    def point(self, session: str, key: str | None, *, number: int | None = 0, created: int = 1) -> None:
        self.written[session] = key
        BACKUPS[session] = {
            "id": session,
            "repository_id": "repo",
            "job_id": JOB_DAILY,
            "encryption_enabled": True,
            "encryption_key_id": number,
            "created_at": f"2026-12-{created:02d}T00:00:00+00:00",
            "artifact": {"backup_root": str(self.root / session), "disks": [{"abr_backup_name": "scsi0"}]},
        }

    def job(self) -> None:
        JOBS[JOB_DAILY] = {"id": JOB_DAILY, "name": "Daily", "task_parameters": {"encryption_enabled": True}}

    def add(self, *keys: str) -> dict[str, Any]:
        return backup_keys.add_job_keys(JOB_DAILY, {"encryption_keys": list(keys)})

    def test_each_point_keeps_the_key_that_opens_it(self) -> None:
        self.job()
        self.point("a", FIRST_KEY, number=0, created=1)
        self.point("b", SECOND_KEY, number=1, created=2)
        self.point("c", "unknown-key", number=2, created=3)

        report = self.add(FIRST_KEY, SECOND_KEY)

        self.assertEqual((BACKUPS["a"]["encryption_key"], BACKUPS["b"]["encryption_key"]), (FIRST_KEY, SECOND_KEY))
        self.assertNotIn("encryption_key", BACKUPS["c"])
        self.assertEqual(report["keyed"], [{"restore_point_id": "a", "key": 1}, {"restore_point_id": "b", "key": 2}])
        self.assertEqual(report["unmatched"], ["c"])
        self.assertTrue(report["needs_current_key"])
        self.assertNotIn(FIRST_KEY, json.dumps(report))

    def test_the_job_notes_each_key_under_the_number_of_the_manifest(self) -> None:
        self.job()
        self.point("b", SECOND_KEY, number=3)

        self.add(FIRST_KEY, SECOND_KEY)

        self.assertEqual(JOBS[JOB_DAILY]["task_parameters"]["encryption_keys"], [{"key_id": 3, "key": SECOND_KEY}])

    def test_a_point_without_data_takes_the_key_of_its_number(self) -> None:
        self.job()
        self.point("empty", None, number=0, created=2)
        self.point("a", FIRST_KEY, number=0, created=1)
        self.point("alone", None, number=7, created=3)

        report = self.add(FIRST_KEY)

        self.assertEqual(BACKUPS["empty"]["encryption_key"], FIRST_KEY)
        self.assertEqual(report["unmatched"], ["alone"])

    def test_a_point_that_cannot_be_read_is_named_and_one_with_a_key_left_alone(self) -> None:
        self.job()
        self.point("broken", FIRST_KEY)
        self.point("kept", FIRST_KEY)
        BACKUPS["kept"]["encryption_key"] = "already-there"

        report = self.add(FIRST_KEY)

        self.assertEqual([item["restore_point_id"] for item in report["errors"]], ["broken"])
        self.assertEqual((report["already_keyed"], BACKUPS["kept"]["encryption_key"]), (1, "already-there"))

    def test_no_key_and_a_tool_too_old_are_refused(self) -> None:
        self.job()
        with self.assertRaises(ApiError) as missing:
            backup_keys.add_job_keys(JOB_DAILY, {"encryption_keys": [" "]})
        with patch.object(backup_keys, "disk_tool_checks_keys", lambda: False), self.assertRaises(ApiError) as old:
            self.add(FIRST_KEY)

        self.assertEqual((missing.exception.code, old.exception.code), ("invalid_argument", "disk_tool_too_old"))


class CleanupTests(_Rebuild):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.object(orphan_cleanup, "list_repository_names", lambda *a, **kw: self.tool.list_names(*a, **kw)))
        self.enterContext(patch.object(orphan_cleanup, "remove_disk_tool_backup", self._remove))

    def _remove(self, repository: dict[str, Any], abr_path: str, name: str, **_kwargs: Any) -> None:
        for suffix in (".abri", ".abrd"):
            (Path(abr_path) / f"{name}{suffix}").unlink(missing_ok=True)

    def folder(self, *files: str, age: timedelta = timedelta(days=3), path: str | None = None) -> str:
        relative = path or f"{JOB_DAILY}/9500/{uuid4()}"
        folder = self.root / relative
        folder.mkdir(parents=True, exist_ok=True)
        stamp = time.time() - age.total_seconds()
        for name in files:
            (folder / name).write_bytes(b"data")
            os.utime(folder / name, (stamp, stamp))
        os.utime(folder, (stamp, stamp))
        return relative

    def cleanup(self, **options: Any) -> dict[str, Any]:
        return orphan_cleanup.cleanup_orphans(REPOSITORIES["repo"], **{"dry_run": False, **options})

    def test_sessions_without_a_manifest_are_removed_after_a_dry_run_named_them(self) -> None:
        interrupted = self.folder("scsi0.abri", "scsi0.abrd")
        data_only = self.folder("scsi0.abrd")

        found = self.cleanup(dry_run=True)

        self.assertEqual({item["session"] for item in found["orphans"]}, {interrupted, data_only})
        self.assertTrue((self.root / interrupted).is_dir())

        report = self.cleanup(only={item["session"] for item in found["orphans"]})

        self.assertEqual(set(report["removed"]), {interrupted, data_only})
        self.assertFalse((self.root / JOB_DAILY).exists())
        self.assertTrue(self.root.is_dir())

    def test_what_has_a_manifest_or_is_referred_to_or_running_or_new_stays(self) -> None:
        with_object = self.folder("scsi0.abri", "scsi0.abrd", "manifest.abrm")
        with_json = self.folder("scsi0.abri", "scsi0.abrd", "manifest.json")
        registered = self.folder("scsi0.abri", "scsi0.abrd")
        referred = self.folder("scsi0.abri", "scsi0.abrd")
        running = self.folder("scsi0.abri", "scsi0.abrd")
        new = self.folder("scsi0.abri", "scsi0.abrd", age=timedelta(hours=1))
        BACKUPS["p1"] = {"id": "p1", "repository_id": "repo", "artifact": {"session": registered}}
        BACKUPS["p2"] = {
            "id": "p2",
            "repository_id": "other",
            "artifact": {"disks": [{"abr_path": str(self.root / referred), "abr_backup_name": "scsi0"}]},
        }
        TASKS[running.split("/")[-1]] = {"id": running.split("/")[-1], "status": "running"}

        report = self.cleanup()

        self.assertEqual(report["removed"], [])
        self.assertEqual([item["session"] for item in report["kept"]], [new])
        for relative in (with_object, with_json, registered, referred, running, new):
            self.assertTrue((self.root / relative).is_dir(), relative)

    def test_nothing_but_session_folders_is_ever_removed(self) -> None:
        self.folder("manual.abri", "manual.abrd", path=".")
        chain = self.folder("scsi0.abri", "scsi0.abrd", path=f"{JOB_DAILY}/9500")
        named = self.folder("scsi0.abri", "scsi0.abrd", path="web-01/before-upgrade")
        foreign = self.folder("scsi0.abri", "scsi0.abrd", "notes.txt")

        report = self.cleanup()

        self.assertEqual(report["removed"], [])
        self.assertTrue((self.root / "manual.abrd").is_file())
        for relative in (chain, named, foreign):
            self.assertTrue((self.root / relative / "scsi0.abrd").is_file(), relative)
        self.assertEqual([item["session"] for item in report["kept"]], [foreign])

    def test_the_folder_of_inventory_backups_is_never_a_session(self) -> None:
        name = "abr-inventory-pve-1-20261211T020000Z.abrm"
        folder = self.folder(name, path=".abr-inventory")

        report = self.cleanup()

        self.assertEqual((report["orphans"], report["removed"], report["kept"]), ([], [], []))
        self.assertTrue((self.root / folder / name).is_file())

    def test_nothing_is_removed_while_another_server_writes_into_the_repository(self) -> None:
        orphan = self.folder("scsi0.abri", "scsi0.abrd")
        marker = self.root / ".abr-catalog" / "repository.abrm"
        marker.parent.mkdir()
        marker.write_text(
            json.dumps(
                {
                    "format": "altastor-repository",
                    "server_id": OLD_SERVER,
                    "written_at": datetime.now(timezone.utc).isoformat(),
                }
            ),
            encoding="utf-8",
        )

        with self.assertRaises(ApiError) as refused:
            self.cleanup()

        self.assertEqual(refused.exception.code, "repository_used_by_another_server")
        self.assertTrue((self.root / orphan).is_dir())


if __name__ == "__main__":
    unittest.main()
