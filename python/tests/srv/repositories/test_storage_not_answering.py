# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

from __future__ import annotations

import shutil
import tempfile
import threading
import time
import unittest
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from python.srv.core.mongo_db_wrapper import BACKUPS, JOBS, REPOSITORIES, TASKS
from python.srv.services import share_mount
from python.srv.services.engine import point_storage, repository_records, repository_storage
from python.srv.services.inventory_backup import reading

LIMIT = 1.0


class StorageNotAnsweringTests(unittest.TestCase):
    def setUp(self) -> None:
        for store in (BACKUPS, JOBS, REPOSITORIES, TASKS):
            store.clear()
            self.addCleanup(store.clear)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.back = threading.Event()
        self.hung: set[str] = set()
        self.asked: Counter[str] = Counter()
        self.enterContext(patch.object(repository_storage, "ANSWER_SECONDS", LIMIT))
        self.enterContext(patch.object(repository_records, "shutil", SimpleNamespace(disk_usage=self.disk_usage)))
        self.addCleanup(self.storage_is_back)

    def disk_usage(self, path: str):
        self.asked[Path(path).name] += 1
        if Path(path).name in self.hung:
            self.back.wait(30)
        return shutil.disk_usage(path)

    def storage_is_back(self) -> None:
        self.hung.clear()
        self.back.set()
        for thread in self.readers():
            thread.join(10)

    def readers(self) -> list[threading.Thread]:
        return [thread for thread in threading.enumerate() if thread.name == "repository-storage"]

    def repository(self, name: str, *, hung: bool = False) -> None:
        (self.root / name).mkdir(mode=0o750)
        REPOSITORIES[name] = {"id": name, "name": name, "type": "local", "path": str(self.root / name)}
        if hung:
            self.hung.add(name)

    def listed(self) -> dict[str, dict]:
        return {item["id"]: item for item in repository_records.list_repository_records()}

    def test_the_list_names_the_storage_and_shows_the_others_as_usual(self) -> None:
        self.repository("disk")
        before = self.listed()["disk"]
        self.repository("nfs", hung=True)

        started = time.monotonic()
        items = self.listed()

        self.assertLess(time.monotonic() - started, LIMIT * 4)
        self.assertEqual((items["nfs"]["status"], items["nfs"]["storage"]["available"]), ("unavailable", False))
        self.assertEqual(
            items["nfs"]["storage"]["error"],
            f"The storage at {self.root / 'nfs'} does not answer. Check the file server or the disk that holds it",
        )
        self.assertIsNone(items["nfs"]["capacity_bytes"])
        self.assertEqual(items["disk"]["status"], "available")
        self.assertEqual(items["disk"]["storage"]["permissions"], before["storage"]["permissions"])
        self.assertEqual(items["disk"]["capacity_bytes"], before["capacity_bytes"])

    def test_a_repository_beside_it_is_answered_at_once(self) -> None:
        self.repository("nfs", hung=True)
        self.repository("disk")
        with patch.object(repository_storage, "ANSWER_SECONDS", 30):
            repository_records.start_folder_reading(REPOSITORIES["nfs"])
            started = time.monotonic()
            item = repository_records.normalize_repository_record(REPOSITORIES["disk"])
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(item["status"], "available")

    def test_many_requests_hold_one_thread_for_a_storage(self) -> None:
        self.repository("nfs", hung=True)
        with ThreadPoolExecutor(45) as pool:
            lists = list(pool.map(lambda _: self.listed(), range(45)))
        self.assertEqual({items["nfs"]["status"] for items in lists}, {"unavailable"})
        self.assertEqual(len(self.readers()), 1)
        self.assertEqual(self.asked["nfs"], 1)

    def test_only_the_first_request_waits(self) -> None:
        self.repository("nfs", hung=True)
        self.listed()
        started = time.monotonic()
        self.assertEqual(self.listed()["nfs"]["status"], "unavailable")
        self.assertLess(time.monotonic() - started, LIMIT * 0.8)

    def test_several_storages_cost_one_wait(self) -> None:
        for number in range(8):
            self.repository(f"nfs-{number}", hung=True)
        started = time.monotonic()
        items = self.listed()
        self.assertLess(time.monotonic() - started, LIMIT * 4)
        self.assertEqual({item["status"] for item in items.values()}, {"unavailable"})

    def test_it_is_available_again_when_the_storage_is_back(self) -> None:
        self.repository("nfs", hung=True)
        self.assertEqual(self.listed()["nfs"]["status"], "unavailable")
        self.storage_is_back()
        item = self.listed()["nfs"]
        self.assertEqual((item["status"], item["storage"]["error"]), ("available", None))
        self.assertEqual(self.readers(), [])

    def test_the_new_folder_of_a_moved_repository_is_read_by_itself(self) -> None:
        self.repository("nfs", hung=True)
        self.listed()
        (self.root / "moved").mkdir(mode=0o750)
        REPOSITORIES["nfs"]["path"] = str(self.root / "moved")
        self.assertEqual(self.listed()["nfs"]["status"], "available")

    def test_a_storage_mounted_anew_at_the_same_folder_is_read_by_itself(self) -> None:
        self.repository("nfs", hung=True)
        mountinfo = self.root / "mountinfo"
        self.enterContext(patch.object(share_mount, "MOUNTINFO", mountinfo))
        line = "{} 1 0:50 / " + str(self.root / "nfs") + " rw - nfs4 nas.example.test:/backups rw"
        mountinfo.write_text("1 0 8:1 / / rw - ext4 /dev/sda1 rw\n" + line.format(40) + "\n", encoding="utf-8")
        self.assertEqual(self.listed()["nfs"]["status"], "unavailable")
        self.hung.clear()
        self.assertEqual(self.listed()["nfs"]["status"], "unavailable")

        mountinfo.write_text("1 0 8:1 / / rw - ext4 /dev/sda1 rw\n" + line.format(41) + "\n", encoding="utf-8")
        self.assertEqual(self.listed()["nfs"]["status"], "available")

    def test_the_space_is_asked_for_before_the_mount_so_that_an_automatic_mount_happens(self) -> None:
        self.repository("disk")
        order: list[str] = []
        disk_usage = SimpleNamespace(disk_usage=lambda path: order.append("space") or shutil.disk_usage(path))
        with (
            patch.object(repository_records, "shutil", disk_usage),
            patch.object(repository_records, "unmounted_share_message", side_effect=lambda record: order.append("mount")),
        ):
            self.assertEqual(self.listed()["disk"]["status"], "available")
        self.assertEqual(order, ["space", "mount"])

    def hang_resolving(self) -> None:
        resolve = Path.resolve

        def hanging(path: Path, strict: bool = False) -> Path:
            if path.name in self.hung:
                self.back.wait(30)
            return resolve(path, strict)

        self.enterContext(patch.object(Path, "resolve", hanging))

    def test_a_new_repository_is_compared_with_the_path_of_a_storage_that_does_not_answer(self) -> None:
        self.repository("disk")
        self.repository("nfs", hung=True)
        self.repository("nfs-2", hung=True)
        self.hang_resolving()
        overlapping = point_storage._find_overlapping_repository

        started = time.monotonic()
        self.assertIsNone(overlapping(str(self.root / "new")))
        self.assertLess(time.monotonic() - started, LIMIT * 1.9)
        self.assertEqual(overlapping(str(self.root / "nfs" / "inside"))["id"], "nfs")
        self.assertEqual(overlapping(str(self.root / "disk" / "inside"))["id"], "disk")
        self.assertEqual(len(self.readers()), 2)

    def test_the_backups_of_another_repository_are_still_owned_by_it(self) -> None:
        self.repository("nfs", hung=True)
        self.repository("disk")
        self.hang_resolving()
        self.assertEqual(point_storage._resolve_owning_repository_id(self.root / "disk" / "job" / "vm"), "disk")
        self.assertEqual(point_storage._resolve_owning_repository_id(self.root / "nfs" / "job" / "vm"), "nfs")

    def test_the_folder_of_a_backup_to_delete_is_waited_for(self) -> None:
        self.repository("nfs", hung=True)
        link = self.root / "link"
        link.symlink_to(self.root / "nfs")
        REPOSITORIES["nfs"]["path"] = str(link)
        self.hung = {"link"}
        self.hang_resolving()
        threading.Timer(LIMIT * 1.5, self.back.set).start()
        roots = point_storage._repository_storage_roots(REPOSITORIES["nfs"])
        self.assertEqual(roots, [self.root / "nfs"])
        self.assertTrue(point_storage._path_is_within_repository(self.root / "nfs" / "job" / "vm", roots, "nfs"))

    def test_the_inventory_backups_of_the_other_repositories_are_listed(self) -> None:
        self.repository("disk")
        self.repository("nfs", hung=True)
        ask = SimpleNamespace(statvfs=lambda path: self.disk_usage(path))
        with patch.object(reading.store, "stored_names", return_value=[]) as names, patch.object(reading, "os", ask):
            listed = reading.list_backups({})
        self.assertEqual([call.args[0]["id"] for call in names.call_args_list], ["disk"])
        outcomes = {entry["id"]: entry for entry in listed["repositories"]}
        self.assertEqual(outcomes["disk"]["status"], "ok")
        self.assertEqual(outcomes["nfs"]["status"], "unavailable")
        self.assertIn("does not answer", outcomes["nfs"]["error"])

    def test_an_error_of_the_storage_is_told_as_before(self) -> None:
        self.repository("disk")
        with patch.object(repository_records, "shutil", SimpleNamespace(disk_usage=Mock(side_effect=OSError(5, "Input/output error")))):
            item = self.listed()["disk"]
        self.assertEqual((item["status"], item["storage"]["error"]), ("unavailable", "[Errno 5] Input/output error"))

    def test_an_unexpected_failure_reaches_the_request(self) -> None:
        self.repository("disk")
        with patch.object(repository_records, "unmounted_share_message", side_effect=ValueError("broken record")):
            with self.assertRaisesRegex(ValueError, "broken record"):
                self.listed()
        self.assertEqual(self.listed()["disk"]["status"], "available")

    def test_a_repository_without_a_folder_is_told_as_before(self) -> None:
        REPOSITORIES["none"] = {"id": "none", "name": "none", "type": "local", "path": ""}
        self.assertEqual(self.listed()["none"]["storage"]["error"], "Repository path is empty")
        self.assertEqual(self.readers(), [])


if __name__ == "__main__":
    unittest.main()
